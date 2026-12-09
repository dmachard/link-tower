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
from app.services.download_tasks import run_download_task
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
