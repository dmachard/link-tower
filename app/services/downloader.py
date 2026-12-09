import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from sqlalchemy import select

from app.core.config import settings
from app.db.database import get_db_ctx
from app.db.models import ActiveDownload, DownloadHistory, MediaTechMeta
from app.services import download_policy, download_transport
from app.services.extraction import extraction_service
from app.services.library_service import library_service
from app.services.parser_service import parser_service

logger = logging.getLogger(__name__)


def _build_group_state(group_name: str, status: str = "waiting") -> dict:
    return {
        "name": group_name,
        "files": {},
        "progress": 0,
        "total": 0,
        "downloaded": 0,
        "status": status,
        "extraction_triggered": False,
    }


class DownloaderService:
    def __init__(self, download_dir: str = settings.DOWNLOAD_DIR):
        self.download_dir = Path(download_dir)
        try:
            self.download_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.active_downloads: dict = {}
        self.lock = asyncio.Lock()

    def _get_group_name(self, filename: str) -> str:
        """Returns the base name for grouping multi-part RAR archives."""
        name = re.sub(r"\.part\d+\.rar$", "", filename, flags=re.I)
        return re.sub(r"\.rar$", "", name, flags=re.I)

    def pre_register_files(self, files: List[tuple]) -> None:
        """Pre-registers (url, filename) tuples so the UI shows full group structure immediately."""
        for _, filename in files:
            if not filename:
                continue
            group_name = self._get_group_name(filename)
            group = self.active_downloads.setdefault(group_name, _build_group_state(group_name, "waiting"))
            group["files"].setdefault(
                filename,
                {"progress": 0, "total": 0, "downloaded": 0, "status": "waiting"},
            )

    def _remove_from_active(self, group_name: str, filename: str) -> None:
        if group_name in self.active_downloads:
            group = self.active_downloads[group_name]
            group["files"].pop(filename, None)
            if not group["files"]:
                self.active_downloads.pop(group_name, None)

    async def _save_to_db(self, url: str, filename: str, meta: MediaTechMeta, status: str) -> None:
        async with get_db_ctx() as session:
            q = await session.execute(select(ActiveDownload).where(ActiveDownload.url == url))
            existing = q.scalar_one_or_none()
            if existing:
                existing.filename = filename
                meta.apply_to(existing)
                existing.status = status
            else:
                session.add(ActiveDownload(url=url, filename=filename, status=status, **meta.to_orm_kwargs()))
            await session.commit()

    async def _update_db_status(self, url: str, status: str, error_msg: Optional[str] = None) -> None:
        async with get_db_ctx() as session:
            q = await session.execute(select(ActiveDownload).where(ActiveDownload.url == url))
            existing = q.scalar_one_or_none()
            if existing:
                existing.status = status
                existing.error = error_msg
            await session.commit()

    async def _delete_from_db(self, url: str) -> None:
        async with get_db_ctx() as session:
            q = await session.execute(select(ActiveDownload).where(ActiveDownload.url == url))
            existing = q.scalar_one_or_none()
            if existing:
                await session.delete(existing)
            await session.commit()

    def _set_memory_group_status(self, group_name: str, status: str) -> None:
        if group_name in self.active_downloads:
            group = self.active_downloads[group_name]
            group["status"] = status
            for fn in group["files"]:
                group["files"][fn]["status"] = status

    async def pause_group(self, group_name: str) -> None:
        self._set_memory_group_status(group_name, "paused")
        async with get_db_ctx() as session:
            rows = (await session.execute(select(ActiveDownload))).scalars().all()
            for row in rows:
                if self._get_group_name(row.filename) == group_name:
                    row.status = "paused"
            await session.commit()

    async def resume_group(self, group_name: str) -> None:
        async with get_db_ctx() as session:
            rows = (await session.execute(select(ActiveDownload))).scalars().all()
            group_rows = [row for row in rows if self._get_group_name(row.filename) == group_name]
            if not group_rows:
                return

            self._set_memory_group_status(group_name, "waiting")
            for row in group_rows:
                row.status = "waiting"
                row.error = None
            await session.commit()

            for row in group_rows:
                asyncio.create_task(
                    self.download_file(row.url, row.filename, meta=MediaTechMeta.from_orm(row))
                )

    async def delete_group(self, group_name: str) -> None:
        self._set_memory_group_status(group_name, "paused")
        async with get_db_ctx() as session:
            rows = (await session.execute(select(ActiveDownload))).scalars().all()
            for row in rows:
                if self._get_group_name(row.filename) == group_name:
                    await session.delete(row)
            await session.commit()
        self.active_downloads.pop(group_name, None)

    async def resume_active_downloads(self) -> None:
        async with get_db_ctx() as session:
            rows = (await session.execute(select(ActiveDownload))).scalars().all()
            if not rows:
                return

            logger.info(f"[DOWNLOADER] Found {len(rows)} active downloads in database on startup.")
            for row in rows:
                group_name = self._get_group_name(row.filename)
                row_status = "paused" if row.status == "paused" else "waiting"
                group = self.active_downloads.setdefault(group_name, _build_group_state(group_name, row_status))
                file_path = self.download_dir / row.filename
                downloaded = file_path.stat().st_size if file_path.exists() else 0
                group["files"][row.filename] = {
                    "progress": 0,
                    "total": 0,
                    "downloaded": downloaded,
                    "status": row_status,
                }

            for row in rows:
                if row.status != "paused":
                    row.status = "waiting"
                    row.error = None
                    asyncio.create_task(
                        self.download_file(row.url, row.filename, meta=MediaTechMeta.from_orm(row))
                    )
            await session.commit()

    @staticmethod
    def _resolve_meta(
        meta: Optional[MediaTechMeta],
        category: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        is_auto: bool = False,
        imdb_id: Optional[str] = None,
        season: Optional[str] = None,
        episode: Optional[str] = None,
        resolution: Optional[str] = None,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        v_quality: Optional[str] = None,
        codec: Optional[str] = None,
        network: Optional[str] = None,
        audio: Optional[str] = None,
        channels: Optional[str] = None,
    ) -> MediaTechMeta:
        if meta is not None:
            return meta
        return MediaTechMeta(
            category=category, title=title, year=year, imdb_id=imdb_id,
            season=season, episode=episode, resolution=resolution, quality=quality,
            language=language, v_quality=v_quality, codec=codec, network=network,
            audio=audio, channels=channels, is_auto=is_auto,
        )

    async def _cancel_superseded_running(self, url: str, fn: str, meta: MediaTechMeta) -> None:
        try:
            async with get_db_ctx() as session:
                superseded = await download_policy.find_superseded_active_rows(session, url, meta)
            for row, row_score, current_score in superseded:
                logger.info(
                    f"[DOWNLOADER] Cancelling active lower-quality download {row.filename} "
                    f"(score {row_score}) in favor of better version {fn} (score {current_score})"
                )
                await self._delete_from_db(row.url)
                r_group_name = self._get_group_name(row.filename)
                if r_group_name in self.active_downloads:
                    group = self.active_downloads[r_group_name]
                    group["status"] = "cancelled"
                    if row.filename in group["files"]:
                        group["files"][row.filename]["status"] = "cancelled"
        except Exception as e:
            logger.error(f"[DOWNLOADER] Error checking/cancelling active lower-quality downloads: {e}")

    async def download_file(
        self,
        url: str,
        filename: Optional[str] = None,
        category: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        is_auto: bool = False,
        imdb_id: Optional[str] = None,
        season: Optional[str] = None,
        episode: Optional[str] = None,
        resolution: Optional[str] = None,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        v_quality: Optional[str] = None,
        codec: Optional[str] = None,
        network: Optional[str] = None,
        audio: Optional[str] = None,
        channels: Optional[str] = None,
        *,
        meta: Optional[MediaTechMeta] = None,
    ) -> Optional[str]:
        """Downloads a file sequentially with resume, retries, and quality upgrade arbitration."""
        resolved = self._resolve_meta(
            meta, category, title, year, is_auto, imdb_id, season, episode,
            resolution, quality, language, v_quality, codec, network, audio, channels,
        )
        fn = filename or os.path.basename(url.split("?")[0]) or "unknown_file"
        try:
            await self._save_to_db(url, fn, resolved, "waiting")
        except Exception as e:
            logger.error(f"[DOWNLOADER] Error saving initial waiting state to DB: {e}")

        if resolved.title or resolved.imdb_id:
            await self._cancel_superseded_running(url, fn, resolved)

        async with self.lock:
            return await self._do_download(url, filename, meta=resolved)

    async def _should_skip_for_better_active(
        self, url: str, filename: str, group_name: str, meta: MediaTechMeta
    ) -> bool:
        async with get_db_ctx() as session:
            blocking = await download_policy.find_blocking_active_row(session, url, meta)
        if not blocking:
            return False
        act, reason, current_score = blocking
        logger.info(
            f"[DOWNLOADER] Skipping download of {filename} (score {current_score}) "
            f"because a same/better version ({act.filename}) is {reason}."
        )
        await self._delete_from_db(url)
        self._remove_from_active(group_name, filename)
        return True

    async def _already_in_library_by_metadata(
        self, url: str, filename: str, group_name: str, meta: MediaTechMeta
    ) -> bool:
        async with get_db_ctx() as session:
            existing_fn = await download_policy.is_already_in_library(session, meta)
        if not existing_fn:
            return False
        logger.info(
            f"[DOWNLOADER] Content '{meta.title}' already exists in library "
            f"with same/better quality ({existing_fn}). skipping."
        )
        await self._delete_from_db(url)
        self._remove_from_active(group_name, filename)
        return True

    async def _do_download(
        self,
        url: str,
        filename: Optional[str] = None,
        category: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        is_auto: bool = False,
        imdb_id: Optional[str] = None,
        season: Optional[str] = None,
        episode: Optional[str] = None,
        resolution: Optional[str] = None,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        v_quality: Optional[str] = None,
        codec: Optional[str] = None,
        network: Optional[str] = None,
        audio: Optional[str] = None,
        channels: Optional[str] = None,
        *,
        meta: Optional[MediaTechMeta] = None,
    ) -> Optional[str]:
        resolved = self._resolve_meta(
            meta, category, title, year, is_auto, imdb_id, season, episode,
            resolution, quality, language, v_quality, codec, network, audio, channels,
        )
        is_youtube = download_transport.is_youtube_url(url)
        total_size, filename = await download_transport.resolve_remote_metadata(url, filename, is_youtube)
        file_path = self.download_dir / filename
        group_name = self._get_group_name(filename)

        if (resolved.title or resolved.imdb_id) and await self._should_skip_for_better_active(
            url, filename, group_name, resolved
        ):
            return None

        exists_complete = False
        if file_path.exists():
            on_disk_size = file_path.stat().st_size
            if is_youtube or (total_size > 0 and on_disk_size == total_size):
                logger.info(f"[DOWNLOADER] {filename} already exists and is complete in download directory. Skipping.")
                exists_complete = True
                await self._delete_from_db(url)

        if not exists_complete:
            lib_path = library_service.find_in_library(filename)
            if lib_path and lib_path.exists():
                on_disk_size = lib_path.stat().st_size
                if is_youtube or (total_size > 0 and on_disk_size == total_size):
                    logger.info(f"[DOWNLOADER] {filename} found in library ({lib_path}). Skipping download.")
                    exists_complete = True
                    await self._delete_from_db(url)

        if not exists_complete and (resolved.title or resolved.imdb_id) and await self._already_in_library_by_metadata(
            url, filename, group_name, resolved
        ):
            return None

        group = self.active_downloads.setdefault(group_name, _build_group_state(group_name, "downloading"))

        if exists_complete:
            if filename not in group["files"]:
                group["files"][filename] = {
                    "progress": 100, "total": total_size, "downloaded": total_size, "status": "done"
                }
                group["total"] += total_size
                group["downloaded"] += total_size
            else:
                group["files"][filename]["progress"] = 100
                group["files"][filename]["status"] = "done"
            if group["total"] > 0:
                group["progress"] = round((group["downloaded"] / group["total"]) * 100, 1)

            await self._delete_from_db(url)
            return await self._finalize_download(file_path, filename, group_name, meta=resolved)

        if is_youtube:
            yt_res = await download_transport.download_youtube(url, file_path, filename, group)
            if not yt_res:
                return None
            final_path, final_name = yt_res
            return await self._finalize_download(final_path, final_name, group_name, meta=resolved)

        if group["status"] not in ("extracting", "error"):
            group["status"] = "downloading"

        completed = await download_transport.stream_http_download(
            url,
            file_path,
            filename,
            group,
            on_attempt_start=lambda: self._save_to_db(url, filename, resolved, "downloading"),
            on_status_change=lambda st, err: self._update_db_status(url, st, err),
            on_completed=lambda: self._delete_from_db(url),
            on_cancelled=lambda: self._remove_from_active(group_name, filename),
        )
        if not completed:
            return None
        return await self._finalize_download(file_path, filename, group_name, meta=resolved)

    async def _record_download_history(self, filename: str, meta: MediaTechMeta) -> None:
        try:
            async with get_db_ctx() as session:
                stmt = select(DownloadHistory).where(DownloadHistory.filename == filename)
                existing_hist = (await session.execute(stmt)).scalars().first()

                if existing_hist:
                    if meta.title and existing_hist.title == existing_hist.filename:
                        existing_hist.title = meta.title
                    if meta.year and not existing_hist.year:
                        existing_hist.year = meta.year
                    if meta.imdb_id and not existing_hist.imdb_id:
                        existing_hist.imdb_id = meta.imdb_id
                    existing_hist.download_date = datetime.now(timezone.utc)
                else:
                    final_title = meta.title
                    final_year = meta.year
                    if not final_title or not final_year:
                        parsed = parser_service.parse_filename(filename)
                        final_title = final_title or parsed.get("title") or filename
                        final_year = final_year or parsed.get("year")

                    hist_kwargs = meta.to_orm_kwargs()
                    hist_kwargs["title"] = final_title
                    hist_kwargs["year"] = final_year
                    session.add(DownloadHistory(filename=filename, **hist_kwargs))
                await session.commit()
        except Exception as e:
            logger.error(f"[DOWNLOADER] Error saving history for {filename}: {e}")

    async def _find_old_library_filenames(self, meta: MediaTechMeta) -> List[str]:
        try:
            async with get_db_ctx() as session:
                return await download_policy.find_old_library_filenames(session, meta)
        except Exception as e:
            logger.error(f"[DOWNLOADER] Error fetching old versions: {e}")
            return []

    async def _finalize_download(
        self,
        file_path: Path,
        filename: str,
        group_name: str,
        category: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        is_auto: bool = False,
        imdb_id: Optional[str] = None,
        season: Optional[str] = None,
        episode: Optional[str] = None,
        resolution: Optional[str] = None,
        quality: Optional[str] = None,
        language: Optional[str] = None,
        v_quality: Optional[str] = None,
        codec: Optional[str] = None,
        network: Optional[str] = None,
        audio: Optional[str] = None,
        channels: Optional[str] = None,
        *,
        meta: Optional[MediaTechMeta] = None,
    ) -> str:
        resolved = self._resolve_meta(
            meta, category, title, year, is_auto, imdb_id, season, episode,
            resolution, quality, language, v_quality, codec, network, audio, channels,
        )
        group = self.active_downloads.get(group_name)
        if not group:
            return str(file_path)

        is_archive_file = extraction_service.is_archive(str(file_path))

        if settings.EXTRACT_RAR and is_archive_file and not group.get("extraction_triggered"):
            if extraction_service.should_extract(str(file_path), self.active_downloads):
                group["extraction_triggered"] = True
                group["status"] = "extracting"
                group["progress"] = 100

                success, promoted_files = await extraction_service.extract_archive(
                    str(file_path),
                    self.active_downloads,
                    category=resolved.category,
                    title=resolved.title,
                    year=resolved.year,
                    season=resolved.season,
                    episode=resolved.episode,
                )
                if not success:
                    group["status"] = "error"
                    group["error"] = "Extraction failed"
                    return str(file_path)

                group["status"] = "done"
                for p_file in promoted_files or [filename]:
                    await self._record_download_history(p_file, resolved)
                self.active_downloads.pop(group_name, None)
                return str(file_path)

            all_finished = all(
                info.get("status") == "done" or info.get("progress", 0) >= 100
                for info in group.get("files", {}).values()
            )
            if all_finished:
                missing_parts = extraction_service.check_missing_parts(str(file_path))
                if missing_parts:
                    group["status"] = "error"
                    group["error"] = f"Missing part(s): {', '.join(f'part{p}' for p in missing_parts)}"
                    logger.error(
                        f"[DOWNLOADER] Group {group_name} marked as error because of missing parts: {missing_parts}"
                    )
            return str(file_path)

        if group["status"] != "error":
            if resolved.category in ("movie", "series") and not is_archive_file and file_path.exists():
                old_filenames = await self._find_old_library_filenames(resolved)
                await asyncio.to_thread(
                    library_service.organize_file,
                    str(file_path),
                    resolved.category,
                    title=resolved.title,
                    year=resolved.year,
                    season=resolved.season,
                    episode=resolved.episode,
                    old_filenames=old_filenames,
                )

            await self._record_download_history(filename, resolved)

            if not extraction_service.is_rar(str(file_path)):
                self._remove_from_active(group_name, filename)

        return str(file_path)


downloader_service = DownloaderService()
