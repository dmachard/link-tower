import asyncio
import os
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

from sqlalchemy import select

from app.core.config import settings
from app.core.utils import get_quality_score, normalize_title, parse_size
from app.db.database import AsyncSessionLocal
from app.db.models import DownloadHistory, DownloadLink, MediaMetadata, ScrapedURL
from app.debrid.debrid import debrid_service
from app.services.downloader import downloader_service
from app.services.parser_service import parser_service

_ARCHIVE_EXTENSIONS = (".rar", ".zip", ".7z")


def _candidate_from_parsed(parsed: dict) -> SimpleNamespace:
    return SimpleNamespace(
        resolution=parsed.get("resolution"),
        language=", ".join(parsed.get("languages", [])),
        v_quality=parsed.get("v_quality"),
        quality=parsed.get("quality"),
        audio=parsed.get("audio"),
        codec=parsed.get("codec"),
    )


def _matches_media(
    parsed: dict,
    fallback_name: str,
    target_norm: str,
    target_year: Optional[object],
    category: Optional[str],
    target_season: Optional[str],
    target_episode: Optional[str],
) -> bool:
    if category == "series":
        if str(target_season) != str(parsed.get("season")) or str(target_episode) != str(parsed.get("episode")):
            return False

    item_norm = normalize_title(parsed.get("title", fallback_name))
    if item_norm != target_norm:
        return False

    item_year = parsed.get("year")
    return not target_year or not item_year or str(target_year) == str(item_year)


async def _record_debrid_error(orig_url: str, error_val: object) -> None:
    if isinstance(error_val, dict):
        err_msg = error_val.get("message") or error_val.get("code") or str(error_val)
    else:
        err_msg = str(error_val)
    err_msg = err_msg.strip() or "Debrid unlock failed"
    print(f"[API] Failed to unlock {orig_url}: {err_msg}")

    try:
        async with AsyncSessionLocal() as session:
            result = await session.execute(select(ScrapedURL).where(ScrapedURL.url == orig_url))
            existing = result.scalar_one_or_none()
            status = f"failed: {err_msg[:100]}"
            if existing:
                existing.status = status
                existing.last_scraped = datetime.now(timezone.utc)
                existing.source_name = "Debrid"
            else:
                session.add(ScrapedURL(url=orig_url, source_name="Debrid", status=status))
            await session.commit()
    except Exception as e:
        print(f"[API] Error saving debrid error: {e}")


async def _unlock_and_deduplicate(urls: List[str]) -> List[Tuple[str, str, str]]:
    print(f"[API] Unlocking {len(urls)} links in parallel...")

    async def unlock_one(url: str) -> dict:
        if "youtube.com/" in url or "youtu.be/" in url:
            return {"status": "success", "data": {"link": url, "filename": "YouTube Video"}}
        return await debrid_service.unlock_link(url)

    results = await asyncio.gather(*(unlock_one(url) for url in urls))
    valid_downloads: List[Tuple[str, str, str]] = []
    seen_mirrors = set()

    for orig_url, res in zip(urls, results):
        if res.get("status") != "success":
            await _record_debrid_error(orig_url, res.get("error", "Unknown error"))
            continue

        data = res.get("data", {})
        link = data.get("link")
        filename = data.get("filename")
        if not link or not filename:
            continue

        parsed = parser_service.parse_filename(filename)
        part_match = re.search(r"\.part(\d+)\.rar$", filename, re.I)
        part_str = part_match.group(1) if part_match else "1"
        mirror_key = (
            normalize_title(parsed.get("title", filename)),
            parsed.get("year"),
            parsed.get("season"),
            parsed.get("episode"),
            parsed.get("resolution"),
            parsed.get("quality"),
            parsed.get("codec"),
            part_str,
        )
        if mirror_key in seen_mirrors:
            print(f"[API] Skipping duplicate mirror link in batch: {filename}")
            continue

        seen_mirrors.add(mirror_key)
        valid_downloads.append((orig_url, link, filename))

    return valid_downloads


async def _fetch_urls_metadata(urls: List[str]) -> Dict[str, dict]:
    url_to_meta: Dict[str, dict] = {}
    async with AsyncSessionLocal() as session:
        stmt = (
            select(
                DownloadLink.url,
                DownloadLink.category,
                MediaMetadata.title_fr,
                MediaMetadata.official_title,
                DownloadLink.title,
                DownloadLink.filename,
                MediaMetadata.year,
                DownloadLink.year,
                DownloadLink.imdb_id,
                DownloadLink.season,
                DownloadLink.episode,
                DownloadLink.resolution,
                DownloadLink.quality,
                DownloadLink.language,
                DownloadLink.v_quality,
                DownloadLink.codec,
                DownloadLink.network,
                DownloadLink.audio,
                DownloadLink.channels,
                DownloadLink.size,
                DownloadLink.size_bytes,
            )
            .outerjoin(MediaMetadata, DownloadLink.imdb_id == MediaMetadata.imdb_id)
            .where(DownloadLink.url.in_(urls))
        )
        result = await session.execute(stmt)
        for row in result:
            if settings.DEFAULT_LANGUAGE == "fr":
                title_candidates = [row.title_fr, row.official_title, row.title, row.filename]
            else:
                title_candidates = [row.official_title, row.title_fr, row.title, row.filename]

            final_title = next((t for t in title_candidates if t), "Unknown-Series")
            url_to_meta[row.url.strip()] = {
                "category": row.category or "movie",
                "title": final_title,
                "year": row.year or row.year_1,
                "imdb_id": row.imdb_id,
                "season": row.season,
                "episode": row.episode,
                "resolution": row.resolution,
                "quality": row.quality,
                "language": row.language,
                "v_quality": row.v_quality,
                "codec": row.codec,
                "network": row.network,
                "audio": row.audio,
                "channels": row.channels,
                "size": row.size,
                "size_bytes": row.size_bytes,
            }

    return url_to_meta


async def _find_existing_versions(session, meta: dict) -> list:
    category = meta.get("category")
    title = meta.get("title")
    imdb_id = meta.get("imdb_id")
    target_season = meta.get("season")
    target_episode = meta.get("episode")

    h_stmt = select(DownloadHistory).where(DownloadHistory.category == category)
    if category == "series":
        h_stmt = h_stmt.where(
            DownloadHistory.season == target_season,
            DownloadHistory.episode == target_episode,
        )
    history_rows = list((await session.execute(h_stmt)).scalars().all())

    target_parsed = parser_service.parse_filename(title)
    target_norm = normalize_title(target_parsed.get("title", title))
    target_year = target_parsed.get("year") or meta.get("year")

    existing = []
    for ex in history_rows:
        if imdb_id and ex.imdb_id and not imdb_id.startswith("local_") and not ex.imdb_id.startswith("local_"):
            if imdb_id == ex.imdb_id:
                existing.append(ex)
                continue

        ex_parsed = parser_service.parse_filename(ex.title)
        ex_norm = normalize_title(ex_parsed.get("title", ex.title))
        ex_year = ex_parsed.get("year") or ex.year
        if ex_norm == target_norm and (not target_year or not ex_year or str(target_year) == str(ex_year)):
            existing.append(ex)

    if os.path.exists(settings.DOWNLOAD_DIR):
        valid_exts = tuple(settings.VIDEO_EXTENSIONS) + _ARCHIVE_EXTENSIONS
        for local_item in os.listdir(settings.DOWNLOAD_DIR):
            local_path = os.path.join(settings.DOWNLOAD_DIR, local_item)
            if not (os.path.isfile(local_path) and local_item.lower().endswith(valid_exts)):
                continue
            local_parsed = parser_service.parse_filename(local_item)
            if _matches_media(local_parsed, local_item, target_norm, target_year, category, target_season, target_episode):
                existing.append(_candidate_from_parsed(local_parsed))

    try:
        for active_group in downloader_service.active_downloads:
            active_parsed = parser_service.parse_filename(active_group)
            if _matches_media(active_parsed, active_group, target_norm, target_year, category, target_season, target_episode):
                existing.append(_candidate_from_parsed(active_parsed))
    except Exception as e:
        print(f"[API] Error checking active downloads: {e}")

    return existing


async def _should_auto_download(session, meta: dict) -> bool:
    title = meta.get("title")
    existing = await _find_existing_versions(session, meta)
    if existing:
        new_score = get_quality_score(
            meta.get("resolution"),
            meta.get("language"),
            meta.get("v_quality"),
            meta.get("quality"),
            meta.get("audio"),
            meta.get("codec"),
        )
        for ex in existing:
            ex_score = get_quality_score(
                ex.resolution,
                ex.language,
                ex.v_quality,
                ex.quality,
                ex.audio,
                ex.codec,
            )
            if ex_score >= new_score:
                print(f"[API] Skipping auto-download for {title}: Already have same or better quality.")
                return False
        print(f"[API] Upgrade detected for {title}: {meta.get('resolution')} is better than existing.")

    if settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
        link_size_bytes = meta.get("size_bytes")
        if not link_size_bytes and meta.get("size"):
            try:
                link_size_bytes = parse_size(meta.get("size"))
            except Exception:
                link_size_bytes = 0
        if link_size_bytes and link_size_bytes > settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
            print(
                f"[API] Skipping auto-download for {title}: "
                f"Size {meta.get('size')} exceeds the limit of {settings.AUTO_DOWNLOAD_LOWER_THAN}."
            )
            return False

    if not settings.AUTO_DOWNLOAD_SERIES_PACKS and meta.get("category") == "series":
        if meta.get("season") and not meta.get("episode"):
            print(f"[API] Skipping auto-download for {title}: Series packs are disabled in settings.")
            return False

    return True


async def run_download_task(urls: List[str], is_auto: bool = False):
    """Background task to unlock, filter, and download files."""
    valid_downloads = await _unlock_and_deduplicate(urls)
    if not valid_downloads:
        return

    url_to_meta = await _fetch_urls_metadata(urls)

    if is_auto:
        filtered_downloads = []
        async with AsyncSessionLocal() as session:
            for item in valid_downloads:
                meta = url_to_meta.get(item[0].strip(), {})
                if await _should_auto_download(session, meta):
                    filtered_downloads.append(item)
    else:
        filtered_downloads = valid_downloads

    if not filtered_downloads:
        return

    downloader_service.pre_register_files([(d[1], d[2]) for d in filtered_downloads])
    print(f"[API] Starting {len(filtered_downloads)} downloads concurrently...")

    sem = asyncio.Semaphore(1)

    async def download_one(orig_url: str, link: str, filename: str):
        meta = url_to_meta.get(orig_url.strip(), {})
        async with sem:
            await downloader_service.download_file(
                link,
                filename,
                category=meta.get("category", "movie"),
                title=meta.get("title"),
                year=meta.get("year"),
                is_auto=is_auto,
                imdb_id=meta.get("imdb_id"),
                season=meta.get("season"),
                episode=meta.get("episode"),
                resolution=meta.get("resolution"),
                quality=meta.get("quality"),
                language=meta.get("language"),
                v_quality=meta.get("v_quality"),
                codec=meta.get("codec"),
                network=meta.get("network"),
                audio=meta.get("audio"),
                channels=meta.get("channels"),
            )

    await asyncio.gather(*(download_one(orig, link, fname) for orig, link, fname in filtered_downloads))
