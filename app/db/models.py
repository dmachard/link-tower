from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import relationship
from app.db.database import Base

_TECH_ATTRS = (
    "category", "title", "year", "imdb_id",
    "season", "episode", "resolution", "quality", "language",
    "v_quality", "codec", "network", "audio", "channels", "is_auto",
)


@dataclass
class MediaTechMeta:
    """Unified media + technical metadata value object shared across queue, history, and links."""
    category: Optional[str] = None
    title: Optional[str] = None
    year: Optional[int] = None
    imdb_id: Optional[str] = None
    season: Optional[str] = None
    episode: Optional[str] = None
    resolution: Optional[str] = None
    quality: Optional[str] = None
    language: Optional[str] = None
    v_quality: Optional[str] = None
    codec: Optional[str] = None
    network: Optional[str] = None
    audio: Optional[str] = None
    channels: Optional[str] = None
    is_auto: bool = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], **overrides: Any) -> "MediaTechMeta":
        kwargs = {f.name: data.get(f.name, f.default) for f in fields(cls)}
        kwargs.update(overrides)
        return cls(**kwargs)

    @classmethod
    def from_orm(cls, obj: Any, **overrides: Any) -> "MediaTechMeta":
        kwargs = {f.name: getattr(obj, f.name, f.default) for f in fields(cls)}
        kwargs.update(overrides)
        return cls(**kwargs)

    @classmethod
    def from_parsed(
        cls,
        parsed: Mapping[str, Any],
        fallback_title: Optional[str] = None,
        category: Optional[str] = None,
    ) -> "MediaTechMeta":
        langs = parsed.get("languages")
        lang_str = ", ".join(langs) if isinstance(langs, list) else parsed.get("language")
        return cls(
            category=category or parsed.get("category"),
            title=parsed.get("title") or fallback_title,
            year=parsed.get("year"),
            season=parsed.get("season"),
            episode=parsed.get("episode"),
            resolution=parsed.get("resolution"),
            quality=parsed.get("quality"),
            language=lang_str,
            v_quality=parsed.get("v_quality"),
            codec=parsed.get("codec"),
            network=parsed.get("network"),
            audio=parsed.get("audio"),
            channels=parsed.get("channels"),
        )

    def quality_args(self) -> tuple:
        return (self.resolution, self.language, self.v_quality, self.quality, self.audio, self.codec)

    def to_orm_kwargs(self, include_is_auto: bool = True) -> dict:
        keys = _TECH_ATTRS if include_is_auto else tuple(k for k in _TECH_ATTRS if k != "is_auto")
        return {k: getattr(self, k) for k in keys}

    def apply_to(self, target: Any, include_is_auto: bool = True) -> None:
        for k, v in self.to_orm_kwargs(include_is_auto=include_is_auto).items():
            setattr(target, k, v)


class MediaTechColumnsMixin:
    """Shared SQLAlchemy technical columns across DownloadLink, DownloadHistory, and ActiveDownload."""
    year = Column(Integer, nullable=True)
    season = Column(String, nullable=True)
    episode = Column(String, nullable=True)
    resolution = Column(String, nullable=True)
    quality = Column(String, nullable=True)
    codec = Column(String, nullable=True)
    language = Column(String, nullable=True)
    network = Column(String, nullable=True)
    v_quality = Column(String, nullable=True)
    audio = Column(String, nullable=True)
    channels = Column(String, nullable=True)


class DownloadLink(MediaTechColumnsMixin, Base):
    __tablename__ = "download_links"

    id = Column(Integer, primary_key=True, index=True)
    url = Column(String, unique=True, index=True)
    hoster = Column(String)
    status = Column(String)
    filename = Column(String)
    size = Column(String, nullable=True)
    size_bytes = Column(Integer, nullable=True)
    last_checked = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    source_name = Column(String, nullable=True)
    source_url = Column(String, nullable=True)

    # Metadata extracted from filename
    title = Column(String, nullable=True)  # Enriched title
    raw_title = Column(String, nullable=True)  # Original scraper/feed title
    category = Column(String, nullable=True)  # movie/series

    # Reference to centralized metadata
    imdb_id = Column(String, ForeignKey("media_metadata.imdb_id"), nullable=True)
    metadata_rel = relationship("MediaMetadata", back_populates="links")

    __table_args__ = (
        Index("ix_dl_status_source_cat_checked", "status", "source_name", "category", "last_checked"),
        Index("ix_dl_source_checked", "source_name", "last_checked"),
        Index("ix_dl_status_cat_checked", "status", "category", "last_checked"),
        Index("ix_dl_imdb_status", "imdb_id", "status"),
        Index("ix_dl_status_checked", "status", "last_checked"),
        Index("ix_dl_title_status", "title", "status"),
    )


class MediaMetadata(Base):
    __tablename__ = "media_metadata"

    imdb_id = Column(String, primary_key=True)  # Unique identifier (IMDb ID)
    official_title = Column(String, nullable=True)
    title_fr = Column(String, nullable=True)
    year = Column(Integer, nullable=True)
    poster_path = Column(String, nullable=True)
    plot_en = Column(String, nullable=True)
    plot_fr = Column(String, nullable=True)
    rating = Column(String, nullable=True)
    genres = Column(String, nullable=True)

    links = relationship("DownloadLink", back_populates="metadata_rel")


class ScrapedURL(Base):
    __tablename__ = "scraped_urls"

    url = Column(String, primary_key=True)
    source_name = Column(String, index=True)
    last_scraped = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    status = Column(String, default="success")  # 'success' or 'failed'
    scrape_once = Column(Boolean, default=False)
    duration_ms = Column(Integer, nullable=True)
    screenshot_path = Column(String, nullable=True)
    html_path = Column(String, nullable=True)


class DownloadHistory(MediaTechColumnsMixin, Base):
    __tablename__ = "download_history"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    filename = Column(String)
    category = Column(String)  # movie/series
    download_date = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    is_auto = Column(Boolean, default=False)

    # Reference to centralized metadata for poster/plot in RSS
    imdb_id = Column(String, ForeignKey("media_metadata.imdb_id"), nullable=True)
    metadata_rel = relationship("MediaMetadata")


class ActiveDownload(MediaTechColumnsMixin, Base):
    __tablename__ = "active_downloads"

    url = Column(String, primary_key=True)
    filename = Column(String, nullable=True)
    category = Column(String, nullable=True)
    title = Column(String, nullable=True)
    is_auto = Column(Boolean, default=False)
    imdb_id = Column(String, nullable=True)
    status = Column(String, default="waiting")  # waiting, downloading, paused, error
    error = Column(String, nullable=True)

