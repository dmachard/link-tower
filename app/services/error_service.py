import logging
import os
from typing import Callable, Optional
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.link import LinkManager, schedule_old_links_recheck
from app.core.scheduler import run_scrapers
from app.db.models import DownloadLink, ScrapedURL
from app.services.enrichment_service import enrichment_service
from app.services.source_service import get_source_entry_url

logger = logging.getLogger(__name__)


def _remove_dump_file(raw_path: Optional[str], kind: str) -> None:
    if not raw_path:
        return
    stripped = raw_path.lstrip("/")
    path_data = (
        stripped.replace("static/error_dumps/", "data/error_dumps/")
        if stripped.startswith("static/error_dumps/")
        else stripped
    )
    path_app = f"app/{stripped}" if stripped.startswith("static/") else stripped
    for candidate in (path_data, path_app):
        try:
            if os.path.exists(candidate):
                os.remove(candidate)
        except Exception as e:
            logger.error(f"[DB] Error removing {kind} file {candidate}: {e}")


def cleanup_error_dumps(record: ScrapedURL) -> None:
    _remove_dump_file(record.screenshot_path, "screenshot")
    _remove_dump_file(record.html_path, "HTML dump")


class ErrorService:
    @staticmethod
    async def list_errors(db: AsyncSession, page: int = 1, limit: int = 20) -> dict:
        count_stmt = select(func.count(ScrapedURL.url)).where(ScrapedURL.status.like("failed%"))
        total_count = (await db.execute(count_stmt)).scalar() or 0

        offset = (page - 1) * limit
        pages = (total_count + limit - 1) // limit if total_count > 0 else 0

        stmt = (
            select(ScrapedURL)
            .where(ScrapedURL.status.like("failed%"))
            .order_by(ScrapedURL.last_scraped.desc())
            .offset(offset)
            .limit(limit)
        )
        errors = (await db.execute(stmt)).scalars().all()

        serialized = []
        for err in errors:
            source_url = get_source_entry_url(err.source_name) if err.url.startswith("source:") else None
            serialized.append({
                "url": err.url,
                "source": err.source_name,
                "source_url": source_url,
                "date": err.last_scraped.isoformat(),
                "error": err.status.replace("failed: ", "") if err.status.startswith("failed: ") else err.status,
                "screenshot_path": err.screenshot_path,
                "html_path": err.html_path,
            })

        return {
            "total": total_count,
            "pages": pages,
            "page": page,
            "limit": limit,
            "items": serialized,
            "errors": serialized,
        }

    @staticmethod
    async def clear_errors(db: AsyncSession, url: Optional[str] = None) -> dict:
        cond = (ScrapedURL.url == url) if url else ScrapedURL.status.like("failed%")
        records = (await db.execute(select(ScrapedURL).where(cond))).scalars().all()
        for rec in records:
            cleanup_error_dumps(rec)

        stmt = update(ScrapedURL).where(cond).values(
            status="ignored",
            screenshot_path=None,
            html_path=None,
        )
        await db.execute(stmt)
        await db.commit()
        return {"message": "Errors cleared" if not url else "Error cleared"}

    @staticmethod
    def _resolve_configured_source_name(url: str, scraped_entry: ScrapedURL) -> Optional[str]:
        if url.startswith("source:"):
            return url.split(":", 1)[1]
        if scraped_entry.source_name:
            for src in settings.SCRAPER_SOURCES:
                if src.get("name", "").lower() == scraped_entry.source_name.lower():
                    return src.get("name")
        return None

    @staticmethod
    async def rescan_error(
        db: AsyncSession,
        url: str,
        schedule_task: Callable[..., None],
    ) -> dict:
        scraped_entry = (
            await db.execute(select(ScrapedURL).where(ScrapedURL.url == url))
        ).scalar_one_or_none()
        if not scraped_entry:
            raise HTTPException(status_code=404, detail="Error URL not found in database")

        source_name = ErrorService._resolve_configured_source_name(url, scraped_entry)
        if source_name:
            matched_source = next(
                (s for s in settings.SCRAPER_SOURCES if s.get("name", "").lower() == source_name.lower()),
                None,
            )
            if not matched_source:
                raise HTTPException(status_code=404, detail=f"Source '{source_name}' not found in configuration")

            enabled = matched_source.get("enable") if matched_source.get("enable") is not None else True
            if not enabled:
                raise HTTPException(status_code=400, detail=f"Source '{source_name}' is disabled")

            if not url.startswith("source:"):
                await db.delete(scraped_entry)
                await db.commit()

            schedule_task(run_scrapers, matched_source.get("name"))
            return {
                "status": "success",
                "message": f"Manual scan triggered for source: {matched_source.get('name')}",
                "source_trigger": True,
            }

        dl = (
            await db.execute(select(DownloadLink).where(DownloadLink.url == url))
        ).scalar_one_or_none()

        orig_source_name = dl.source_name if dl else scraped_entry.source_name
        if orig_source_name == "Hoster-Check" and dl and dl.source_name:
            orig_source_name = dl.source_name
        orig_source_url = dl.source_url if dl else url
        orig_title = dl.title if dl else None
        orig_year = dl.year if dl else None
        orig_category = dl.category if dl else None

        if dl:
            await db.execute(delete(DownloadLink).where(DownloadLink.url == url))
            await db.commit()

        manager = LinkManager()
        try:
            added = await manager.check_links(
                session=db,
                raw_links=[url],
                source_url=orig_source_url,
                source_name=orig_source_name,
                override_title=orig_title,
                override_year=orig_year,
                category=orig_category,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Hoster check error: {str(e)}")

        new_dl = (
            await db.execute(select(DownloadLink).where(DownloadLink.url == url))
        ).scalar_one_or_none()

        if new_dl and new_dl.status != "error":
            if added:
                await enrichment_service.enrich_links(db, links=added)
                await schedule_old_links_recheck(db, added)

            cleanup_error_dumps(scraped_entry)
            scraped_entry.status = "success"
            scraped_entry.screenshot_path = None
            scraped_entry.html_path = None
            await db.commit()
            return {"status": "success", "message": f"Link checked successfully. Status: {new_dl.status}"}

        await db.commit()
        latest_scraped = (
            await db.execute(select(ScrapedURL).where(ScrapedURL.url == url))
        ).scalar_one_or_none()
        err_msg = latest_scraped.status if latest_scraped else "Hoster check failed"
        raise HTTPException(status_code=400, detail=f"Rescan failed: {err_msg}")


error_service = ErrorService()
