import logging
import os
from typing import Any, Iterable, List, Optional, Tuple
from sqlalchemy import and_, select

from app.core.config import settings
from app.core.utils import get_quality_score, normalize_title, parse_size
from app.db.models import ActiveDownload, DownloadHistory, MediaTechMeta
from app.services.library_service import library_service
from app.services.parser_service import parser_service

logger = logging.getLogger(__name__)

ARCHIVE_EXTENSIONS = (".rar", ".zip", ".7z")


def score_of(item: Any) -> int:
    return get_quality_score(
        getattr(item, "resolution", None),
        getattr(item, "language", None),
        getattr(item, "v_quality", None),
        getattr(item, "quality", None),
        getattr(item, "audio", None),
        getattr(item, "codec", None),
    )


def matches_meta(
    candidate: Any,
    target: MediaTechMeta,
    *,
    check_category: bool = True,
    check_episode: bool = True,
    fallback_on_imdb_mismatch: bool = True,
) -> bool:
    return parser_service.matches_media(
        getattr(candidate, "title", None),
        target.title,
        candidate_year=getattr(candidate, "year", None),
        target_year=target.year,
        candidate_imdb_id=getattr(candidate, "imdb_id", None),
        target_imdb_id=target.imdb_id,
        candidate_category=getattr(candidate, "category", None) if check_category else None,
        target_category=target.category if (check_category or check_episode) else None,
        candidate_season=getattr(candidate, "season", None) if check_episode else None,
        target_season=target.season if check_episode else None,
        candidate_episode=getattr(candidate, "episode", None) if check_episode else None,
        target_episode=target.episode if check_episode else None,
        fallback_on_imdb_mismatch=fallback_on_imdb_mismatch,
    )


async def find_superseded_active_rows(session, url: str, meta: MediaTechMeta) -> List[ActiveDownload]:
    """Returns currently downloading rows that belong to the same media with strictly lower quality."""
    current_score = score_of(meta)
    q = await session.execute(
        select(ActiveDownload).where(
            ActiveDownload.url != url,
            ActiveDownload.status == "downloading",
        )
    )
    superseded = []
    for row in q.scalars().all():
        if matches_meta(row, meta, fallback_on_imdb_mismatch=False):
            row_score = score_of(row)
            if current_score > row_score:
                superseded.append((row, row_score, current_score))
    return superseded


async def find_blocking_active_row(
    session, url: str, meta: MediaTechMeta
) -> Optional[Tuple[ActiveDownload, str, int]]:
    """Returns (blocking_row, reason, current_score) if a same/better active download supersedes this one."""
    current_score = score_of(meta)
    q = await session.execute(
        select(ActiveDownload).where(
            ActiveDownload.url != url,
            ActiveDownload.status.in_(["waiting", "downloading"]),
        )
    )
    for act in q.scalars().all():
        if not matches_meta(act, meta):
            continue
        act_score = score_of(act)
        if act.status == "downloading" and act_score >= current_score:
            return act, "downloading", current_score
        if act.status == "waiting" and act_score > current_score:
            return act, "waiting in queue", current_score
    return None


async def is_already_in_library(session, meta: MediaTechMeta) -> Optional[str]:
    """Returns existing library filename if same/better quality is already organized on disk."""
    if meta.imdb_id:
        h_stmt = select(DownloadHistory).where(DownloadHistory.imdb_id == meta.imdb_id)
    else:
        h_stmt = select(DownloadHistory).where(DownloadHistory.category == meta.category)
    if meta.category == "series":
        h_stmt = h_stmt.where(DownloadHistory.season == meta.season, DownloadHistory.episode == meta.episode)
    existing_entries = (await session.execute(h_stmt)).scalars().all()

    if not meta.imdb_id and existing_entries:
        existing_entries = [
            ex for ex in existing_entries
            if parser_service.matches_media(
                ex.title, meta.title, candidate_year=ex.year, target_year=meta.year
            )
        ]

    if not existing_entries:
        return None

    new_score = score_of(meta)
    for ex in existing_entries:
        if score_of(ex) < new_score:
            continue
        lib_path = library_service.find_in_library(ex.filename)
        if not lib_path or not lib_path.exists():
            lib_path = library_service.find_by_metadata(ex.title, ex.year, ex.category)
        if lib_path and lib_path.exists():
            return ex.filename
    return None


async def find_old_library_filenames(session, meta: MediaTechMeta) -> List[str]:
    if meta.imdb_id:
        h_stmt = select(DownloadHistory).where(DownloadHistory.imdb_id == meta.imdb_id)
    else:
        h_stmt = select(DownloadHistory).where(
            and_(DownloadHistory.year == meta.year, DownloadHistory.category == meta.category)
        )
    entries = (await session.execute(h_stmt)).scalars().all()
    if not meta.title:
        return [ex.filename for ex in entries]

    target_norm = normalize_title(parser_service.parse_filename(meta.title).get("title", meta.title))
    return [
        ex.filename
        for ex in entries
        if normalize_title(parser_service.parse_filename(ex.title).get("title", ex.title)) == target_norm
    ]


async def find_existing_versions(
    session,
    meta: MediaTechMeta,
    active_group_names: Iterable[str] = (),
) -> list:
    """Collects existing versions across DownloadHistory, DOWNLOAD_DIR, and active download groups."""
    h_stmt = select(DownloadHistory).where(DownloadHistory.category == meta.category)
    if meta.category == "series":
        h_stmt = h_stmt.where(
            DownloadHistory.season == meta.season,
            DownloadHistory.episode == meta.episode,
        )
    history_rows = list((await session.execute(h_stmt)).scalars().all())

    existing: list = [
        ex for ex in history_rows
        if matches_meta(ex, meta, check_category=False, check_episode=False)
    ]

    if os.path.exists(settings.DOWNLOAD_DIR):
        valid_exts = tuple(settings.VIDEO_EXTENSIONS) + ARCHIVE_EXTENSIONS
        for local_item in os.listdir(settings.DOWNLOAD_DIR):
            local_path = os.path.join(settings.DOWNLOAD_DIR, local_item)
            if not (os.path.isfile(local_path) and local_item.lower().endswith(valid_exts)):
                continue
            cand = MediaTechMeta.from_parsed(parser_service.parse_filename(local_item), fallback_title=local_item)
            if matches_meta(cand, meta, check_category=False):
                existing.append(cand)

    try:
        for active_group in active_group_names:
            cand = MediaTechMeta.from_parsed(parser_service.parse_filename(active_group), fallback_title=active_group)
            if matches_meta(cand, meta, check_category=False):
                existing.append(cand)
    except Exception as e:
        logger.error(f"[API] Error checking active downloads: {e}")

    return existing


async def should_auto_download(
    session,
    meta: MediaTechMeta,
    *,
    size: Optional[str] = None,
    size_bytes: Optional[int] = None,
    active_group_names: Iterable[str] = (),
) -> bool:
    existing = await find_existing_versions(session, meta, active_group_names=active_group_names)
    if existing:
        new_score = score_of(meta)
        for ex in existing:
            if score_of(ex) >= new_score:
                logger.info(f"[API] Skipping auto-download for {meta.title}: Already have same or better quality.")
                return False
        logger.info(f"[API] Upgrade detected for {meta.title}: {meta.resolution} is better than existing.")

    if settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
        link_size_bytes = size_bytes
        if not link_size_bytes and size:
            try:
                link_size_bytes = parse_size(size)
            except Exception:
                link_size_bytes = 0
        if link_size_bytes and link_size_bytes > settings.AUTO_DOWNLOAD_MAX_SIZE_BYTES:
            logger.info(
                f"[API] Skipping auto-download for {meta.title}: "
                f"Size {size} exceeds the limit of {settings.AUTO_DOWNLOAD_LOWER_THAN}."
            )
            return False

    if not settings.AUTO_DOWNLOAD_SERIES_PACKS and meta.category == "series":
        if meta.season and not meta.episode:
            logger.info(f"[API] Skipping auto-download for {meta.title}: Series packs are disabled in settings.")
            return False

    return True
