import asyncio
import html
import logging
from pathlib import Path
import re
from typing import Any, Dict, Optional
import httpx

from app.core.config import settings
from app.services.parser_service import parser_service

logger = logging.getLogger(__name__)


class TMDbService:
    def __init__(self):
        self.api_key = settings.TMDB_API_KEY
        self.base_url = "https://api.themoviedb.org/3"
        self.image_url = "https://image.tmdb.org/t/p/w500"
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

        try:
            self.poster_dir = Path(settings.POSTER_DIR)
            self.poster_dir.mkdir(parents=True, exist_ok=True)
        except (PermissionError, OSError):
            try:
                self.poster_dir = Path("./data/posters")
                self.poster_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def get_client(self) -> httpx.AsyncClient:
        """Returns a loop-bound keep-alive AsyncClient to avoid repeated TLS handshakes."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    def _build_metadata_dict(
        self,
        details: Dict[str, Any],
        tmdb_id: int,
        fallback_year: Optional[int] = None,
    ) -> Dict[str, Any]:
        plot_en = details.get("overview")
        plot_fr = None
        title_fr = None

        for trans in details.get("translations", {}).get("translations", []):
            if trans.get("iso_639_1") == "fr":
                data = trans.get("data", {})
                plot_fr = data.get("overview")
                title_fr = data.get("title") or data.get("name")
                break

        res_date = details.get("release_date") or details.get("first_air_date")
        found_year = int(res_date[:4]) if res_date else fallback_year
        official_title = (
            details.get("original_title")
            or details.get("original_name")
            or details.get("title")
            or details.get("name")
        )
        genres_list = [g.get("name") for g in details.get("genres", []) if g.get("name")]

        return {
            "official_title": html.unescape(official_title) if official_title else None,
            "title_fr": html.unescape(title_fr) if title_fr else None,
            "year": found_year,
            "poster_url": f"{self.image_url}{details.get('poster_path')}" if details.get("poster_path") else None,
            "plot_en": plot_en,
            "plot_fr": plot_fr,
            "rating": str(details.get("vote_average")) if details.get("vote_average") else None,
            "imdb_id": details.get("external_ids", {}).get("imdb_id") or details.get("imdb_id"),
            "tmdb_id": tmdb_id,
            "genres": ", ".join(genres_list) if genres_list else None,
        }

    async def fetch_metadata(
        self,
        title: str,
        year: Optional[int] = None,
        media_type: Optional[str] = "movie",
        language: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch movie/series metadata (Title, Plot, IMDB ID, Poster Path) from TMDb."""
        if not self.api_key or "[YOUR_KEY]" in self.api_key or "TMDB_API_KEY" in self.api_key:
            return None

        if title and re.search(r"(?:^|[\s._])a\.?k\.?a\.?(?:$|[\s._])", title, re.I):
            candidates = parser_service.split_aka_titles(title)
            if len(candidates) > 1:
                for cand in candidates:
                    res = await self.fetch_metadata(cand, year=year, media_type=media_type, language=language)
                    if res:
                        return res
                return None

        search_lang = language or settings.DEFAULT_LANGUAGE
        if len(search_lang) == 2:
            search_lang = "en-US" if search_lang.lower() == "en" else f"{search_lang}-{search_lang.upper()}"

        try:
            logger.info(f"[TMDB] Searching for '{title}' ({year}) in {search_lang}...")
            client = self.get_client()

            search_params: Dict[str, Any] = {
                "api_key": self.api_key,
                "query": title,
                "language": search_lang,
            }
            if year:
                search_params["year" if media_type == "movie" else "first_air_date_year"] = year

            endpoint = "search/movie" if media_type == "movie" else "search/tv"
            r = await client.get(f"{self.base_url}/{endpoint}", params=search_params)
            r.raise_for_status()
            search_data = r.json()

            if not search_data.get("results"):
                logger.info(f"[TMDB] No results found with year filter for '{title}'.")
                if year:
                    del search_params["year" if media_type == "movie" else "first_air_date_year"]
                    r = await client.get(f"{self.base_url}/{endpoint}", params=search_params)
                    search_data = r.json()

            if not search_data.get("results"):
                alt_media_type = "tv" if media_type == "movie" else "movie"
                alt_endpoint = "search/movie" if alt_media_type == "movie" else "search/tv"
                logger.info(f"[TMDB] No results as {media_type}, trying as {alt_media_type} for '{title}'...")

                alt_params: Dict[str, Any] = {
                    "api_key": self.api_key,
                    "query": title,
                    "language": search_lang,
                }
                if year:
                    alt_params["year" if alt_media_type == "movie" else "first_air_date_year"] = year

                r = await client.get(f"{self.base_url}/{alt_endpoint}", params=alt_params)
                search_data = r.json()

                if not search_data.get("results") and year:
                    del alt_params["year" if alt_media_type == "movie" else "first_air_date_year"]
                    r = await client.get(f"{self.base_url}/{alt_endpoint}", params=alt_params)
                    search_data = r.json()

                if search_data.get("results"):
                    media_type = alt_media_type

            if not search_data.get("results"):
                logger.info(f"[TMDB] No results found at all for '{title}'.")
                return None

            logger.info(f"[TMDB] Found {len(search_data['results'])} results for '{title}'.")

            query_low = title.lower()

            def _match_sort_key(item: dict):
                t = (item.get("title") or item.get("name") or "").lower()
                ot = (item.get("original_title") or item.get("original_name") or "").lower()
                return (t == query_low or ot == query_low, item.get("poster_path") is not None, item.get("popularity", 0))

            best_match = None
            if year:
                year_candidates = [
                    res for res in search_data["results"]
                    if (res.get("release_date") or res.get("first_air_date"))
                    and str(year) in (res.get("release_date") or res.get("first_air_date"))
                ]
                if year_candidates:
                    year_candidates.sort(key=_match_sort_key, reverse=True)
                    best_match = year_candidates[0]
                    logger.info(
                        f"[TMDB] Selected best candidate among {len(year_candidates)} year matches: "
                        f"'{best_match.get('title') or best_match.get('name')}'"
                    )

            if not best_match:
                results = search_data["results"]
                results.sort(key=_match_sort_key, reverse=True)
                best_match = results[0]
                logger.info(
                    f"[TMDB] Selected best candidate by name/popularity: "
                    f"'{best_match.get('title') or best_match.get('name')}'"
                )

            tmdb_id = best_match["id"]
            detail_endpoint = "movie" if media_type == "movie" else "tv"
            r = await client.get(
                f"{self.base_url}/{detail_endpoint}/{tmdb_id}",
                params={"api_key": self.api_key, "append_to_response": "translations,external_ids"},
            )
            r.raise_for_status()
            details = r.json()

            logger.info(
                f"[TMDB] Found details for '{details.get('title') or details.get('name')}' "
                f"(ID: {details.get('imdb_id') or details.get('external_ids', {}).get('imdb_id')})"
            )
            return self._build_metadata_dict(details, tmdb_id=tmdb_id, fallback_year=year)
        except Exception as e:
            logger.error(f"[TMDB] Error fetching metadata for '{title}': {e}")
            return None

    async def fetch_metadata_by_tmdb_id(
        self, tmdb_id: int, media_type: str = "movie", language: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Fetch metadata from TMDb using a TMDb ID."""
        if not self.api_key or not tmdb_id:
            return None

        search_lang = language or settings.DEFAULT_LANGUAGE
        if len(search_lang) == 2:
            search_lang = f"{search_lang}-{search_lang.upper()}"

        try:
            logger.info(f"[TMDB] Fetching details for tmdb_id '{tmdb_id}' ({media_type}) in {search_lang}...")
            client = self.get_client()
            detail_endpoint = "movie" if media_type == "movie" else "tv"
            r = await client.get(
                f"{self.base_url}/{detail_endpoint}/{tmdb_id}",
                params={
                    "api_key": self.api_key,
                    "language": search_lang,
                    "append_to_response": "translations,external_ids",
                },
            )
            r.raise_for_status()
            return self._build_metadata_dict(r.json(), tmdb_id=tmdb_id)
        except Exception as e:
            logger.error(f"[TMDB] Error fetching details for tmdb_id '{tmdb_id}': {e}")
            return None

    async def fetch_metadata_by_imdb_id(
        self,
        imdb_id: str,
        title: Optional[str] = None,
        year: Optional[int] = None,
        language: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch metadata from TMDb using an IMDB ID (/find endpoint + title fallback)."""
        if not self.api_key:
            return None

        try:
            if imdb_id:
                logger.info(f"[TMDB] Finding metadata for IMDB ID '{imdb_id}'...")
                client = self.get_client()
                r = await client.get(
                    f"{self.base_url}/find/{imdb_id}",
                    params={"api_key": self.api_key, "external_source": "imdb_id"},
                )
                r.raise_for_status()
                data = r.json()

                results = data.get("movie_results", []) + data.get("tv_results", [])
                if results:
                    best_match = results[0]
                    media_type = "movie" if best_match in data.get("movie_results", []) else "tv"
                    return await self.fetch_metadata(
                        title=best_match.get("title") or best_match.get("name"),
                        year=year,
                        media_type=media_type,
                        language=language,
                    )

            if title:
                logger.info(f"[TMDB] IMDB ID lookup failed, falling back to title search for '{title}'...")
                return await self.fetch_metadata(title=title, year=year, language=language)

            return None
        except Exception as e:
            logger.error(f"[TMDB] Error finding metadata by IMDB ID '{imdb_id}': {e}")
            return None

    async def download_poster(self, imdb_id: str, poster_url: str) -> Optional[str]:
        """Download a poster image and save it locally."""
        if not poster_url or not imdb_id:
            return None

        filename = f"{imdb_id}.jpg"
        local_path = self.poster_dir / filename
        local_url = f"posters/{filename}"

        if local_path.exists() and local_path.stat().st_size > 0:
            logger.info(f"[TMDB] Poster already exists at {local_path}, skipping download.")
            return local_url

        try:
            logger.info(f"[TMDB] Downloading poster: {poster_url}")
            response = await self.get_client().get(poster_url)
            response.raise_for_status()
            with open(local_path, "wb") as f:
                f.write(response.content)
            return local_url
        except Exception as e:
            logger.error(f"[TMDB] Failed to download poster for {imdb_id}: {e}")
            return None


tmdb_service = TMDbService()
