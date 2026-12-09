from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import DownloadLink, ScrapedURL


def get_source_entry_url(source_name: str) -> Optional[str]:
    """Return the configured entry URL for a scraper source, if any."""
    if not source_name:
        return None
    for source in settings.SCRAPER_SOURCES:
        if source.get("name", "").lower() != source_name.lower():
            continue
        if source.get("entry_url"):
            return source.get("entry_url")
        steps = source.get("steps", [])
        if steps:
            url_field = steps[0].get("url")
            if isinstance(url_field, list) and url_field:
                return url_field[0]
            if isinstance(url_field, str):
                return url_field
    return None


async def check_sources_novelty(db: AsyncSession) -> None:
    """Flag enabled sources that have not yielded any new item within the configured threshold."""
    now = datetime.now(timezone.utc)
    threshold_days = settings.SOURCE_NO_NEW_THRESHOLD_DAYS
    threshold_time = now - timedelta(days=threshold_days)

    for source_config in settings.SCRAPER_SOURCES:
        source_name = source_config.get("name")
        if not source_name:
            continue

        enabled = source_config.get("enable") if source_config.get("enable") is not None else True
        error_url = f"source:{source_name}"

        if not enabled:
            await db.execute(
                delete(ScrapedURL).where(
                    ScrapedURL.url == error_url,
                    ScrapedURL.status.like("failed: No new items%"),
                )
            )
            continue

        res = await db.execute(
            select(func.max(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked))).where(
                DownloadLink.source_name == source_name
            )
        )
        last_new_time = res.scalar()

        if last_new_time is None:
            res_scraped = await db.execute(
                select(func.min(ScrapedURL.last_scraped)).where(
                    ScrapedURL.source_name == source_name,
                    ScrapedURL.status == "success",
                )
            )
            last_new_time = res_scraped.scalar()

        if last_new_time is None:
            continue

        if last_new_time.tzinfo is None:
            last_new_time = last_new_time.replace(tzinfo=timezone.utc)

        if last_new_time < threshold_time:
            error_status = f"failed: No new items found in {threshold_days} days"
            res_err = await db.execute(select(ScrapedURL).where(ScrapedURL.url == error_url))
            existing_err = res_err.scalar_one_or_none()
            if existing_err:
                if existing_err.status != "ignored":
                    existing_err.status = error_status
                    existing_err.last_scraped = now
            else:
                db.add(
                    ScrapedURL(
                        url=error_url,
                        source_name=source_name,
                        status=error_status,
                        last_scraped=now,
                    )
                )
        else:
            await db.execute(
                delete(ScrapedURL).where(
                    ScrapedURL.url == error_url,
                    ScrapedURL.status.like("failed: No new items%"),
                )
            )
