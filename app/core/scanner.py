import re
import asyncio
from datetime import datetime, timezone
from typing import List, Set
from playwright.async_api import async_playwright
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import ScrapedURL, DownloadLink
from app.core.link import LinkManager
from app.services.enrichment_service import enrichment_service
import logging

logger = logging.getLogger(__name__)

class DirectScanner:
    def __init__(self):
        self.link_manager = LinkManager()
        # Use explicit patterns from config
        self.target_patterns = settings.DIRECT_SCAN_PATTERNS

    async def scan_urls(self, urls: List[str], force: bool = False):
        """
        Processes a list of URLs and returns stats.
        """
        from app.core.scheduler import get_scan_lock
        async with get_scan_lock():
            return await self._scan_urls_impl(urls, force=force)

    async def _scan_urls_impl(self, urls: List[str], force: bool = False):
        results = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            # Use a realistic User-Agent to avoid basic bot blocks
            user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            context = await browser.new_context(user_agent=user_agent)
            
            for url in urls:
                if not url.strip():
                    continue
                
                logger.info(f"[DIRECT-SCAN] Processing URL: {url}")
                page = await context.new_page()
                start_time = datetime.now(timezone.utc)
                try:
                    await page.goto(url, wait_until="networkidle", timeout=60000)
                    
                    # Extract from all frames
                    all_content = [await page.content()]
                    for frame in page.frames:
                        try:
                            all_content.append(await frame.content())
                        except Exception:
                            continue
                    
                    combined_content = " ".join(all_content)
                    
                    found_links = set()
                    for pattern in self.target_patterns:
                        found_links.update(re.findall(pattern, combined_content))
                    
                    total_found = len(found_links)
                    
                    async with AsyncSessionLocal() as session:
                        if not found_links:
                            scraped_entry = ScrapedURL(
                                url=url,
                                source_name="Direct-Scan",
                                status="finished",
                                scrape_once=True,
                                last_scraped=datetime.now(timezone.utc),
                                duration_ms=int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                            )
                            await session.merge(scraped_entry)
                            await session.commit()
                            results.append({"url": url, "total": 0, "new": 0})
                            continue
                        
                        logger.info(f"[DIRECT-SCAN] Found {total_found} links on {url}")
                        new_links = await self.link_manager.check_links(
                            session=session,
                            raw_links=list(found_links),
                            source_url=url,
                            source_name="Direct-Scan",
                            force=force
                        )
                        new_added = len(new_links) if new_links else 0
                        await session.commit()
                        
                        if new_links:
                            await enrichment_service.enrich_links(session, links=new_links)
                            await session.commit()
                            from app.core.link import schedule_old_links_recheck
                            await schedule_old_links_recheck(session, new_links)
                        
                        results.append({"url": url, "total": total_found, "new": new_added})
                        
                except Exception as e:
                    logger.error(f"[DIRECT-SCAN] Error scanning {url}: {e}")
                    results.append({"url": url, "error": str(e)})
                finally:
                    await page.close()
            
            await browser.close()
        return results

    async def scan_text(self, text: str, force: bool = False):
        """
        Extracts links from raw text using configured patterns and processes them.
        Supports both direct hoster links and unlocker links (e.g. MultiUp).
        """
        from app.core.scheduler import get_scan_lock
        async with get_scan_lock():
            return await self._scan_text_impl(text, force=force)

    async def _scan_text_impl(self, text: str, force: bool = False):
        from app.core.config import settings
        from app.services.unlocker import LinkUnlocker

        found_links = set()

        # 1. Extract direct hoster links via configured patterns
        for pattern in self.target_patterns:
            found_links.update(re.findall(pattern, text))

        # 2. Detect and unlock any unlocker links (e.g. MultiUp)
        unlocker = LinkUnlocker()
        for unl_cfg in settings.UNLOCKERS:
            unl_patterns = unl_cfg.get("patterns", [])
            for unl_pattern in unl_patterns:
                unlocker_matches = re.findall(unl_pattern, text)
                for unlocker_url in unlocker_matches:
                    logger.info(f"[DIRECT-SCAN] Unlocker link detected ({unl_cfg.get('name', '?')}): {unlocker_url}")
                    try:
                        unlocked = await unlocker.unlock(unlocker_url)
                        if unlocked:
                            logger.info(f"[DIRECT-SCAN] Unlocked {len(unlocked)} link(s) from {unlocker_url}")
                            found_links.update(unlocked)
                        else:
                            logger.info(f"[DIRECT-SCAN] No links unlocked from {unlocker_url}")
                    except Exception as e:
                        logger.error(f"[DIRECT-SCAN] Unlock failed for {unlocker_url}: {e}")

        if not found_links:
            logger.info("[DIRECT-SCAN] No links found in provided text.")
            return []

        total_found = len(found_links)
        logger.info(f"[DIRECT-SCAN] Found {total_found} links in text.")

        async with AsyncSessionLocal() as session:
            new_links = await self.link_manager.check_links(
                session=session,
                raw_links=list(found_links),
                source_url="manual-paste",
                source_name="Quick-Scan",
                force=force
            )
            await session.commit()

            new_added = len(new_links) if new_links else 0

            if new_links:
                await enrichment_service.enrich_links(session, links=new_links)
                await session.commit()
                from app.core.link import schedule_old_links_recheck
                await schedule_old_links_recheck(session, new_links)

            return {
                "total_found": total_found,
                "new_added": new_added,
                "links": new_links
            }

