import logging
import time
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy import case, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.core.config import settings
from app.core.utils import format_size
from app.db.database import get_db
from app.db.models import DownloadLink, MediaMetadata, ScrapedURL
from app.services.error_service import error_service
from app.services.source_service import check_sources_novelty, get_source_entry_url

logger = logging.getLogger(__name__)

router = APIRouter()
_STATS_CACHE = {}
_STATS_TTL = 30.0


@router.get("/stats")
async def get_stats(db: AsyncSession = Depends(get_db)):
    """Returns global statistics using optimized SQL aggregation."""
    now = time.monotonic()
    cached = _STATS_CACHE.get("stats")
    if cached and (now - cached[0]) < _STATS_TTL:
        return cached[1]

    agg_stmt = select(
        func.count(DownloadLink.id),
        func.sum(case((DownloadLink.category == "movie", 1), else_=0)),
        func.sum(case((DownloadLink.category == "series", 1), else_=0)),
        func.sum(case((DownloadLink.status == "dead", 1), else_=0)),
    )
    total_links, links_movies, links_series, dead_links = (await db.execute(agg_stmt)).one()
    total_links = int(total_links or 0)
    links_movies = int(links_movies or 0)
    links_series = int(links_series or 0)
    dead_links = int(dead_links or 0)

    unique_movies = (await db.execute(
        select(func.count(func.distinct(DownloadLink.title))).where(DownloadLink.category == "movie")
    )).scalar() or 0
    unique_series = (await db.execute(
        select(func.count(func.distinct(DownloadLink.title))).where(DownloadLink.category == "series")
    )).scalar() or 0

    size_rows = (await db.execute(
        select(
            DownloadLink.source_name,
            func.sum(func.coalesce(DownloadLink.size_bytes, 0)),
        ).group_by(DownloadLink.source_name)
    )).all()

    size_by_source = {}
    total_size_bytes = 0
    for source, bytes_sum in size_rows:
        source_name = source or "Unknown"
        bytes_val = int(bytes_sum or 0)
        size_by_source[source_name] = size_by_source.get(source_name, 0) + bytes_val
        total_size_bytes += bytes_val

    fmt_size_by_source = {src: format_size(val) for src, val in size_by_source.items()}

    stats = {
        "unique_movies": unique_movies,
        "unique_series": unique_series,
        "links_movies": links_movies,
        "links_series": links_series,
        "total_movies": links_movies,
        "total_series": links_series,
        "total_links": total_links,
        "dead_links": dead_links,
        "total_size": format_size(total_size_bytes),
        "total_size_bytes": total_size_bytes,
        "size_by_source": fmt_size_by_source,
        "size_by_source_raw": size_by_source,
    }
    _STATS_CACHE["stats"] = (time.monotonic(), stats)
    return stats


@router.get("/sources/dashboard")
async def get_sources_dashboard(db: AsyncSession = Depends(get_db)):
    """Returns a detailed dashboard of all sources, their health and last additions."""
    now = time.monotonic()
    cached = _STATS_CACHE.get("dashboard")
    if cached and (now - cached[0]) < _STATS_TTL:
        return cached[1]

    configured_sources = {s["name"]: s.get("entry_url") for s in settings.SCRAPER_SOURCES}

    source_stats_stmt = select(
        DownloadLink.source_name,
        func.count(DownloadLink.id).label("count"),
        func.max(DownloadLink.last_checked).label("last_checked"),
    ).group_by(DownloadLink.source_name)

    res_stats = await db.execute(source_stats_stmt)
    db_stats = {r.source_name: {"count": r.count, "last_checked": r.last_checked} for r in res_stats.all()}

    sources_dashboard = []
    all_names = sorted(set(configured_sources.keys()) | set(db_stats.keys()))

    for name in all_names:
        if name == "Unknown" or not name:
            continue

        entry_url = get_source_entry_url(name)
        if not entry_url or entry_url.startswith("source:"):
            last_scraped_stmt = (
                select(ScrapedURL.url)
                .where(ScrapedURL.source_name == name, ~ScrapedURL.url.like("source:%"))
                .order_by(ScrapedURL.last_scraped.desc())
                .limit(1)
            )
            db_url = (await db.execute(last_scraped_stmt)).scalar()
            if db_url:
                entry_url = db_url

        last_link = (await db.execute(
            select(DownloadLink).where(DownloadLink.source_name == name).order_by(DownloadLink.last_checked.desc()).limit(1)
        )).scalar()

        last_scan = (await db.execute(
            select(ScrapedURL).where(ScrapedURL.source_name == name).order_by(ScrapedURL.last_scraped.desc()).limit(1)
        )).scalar()

        sources_dashboard.append({
            "name": name,
            "entry_url": entry_url,
            "total_items": db_stats.get(name, {}).get("count", 0),
            "last_scan": last_scan.last_scraped.isoformat() if last_scan else None,
            "last_status": last_scan.status if last_scan else "unknown",
            "last_item": {
                "title": last_link.title if last_link else None,
                "url": last_link.source_url if last_link else None,
                "date": last_link.last_checked.isoformat() if last_link else None,
            } if last_link else None,
        })

    payload = {"sources": sources_dashboard}
    _STATS_CACHE["dashboard"] = (time.monotonic(), payload)
    return payload


@router.get("/sources")
async def get_sources(db: AsyncSession = Depends(get_db)):
    stmt = select(func.distinct(DownloadLink.source_name)).where(DownloadLink.source_name != None)
    sources = (await db.execute(stmt)).scalars().all()
    return sorted([s for s in sources if s])


@router.get("/years")
async def get_years(db: AsyncSession = Depends(get_db)):
    stmt_dl = select(func.distinct(DownloadLink.year)).where(DownloadLink.year != None)
    stmt_meta = select(func.distinct(MediaMetadata.year)).where(MediaMetadata.year != None)
    res_dl = await db.execute(stmt_dl)
    res_meta = await db.execute(stmt_meta)
    years = set(res_dl.scalars().all()) | set(res_meta.scalars().all())
    return sorted([y for y in years if y], reverse=True)


@router.get("/networks")
async def get_networks(db: AsyncSession = Depends(get_db)):
    stmt = select(func.distinct(DownloadLink.network)).where(DownloadLink.network != None)
    networks = (await db.execute(stmt)).scalars().all()
    return sorted([n for n in networks if n])


@router.get("/errors")
async def get_errors(page: int = 1, limit: int = 20, db: AsyncSession = Depends(get_db)):
    now = time.monotonic()
    if (now - _STATS_CACHE.get("novelty_ts", 0)) >= 60.0:
        await check_sources_novelty(db)
        _STATS_CACHE["novelty_ts"] = now
    return await error_service.list_errors(db, page=page, limit=limit)


@router.delete("/errors")
async def clear_errors(url: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    return await error_service.clear_errors(db, url=url)


@router.post("/errors/rescan")
async def rescan_error(url: str, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    """Rescans/re-checks a failed link from Hoster-Check or triggers manual source scan."""
    return await error_service.rescan_error(db, url=url, schedule_task=background_tasks.add_task)
