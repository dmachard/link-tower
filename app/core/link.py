import asyncio
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, List
import sqlalchemy.exc
from sqlalchemy import func, or_, update
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import database
from app.db.models import DownloadLink, ScrapedURL
from app.core.hoster import Hoster
from app.core.utils import format_size
import logging

logger = logging.getLogger(__name__)

_RECHECK_MIN_AGE = timedelta(hours=24)
_RECHECK_MAX_PER_BATCH = 20
_LINK_CHANGE_LISTENERS: List[Callable[[], None]] = []


def register_link_change_listener(listener: Callable[[], None]) -> None:
    if listener not in _LINK_CHANGE_LISTENERS:
        _LINK_CHANGE_LISTENERS.append(listener)


async def check_and_persist_links(
    urls: List[str],
    session: AsyncSession = None,
    *,
    commit: bool = True,
    update_alive_status: bool = True,
    touch_other: bool = False,
):
    """Checks URLs via Hoster, persists alive/dead status + last_checked, and invalidates release cache."""
    if not urls:
        return {}, [], [], []

    results = await Hoster().check_links(urls)
    dead_urls = [u for u, r in results.items() if r.get("status") == "dead"]
    alive_urls = [u for u, r in results.items() if r.get("status") == "alive"]
    other_urls = [u for u in urls if u not in dead_urls and u not in alive_urls]

    if not dead_urls and not alive_urls and not (touch_other and other_urls):
        return results, alive_urls, dead_urls, other_urls

    now = datetime.now(timezone.utc)

    async def _apply(db: AsyncSession):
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
            alive_vals = {
                "created_at": func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                "last_checked": now,
            }
            if update_alive_status:
                alive_vals["status"] = "alive"
            await db.execute(
                update(DownloadLink).where(DownloadLink.url.in_(alive_urls)).values(**alive_vals)
            )
        if touch_other and other_urls:
            await db.execute(
                update(DownloadLink)
                .where(DownloadLink.url.in_(other_urls))
                .values(
                    created_at=func.coalesce(DownloadLink.created_at, DownloadLink.last_checked),
                    last_checked=now,
                )
            )

    if session is not None:
        await _apply(session)
        if commit:
            await session.commit()
        else:
            await session.flush()
    else:
        async with database.AsyncSessionLocal() as db:
            await _apply(db)
            await db.commit()

    for listener in _LINK_CHANGE_LISTENERS:
        listener()
    return results, alive_urls, dead_urls, other_urls


async def _reverify_old_links_bg(urls: List[str], session: AsyncSession = None):
    """Checks older alive links sequentially; marks confirmed dead links."""
    if not urls:
        return
    try:
        _, alive_urls, dead_urls, _ = await check_and_persist_links(
            urls,
            session=session,
            commit=(session is None),
            update_alive_status=False,
        )
        if alive_urls or dead_urls:
            logger.info(f"[LINK] Rechecked old link(s): {len(alive_urls)} alive, {len(dead_urls)} dead.")
    except Exception as e:
        logger.error(f"[LINK] Old-link recheck error: {e}")


async def schedule_old_links_recheck(session: AsyncSession, added_links: List[DownloadLink]):
    """Schedules a capped background check for older alive links of the same title/imdb_id."""
    if not added_links:
        return
    try:
        imdb_ids = {l.imdb_id for l in added_links if l.imdb_id and not str(l.imdb_id).startswith("local")}
        titles = {l.title.lower() for l in added_links if l.title}
        if not imdb_ids and not titles:
            return

        conds = []
        if imdb_ids:
            conds.append(DownloadLink.imdb_id.in_(imdb_ids))
        if titles:
            conds.append(func.lower(DownloadLink.title).in_(titles))

        cutoff = datetime.now(timezone.utc) - _RECHECK_MIN_AGE
        new_urls = {l.url for l in added_links if l.url}
        stmt = (
            select(DownloadLink.url)
            .where(
                or_(*conds),
                DownloadLink.status == "alive",
                DownloadLink.last_checked < cutoff,
                ~DownloadLink.url.in_(new_urls) if new_urls else True,
            )
            .order_by(DownloadLink.last_checked.asc())
            .limit(_RECHECK_MAX_PER_BATCH)
        )
        res = await session.execute(stmt)
        old_urls = [u for u in res.scalars().all() if isinstance(u, str)]
        if old_urls:
            logger.info(f"[LINK] Rechecking {len(old_urls)} old link(s) sequentially...")
            # Release any SQLite write lock held by the caller before slow network/browser checks
            await session.commit()
            await _reverify_old_links_bg(old_urls)
    except Exception as e:
        logger.error(f"[LINK] Schedule old-link recheck error: {e}")

class LinkManager:
    def __init__(self):
        self.hoster = Hoster()

    def _get_best_raw_title(self, override_title: str, filename: str, url: str) -> str:
        """
        Determines the best string for the tooltip (raw_title).
        Prioritizes override_title (RSS) if filename is technical (.rar) or less descriptive.
        """
        if not override_title or override_title in ["Untitled", "None"]:
            return filename or override_title or url
        
        if not filename:
            return override_title
            
        # 1. If filename is clearly unhelpful (archive, part), use override_title
        bad_exts = ['.rar', '.zip', '.7z', '.tar', '.001', '.002']
        if any(filename.lower().endswith(ext) for ext in bad_exts) or '.part' in filename.lower():
            return override_title
            
        # 2. If override_title looks like a full release name (has resolution/year) 
        # and filename does not, use override_title
        tags_pattern = r'\b(720p|1080p|2160p|4k|bluray|webrip|web-dl|h26[45]|x26[45]|\b(19|20)\d{2}\b)\b'
        has_tags_override = bool(re.search(tags_pattern, override_title, re.I))
        has_tags_filename = bool(re.search(tags_pattern, filename, re.I))
        
        if has_tags_override and not has_tags_filename:
            return override_title
            
        # 3. Otherwise, filename is usually more specific to the actual link (version, group, etc.)
        return filename

    async def check_links(self, session: AsyncSession, raw_links: List[str], source_url: str, source_name: str, 
                          override_filename: str = None, override_title: str = None, override_year: int = None, 
                          tags: List[str] = None, category: str = None, force: bool = False) -> List[DownloadLink]:
        """
        Manages link verification and database insertion with duplicate prevention.
        """
        if not raw_links: return []
        
        # 1. Clean and deduplicate incoming list
        cleaned_links = set()
        for l in raw_links:
            if not l: continue
            url = l.strip()
            # Clean 1fichier affiliate links
            if "1fichier.com" in url:
                url = re.sub(r'&af=\d+', '', url)
            cleaned_links.add(url)
            
        raw_links = list(cleaned_links)

        # 2. Identify links that are truly new (not in DB AND not in current session)
        # We flush current changes to make sure the SELECT can see them if they were just added
        try:
            await session.flush()
        except Exception:
            await session.rollback()
            raise

        if not force:
            q_links = await session.execute(
                select(DownloadLink.url).where(DownloadLink.url.in_(raw_links))
            )
            known_urls = {r[0] for r in q_links.all()}
            
            # Also check links currently pending in the session to avoid double-adding in same batch
            for obj in session.new:
                if isinstance(obj, DownloadLink):
                    known_urls.add(obj.url)

            new_links = [l for l in raw_links if l not in known_urls]
        else:
            new_links = raw_links
        
        if not new_links:
            logger.info(f"[LINK] No new links for {source_name} in this batch.")
            return []

        # Release any read/write transaction before slow hoster network/browser checks
        # so SQLite never holds a stale snapshot across hoster I/O (avoids instant SQLITE_BUSY on write upgrade).
        await session.commit()

        logger.info(f"[LINK] Verifying {len(new_links)} {'(forced)' if force else 'new'} links via hoster...")
        hv_results = await self.hoster.check_links(new_links)
        
        added_links = []
        
        for link in new_links:
            info = hv_results.get(link, {"status": "unknown"})
            h_filename = info.get('filename')
            status = info.get('status', 'dead')
            
            final_filename = override_filename if override_filename else h_filename
            
            if status == "error" or bool(info.get("error")):
                status = "error"
                err_msg = info.get("error", "Unknown hoster error").strip() or "Hoster check failed"
                screenshot_path = info.get("screenshot_path")
                html_path = info.get("html_path")
                try:
                    async with session.begin_nested():
                        # We don't overwrite if it already exists, just insert/update
                        q_scraped = await session.execute(select(ScrapedURL).where(ScrapedURL.url == link))
                        scraped_existing = q_scraped.scalar_one_or_none()
                        if scraped_existing:
                            scraped_existing.status = f"failed: {err_msg[:100]}"
                            scraped_existing.last_scraped = datetime.now(timezone.utc)
                            scraped_existing.source_name = "Hoster-Check"
                            if screenshot_path:
                                scraped_existing.screenshot_path = screenshot_path
                            if html_path:
                                scraped_existing.html_path = html_path
                        else:
                            session.add(ScrapedURL(
                                url=link,
                                source_name="Hoster-Check",
                                status=f"failed: {err_msg[:100]}",
                                screenshot_path=screenshot_path,
                                html_path=html_path
                            ))
                        await session.flush()
                except Exception as e:
                    logger.error(f"[LINK] Failed to record hoster error for {link}: {e}")
            else:
                try:
                    async with session.begin_nested():
                        q_scraped = await session.execute(
                            select(ScrapedURL).where(ScrapedURL.url == link, ScrapedURL.source_name == "Hoster-Check")
                        )
                        scraped_existing = q_scraped.scalar_one_or_none()
                        if scraped_existing:
                            scraped_existing.status = "success"
                            scraped_existing.screenshot_path = None
                            scraped_existing.html_path = None
                            await session.flush()
                except Exception:
                    pass

            inserted = False
            for attempt in range(5):
                try:
                    # Use a nested transaction (savepoint) so we can gracefully recover from IntegrityError
                    async with session.begin_nested():
                        # Double-check if the link was added by another task while we were awaiting hoster
                        q = await session.execute(select(DownloadLink).where(DownloadLink.url == link))
                        existing = q.scalar_one_or_none()
                        
                        if existing:
                            if existing.status == "ignored":
                                inserted = True
                                break
                            existing.status = status
                            existing.filename = final_filename
                            # Only update titles if we have a new override, or if they were empty
                            if override_title:
                                existing.title = override_title
                            
                            # Determine best raw_title for tooltips
                            existing.raw_title = self._get_best_raw_title(override_title, final_filename, link)
                            
                            if category:
                                existing.category = category
                            existing.year = override_year
                            existing.size = format_size(info.get('size', 0))
                            existing.size_bytes = info.get('size', 0)
                            if existing.created_at is None:
                                existing.created_at = existing.last_checked or datetime.now(timezone.utc)
                            existing.last_checked = datetime.now(timezone.utc)
                            existing.source_name = source_name
                            existing.source_url = source_url
                            existing.language = ", ".join(tags) if tags else None
                            added_links.append(existing)
                        else:
                            new_db_link = DownloadLink(
                                url=link,
                                hoster=info.get('host', 'unknown'),
                                status=status,
                                filename=final_filename,
                                title=override_title, 
                                raw_title=self._get_best_raw_title(override_title, final_filename, link),
                                year=override_year,
                                category=category,
                                size=format_size(info.get('size', 0)),
                                size_bytes=info.get('size', 0),
                                last_checked=datetime.now(timezone.utc),
                                source_name=source_name,
                                source_url=source_url,
                                language=", ".join(tags) if tags else None
                            )
                            session.add(new_db_link)
                            added_links.append(new_db_link)
                        
                        # Flush immediately so any IntegrityError is raised inside the savepoint block
                        await session.flush()
                        logger.info(f"[LINK] Added/Updated link: {final_filename or link}")
                    inserted = True
                    break
                except sqlalchemy.exc.IntegrityError:
                    logger.info(f"[LINK] Race condition inserting {link}, skipped.")
                    inserted = True
                    break
                except sqlalchemy.exc.OperationalError as oe:
                    if "locked" in str(oe).lower() and attempt < 4:
                        logger.info(f"[LINK] Database locked while inserting {link}, retrying in {(attempt + 1) * 0.5}s...")
                        await session.rollback()
                        await asyncio.sleep((attempt + 1) * 0.5)
                    else:
                        raise
        
        # Final flush for this batch
        await session.flush()
        await schedule_old_links_recheck(session, added_links)
        return added_links
