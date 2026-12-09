import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Dict, List, Optional, Tuple
from sqlalchemy import select

from app.core.config import settings
from app.core.utils import normalize_title
from app.db.database import AsyncSessionLocal
from app.db.models import DownloadLink, MediaMetadata, MediaTechMeta, ScrapedURL
from app.debrid.debrid import debrid_service
from app.services import download_policy, download_transport
from app.services.downloader import downloader_service
from app.services.parser_service import parser_service

logger = logging.getLogger(__name__)


@dataclass
class _UrlLinkContext:
    meta: MediaTechMeta
    size: Optional[str] = None
    size_bytes: Optional[int] = None


async def _record_debrid_error(orig_url: str, error_val: object) -> None:
    if isinstance(error_val, dict):
        err_msg = error_val.get("message") or error_val.get("code") or str(error_val)
    else:
        err_msg = str(error_val)
    err_msg = err_msg.strip() or "Debrid unlock failed"
    logger.error(f"[API] Failed to unlock {orig_url}: {err_msg}")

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
        logger.error(f"[API] Error saving debrid error: {e}")


async def _unlock_and_deduplicate(urls: List[str]) -> List[Tuple[str, str, str]]:
    logger.info(f"[API] Unlocking {len(urls)} links in parallel...")

    async def unlock_one(url: str) -> dict:
        if download_transport.is_youtube_url(url):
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
            logger.info(f"[API] Skipping duplicate mirror link in batch: {filename}")
            continue

        seen_mirrors.add(mirror_key)
        valid_downloads.append((orig_url, link, filename))

    return valid_downloads


async def _fetch_urls_metadata(urls: List[str], is_auto: bool = False) -> Dict[str, _UrlLinkContext]:
    url_to_ctx: Dict[str, _UrlLinkContext] = {}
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
            meta = MediaTechMeta.from_orm(
                row,
                category=row.category or "movie",
                title=final_title,
                year=row.year or row.year_1,
                is_auto=is_auto,
            )
            url_to_ctx[row.url.strip()] = _UrlLinkContext(
                meta=meta,
                size=row.size,
                size_bytes=row.size_bytes,
            )

    return url_to_ctx


async def run_download_task(urls: List[str], is_auto: bool = False) -> None:
    """Background task to unlock, filter, and download files."""
    valid_downloads = await _unlock_and_deduplicate(urls)
    if not valid_downloads:
        return

    url_to_ctx = await _fetch_urls_metadata(urls, is_auto=is_auto)

    if is_auto:
        filtered_downloads = []
        async with AsyncSessionLocal() as session:
            for item in valid_downloads:
                ctx = url_to_ctx.get(item[0].strip()) or _UrlLinkContext(
                    meta=MediaTechMeta(category="movie", is_auto=True)
                )
                if await download_policy.should_auto_download(
                    session,
                    ctx.meta,
                    size=ctx.size,
                    size_bytes=ctx.size_bytes,
                    active_group_names=downloader_service.active_downloads.keys(),
                ):
                    filtered_downloads.append(item)
    else:
        filtered_downloads = valid_downloads

    if not filtered_downloads:
        return

    downloader_service.pre_register_files([(d[1], d[2]) for d in filtered_downloads])
    logger.info(f"[API] Starting {len(filtered_downloads)} downloads concurrently...")

    sem = asyncio.Semaphore(1)

    async def download_one(orig_url: str, link: str, filename: str) -> None:
        ctx = url_to_ctx.get(orig_url.strip())
        meta = ctx.meta if ctx else MediaTechMeta(category="movie", is_auto=is_auto)
        async with sem:
            await downloader_service.download_file(link, filename, meta=meta)

    await asyncio.gather(*(download_one(orig, link, fname) for orig, link, fname in filtered_downloads))
