import asyncio
import os
import shutil
from typing import List
from pathlib import Path
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.link import check_and_persist_links
from app.core.utils import format_size, get_quality_score
from app.services.downloader import downloader_service
from app.services.download_tasks import run_download_task
from app.services.library_service import library_service
from app.debrid.debrid import debrid_service
from app.db.database import get_db, AsyncSessionLocal
from app.db.models import DownloadHistory, DownloadLink
from pydantic import BaseModel
import logging

logger = logging.getLogger(__name__)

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

def _scan_dir_sizes(dir_path: Path, recursive_one_level: bool = False) -> dict[str, tuple[int, float]]:
    """Single-pass directory size/mtime index via os.scandir to avoid O(N*M) stat syscalls."""
    sizes: dict[str, tuple[int, float]] = {}
    if not dir_path.exists():
        return sizes
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                try:
                    if entry.is_file():
                        st = entry.stat()
                        sizes[entry.name] = (st.st_size, st.st_mtime)
                    elif recursive_one_level and entry.is_dir():
                        with os.scandir(entry.path) as sub_it:
                            for sub in sub_it:
                                try:
                                    if sub.is_file():
                                        st = sub.stat()
                                        sizes.setdefault(sub.name, (st.st_size, st.st_mtime))
                                except OSError:
                                    continue
                except OSError:
                    continue
    except OSError:
        pass
    return sizes


def _build_downloads_list(history_snapshots: list[tuple[str, datetime | None]]) -> list[dict]:
    files_dict: dict[str, dict] = {}
    dl_dir = Path(settings.DOWNLOAD_DIR)
    dl_index = _scan_dir_sizes(dl_dir)
    movies_index = _scan_dir_sizes(library_service.movies_dir)
    series_index = _scan_dir_sizes(library_service.series_dir, recursive_one_level=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    for fname, dl_date in history_snapshots:
        if not fname or fname in files_dict:
            continue
        info = dl_index.get(fname) or movies_index.get(fname) or series_index.get(fname)
        size_bytes = info[0] if info else 0
        files_dict[fname] = {
            "name": fname,
            "is_dir": False,
            "size": format_size(size_bytes),
            "size_bytes": size_bytes,
            "modified": dl_date.isoformat() if dl_date else now_iso,
        }

    video_exts = tuple(e.lower() for e in settings.VIDEO_EXTENSIONS)
    for fname, (size_bytes, mtime) in dl_index.items():
        if fname in files_dict or not fname.lower().endswith(video_exts):
            continue
        files_dict[fname] = {
            "name": fname,
            "is_dir": False,
            "size": format_size(size_bytes),
            "size_bytes": size_bytes,
            "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        }

    return sorted(files_dict.values(), key=lambda x: x["modified"], reverse=True)


@router.get("/downloads")
async def get_downloads(db: AsyncSession = Depends(get_db)):
    """Lists completed downloads from DownloadHistory and current download directory without blocking the event loop."""
    stmt = (
        select(DownloadHistory.filename, DownloadHistory.download_date)
        .order_by(DownloadHistory.download_date.desc())
        .limit(200)
    )
    history_rows = [(r[0], r[1]) for r in (await db.execute(stmt)).all()]
    return await asyncio.to_thread(_build_downloads_list, history_rows)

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
                logger.error(f"[DOWNLOADS] Error clearing {item}: {e}")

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
        logger.error(f"[DOWNLOADS] Error unlinking {path}: {e}")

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
        checked, _, _, _ = await check_and_persist_links(urls_to_check, session=db, commit=True)
        result.update(checked)

    return result


class SourceCheckRequest(BaseModel):
    source: str
    category: str | None = None
    limit: int = 50


_SOURCE_CHECK_JOBS = {}


async def _check_source_links_bg(job_key: str, source: str, urls: List[str]):
    try:
        _, alive_urls, dead_urls, other_urls = await check_and_persist_links(
            urls,
            update_alive_status=False,
            touch_other=True,
        )
        logger.info(f"[SOURCE-CHECK] {source}: {len(alive_urls)} alive, {len(dead_urls)} dead, {len(other_urls)} error/unknown")
    except Exception as e:
        logger.error(f"[SOURCE-CHECK] Error checking {source}: {e}")
    finally:
        _SOURCE_CHECK_JOBS[job_key] = {"running": False}


@router.get("/sources/check-links/status")
async def get_source_check_status(source: str, category: str | None = None):
    job_key = f"{source}:{category or ''}"
    return _SOURCE_CHECK_JOBS.get(job_key, {"running": False})


@router.post("/sources/check-links")
async def check_source_links(request: SourceCheckRequest, db: AsyncSession = Depends(get_db)):
    """Queues a background check for the oldest alive links of a source."""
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
