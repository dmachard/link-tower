import aiohttp
import asyncio
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable, Optional, Tuple

logger = logging.getLogger(__name__)


def is_youtube_url(url: str) -> bool:
    return "youtube.com/" in url or "youtu.be/" in url


async def resolve_remote_metadata(url: str, filename: Optional[str], is_youtube: bool) -> Tuple[int, str]:
    total_size = 0
    if not is_youtube:
        async with aiohttp.ClientSession() as session:
            try:
                async with session.head(url, allow_redirects=True, timeout=10) as resp:
                    if resp.status == 200:
                        total_size = int(resp.headers.get("Content-Length", 0))
                        if not filename:
                            cd = resp.headers.get("Content-Disposition")
                            if cd and "filename=" in cd:
                                filename = cd.split("filename=")[1].strip('"')
                            else:
                                filename = os.path.basename(url.split("?")[0])
            except Exception as e:
                logger.error(f"[DOWNLOADER] HEAD request failed for {url}: {e}")

    if not filename:
        filename = os.path.basename(url.split("?")[0]) or "unknown_file"
    return total_size, filename


async def download_youtube(
    url: str,
    file_path: Path,
    filename: str,
    group: dict,
) -> Optional[Tuple[Path, str]]:
    """Downloads via yt-dlp and returns (final_path, final_filename), or None on failure."""
    logger.info(f"[DOWNLOADER] Downloading YouTube video {url} using yt-dlp...")
    import yt_dlp

    def ydl_hook(d):
        if d["status"] == "downloading":
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
            if total > 0:
                prog = round((downloaded / total) * 100, 1)
                group["files"][filename] = {
                    "progress": prog,
                    "total": total,
                    "downloaded": downloaded,
                    "status": "downloading",
                }
                group["total"] = total
                group["downloaded"] = downloaded
                group["progress"] = prog

    ydl_opts = {
        "outtmpl": str(file_path.parent / (file_path.stem + ".%(ext)s")),
        "format": "bestvideo+bestaudio/best",
        "progress_hooks": [ydl_hook],
        "quiet": True,
        "no_warnings": True,
        "merge_output_format": "mp4",
    }

    try:
        loop = asyncio.get_running_loop()

        def sync_download():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

        await loop.run_in_executor(None, sync_download)

        actual_file_path = file_path
        if not file_path.exists():
            for f in file_path.parent.iterdir():
                if f.stem == file_path.stem and f.suffix in (".mp4", ".mkv", ".webm"):
                    actual_file_path = f
                    break

        if actual_file_path != file_path and actual_file_path.exists():
            filename = actual_file_path.name
            file_path = actual_file_path

        file_size = file_path.stat().st_size if file_path.exists() else 0
        group["files"][filename] = {
            "progress": 100.0,
            "total": file_size,
            "downloaded": file_size,
            "status": "done",
        }
        group["total"] = file_size
        group["downloaded"] = file_size
        group["progress"] = 100.0
        logger.info(f"[DOWNLOADER] YouTube download finished: {filename}")
        return file_path, filename
    except Exception as e:
        logger.error(f"[DOWNLOADER] YouTube download failed: {e}")
        group["status"] = "error"
        if filename in group["files"]:
            group["files"][filename]["status"] = "error"
        return None


async def write_response_chunks(
    response,
    file_path: Path,
    filename: str,
    group: dict,
    total_size: int,
    is_resume: bool,
) -> Tuple[bool, bool]:
    mode = "ab" if is_resume else "wb"
    is_paused = False
    is_cancelled = False
    with open(file_path, mode) as f:
        async for chunk in response.content.iter_chunked(1024 * 64):
            current_status = group["files"].get(filename, {}).get("status")
            if group.get("status") in ("paused", "cancelled") or current_status in ("paused", "cancelled"):
                is_paused = group.get("status") == "paused" or current_status == "paused"
                is_cancelled = group.get("status") == "cancelled" or current_status == "cancelled"
                break

            f.write(chunk)
            chunk_len = len(chunk)
            group["downloaded"] += chunk_len
            group["files"][filename]["downloaded"] += chunk_len

            if total_size > 0:
                group["files"][filename]["progress"] = round(
                    (group["files"][filename]["downloaded"] / total_size) * 100, 1
                )
            if group["total"] > 0:
                group["progress"] = round((group["downloaded"] / group["total"]) * 100, 1)

    return is_paused, is_cancelled


async def stream_http_download(
    url: str,
    file_path: Path,
    filename: str,
    group: dict,
    *,
    on_attempt_start: Callable[[], Awaitable[None]],
    on_status_change: Callable[[str, Optional[str]], Awaitable[None]],
    on_completed: Callable[[], Awaitable[None]],
    on_cancelled: Callable[[], None],
) -> bool:
    """Streams an HTTP download with Range resume and retries. Returns True when completed."""
    max_retries = 5
    retry_delay = 2
    attempt = 0
    last_downloaded = 0

    while attempt < max_retries:
        if group.get("status") == "paused" or group["files"].get(filename, {}).get("status") == "paused":
            logger.info(f"[DOWNLOADER] Download of {filename} is paused. Skipping start.")
            return False

        try:
            await on_attempt_start()

            downloaded_on_disk = file_path.stat().st_size if file_path.exists() else 0
            if downloaded_on_disk > last_downloaded:
                attempt = 0
            last_downloaded = downloaded_on_disk

            headers = {}
            if downloaded_on_disk > 0:
                headers["Range"] = f"bytes={downloaded_on_disk}-"
                logger.info(
                    f"[DOWNLOADER] Attempting to resume {filename} from {downloaded_on_disk} bytes (Attempt {attempt + 1})"
                )
            else:
                logger.info(f"[DOWNLOADER] Starting download of {filename} (Attempt {attempt + 1})")

            timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as response:
                    if response.status not in (200, 206):
                        logger.error(f"[DOWNLOADER] Failed to download {url}: HTTP {response.status}")
                        attempt += 1
                        if attempt >= max_retries:
                            await on_status_change("error", f"HTTP {response.status}")
                            return False
                        await asyncio.sleep(retry_delay * attempt)
                        continue

                    is_resume = response.status == 206
                    if not is_resume:
                        downloaded_on_disk = 0

                    content_length = int(response.headers.get("Content-Length", 0))
                    total_size = content_length + downloaded_on_disk if is_resume else content_length

                    file_info = group["files"].get(filename, {})
                    old_total = file_info.get("total", 0)
                    group["files"][filename] = {
                        "progress": file_info.get("progress", 0),
                        "total": total_size,
                        "downloaded": downloaded_on_disk,
                        "status": "downloading",
                    }
                    if old_total == 0:
                        group["total"] += total_size

                    is_paused, is_cancelled = await write_response_chunks(
                        response, file_path, filename, group, total_size, is_resume
                    )

                    if is_paused:
                        logger.info(f"[DOWNLOADER] Cleanly paused download of {filename}")
                        group["status"] = "paused"
                        group["files"][filename]["status"] = "paused"
                        await on_status_change("paused", None)
                        return False

                    if is_cancelled:
                        logger.info(f"[DOWNLOADER] Cancelled download of {filename} (superseded by better version)")
                        try:
                            if file_path.exists():
                                file_path.unlink()
                        except Exception as e:
                            logger.error(f"[DOWNLOADER] Error deleting cancelled file: {e}")
                        on_cancelled()
                        return False

                    logger.info(f"[DOWNLOADER] Finished download of {filename}")
                    group["files"][filename]["progress"] = 100
                    group["files"][filename]["status"] = "done"
                    await on_completed()
                    return True

        except (aiohttp.ClientPayloadError, aiohttp.ClientConnectorError, asyncio.TimeoutError) as e:
            logger.error(f"[DOWNLOADER] Connection error during {filename} (attempt {attempt + 1}): {e}")
            attempt += 1
            if attempt >= max_retries:
                msg = f"Download failed after {max_retries} attempts: {e}"
                group["status"] = "error"
                group["error"] = msg
                await on_status_change("error", msg)
                return False
            await asyncio.sleep(retry_delay * attempt)
        except Exception as e:
            logger.error(f"[DOWNLOADER] Unexpected exception during download of {url}: {e}")
            group["status"] = "error"
            group["error"] = str(e)
            await on_status_change("error", str(e))
            return False

    return False
