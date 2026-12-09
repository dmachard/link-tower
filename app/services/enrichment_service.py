import re
import os
import html
from typing import List, Optional, Tuple, Dict
from pathlib import Path
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DownloadLink, MediaMetadata
from app.services.tmdb import tmdb_service
from app.services.parser_service import parser_service
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

class EnrichmentService:
    @staticmethod
    async def enrich_links(session: AsyncSession, links: List[DownloadLink] = None, force_year: int = None, force_type: str = None, force_imdb_id: str = None, url_to_poster: dict = None):
        """
        Entry point to orchestrate filename parsing and TMDb enrichment for a list of links.
        If no links are provided, it fetches all links that are missing metadata.
        """
        from sqlalchemy import or_, and_
        if links is None:
            # Fix: Ignore links with empty or null filenames to avoid infinite loops on junk data
            stmt = select(DownloadLink).where(
                and_(
                    DownloadLink.filename != None,
                    DownloadLink.filename != "",
                    or_(
                        DownloadLink.imdb_id == None,
                        DownloadLink.imdb_id == "N/A"
                    ),
                    or_(
                        DownloadLink.title == None,
                        DownloadLink.title == ""
                    )
                )
            )
            q = await session.execute(stmt)
            processed_links = q.scalars().all()
        else:
            processed_links = links
            
        if not processed_links:
            return

        await enrichment_service.process_batch(session, processed_links, force_year, force_type, force_imdb_id, url_to_poster)

    @staticmethod
    async def enrich_link_metadata(session: AsyncSession, link: DownloadLink, force_year: int = None, force_type: str = None, force_imdb_id: str = None, url_to_poster: dict = None):
        """
        Enriches a single link by fetching metadata from TMDb.
        """
        if not link.title:
            return
            
        # 1. Check for existing metadata in DB
        stmt = select(MediaMetadata).where(MediaMetadata.official_title == link.title)
        if link.year:
            stmt = stmt.where(MediaMetadata.year == link.year)
        
        existing_meta = (await session.execute(stmt.limit(1))).scalar()
        
        # 2. Re-fetch if poster is missing from disk
        if existing_meta and existing_meta.poster_path:
            p_filename = os.path.basename(existing_meta.poster_path)
            p_disk_path = Path(settings.POSTER_DIR) / p_filename
            if not p_disk_path.exists():
                existing_meta = None

        if not existing_meta:
            search_title = parser_service.clean_search_title(link.title)
            logger.info(f"[ENRICHMENT] 🔍 Searching TMDb for: {search_title} ({link.year or 'any year'})")
            res_data = None
            
            if force_imdb_id:
                res_data = await tmdb_service.fetch_metadata_by_imdb_id(force_imdb_id, link.title, link.year)
            
            if not res_data:
                candidates = parser_service.split_aka_titles(link.title) or [search_title]
                for cand in candidates:
                    res_data = await tmdb_service.fetch_metadata(cand, link.year, link.category)
                    if res_data:
                        break
            
            if res_data:
                official_title = res_data.get("official_title")
                logger.info(f"[ENRICHMENT] ✅ Found match: {official_title} ({res_data.get('year')})")
                imdb_id = res_data.get("imdb_id")
                if not imdb_id:
                    tmdb_id = res_data.get("tmdb_id")
                    if tmdb_id:
                        imdb_id = f"tmdb_{tmdb_id}"
                    else:
                        clean_t = re.sub(r'[^a-zA-Z0-9\s]', '', link.title).lower()
                        imdb_id = f"local_{clean_t.replace(' ', '_')}"[:40]
                
                # Check for existing meta with this ID
                stmt_id = select(MediaMetadata).where(MediaMetadata.imdb_id == imdb_id).limit(1)
                existing_meta = (await session.execute(stmt_id)).scalar()

                # Prep plots
                plot_en = res_data.get("plot_en") or res_data.get("plot")
                plot_fr = res_data.get("plot_fr")
                if not plot_en and plot_fr:
                    plot_en = plot_fr
                
                if not existing_meta:
                    p_url = res_data.get("poster_url")
                    local_path = None
                    if p_url and p_url != "N/A":
                        local_path = await tmdb_service.download_poster(imdb_id, p_url)
                    
                    existing_meta = MediaMetadata(
                        imdb_id=imdb_id,
                        official_title=res_data.get("official_title"),
                        title_fr=res_data.get("title_fr"),
                        year=res_data.get("year"),
                        poster_path=local_path,
                        plot_en=plot_en,
                        plot_fr=plot_fr,
                        rating=res_data.get("rating"),
                        genres=res_data.get("genres")
                    )
                    session.add(existing_meta)
                    await session.flush()
                else:
                    # Update existing
                    if res_data.get("poster_url") and not existing_meta.poster_path:
                         existing_meta.poster_path = await tmdb_service.download_poster(existing_meta.imdb_id, res_data.get("poster_url"))
                    if res_data.get("official_title"): existing_meta.official_title = html.unescape(res_data.get("official_title"))
                    if res_data.get("title_fr"): existing_meta.title_fr = html.unescape(res_data.get("title_fr"))
                    if not existing_meta.plot_fr and plot_fr: existing_meta.plot_fr = plot_fr
                    if not existing_meta.plot_en and plot_en: existing_meta.plot_en = plot_en
                    if not existing_meta.year: existing_meta.year = res_data.get("year")
                    if not existing_meta.rating: existing_meta.rating = res_data.get("rating")
                    if not existing_meta.genres and res_data.get("genres"): existing_meta.genres = res_data.get("genres")
        
        if existing_meta:
            link.imdb_id = existing_meta.imdb_id
            if existing_meta.official_title: link.title = existing_meta.official_title
            if existing_meta.year: link.year = existing_meta.year
        else:
            # Generate a local ID based on title to avoid grouping everything under "N/A"
            clean_t = re.sub(r'[^a-zA-Z0-9\s]', '', link.title or "unknown").lower().strip()
            imdb_id = f"local_{clean_t.replace(' ', '_')}"[:40]
            link.imdb_id = imdb_id
            
            # Check if MediaMetadata entry already exists for this local ID
            stmt_id = select(MediaMetadata).where(MediaMetadata.imdb_id == imdb_id).limit(1)
            existing_meta = (await session.execute(stmt_id)).scalar()
            
            if not existing_meta:
                p_url = None
                if url_to_poster and link.url in url_to_poster:
                    p_url = url_to_poster[link.url]
                
                local_path = None
                if p_url:
                    local_path = await tmdb_service.download_poster(imdb_id, p_url)
                
                existing_meta = MediaMetadata(
                    imdb_id=imdb_id,
                    official_title=link.title,
                    title_fr=link.title,
                    year=link.year,
                    poster_path=local_path,
                    plot_en="Local Release",
                    plot_fr="Sortie Locale"
                )
                session.add(existing_meta)
                await session.flush()
            else:
                p_url = None
                if url_to_poster and link.url in url_to_poster:
                    p_url = url_to_poster[link.url]
                if p_url and not existing_meta.poster_path:
                    existing_meta.poster_path = await tmdb_service.download_poster(existing_meta.imdb_id, p_url)

    @staticmethod
    async def process_batch(session: AsyncSession, links: List[DownloadLink], force_year: int = None, force_type: str = None, force_imdb_id: str = None, url_to_poster: dict = None):
        """
        Processes a batch of links for enrichment.
        """
        logger.info(f"[ENRICHMENT] Processing {len(links)} links for enrichment...")
        # First, ensure all links have technical parsing done
        count = 0
        for link in links:
            # 1. Determine title source
            # If scraper provided a title, it's our primary source.
            # Otherwise, use filename.
            source = link.title if link.title else link.filename
            if not source:
                continue
                
            p = parser_service.parse_filename(source)
            
            # 2. Merge technical details from filename if primary source was the scraper title
            if link.title and link.filename:
                p_file = parser_service.parse_filename(link.filename)
                for key in ["resolution", "quality", "codec", "v_quality", "season", "episode", "languages", "year"]:
                    if not p.get(key) and p_file.get(key):
                        p[key] = p_file[key]

            if p:
                if p.get("title"):
                    link.title = p["title"]
                
                if p.get("season") or p.get("episode"):
                    link.category = "series"
                elif not link.category:
                    link.category = "movie"
                
                if force_year is not None: link.year = force_year
                elif not link.year: link.year = p["year"]

                link.season = p["season"]
                link.episode = p["episode"]
                link.resolution = p["resolution"]
                link.quality = p["quality"]
                link.codec = p["codec"]
                link.audio = p["audio"]
                link.channels = p["channels"]
                link.network = p["network"]
                link.v_quality = p["v_quality"]
                
                # Language merge
                langs = p["languages"]
                if link.language:
                    existing = [t.strip() for t in link.language.split(",") if t.strip()]
                    for et in existing:
                        if et.upper() not in [l.upper() for l in langs]: langs.append(et)
                link.language = ", ".join(langs) if langs else None

        # Group by (title, year, category) to optimize TMDb calls
        needed = {}
        for link in links:
            if link.title and (not link.imdb_id or link.imdb_id == "N/A"):
                key = (link.title, link.year, link.category)
                if key not in needed: needed[key] = []
                needed[key].append(link)
        
        titles_count = 0
        for (title, year, cat), group in needed.items():
            # We just need to enrich ONE link and then copy to others
            base_link = group[0]
            await EnrichmentService.enrich_link_metadata(session, base_link, force_year, force_type, force_imdb_id, url_to_poster)
            for other in group[1:]:
                other.imdb_id = base_link.imdb_id
                other.title = base_link.title
                other.year = base_link.year
            
            titles_count += 1
            if titles_count % 20 == 0:
                logger.info(f"[ENRICHMENT] Progress: {titles_count}/{len(needed)} unique titles processed...")

enrichment_service = EnrichmentService()
