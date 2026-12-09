import asyncio
import random
import traceback
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DownloadLink
from app.core.scraper import Scraper
from app.core.link import LinkManager
from app.services.enrichment_service import enrichment_service
from app.core.config import settings
from app.db.database import get_db_ctx
import logging

logger = logging.getLogger(__name__)

async def get_scrapers():
    """Initialize scrapers based on settings."""
    scrapers = []
    for config in settings.SCRAPER_SOURCES:
        scrapers.append(Scraper(config))
    return scrapers

async def run_scraper(scraper):
    """Run a single scraper and process found links."""
    logger.info(f"[SCHEDULER] Running scraper: {scraper.name}")
    try:
        manager = LinkManager()
        async for batch in scraper.run():
            links = batch.get("links", [])
            source_url = batch.get("source_url")
            override_title = batch.get("override_title")
            override_year = batch.get("override_year")
            tags = batch.get("tags", [])
            category = batch.get("category")

            if links:
                # 1. Insert/Update links first (Short transaction)
                added = []
                async with get_db_ctx() as db:
                    added = await manager.check_links(
                        db, 
                        links, 
                        source_url=source_url, 
                        source_name=scraper.name, 
                        override_title=override_title, 
                        override_year=int(override_year) if override_year and str(override_year).isdigit() else None,
                        tags=tags,
                        category=category
                    )
                
                # 2. Enrich links (Separate transaction, can take time)
                if added:
                    async with get_db_ctx() as db:
                        # Re-fetch objects in new session or use IDs? 
                        # Categorizer.enrich_links can take a list of objects, 
                        # but they must be attached to the current session.
                        # We'll pass the IDs to be safe or just re-run for missing titles.
                        link_ids = [l.id for l in added if l.id]
                        if link_ids:
                            from sqlalchemy import select
                            stmt = select(DownloadLink).where(DownloadLink.id.in_(link_ids))
                            res = await db.execute(stmt)
                            links_to_enrich = res.scalars().all()
                            
                            url_to_poster = {}
                            poster_url = batch.get("poster_url")
                            if poster_url:
                                for l in links_to_enrich:
                                    url_to_poster[l.url] = poster_url
                            
                            await enrichment_service.enrich_links(db, links=links_to_enrich, url_to_poster=url_to_poster)
                        
                        # 3. Auto-download if requested in scraper config
                        auto_download = batch.get("auto_download")
                        if auto_download:
                            # Determine if there is any year restriction
                            allowed_years = []
                            if isinstance(auto_download, list):
                                allowed_years = auto_download
                            elif isinstance(batch.get("auto_download_years"), list):
                                allowed_years = batch.get("auto_download_years")
                            
                            should_download = True
                            if allowed_years:
                                # Find parsed/enriched year from the links in this batch
                                year_found = None
                                for link in (links_to_enrich or []):
                                    if link.year:
                                        year_found = link.year
                                        break
                                
                                if year_found:
                                    # Type-safe check for matching year
                                    def matches_allowed_years(y, allowed):
                                        try:
                                            y_int = int(y)
                                        except (ValueError, TypeError):
                                            return False
                                        for ay in allowed:
                                            try:
                                                if int(ay) == y_int:
                                                    return True
                                            except (ValueError, TypeError):
                                                if str(ay).strip() == str(y).strip():
                                                    return True
                                        return False
                                    
                                    if not matches_allowed_years(year_found, allowed_years):
                                        logger.info(f"[SCHEDULER] [{scraper.name}] ⏭ Auto-download skipped: Year {year_found} not in allowed years {allowed_years}")
                                        should_download = False
                                else:
                                    logger.info(f"[SCHEDULER] [{scraper.name}] ⏭ Auto-download skipped: No year found for release and year filters {allowed_years} are active")
                                    should_download = False
                            
                            allowed_keywords = batch.get("auto_download_keywords", [])
                            if isinstance(allowed_keywords, str):
                                allowed_keywords = [allowed_keywords]
                            
                            if should_download and allowed_keywords:
                                keyword_found = False
                                for link in (links_to_enrich or []):
                                    link_text = f"{link.title or ''} {link.filename or ''}".lower()
                                    for kw in allowed_keywords:
                                        if str(kw).lower() in link_text:
                                            keyword_found = True
                                            break
                                    if keyword_found:
                                        break
                                
                                if not keyword_found:
                                    logger.info(f"[SCHEDULER] [{scraper.name}] ⏭ Auto-download skipped: No keyword from {allowed_keywords} found in release")
                                    should_download = False
                            
                            allowed_resolutions = batch.get("auto_download_resolutions", [])
                            if isinstance(allowed_resolutions, str):
                                allowed_resolutions = [allowed_resolutions]
                                
                            if should_download and allowed_resolutions:
                                resolution_found = False
                                for link in (links_to_enrich or []):
                                    link_res = (link.resolution or "").strip().lower()
                                    link_text = f"{link.title or ''} {link.filename or ''}".lower()
                                    for res in allowed_resolutions:
                                        res_clean = str(res).strip().lower()
                                        if res_clean == link_res or (res_clean in link_text):
                                            resolution_found = True
                                            break
                                    if resolution_found:
                                        break
                                        
                                if not resolution_found:
                                    logger.info(f"[SCHEDULER] [{scraper.name}] ⏭ Auto-download skipped: No resolution from {allowed_resolutions} found in release")
                                    should_download = False
                            
                            # Filter by excluded genres if configured
                            exclude_genres = settings.AUTO_DOWNLOAD_EXCLUDE_GENRES
                            if should_download and exclude_genres:
                                imdb_ids = [link.imdb_id for link in (links_to_enrich or []) if link.imdb_id]
                                if imdb_ids:
                                    from app.db.models import MediaMetadata
                                    meta_stmt = select(MediaMetadata).where(MediaMetadata.imdb_id.in_(imdb_ids))
                                    meta_res = await db.execute(meta_stmt)
                                    metadata_items = meta_res.scalars().all()
                                    
                                    item_genres = set()
                                    for meta in metadata_items:
                                        if meta.genres:
                                            for g in meta.genres.split(","):
                                                g_clean = g.strip().lower()
                                                if g_clean:
                                                    item_genres.add(g_clean)
                                    
                                    excluded_matched = []
                                    for ex_g in exclude_genres:
                                        ex_g_clean = str(ex_g).strip().lower()
                                        if ex_g_clean in item_genres:
                                            excluded_matched.append(ex_g)
                                            
                                    if excluded_matched:
                                        logger.info(f"[SCHEDULER] [{scraper.name}] ⏭ Auto-download skipped: Excluded genre(s) matched: {excluded_matched}")
                                        should_download = False

                            if should_download:
                                web_api = getattr(settings, "WEB_API_URL", "")
                                if isinstance(web_api, str) and web_api:
                                    asyncio.create_task(_delegate_auto_download(links))
                                else:
                                    from app.services.download_tasks import run_download_task
                                    # We run it in the background as a task to not block the scraper
                                    asyncio.create_task(run_download_task(links, is_auto=True))

                        if link_ids:
                            from app.core.link import schedule_old_links_recheck
                            await schedule_old_links_recheck(db, links_to_enrich)
    except Exception as e:
        if isinstance(e, RuntimeError) and ("closed" in str(e).lower() or "finalized" in str(e).lower() or "no running" in str(e).lower()):
            return
        logger.error(f"[SCHEDULER] Error running scraper {scraper.name}: {e}")
        traceback.print_exc()

async def post_scraping_flow():
    """Runs categorization and handles auto-export if enabled."""
    logger.info(f"[SCHEDULER] [{datetime_now()}] Triggering categorization/enrichment...")
    async with get_db_ctx() as db:
        await enrichment_service.enrich_links(db)
        from app.services.source_service import check_sources_novelty
        await check_sources_novelty(db)
        
    if settings.AUTO_EXPORT_ENABLED:
        logger.info(f"[SCHEDULER] [{datetime_now()}] Auto-export triggered (Type: {settings.AUTO_EXPORT_TYPE})")
        try:
            from app.services.export_service import ExportService
            await ExportService.run_export(export_type=settings.AUTO_EXPORT_TYPE)
        except Exception as e:
            logger.error(f"[SCHEDULER] Error during auto-export: {e}")

async def _delegate_auto_download(links: list):
    """Delegate auto-download from worker container to web container so active_downloads stays visible in UI."""
    import httpx
    url = f"{settings.WEB_API_URL}/api/download"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json={"urls": links, "is_auto": True})
            resp.raise_for_status()
            logger.info(f"[SCHEDULER] Delegated auto-download ({len(links)} link(s)) to {url}")
            return
    except Exception as e:
        logger.error(f"[SCHEDULER] Failed to delegate auto-download to {url} ({e}), falling back locally.")
    from app.services.download_tasks import run_download_task
    await run_download_task(links, is_auto=True)


_SCAN_LOCK: Optional[asyncio.Lock] = None
_SCAN_LOCK_LOOP: Optional[asyncio.AbstractEventLoop] = None


class _CrossProcessScanLock:
    """Serializes scans within the event loop and across web/worker containers via flock."""
    def __init__(self, async_lock: asyncio.Lock):
        self._async_lock = async_lock
        self._fd = None

    async def __aenter__(self):
        await self._async_lock.acquire()
        try:
            self._fd = await asyncio.to_thread(self._acquire_flock)
        except Exception:
            self._async_lock.release()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            if self._fd is not None:
                fd, self._fd = self._fd, None
                await asyncio.to_thread(self._release_flock, fd)
        finally:
            self._async_lock.release()

    @staticmethod
    def _acquire_flock():
        try:
            import fcntl
            from pathlib import Path
            lock_path = Path(settings.POSTER_DIR).parent / ".scan.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = open(lock_path, "w")
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
            return fd
        except Exception:
            return None

    @staticmethod
    def _release_flock(fd):
        try:
            import fcntl
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            try:
                fd.close()
            except Exception:
                pass


def get_scan_lock() -> _CrossProcessScanLock:
    """Global lock per event loop (+ cross-process flock) to serialize scraping/scanning tasks 1 by 1."""
    global _SCAN_LOCK, _SCAN_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _SCAN_LOCK is None or _SCAN_LOCK_LOOP is not loop:
        _SCAN_LOCK = asyncio.Lock()
        _SCAN_LOCK_LOOP = loop
    return _CrossProcessScanLock(_SCAN_LOCK)


async def run_scrapers(source_name: str = None):
    """Runs all scrapers or a specific one once. Used by manual trigger."""
    async with get_scan_lock():
        scrapers = await get_scrapers()
        for scraper in scrapers:
            if source_name:
                if scraper.name.lower() != source_name.lower():
                    continue
            elif not scraper.enabled:
                logger.info(f"[SCHEDULER] Skipping scraper {scraper.name} (disabled in config)")
                continue
            
            await run_scraper(scraper)
        
        await post_scraping_flow()

async def run_categorization():
    """Runs the categorization process only."""
    async with get_db_ctx() as db:
        await enrichment_service.enrich_links(db)

def is_in_scan_window():
    from datetime import datetime
    now = datetime.now()
    start = settings.SCAN_START_HOUR
    end = settings.SCAN_END_HOUR
    
    # If both are same, assume 24h scanning
    if start == end:
        return True
        
    current_hour = now.hour
    
    if start < end:
        return start <= current_hour < end
    else:
        # Crosses midnight (e.g. 6 to 0)
        return current_hour >= start or current_hour < end

def _next_interval_seconds() -> float:
    import random
    base = settings.SCAN_INTERVAL_MINUTES * 60
    jitter = max(0, getattr(settings, "SCAN_INTERVAL_JITTER_MINUTES", 0)) * 60
    if jitter == 0:
        return float(base)
    return max(60.0, base + random.uniform(-jitter, jitter))

async def scheduler_loop():
    """Main scheduler loop."""
    jitter_min = max(0, getattr(settings, "SCAN_INTERVAL_JITTER_MINUTES", 0))
    logger.info(f"[SCHEDULER] Starting loop with global interval: {settings.SCAN_INTERVAL_MINUTES} minutes (±{jitter_min}m jitter)")
    logger.info(f"[SCHEDULER] Global allowed window: {settings.SCAN_START_HOUR:02d}h to {settings.SCAN_END_HOUR:02d}h")
    
    import time
    from datetime import datetime
    
    last_run_dates = {}  # scraper_name -> YYYY-MM-DD
    next_run_times = {}  # scraper_name -> timestamp of next scheduled run
    first_run = True
    last_status_print = 0
    
    while True:
        try:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            current_hour = now.hour
            current_time = time.time()
            
            scrapers = await get_scrapers()
            run_any = False
            
            for scraper in scrapers:
                if not scraper.enabled:
                    continue
                
                # Check for per-source schedule
                schedule_hour_val = scraper.config.get("schedule_hour")
                sc_hour = None
                if schedule_hour_val is not None:
                    try:
                        sc_hour = int(schedule_hour_val)
                    except (ValueError, TypeError):
                        if isinstance(schedule_hour_val, str) and ":" in schedule_hour_val:
                            try:
                                sc_hour = int(schedule_hour_val.split(":")[0])
                            except ValueError:
                                pass
                
                if sc_hour is not None:
                    # Scheduled scraper: runs only at specific hour, ignoring global window
                    if current_hour == sc_hour:
                        if last_run_dates.get(scraper.name) != today_str:
                            logger.info(f"[SCHEDULER] [{datetime_now()}] Triggering scheduled scraper: {scraper.name} (scheduled for {sc_hour:02d}h)")
                            last_run_dates[scraper.name] = today_str
                            async with get_scan_lock():
                                await run_scraper(scraper)
                            run_any = True
                else:
                    # Interval scraper: runs in global window, at the specified interval (+/- jitter)
                    if is_in_scan_window():
                        next_run = next_run_times.get(scraper.name, 0)
                        if current_time >= next_run:
                            logger.info(f"[SCHEDULER] [{datetime_now()}] Triggering interval scraper: {scraper.name}")
                            next_run_times[scraper.name] = current_time + _next_interval_seconds()
                            async with get_scan_lock():
                                await run_scraper(scraper)
                            run_any = True
            
            if run_any:
                logger.info(f"[SCHEDULER] [{datetime_now()}] Scrapers sequence finished.")
                await post_scraping_flow()
            
            # Print status update on first run, after any execution, or every 10 minutes (600 seconds)
            if first_run or run_any or (current_time - last_status_print >= 600):
                first_run = False
                last_status_print = current_time
                
                next_runs_info = []
                for s in scrapers:
                    if not s.enabled:
                        continue
                    
                    s_hour_val = s.config.get("schedule_hour")
                    s_hour = None
                    if s_hour_val is not None:
                        try:
                            s_hour = int(s_hour_val)
                        except (ValueError, TypeError):
                            if isinstance(s_hour_val, str) and ":" in s_hour_val:
                                try:
                                    s_hour = int(s_hour_val.split(":")[0])
                                except ValueError:
                                    pass
                    
                    if s_hour is not None:
                        if current_hour < s_hour:
                            next_runs_info.append(f"{s.name} at {s_hour:02d}:00 today")
                        else:
                            next_runs_info.append(f"{s.name} at {s_hour:02d}:00 tomorrow")
                    else:
                        if is_in_scan_window():
                            next_run = next_run_times.get(s.name, 0)
                            remaining = max(0.0, next_run - current_time)
                            next_runs_info.append(f"{s.name} in {remaining/60:.1f}m")
                        else:
                            next_runs_info.append(f"{s.name} (waiting for scan window)")
                
                if next_runs_info:
                    logger.info(f"[SCHEDULER] [{datetime_now()}] Next runs: {', '.join(next_runs_info)}")
                else:
                    logger.info(f"[SCHEDULER] [{datetime_now()}] No active scrapers configured.")
            
            # Check conditions every 60 seconds
            await asyncio.sleep(60)
            
        except Exception as e:
            if isinstance(e, RuntimeError) and ("closed" in str(e).lower() or "finalized" in str(e).lower() or "no running" in str(e).lower()):
                break
            logger.error(f"[SCHEDULER] Critical error: {e}")
            traceback.print_exc()
            await asyncio.sleep(60)

def datetime_now():
    from datetime import datetime
    return datetime.now().strftime("%H:%M:%S")

def start_scheduler():
    """Starts the scheduler in the background."""
    asyncio.create_task(scheduler_loop())
