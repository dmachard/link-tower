import re
import httpx
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import DownloadLink, MediaMetadata
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

class IdentificationRequest(BaseModel):
    imdb_id: Optional[str] = None
    tmdb_id: Optional[int] = None
    title: Optional[str] = None
    year: Optional[int] = None
    category: str = "movie"
    lang: Optional[str] = None
    poster_url: Optional[str] = None
    link_ids: List[int]

@router.get("/tmdb/search")
async def search_tmdb(query: str, type: str = "movie", lang: str = None):
    """
    Search TMDb for a title.
    """
    try:
        from app.services.tmdb import tmdb_service
        from app.services.parser_service import parser_service
        search_lang = lang or settings.DEFAULT_LANGUAGE
        if len(search_lang) == 2:
            search_lang = f"{search_lang}-{search_lang.upper()}"

        queries = parser_service.split_aka_titles(query) if re.search(r'(?:^|[\s._])a\.?k\.?a\.?(?:$|[\s._])', query, re.I) else [query]
        queries = queries or [query]

        async with httpx.AsyncClient(timeout=10.0) as client:
            endpoint = "search/movie" if type == "movie" else "search/tv"
            results = []
            seen_ids = set()
            for q_part in queries:
                search_params = {
                    "api_key": tmdb_service.api_key,
                    "query": q_part,
                    "language": search_lang
                }
                r = await client.get(f"{tmdb_service.base_url}/{endpoint}", params=search_params)
                r.raise_for_status()
                data = r.json()

                for res in data.get("results", []):
                    rid = res.get("id")
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    date_str = res.get("release_date") or res.get("first_air_date") or ""
                    results.append({
                        "id": rid,
                        "title": res.get("title") or res.get("name"),
                        "year": date_str[:4] if date_str else "N/A",
                        "poster_path": f"https://image.tmdb.org/t/p/w200{res.get('poster_path')}" if res.get("poster_path") else None,
                        "overview": res.get("overview")
                    })
            return results
    except Exception as e:
        logger.error(f"[API] TMDb search error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/releases/identify")
async def identify_release(req: IdentificationRequest, db: AsyncSession = Depends(get_db)):
    """
    Manually identify a release by providing an IMDb ID or searching TMDb.
    """
    try:
        from app.services.tmdb import tmdb_service
        
        # 1. Fetch metadata from TMDb
        res_data = None
        if req.imdb_id:
            res_data = await tmdb_service.fetch_metadata_by_imdb_id(req.imdb_id, title=req.title, year=req.year)
        elif req.tmdb_id:
            res_data = await tmdb_service.fetch_metadata_by_tmdb_id(req.tmdb_id, media_type=req.category, language=req.lang)
        elif req.title:
            res_data = await tmdb_service.fetch_metadata(req.title, req.year, req.category, language=req.lang)
            
        if not res_data:
            raise HTTPException(status_code=404, detail="Could not find metadata for provided info")
            
        # 2. Update MediaMetadata or create if new
        raw_local = re.sub(r'[^a-zA-Z0-9\s]', '', res_data.get('official_title') or 'unknown').lower().strip()
        tmdb_id = res_data.get("tmdb_id") or req.tmdb_id
        imdb_id = res_data.get("imdb_id") or (f"tmdb_{tmdb_id}" if tmdb_id else f"local_{raw_local.replace(' ', '_')}"[:40])
        
        stmt = select(MediaMetadata).where(MediaMetadata.imdb_id == imdb_id)
        existing_meta = (await db.execute(stmt)).scalar()
        
        if not existing_meta:
            existing_meta = MediaMetadata(imdb_id=imdb_id)
            db.add(existing_meta)
            await db.flush()

        # Update all fields (for new AND existing records)
        if res_data.get("official_title"): existing_meta.official_title = res_data.get("official_title")
        if res_data.get("title_fr"): existing_meta.title_fr = res_data.get("title_fr")
        if res_data.get("year"): existing_meta.year = res_data.get("year")
        if res_data.get("plot_en"): existing_meta.plot_en = res_data.get("plot_en")
        if res_data.get("plot_fr"): existing_meta.plot_fr = res_data.get("plot_fr")
        if res_data.get("rating"): existing_meta.rating = res_data.get("rating")
            
        p_url = res_data.get("poster_url") or req.poster_url
        if p_url:
             existing_meta.poster_path = await tmdb_service.download_poster(existing_meta.imdb_id, p_url)

        # 3. Update all provided links
        stmt_links = select(DownloadLink).where(DownloadLink.id.in_(req.link_ids))
        links_res = await db.execute(stmt_links)
        links = links_res.scalars().all()
        
        for link in links:
            link.imdb_id = existing_meta.imdb_id
            # Normalize category: TMDb uses 'tv' but our DB uses 'series'
            link.category = "series" if req.category in ["tv", "series"] else "movie"
            if existing_meta.official_title:
                link.title = existing_meta.official_title
            if existing_meta.year:
                link.year = existing_meta.year
        
        await db.commit()
        from app.services.release_service import release_service
        release_service.invalidate_cache()
        return {
            "status": "success",
            "imdb_id": existing_meta.imdb_id,
            "official_title": existing_meta.official_title,
            "title_fr": existing_meta.title_fr,
            "year": existing_meta.year,
            "plot_en": existing_meta.plot_en,
            "plot_fr": existing_meta.plot_fr,
            "rating": existing_meta.rating,
            "poster_path": existing_meta.poster_path,
            "category": "series" if req.category in ["tv", "series"] else "movie",
        }
    except Exception as e:
        logger.error(f"[API] Identification error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
