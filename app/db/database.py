from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from contextlib import asynccontextmanager
from app.core.config import settings
import os
import asyncio
import logging

logger = logging.getLogger(__name__)

# Create data directory if it doesn't exist
os.makedirs("./data", exist_ok=True)

DATABASE_URL = settings.DATABASE_URL

# Connect arguments for SQLite busy_timeout (60 seconds)
connect_args = {
    "timeout": 60,
    "check_same_thread": False
}

engine = create_async_engine(
    DATABASE_URL, 
    echo=False, 
    connect_args=connect_args,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_pre_ping=True
)

@event.listens_for(engine.sync_engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=60000")  # 60s busy timeout
    cursor.execute("PRAGMA cache_size=-64000")  # 64MB cache
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.execute("PRAGMA mmap_size=268435456") # 256MB mmap
    cursor.close()

AsyncSessionLocal = sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)

Base = declarative_base()

async def get_db():
    """Provides a transactional database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except (GeneratorExit, asyncio.CancelledError):
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            raise

get_db_ctx = asynccontextmanager(get_db)

async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    
    # Lightweight migrations for existing tables
    async with engine.connect() as conn:
        def migrate(sync_conn):
            # Add rating column if it doesn't exist
            inspector = sync_conn.connection.cursor()
            inspector.execute("PRAGMA table_info(media_metadata)")
            columns = [col[1] for col in inspector.fetchall()]
            if columns and "rating" not in columns:
                logger.info("[DB] Migration: Adding 'rating' column to 'media_metadata' table")
                sync_conn.connection.execute("ALTER TABLE media_metadata ADD COLUMN rating TEXT")
            
            if columns and "title_fr" not in columns:
                logger.info("[DB] Migration: Adding 'title_fr' column to 'media_metadata' table")
                sync_conn.connection.execute("ALTER TABLE media_metadata ADD COLUMN title_fr TEXT")

            if columns and "genres" not in columns:
                logger.info("[DB] Migration: Adding 'genres' column to 'media_metadata' table")
                sync_conn.connection.execute("ALTER TABLE media_metadata ADD COLUMN genres TEXT")

            # Add columns to download_links
            inspector.execute("PRAGMA table_info(download_links)")
            dl_columns = [col[1] for col in inspector.fetchall()]
            new_dl_cols = ["network", "v_quality", "raw_title", "language", "audio", "channels"]
            for col in new_dl_cols:
                if dl_columns and col not in dl_columns:
                    logger.info(f"[DB] Migration: Adding '{col}' column to 'download_links' table")
                    sync_conn.connection.execute(f"ALTER TABLE download_links ADD COLUMN {col} TEXT")
            if dl_columns and "created_at" not in dl_columns:
                logger.info("[DB] Migration: Adding 'created_at' column to 'download_links' table")
                sync_conn.connection.execute("ALTER TABLE download_links ADD COLUMN created_at DATETIME")
            if dl_columns:
                sync_conn.connection.execute(
                    "UPDATE download_links SET created_at = last_checked WHERE created_at IS NULL AND last_checked IS NOT NULL"
                )
        
            # Add columns to download_history
            inspector.execute("PRAGMA table_info(download_history)")
            dh_columns = [col[1] for col in inspector.fetchall()]
            new_dh_cols = ["season", "episode", "resolution", "quality", "language", "v_quality", "codec", "network", "audio", "channels"]
            if dh_columns:
                for col in new_dh_cols:
                    if col not in dh_columns:
                        logger.info(f"[DB] Migration: Adding '{col}' column to 'download_history' table")
                        sync_conn.connection.execute(f"ALTER TABLE download_history ADD COLUMN {col} TEXT")

            # Add columns to scraped_urls
            inspector.execute("PRAGMA table_info(scraped_urls)")
            su_columns = [col[1] for col in inspector.fetchall()]
            if su_columns:
                if "screenshot_path" not in su_columns:
                    logger.info("[DB] Migration: Adding 'screenshot_path' column to 'scraped_urls' table")
                    sync_conn.connection.execute("ALTER TABLE scraped_urls ADD COLUMN screenshot_path TEXT")
                if "html_path" not in su_columns:
                    logger.info("[DB] Migration: Adding 'html_path' column to 'scraped_urls' table")
                    sync_conn.connection.execute("ALTER TABLE scraped_urls ADD COLUMN html_path TEXT")

            # Performance indexes for large download_links tables
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS ix_dl_status_source_cat_checked ON download_links (status, source_name, category, last_checked)",
                "CREATE INDEX IF NOT EXISTS ix_dl_source_checked ON download_links (source_name, last_checked)",
                "CREATE INDEX IF NOT EXISTS ix_dl_status_cat_checked ON download_links (status, category, last_checked)",
                "CREATE INDEX IF NOT EXISTS ix_dl_imdb_status ON download_links (imdb_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_dl_status_checked ON download_links (status, last_checked)",
                "CREATE INDEX IF NOT EXISTS ix_dl_title_status ON download_links (title, status)",
                "CREATE INDEX IF NOT EXISTS ix_dl_lower_title_status ON download_links (lower(title), status)",
            ):
                sync_conn.connection.execute(idx_sql)
            sync_conn.connection.commit()

        await conn.run_sync(migrate)
