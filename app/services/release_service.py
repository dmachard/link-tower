import re
import math
import time
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from sqlalchemy.future import select
from sqlalchemy import func, or_, and_, case
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DownloadLink, MediaMetadata, ScrapedURL
from app.core.config import settings
from app.core.link import register_link_change_listener
from app.core.utils import format_size
from app.services.source_service import get_source_entry_url

_BY_SOURCE_CACHE = {}
_BY_SOURCE_TTL = 30.0


class ReleaseService:
    @staticmethod
    def invalidate_cache():
        _BY_SOURCE_CACHE.clear()
    @staticmethod
    async def get_latest_scan_time(db: AsyncSession):
        """Retrieve the most recent scan timestamp from ScrapedURL table."""
        stmt = select(func.max(ScrapedURL.last_scraped))
        result = await db.execute(stmt)
        res = result.scalar()
        if res and res.tzinfo is None:
            return res.replace(tzinfo=timezone.utc)
        return res

    @staticmethod
    async def get_threshold(db: AsyncSession, recent: bool, hours: int = None):
        """Unified threshold calculation for novelty window (rolling 24h by default)."""
        if not recent:
            return None
        return datetime.now(timezone.utc) - timedelta(hours=hours or 24)

    @staticmethod
    def _release_sig(filename: Optional[str]) -> str:
        sig = filename or ""
        sig = re.sub(r'[._ ](?:part|pt|vol|volume)[._ ]?\d+', '', sig, flags=re.I)
        sig = re.sub(r'[._ ](?:rar|zip|7z|html|mkv|mp4|avi)$', '', sig, flags=re.I)
        return re.sub(r'[._\s-]+', '.', sig).lower()

    @staticmethod
    def _format_group_releases(releases, threshold):
        release_cards = {}
        for r in releases:
            sig = ReleaseService._release_sig(r.filename)

            card_key = (r.season, r.episode, r.resolution, r.language, r.source_name, r.quality, r.codec, r.network, r.v_quality)
            sub_key = sig

            if card_key not in release_cards:
                is_new = False
                added_dt = r.created_at or r.last_checked
                if added_dt and threshold:
                    l_added = added_dt.replace(tzinfo=timezone.utc) if added_dt.tzinfo is None else added_dt
                    is_new = l_added >= threshold

                release_cards[card_key] = {
                    "id": r.id,
                    "season": r.season, "episode": r.episode,
                    "resolution": r.resolution, "language": r.language,
                    "source": r.source_name, "quality": r.quality, "codec": r.codec,
                    "network": r.network, "v_quality": r.v_quality,
                    "source_url": r.source_url, "is_new": is_new, "last_checked": r.last_checked,
                    "sub_releases": {}
                }

            card = release_cards[card_key]
            if sub_key not in card["sub_releases"]:
                is_sub_new = False
                added_dt = r.created_at or r.last_checked
                if added_dt and threshold:
                    l_added = added_dt.replace(tzinfo=timezone.utc) if added_dt.tzinfo is None else added_dt
                    is_sub_new = l_added >= threshold
                if is_sub_new:
                    card["is_new"] = True

                card["sub_releases"][sub_key] = {
                    "filename": r.filename,
                    "title": r.title,
                    "raw_title": r.raw_title,
                    "is_new": is_sub_new,
                    "part_sizes": {}, "parts": []
                }

            sub = card["sub_releases"][sub_key]
            if not any(p["url"] == r.url for p in sub["parts"]):
                part_match = re.search(r'Part\s*(\d+)', r.filename or '', re.I)
                part_num = int(part_match.group(1)) if part_match else 1
                b = r.size_bytes or 0
                if part_num not in sub["part_sizes"] or b > sub["part_sizes"][part_num]:
                    sub["part_sizes"][part_num] = b

                sub["parts"].append({
                    "id": r.id, "part": part_num, "size": r.size,
                    "size_bytes": r.size_bytes, "hoster": r.hoster, "url": r.url,
                    "status": r.status,
                    "last_checked": r.last_checked.isoformat() if r.last_checked else None,
                })

        resolutions_map = {}
        for card in release_cards.values():
            formatted_subs = []
            for sub in card["sub_releases"].values():
                total_bytes = sum(sub["part_sizes"].values())
                sub["parts"].sort(key=lambda x: x["part"])
                formatted_subs.append({
                    "filename": sub["filename"],
                    "title": sub.get("title"),
                    "raw_title": sub.get("raw_title"),
                    "is_new": sub["is_new"],
                    "total_bytes": total_bytes, "total_size": format_size(total_bytes),
                    "parts": sub["parts"]
                })
            card["sub_releases"] = formatted_subs

            res = card["resolution"] or "HD"
            if res not in resolutions_map:
                resolutions_map[res] = []
            resolutions_map[res].append(card)

        for res in resolutions_map:
            resolutions_map[res].sort(key=lambda x: (
                int(x["season"]) if x["season"] is not None and str(x["season"]).isdigit() else 0,
                int(x["episode"]) if x["episode"] is not None and str(x["episode"]).isdigit() else 0
            ))

        return resolutions_map, len(release_cards)

    @staticmethod
    @staticmethod
    def _apply_resolution_filter(stmt, resolution: str):
        if not resolution:
            return stmt
        if resolution == "2160p":
            return stmt.where(
                DownloadLink.resolution.ilike("2160p")
                | DownloadLink.resolution.ilike("4K")
                | DownloadLink.resolution.ilike("4Klight")
                | DownloadLink.resolution.ilike("4KLIGHT")
            )
        return stmt.where(DownloadLink.resolution == resolution)

    @staticmethod
    def _apply_local_filter(stmt, local: bool, include_metadata: bool = True):
        if local is None:
            return stmt
        if not include_metadata:
            if local:
                return stmt.where(or_(
                    DownloadLink.imdb_id == None,
                    DownloadLink.imdb_id == "N/A",
                    DownloadLink.imdb_id.like("local%"),
                ))
            return stmt.where(and_(
                DownloadLink.imdb_id != None,
                DownloadLink.imdb_id != "N/A",
                ~DownloadLink.imdb_id.like("local%"),
            ))

        if local:
            return stmt.where(or_(
                DownloadLink.imdb_id == None,
                DownloadLink.imdb_id == "N/A",
                and_(
                    DownloadLink.imdb_id.like("local%"),
                    or_(
                        MediaMetadata.plot_fr == "Sortie Locale",
                        MediaMetadata.plot_fr == None,
                        MediaMetadata.plot_fr == "",
                        MediaMetadata.plot_en == "Local Release",
                        MediaMetadata.plot_en == None,
                        MediaMetadata.plot_en == "",
                    ),
                ),
            ))
        return stmt.where(and_(
            DownloadLink.imdb_id != None,
            DownloadLink.imdb_id != "N/A",
            or_(
                ~DownloadLink.imdb_id.like("local%"),
                and_(
                    MediaMetadata.plot_fr != None,
                    MediaMetadata.plot_fr != "",
                    MediaMetadata.plot_fr != "Sortie Locale",
                    MediaMetadata.plot_en != None,
                    MediaMetadata.plot_en != "",
                    MediaMetadata.plot_en != "Local Release",
                ),
            ),
        ))

    @staticmethod
    def _is_recent_timestamp(added_dt, novelty_threshold) -> bool:
        if not novelty_threshold or not added_dt:
            return False
        lc = added_dt.replace(tzinfo=timezone.utc) if added_dt.tzinfo is None else added_dt
        return lc >= novelty_threshold

    @staticmethod
    def _count_release_sigs(links, novelty_threshold, source_filter: str = None) -> tuple[int, int]:
        sigs = {}
        for link in links:
            if link.status != "alive":
                continue
            if source_filter and link.source_name != source_filter:
                continue
            sig = ReleaseService._release_sig(link.filename)
            is_new = ReleaseService._is_recent_timestamp(link.created_at or link.last_checked, novelty_threshold)
            sigs[sig] = sigs.get(sig, False) or is_new
        return len(sigs), sum(1 for v in sigs.values() if v)

    @staticmethod
    def _is_real_imdb(imdb_id: Optional[str]) -> bool:
        return bool(imdb_id) and not str(imdb_id).startswith("local")

    @staticmethod
    async def _fetch_groups_links_batch(db: AsyncSession, groups: list) -> tuple[dict, dict]:
        """Fetches all links for a page of release groups in a single SQL query (eliminates N+1)."""
        real_imdbs = {g[12] for g in groups if g[1] and ReleaseService._is_real_imdb(g[12])}
        fallback_keys = {
            (g[0], g[2], g[3])
            for g in groups
            if g[1] and not ReleaseService._is_real_imdb(g[12])
        }
        fallback_titles = {k[0] for k in fallback_keys if k[0]}

        conds = []
        if real_imdbs:
            conds.append(DownloadLink.imdb_id.in_(real_imdbs))
        if fallback_titles:
            conds.append(func.lower(DownloadLink.title).in_(fallback_titles))
        if not conds:
            return {}, {}

        stmt = (
            select(DownloadLink)
            .where(DownloadLink.status.in_(["alive", "dead"]), or_(*conds))
            .order_by(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked).desc())
        )
        all_links = (await db.execute(stmt)).scalars().all()

        by_imdb: dict[str, list] = {}
        by_fallback: dict[tuple, list] = {}
        for link in all_links:
            if link.imdb_id in real_imdbs:
                by_imdb.setdefault(link.imdb_id, []).append(link)
            fb_key = ((link.title or "").lower(), link.year, link.category)
            if fb_key in fallback_keys:
                by_fallback.setdefault(fb_key, []).append(link)
        return by_imdb, by_fallback

    @staticmethod
    async def get_grouped_releases(
        db: AsyncSession,
        page: int = 1,
        limit: int = 20,
        q: str = None,
        category: str = None,
        source: str = None,
        resolution: str = None,
        year: int = None,
        network: str = None,
        recent: bool = False,
        hours: int = None,
        show_all: bool = True,
        local: bool = None,
        include_total: bool = True
    ):
        """Returns grouped download links (releases) for movies and series."""
        threshold = await ReleaseService.get_threshold(db, recent, hours)
        novelty_threshold = threshold or await ReleaseService.get_threshold(db, True, hours)

        stmt = select(
            func.lower(DownloadLink.title).label("lower_title"),
            func.max(DownloadLink.title).label("display_title"),
            func.max(DownloadLink.year).label("year"),
            DownloadLink.category,
            func.max(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked)).label("latest"),
            func.max(MediaMetadata.poster_path).label("poster_path"),
            func.max(MediaMetadata.plot_en).label("plot_en"),
            func.max(MediaMetadata.plot_fr).label("plot_fr"),
            func.max(MediaMetadata.rating).label("rating"),
            func.max(MediaMetadata.official_title).label("official_title"),
            func.max(MediaMetadata.title_fr).label("title_fr"),
            func.max(MediaMetadata.year).label("official_year"),
            func.coalesce(DownloadLink.imdb_id, MediaMetadata.imdb_id).label("imdb_id"),
        ).where(DownloadLink.status.in_(["alive", "dead"]))
        stmt = stmt.outerjoin(MediaMetadata, DownloadLink.imdb_id == MediaMetadata.imdb_id)

        if q:
            for kw in q.split():
                stmt = stmt.where(or_(
                    DownloadLink.title.ilike(f"%{kw}%"),
                    DownloadLink.filename.ilike(f"%{kw}%"),
                    MediaMetadata.official_title.ilike(f"%{kw}%"),
                    MediaMetadata.title_fr.ilike(f"%{kw}%"),
                ))
        if category:
            stmt = stmt.where(DownloadLink.category == category)
        if source:
            stmt = stmt.where(DownloadLink.source_name == source)
        stmt = ReleaseService._apply_resolution_filter(stmt, resolution)
        if year:
            stmt = stmt.where(or_(DownloadLink.year == year, MediaMetadata.year == year))
        if network:
            stmt = stmt.where(DownloadLink.network == network)
        if recent and threshold:
            stmt = stmt.where(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked) >= threshold)
        stmt = ReleaseService._apply_local_filter(stmt, local, include_metadata=True)

        stmt = stmt.group_by(
            func.coalesce(DownloadLink.imdb_id, func.lower(DownloadLink.title)),
            func.coalesce(DownloadLink.imdb_id, DownloadLink.year),
            DownloadLink.category,
        )

        total = 0
        if include_total:
            total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0

        stmt = stmt.order_by(func.max(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked)).desc())
        stmt = stmt.offset((page - 1) * limit).limit(limit)
        groups = (await db.execute(stmt)).all()
        by_imdb, by_fallback = await ReleaseService._fetch_groups_links_batch(db, groups) if groups else ({}, {})

        items = []
        for g in groups:
            g_lower_title, g_title, g_year, g_cat, g_latest, g_poster, g_plot_en, g_plot_fr, g_rating, g_official, g_title_fr, g_off_year, g_imdb = g
            if not g_title:
                continue

            if ReleaseService._is_real_imdb(g_imdb):
                releases = by_imdb.get(g_imdb, [])
            else:
                releases = by_fallback.get((g_lower_title, g_year, g_cat), [])
            resolutions_map, card_count = ReleaseService._format_group_releases(releases, novelty_threshold)

            if source:
                group_latest = g_latest
                all_cnt, new_cnt = ReleaseService._count_release_sigs(releases, novelty_threshold, source_filter=source)
                item_extra = {"new_count": new_cnt, "all_count": all_cnt}
            else:
                group_latest = (releases[0].created_at or releases[0].last_checked) if releases else None
                item_extra = {}

            items.append({
                "title": g_title, "official_title": g_official, "year": g_off_year or g_year,
                "category": g_cat, "poster_path": g_poster, "plot_en": g_plot_en, "plot_fr": g_plot_fr,
                "title_fr": g_title_fr, "rating": g_rating, "imdb_id": g_imdb,
                "last_updated": group_latest.isoformat() if hasattr(group_latest, "isoformat") else group_latest,
                "resolutions": resolutions_map, "count": card_count,
                **item_extra,
            })

        return {
            "items": items, "total": total, "page": page, "limit": limit,
            "pages": math.ceil(total / limit) if limit > 0 else 0,
        }

    @staticmethod
    async def _fetch_active_sources(db: AsyncSession) -> list[str]:
        src_stmt = select(DownloadLink.source_name).distinct().where(
            DownloadLink.status.in_(["alive", "dead"]),
            DownloadLink.source_name != None,
            DownloadLink.source_name != "",
        )
        sources = [row[0] for row in (await db.execute(src_stmt)).all() if row[0]]
        if settings.SCRAPER_SOURCES:
            active_sources = {
                s.get("name") for s in settings.SCRAPER_SOURCES
                if s.get("name") and s.get("enabled", s.get("enable", True))
            }
            active_sources.update({"Quick-Scan", "Demo-Source"})
            sources = [s for s in sources if s in active_sources]
        return sources

    @staticmethod
    async def _fetch_source_row_stats(db: AsyncSession, sources: list[str], novelty_threshold) -> dict:
        if not sources:
            return {}

        group_key = func.coalesce(DownloadLink.imdb_id, func.lower(DownloadLink.title))
        cols = [
            DownloadLink.source_name,
            DownloadLink.category,
            func.sum(case((DownloadLink.status == "alive", 1), else_=0)).label("alive_links"),
            func.sum(case((DownloadLink.status == "dead", 1), else_=0)).label("dead_links"),
            func.count(func.distinct(case((DownloadLink.status.in_(["alive", "dead"]), group_key)))).label("total_items"),
        ]
        if novelty_threshold:
            cols.append(
                func.count(func.distinct(case((
                    and_(
                        DownloadLink.status == "alive",
                        func.coalesce(DownloadLink.created_at, DownloadLink.last_checked) >= novelty_threshold,
                    ),
                    group_key,
                )))).label("new_items")
            )

        stats_stmt = (
            select(*cols)
            .where(DownloadLink.source_name.in_(sources))
            .group_by(DownloadLink.source_name, DownloadLink.category)
        )
        row_stats = {}
        for row_stat in (await db.execute(stats_stmt)).all():
            s_name, s_cat, alive_cnt, dead_cnt, item_cnt = row_stat[:5]
            new_cnt = row_stat[5] if novelty_threshold else 0
            row_stats[(s_name, s_cat)] = {
                "alive_links": int(alive_cnt or 0),
                "dead_links": int(dead_cnt or 0),
                "total_items": int(item_cnt or 0),
                "new_items": int(new_cnt or 0),
            }
        return row_stats

    @staticmethod
    def _build_source_row(src: str, cat: str, items: list, row_stats: dict) -> dict:
        st = row_stats.get((src, cat), {})
        return {
            "source": src,
            "source_url": get_source_entry_url(src),
            "category": cat,
            "total": len(items),
            "total_items": st.get("total_items", len(items)),
            "new_items": st.get("new_items", 0),
            "alive_links": st.get("alive_links", 0),
            "dead_links": st.get("dead_links", 0),
            "items": items,
        }

    @staticmethod
    async def _fetch_fast_source_items(
        db: AsyncSession, src: str, cat: str, limit_per_source: int,
        resolution: str, network: str, recent: bool, threshold, novelty_threshold, local: bool,
    ) -> list[dict]:
        q_stmt = select(DownloadLink).where(
            DownloadLink.status.in_(["alive", "dead"]),
            DownloadLink.source_name == src,
            DownloadLink.category == cat,
        )
        q_stmt = ReleaseService._apply_local_filter(q_stmt, local, include_metadata=False)
        q_stmt = ReleaseService._apply_resolution_filter(q_stmt, resolution)
        if network:
            q_stmt = q_stmt.where(DownloadLink.network == network)

        added_col = func.coalesce(DownloadLink.created_at, DownloadLink.last_checked)
        if recent and threshold:
            q_stmt = q_stmt.where(added_col >= threshold)

        recent_links = (await db.execute(q_stmt.order_by(added_col.desc()).limit(400))).scalars().all()
        if not recent_links:
            return []

        grouped_map = {}
        ordered_keys = []
        for r in recent_links:
            if not r.title:
                continue
            key = (r.imdb_id if r.imdb_id else r.title.lower(), r.imdb_id if r.imdb_id else r.year, r.category)
            if key not in grouped_map:
                if len(ordered_keys) >= limit_per_source:
                    continue
                ordered_keys.append(key)
                grouped_map[key] = {"rep": r, "links": []}
            grouped_map[key]["links"].append(r)

        if not ordered_keys:
            return []

        all_imdb_ids = [grouped_map[k]["rep"].imdb_id for k in ordered_keys if grouped_map[k]["rep"].imdb_id]
        imdb_ids = [cid for cid in all_imdb_ids if not cid.startswith("local")]

        meta_by_imdb = {}
        if all_imdb_ids:
            meta_res = await db.execute(select(MediaMetadata).where(MediaMetadata.imdb_id.in_(all_imdb_ids)))
            meta_by_imdb = {m.imdb_id: m for m in meta_res.scalars().all()}

        counts_by_imdb = {}
        if imdb_ids:
            cnt_stmt = select(
                DownloadLink.imdb_id, DownloadLink.filename, DownloadLink.created_at, DownloadLink.last_checked
            ).where(
                DownloadLink.imdb_id.in_(imdb_ids),
                DownloadLink.source_name == src,
                DownloadLink.status == "alive",
            )
            rels_by_imdb = {}
            for cid, fname, c_at, l_chk in (await db.execute(cnt_stmt)).all():
                sigs = rels_by_imdb.setdefault(cid, {})
                sig = ReleaseService._release_sig(fname)
                is_new = ReleaseService._is_recent_timestamp(c_at or l_chk, novelty_threshold)
                sigs[sig] = sigs.get(sig, False) or is_new
            counts_by_imdb = {cid: (len(sigs), sum(1 for v in sigs.values() if v)) for cid, sigs in rels_by_imdb.items()}

        items = []
        for k in ordered_keys:
            rep = grouped_map[k]["rep"]
            local_links = grouped_map[k]["links"]
            m = meta_by_imdb.get(rep.imdb_id)
            if rep.imdb_id in counts_by_imdb:
                all_cnt, new_cnt = counts_by_imdb[rep.imdb_id]
            else:
                all_cnt, new_cnt = ReleaseService._count_release_sigs(local_links, novelty_threshold)

            group_latest = (local_links[0].created_at or local_links[0].last_checked) if local_links else (rep.created_at or rep.last_checked)
            items.append({
                "title": rep.title,
                "official_title": m.official_title if m else None,
                "year": (m.year if m and m.year else rep.year),
                "category": rep.category,
                "poster_path": m.poster_path if m else None,
                "plot_en": m.plot_en if m else None,
                "plot_fr": m.plot_fr if m else None,
                "title_fr": m.title_fr if m else None,
                "rating": m.rating if m else None,
                "imdb_id": rep.imdb_id,
                "last_updated": group_latest.isoformat() if hasattr(group_latest, "isoformat") else group_latest,
                "resolutions": None,
                "new_count": new_cnt,
                "all_count": all_cnt,
                "count": all_cnt,
            })
        return items

    @staticmethod
    async def get_releases_by_source(
        db: AsyncSession,
        limit_per_source: int = 20,
        category: str = None,
        resolution: str = None,
        year: int = None,
        network: str = None,
        recent: bool = True,
        hours: int = None,
        local: bool = None
    ):
        """Returns grouped releases organized by source for horizontal carousel rows."""
        cache_key = (limit_per_source, category, resolution, year, network, recent, hours, local)
        cached = _BY_SOURCE_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < _BY_SOURCE_TTL:
            return cached[1]

        threshold = await ReleaseService.get_threshold(db, recent, hours)
        novelty_threshold = threshold or await ReleaseService.get_threshold(db, True, hours)

        sources = await ReleaseService._fetch_active_sources(db)
        cats = [category] if category else ["movie", "series"]
        source_cats = [(src, cat) for src in sources for cat in cats]
        row_stats = await ReleaseService._fetch_source_row_stats(db, sources, novelty_threshold)

        rows = []
        total_items = 0
        for src, cat in source_cats:
            if year is not None:
                res = await ReleaseService.get_grouped_releases(
                    db=db, page=1, limit=limit_per_source, category=cat, source=src,
                    resolution=resolution, year=year, network=network, recent=recent,
                    hours=hours, local=local, include_total=False,
                )
                items = res["items"]
            else:
                items = await ReleaseService._fetch_fast_source_items(
                    db, src, cat, limit_per_source, resolution, network, recent, threshold, novelty_threshold, local
                )

            if items:
                rows.append(ReleaseService._build_source_row(src, cat, items, row_stats))
                total_items += len(items)

        rows.sort(
            key=lambda r: (r["items"][0].get("last_updated") or "") if r.get("items") else "",
            reverse=True,
        )
        payload = {"rows": rows, "total": total_items}
        if len(_BY_SOURCE_CACHE) > 32:
            _BY_SOURCE_CACHE.clear()
        _BY_SOURCE_CACHE[cache_key] = (time.monotonic(), payload)
        return payload

    @staticmethod
    async def get_release_detail(
        db: AsyncSession,
        imdb_id: str = None,
        title: str = None,
        year: int = None,
        category: str = None,
        hours: int = None
    ):
        """Returns formatted resolutions/links for a single release on demand."""
        novelty_threshold = await ReleaseService.get_threshold(db, True, hours)
        if imdb_id and imdb_id != "N/A":
            stmt = select(DownloadLink).where(
                DownloadLink.imdb_id == imdb_id,
                DownloadLink.status.in_(["alive", "dead"])
            )
        else:
            stmt = select(DownloadLink).where(
                func.lower(DownloadLink.title) == (title or "").lower(),
                DownloadLink.status.in_(["alive", "dead"])
            )
            if year is not None:
                stmt = stmt.where(DownloadLink.year == year)
            else:
                stmt = stmt.where(DownloadLink.year == None)
            if category:
                stmt = stmt.where(DownloadLink.category == category)
            else:
                stmt = stmt.where(DownloadLink.category == None)

        stmt = stmt.order_by(func.coalesce(DownloadLink.created_at, DownloadLink.last_checked).desc())
        releases = (await db.execute(stmt)).scalars().all()
        resolutions_map, card_count = ReleaseService._format_group_releases(releases, novelty_threshold)
        return {"resolutions": resolutions_map, "count": card_count}

release_service = ReleaseService()
register_link_change_listener(release_service.invalidate_cache)
