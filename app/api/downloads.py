import asyncio
import shutil
from typing import List
from pathlib import Path
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends
from fastapi.responses import FileResponse
from sqlalchemy import select, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.utils import format_size, get_quality_score
from app.services.downloader import downloader_service
from app.services.library_service import library_service
from app.debrid.debrid import debrid_service
from app.db.database import get_db, AsyncSessionLocal
from app.db.models import DownloadHistory
from pydantic import BaseModel

router = APIRouter()

class DownloadRequest(BaseModel):
    urls: List[str]
    is_auto: bool = False

@router.get("/active-downloads")
async def get_active_downloads():
    """
    Returns the list of active downloads from the downloader service.
    """
    return downloader_service.active_downloads

@router.delete("/active-downloads/{group_name}")
async def delete_active_download(group_name: str):
    """
    Removes an active download from the active list.
    """
    await downloader_service.delete_group(group_name)
    return {"status": "success"}

@router.post("/active-downloads/{group_name}/pause")
async def pause_active_download(group_name: str):
    """
    Pauses an active download group.
    """
    await downloader_service.pause_group(group_name)
    return {"status": "success"}

@router.post("/active-downloads/{group_name}/resume")
async def resume_active_download(group_name: str):
    """
    Resumes or retries a paused/error active download group.
    """
    await downloader_service.resume_group(group_name)
    return {"status": "success"}

@router.get("/downloads")
async def get_downloads(db: AsyncSession = Depends(get_db)):
    """
    Lists completed downloads from DownloadHistory and current download directory.
    """
    files_dict = {}

    # 1. From database history (completed downloads)
    stmt = select(DownloadHistory).order_by(DownloadHistory.download_date.desc()).limit(200)
    result = await db.execute(stmt)
    history_items = result.scalars().all()

    for h in history_items:
        if not h.filename or h.filename in files_dict:
            continue

        file_path = Path(settings.DOWNLOAD_DIR) / h.filename
        if not file_path.exists():
            file_path = library_service.find_in_library(h.filename)

        size_bytes = 0
        if file_path and file_path.exists():
            try:
                size_bytes = file_path.stat().st_size
            except OSError:
                pass

        mod_time = h.download_date.isoformat() if h.download_date else datetime.now(timezone.utc).isoformat()
        files_dict[h.filename] = {
            "name": h.filename,
            "is_dir": False,
            "size": format_size(size_bytes),
            "size_bytes": size_bytes,
            "modified": mod_time
        }

    # 2. From download directory (files in-transit, YouTube, unorganized, etc.)
    download_dir = Path(settings.DOWNLOAD_DIR)
    if download_dir.exists():
        for item in download_dir.iterdir():
            if item.name in files_dict:
                continue
            try:
                if item.is_dir():
                    continue
                if item.suffix.lower() not in settings.VIDEO_EXTENSIONS:
                    continue
                stats = item.stat()
                files_dict[item.name] = {
                    "name": item.name,
                    "is_dir": False,
                    "size": format_size(stats.st_size),
                    "size_bytes": stats.st_size,
                    "modified": datetime.fromtimestamp(stats.st_mtime, tz=timezone.utc).isoformat()
                }
            except (FileNotFoundError, OSError):
                continue

    # Sort by date desc
    return sorted(files_dict.values(), key=lambda x: x["modified"], reverse=True)

@router.delete("/downloads")
async def clear_all_downloads(db: AsyncSession = Depends(get_db)):
    """
    Clears all completed download records from history and cleans leftover files in download directory.
    Does NOT delete files in the library (films/series/youtube).
    """
    # 1. Clear DownloadHistory
    await db.execute(delete(DownloadHistory))
    await db.commit()

    # 2. Clean download directory
    download_dir = Path(settings.DOWNLOAD_DIR)
    if download_dir.exists():
        for item in download_dir.iterdir():
            try:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            except Exception as e:
                print(f"[DOWNLOADS] Error clearing {item}: {e}")

    return {"status": "success", "message": "All downloads cleared from interface"}

@router.delete("/downloads/{filename}")
async def delete_download(filename: str, db: AsyncSession = Depends(get_db)):
    """
    Deletes a download from history / interface.
    Does NOT delete the organized media file from library.
    Removes from download_history and cleans leftover in download dir if any.
    """
    # 1. Remove from download_history
    stmt = delete(DownloadHistory).where(DownloadHistory.filename == filename)
    await db.execute(stmt)
    await db.commit()

    # 2. If present in download directory, remove from download dir
    path = Path(settings.DOWNLOAD_DIR) / filename
    try:
        if path.exists() or path.is_symlink():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
    except Exception as e:
        print(f"[DOWNLOADS] Error unlinking {path}: {e}")

    return {"status": "success"}

@router.get("/downloads/file/{filename}")
async def download_file_to_pc(filename: str):
    """
    Serves a file from the download directory or library to the client PC.
    """
    path = Path(settings.DOWNLOAD_DIR) / filename
    allowed_dirs = [
        Path(settings.DOWNLOAD_DIR).resolve(),
        Path(settings.LIBRARY_MOVIES_DIR).resolve(),
        Path(settings.LIBRARY_SERIES_DIR).resolve(),
        Path(settings.LIBRARY_YOUTUBE_DIR).resolve()
    ]

    if not path.exists():
        lib_path = library_service.find_in_library(filename)
        if lib_path and lib_path.exists():
            path = lib_path
        else:
            raise HTTPException(status_code=404, detail="File not found")

    if path.is_dir():
        raise HTTPException(status_code=400, detail="Cannot download a directory. Please extract it first.")

    resolved_path = path.resolve()
    if not any(resolved_path.is_relative_to(allowed_dir) for allowed_dir in allowed_dirs):
        raise HTTPException(status_code=403, detail="Access denied")

    return FileResponse(str(path), filename=filename)


async def run_download_task(urls: List[str], is_auto: bool = False):
    """
    Background task to unlock and download files.
    """
    client = debrid_service
    
    # 1. Unlock all links in parallel
    print(f"[API] Unlocking {len(urls)} links in parallel...")
    async def unlock_helper(url: str):
        if "youtube.com/" in url or "youtu.be/" in url:
            return {
                "status": "success",
                "data": {
                    "link": url,
                    "filename": "YouTube Video"
                }
            }
        return await client.unlock_link(url)

    unlock_tasks = [unlock_helper(url) for url in urls]
    results = await asyncio.gather(*unlock_tasks)
    
    valid_downloads = [] # List of (orig_url, unlocked_link, filename)
    seen_mirrors = set()
    from app.services.parser_service import parser_service
    from app.core.utils import normalize_title
    
    for idx, res in enumerate(results):
        orig_url = urls[idx]
        if res.get("status") == "success":
            data = res.get("data", {})
            link = data.get("link")
            filename = data.get("filename")
            if link and filename:
                parsed = parser_service.parse_filename(filename)
                import re
                part_match = re.search(r'\.part(\d+)\.rar$', filename, re.I)
                part_str = part_match.group(1) if part_match else "1"
                
                mirror_key = (
                    normalize_title(parsed.get("title", filename)),
                    parsed.get("year"),
                    parsed.get("season"),
                    parsed.get("episode"),
                    parsed.get("resolution"),
                    parsed.get("quality"),
                    parsed.get("codec"),
                    part_str
                )
                if mirror_key in seen_mirrors:
                    print(f"[API] Skipping duplicate mirror link in batch: {filename}")
                    continue
                seen_mirrors.add(mirror_key)
                valid_downloads.append((orig_url, link, filename))
        else:
            error_val = res.get('error', 'Unknown error')
            if isinstance(error_val, dict):
                err_msg = error_val.get('message') or error_val.get('code') or str(error_val)
            else:
                err_msg = str(error_val)
            err_msg = err_msg.strip() or "Debrid unlock failed"
            print(f"[API] Failed to unlock {orig_url}: {err_msg}")
            try:
                from app.db.models import ScrapedURL
                async with AsyncSessionLocal() as session:
                    q = await session.execute(select(ScrapedURL).where(ScrapedURL.url == orig_url))
                    existing = q.scalar_one_or_none()
                    if existing:
                        existing.status = f"failed: {err_msg[:100]}"
                        existing.last_scraped = datetime.now(timezone.utc)
                        existing.source_name = "Debrid"
                    else:
                        session.add(ScrapedURL(url=orig_url, source_name="Debrid", status=f"failed: {err_msg[:100]}"))
                    await session.commit()
            except Exception as e:
                print(f"[API] Error saving debrid error: {e}")

    if not valid_downloads:
        return

    # 3. Start downloads sequentially (one by one)
    sem = asyncio.Semaphore(1)

    async def sem_download(link, filename, category, title, year, imdb_id, season, episode, resolution, quality, language, v_quality, codec, network, audio, channels):
        async with sem:
            await downloader_service.download_file(
                link, filename, category=category, title=title, 
                year=year, is_auto=is_auto, imdb_id=imdb_id,
                season=season, episode=episode, resolution=resolution, quality=quality,
                language=language, v_quality=v_quality, codec=codec, network=network,
                audio=audio, channels=channels
            )

    # 4. Fetch metadata from DB for these URLs - Prioritize Official Metadata
    url_to_meta = {}
    async with AsyncSessionLocal() as session:
        from app.db.models import DownloadLink, MediaMetadata
        from sqlalchemy import func

        # Determine title priority based on default language
        if settings.DEFAULT_LANGUAGE == "fr":
            title_priority = [MediaMetadata.title_fr, MediaMetadata.official_title, DownloadLink.title, DownloadLink.filename]
        else:
            title_priority = [MediaMetadata.official_title, MediaMetadata.title_fr, DownloadLink.title, DownloadLink.filename]
        
        stmt = select(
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
            DownloadLink.size_bytes
        ).outerjoin(
            MediaMetadata, DownloadLink.imdb_id == MediaMetadata.imdb_id
        ).where(DownloadLink.url.in_(urls))
        
        result = await session.execute(stmt)
        for row in result:
            # Robust title fallback in Python (handles None AND empty strings)
            # order: fr -> official -> ptn_title -> filename
            if settings.DEFAULT_LANGUAGE == "fr":
                title_candidates = [row.title_fr, row.official_title, row.title, row.filename]
            else:
                title_candidates = [row.official_title, row.title_fr, row.title, row.filename]
            
            final_title = next((t for t in title_candidates if t), "Unknown-Series")
            final_year = row.year or row.year_1 # SQLAlchemy suffix for double 'year' column
            
            url_to_meta[row.url.strip()] = {
                "category": row.category or "movie",
                "title": final_title,
                "year": final_year,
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
                "size_bytes": row.size_bytes
            }

    # 5. Filter for Auto-download: Skip if already downloaded with same or better quality
    filtered_downloads = []
    if is_auto:
        from app.db.models import DownloadHistory
        from sqlalchemy import and_, or_, func
        async with AsyncSessionLocal() as session:
            for orig_url, link, filename in valid_downloads:
                meta = url_to_meta.get(orig_url.strip(), {})
                title = meta.get("title")
                imdb_id = meta.get("imdb_id")
                
                # Check history
                h_stmt = select(DownloadHistory).where(DownloadHistory.category == meta.get("category"))
                
                # For series, also match season/episode
                if meta.get("category") == "series":
                    h_stmt = h_stmt.where(
                        DownloadHistory.season == meta.get("season"),
                        DownloadHistory.episode == meta.get("episode")
                    )

                h_res = await session.execute(h_stmt)
                existing = list(h_res.scalars().all())
                
                from app.core.utils import normalize_title
                from app.services.parser_service import parser_service
                import os
                
                target_parsed = parser_service.parse_filename(title)
                clean_target = target_parsed.get("title", title)
                target_norm = normalize_title(clean_target)
                target_year = target_parsed.get("year") or meta.get("year")
                target_season = meta.get("season")
                target_episode = meta.get("episode")
                
                if existing:
                    existing_filtered = []
                    for ex in existing:
                        # 1. Match by imdb_id if both have a valid one
                        if imdb_id and ex.imdb_id and not imdb_id.startswith("local_") and not ex.imdb_id.startswith("local_"):
                            if imdb_id == ex.imdb_id:
                                existing_filtered.append(ex)
                                continue
                        
                        # 2. Match by normalized title and year (fallback or if no imdb_id match)
                        ex_parsed = parser_service.parse_filename(ex.title)
                        clean_ex = ex_parsed.get("title", ex.title)
                        ex_year = ex_parsed.get("year") or ex.year
                        
                        if normalize_title(clean_ex) == target_norm:
                            if target_year and ex_year:
                                if str(target_year) == str(ex_year):
                                    existing_filtered.append(ex)
                            else:
                                existing_filtered.append(ex)
                    existing = existing_filtered
                
                # Also check physical files in the download directory
                if os.path.exists(settings.DOWNLOAD_DIR):
                    valid_exts = tuple(settings.VIDEO_EXTENSIONS + ['.rar', '.zip', '.7z'])
                    for local_item in os.listdir(settings.DOWNLOAD_DIR):
                        local_path = os.path.join(settings.DOWNLOAD_DIR, local_item)
                        if os.path.isfile(local_path) and local_item.lower().endswith(valid_exts):
                            local_parsed = parser_service.parse_filename(local_item)
                            local_norm = normalize_title(local_parsed.get("title", local_item))
                            local_year = local_parsed.get("year")
                            local_season = local_parsed.get("season")
                            local_episode = local_parsed.get("episode")
                            
                            if meta.get("category") == "series":
                                if str(target_season) != str(local_season) or str(target_episode) != str(local_episode):
                                    continue
                            
                            if local_norm == target_norm:
                                if not target_year or not local_year or str(target_year) == str(local_year):
                                    class LocalFileMock:
                                        def __init__(self, p):
                                            self.resolution = p.get("resolution")
                                            self.language = ", ".join(p.get("languages", []))
                                            self.v_quality = p.get("v_quality")
                                            self.quality = p.get("quality")
                                            self.audio = p.get("audio")
                                            self.codec = p.get("codec")
                                    existing.append(LocalFileMock(local_parsed))
                
                # Also check currently active downloads
                try:
                    for active_group, _ in downloader_service.active_downloads.items():
                        active_parsed = parser_service.parse_filename(active_group)
                        active_norm = normalize_title(active_parsed.get("title", active_group))
                        active_year = active_parsed.get("year")
                        active_season = active_parsed.get("season")
                        active_episode = active_parsed.get("episode")
                        
                        if meta.get("category") == "series":
                            if str(target_season) != str(active_season) or str(target_episode) != str(active_episode):
                                continue
                        
                        if active_norm == target_norm:
                            if not target_year or not active_year or str(target_year) == str(active_year):
                                class ActiveMock:
                                    def __init__(self, p):
                                        self.resolution = p.get("resolution")
                                        self.language = ", ".join(p.get("languages", []))
                                        self.v_quality = p.get("v_quality")
                                        self.quality = p.get("quality")
                                        self.audio = p.get("audio")
                                        self.codec = p.get("codec")
                                existing.append(ActiveMock(active_parsed))
                except Exception as e:
                    print(f"[API] Error checking active downloads: {e}")
                
                if existing:
                    # Check if any existing version is better or equal
                    new_score = get_quality_score(
                        meta.get("resolution"), 
                        meta.get("language"), 
                        meta.get("v_quality"), 
                        meta.get("quality"),
                        meta.get("audio"),
                        meta.get("codec")
                    )
                    is_upgrade = True
                    for ex in existing:
                        ex_score = get_quality_score(
                            ex.resolution,
                            ex.language,
                            ex.v_quality,
                            ex.quality,
                            ex.audio,
                            ex.codec
                        )
                        if ex_score >= new_score:
                            is_upgrade = False
                            break
                    
                    if not is_upgrade:
                        print(f"[API] Skipping auto-download for {title}: Already have same or better quality.")
                        continue
                    else:
                        print(f"[API] Upgrade detected for {title}: {meta.get('resolution')} is better than existing.")

                # Size filtering
                if settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
                    link_size_bytes = meta.get("size_bytes")
                    if not link_size_bytes and meta.get("size"):
                        from app.core.utils import parse_size
                        try:
                            link_size_bytes = parse_size(meta.get("size"))
                        except Exception:
                            link_size_bytes = 0
                    
                    if link_size_bytes and link_size_bytes > settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
                        print(f"[API] Skipping auto-download for {title}: Size {meta.get('size')} exceeds the limit of {settings.AUTO_DOWNLOAD_LOWER_THAN}.")
                        continue

                # Series Pack filtering
                if not settings.AUTO_DOWNLOAD_SERIES_PACKS and meta.get("category") == "series":
                    # A pack is usually S01, S02, etc. with no specific episode
                    if meta.get("season") and not meta.get("episode"):
                        print(f"[API] Skipping auto-download for {title}: Series packs are disabled in settings.")
                        continue

                filtered_downloads.append((orig_url, link, filename))
    else:
        filtered_downloads = valid_downloads

    if not filtered_downloads:
        return

    # 2. Register only the files we are actually going to download
    downloader_service.pre_register_files([(d[1], d[2]) for d in filtered_downloads])

    print(f"[API] Starting {len(filtered_downloads)} downloads concurrently...")
    
    download_tasks = []
    for orig_url, link, filename in filtered_downloads:
        meta = url_to_meta.get(orig_url.strip(), {})
        
        download_tasks.append(sem_download(
            link, 
            filename, 
            meta.get("category", "movie"),
            meta.get("title"), 
            meta.get("year"),
            meta.get("imdb_id"),
            meta.get("season"),
            meta.get("episode"),
            meta.get("resolution"),
            meta.get("quality"),
            meta.get("language"),
            meta.get("v_quality"),
            meta.get("codec"),
            meta.get("network"),
            meta.get("audio"),
            meta.get("channels")
        ))

    await asyncio.gather(*download_tasks)

@router.post("/download")
async def trigger_download(request: DownloadRequest, background_tasks: BackgroundTasks):
    """
    Triggers download of one or more URLs via AllDebrid.
    """
    background_tasks.add_task(run_download_task, request.urls, is_auto=request.is_auto)
    return {"message": f"Started download of {len(request.urls)} links in background."}

@router.get("/download-link")
async def trigger_download_get(url: str, background_tasks: BackgroundTasks):
    """
    Triggers download of one or more URLs (comma separated) via a GET request.
    Useful for RSS feeds or simple integrations.
    """
    from fastapi.responses import RedirectResponse
    urls = [u.strip() for u in url.split(",") if u.strip()]
    if not urls:
        return RedirectResponse(url="/?error=no_urls")
    
    background_tasks.add_task(run_download_task, urls, is_auto=False)
    return RedirectResponse(url="/?msg=download_started")

class CheckLinksRequest(BaseModel):
    urls: List[str]
    force: bool = False

@router.post("/check-links")
async def check_links(request: CheckLinksRequest, db: AsyncSession = Depends(get_db)):
    """
    Checks if a list of links is alive using the direct Hoster service and persists status/last_checked.
    Skips links already checked within the last 24h unless force=True.
    """
    from sqlalchemy import func, update
    from app.core.hoster import Hoster
    from app.db.models import DownloadLink
    from app.services.release_service import release_service

    result = {}
    urls_to_check = list(request.urls)

    if not request.force and urls_to_check:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        rows = (
            await db.execute(select(DownloadLink).where(DownloadLink.url.in_(urls_to_check)))
        ).scalars().all()
        fresh_urls = set()
        for row in rows:
            if row.status in ("alive", "dead") and row.last_checked:
                lc = row.last_checked.replace(tzinfo=timezone.utc) if row.last_checked.tzinfo is None else row.last_checked
                if lc >= cutoff:
                    fresh_urls.add(row.url)
                    result[row.url] = {
                        "status": row.status,
                        "host": row.hoster,
                        "filename": row.filename,
                        "size": row.size_bytes or 0,
                        "cached": True,
                    }
        urls_to_check = [u for u in urls_to_check if u not in fresh_urls]

    if urls_to_check:
        hoster = Hoster()
        checked = await hoster.check_links(urls_to_check)
        result.update(checked)

        dead_urls = [u for u, r in checked.items() if r.get("status") == "dead"]
        alive_urls = [u for u, r in checked.items() if r.get("status") == "alive"]
        if dead_urls or alive_urls:
            now = datetime.now(timezone.utc)
            if dead_urls:
                await db.execute(
                    update(DownloadLink)
                    .where(DownloadLink.url.in_(dead_urls))
                    .values(
                        status="dead",
                        created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                        last_checked=now,
                    )
                )
            if alive_urls:
                await db.execute(
                    update(DownloadLink)
                    .where(DownloadLink.url.in_(alive_urls))
                    .values(
                        status="alive",
                        created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                        last_checked=now,
                    )
                )
            await db.commit()
            release_service.invalidate_cache()

    return result


class SourceCheckRequest(BaseModel):
    source: str
    category: str | None = None
    limit: int = 50


_SOURCE_CHECK_JOBS = {}


async def _check_source_links_bg(job_key: str, source: str, urls: List[str]):
    from sqlalchemy import func, update
    from app.core.hoster import Hoster
    from app.db.models import DownloadLink
    from app.services.release_service import release_service

    try:
        results = await Hoster().check_links(urls)
        dead_urls = [u for u, r in results.items() if r.get("status") == "dead"]
        alive_urls = [u for u, r in results.items() if r.get("status") == "alive"]
        other_urls = [u for u in urls if u not in dead_urls and u not in alive_urls]
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            if dead_urls:
                await db.execute(
                    update(DownloadLink)
                    .where(DownloadLink.url.in_(dead_urls))
                    .values(
                        status="dead",
                        created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                        last_checked=now,
                    )
                )
            if alive_urls:
                await db.execute(
                    update(DownloadLink)
                    .where(DownloadLink.url.in_(alive_urls))
                    .values(
                        created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                        last_checked=now,
                    )
                )
            if other_urls:
                await db.execute(
                    update(DownloadLink)
                    .where(DownloadLink.url.in_(other_urls))
                    .values(
                        created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                        last_checked=now,
                    )
                )
            await db.commit()
        release_service.invalidate_cache()
        print(f"[SOURCE-CHECK] {source}: {len(alive_urls)} alive, {len(dead_urls)} dead, {len(other_urls)} error/unknown")
    except Exception as e:
        print(f"[SOURCE-CHECK] Error checking {source}: {e}")
    finally:
        _SOURCE_CHECK_JOBS[job_key] = {"running": False}


@router.get("/sources/check-links/status")
async def get_source_check_status(source: str, category: str | None = None):
    job_key = f"{source}:{category or ''}"
    return _SOURCE_CHECK_JOBS.get(job_key, {"running": False})


@router.post("/sources/check-links")
async def check_source_links(request: SourceCheckRequest, db: AsyncSession = Depends(get_db)):
    """Queues a background check for the oldest alive links of a source."""
    from app.db.models import DownloadLink

    job_key = f"{request.source}:{request.category or ''}"
    if _SOURCE_CHECK_JOBS.get(job_key, {}).get("running"):
        return {"status": "running", "queued": _SOURCE_CHECK_JOBS[job_key].get("queued", 0)}

    cap = max(1, min(request.limit, 200))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    stmt = (
        select(DownloadLink.url)
        .where(
            DownloadLink.source_name == request.source,
            DownloadLink.status == "alive",
            or_(DownloadLink.last_checked == None, DownloadLink.last_checked < cutoff),
        )
    )
    if request.category:
        stmt = stmt.where(DownloadLink.category == request.category)
    stmt = stmt.order_by(DownloadLink.last_checked.asc()).limit(cap)

    urls = [u for u in (await db.execute(stmt)).scalars().all() if u]
    if not urls:
        return {"status": "empty", "queued": 0}

    _SOURCE_CHECK_JOBS[job_key] = {"running": True, "queued": len(urls)}
    asyncio.create_task(_check_source_links_bg(job_key, request.source, urls))
    return {"status": "started", "queued": len(urls)}
