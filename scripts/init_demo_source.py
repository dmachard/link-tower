"""Idempotent script to seed Demo-Source with sample releases, downloads, and scrape errors."""
import argparse
import os
import sqlite3
from datetime import datetime, timedelta, timezone

try:
    from app.core.config import settings
    DEFAULT_DB_PATH = settings.DATABASE_URL.split(":///")[-1]
    DEFAULT_POSTER_DIR = settings.POSTER_DIR
except Exception:
    DEFAULT_DB_PATH = "data/ddl.db"
    DEFAULT_POSTER_DIR = "data/posters"

DEMO_MOVIES = [
    ("tt9000001", "Dune: Part Two", 2024, "8.5", "Paul Atreides unites with the Fremen.", "Sci-Fi, Adventure"),
    ("tt9000002", "Blade Runner 2049", 2017, "8.0", "A young blade runner discovers a long-buried secret.", "Sci-Fi, Thriller"),
    ("tt9000003", "Interstellar", 2014, "8.7", "A team of explorers travel through a wormhole in space.", "Sci-Fi, Drama"),
    ("tt9000004", "Mad Max: Fury Road", 2015, "8.1", "In a post-apocalyptic wasteland, Max teams up with Furiosa.", "Action, Sci-Fi"),
    ("tt9000009", "Oppenheimer", 2023, "8.3", "The story of J. Robert Oppenheimer and the Manhattan Project.", "Biography, Drama"),
    ("tt9000010", "Arrival", 2016, "7.9", "A linguist works with the military to communicate with alien lifeforms.", "Sci-Fi, Drama"),
]

DEMO_SERIES = [
    ("tt9000005", "Severance", 2022, "8.7", "Mark leads a team of office workers whose memories have been surgically divided.", "Drama, Sci-Fi"),
    ("tt9000006", "Andor", 2022, "8.4", "Prequel series to Rogue One following Cassian Andor.", "Action, Sci-Fi"),
    ("tt9000007", "The Last of Us", 2023, "8.8", "Joel and Ellie survive across a post-pandemic America.", "Drama, Horror"),
    ("tt9000008", "Dark", 2017, "8.7", "A family saga with a supernatural twist set in a German town.", "Mystery, Sci-Fi"),
]

DEMO_HISTORY = [
    ("Dune: Part Two", "Dune.Part.Two.2024.2160p.REMUX.MULTI.DEMO.mkv", "movie", 2024, None, None, "2160p", "REMUX", "MULTI", "H.265", "tt9000001", 1),
    ("Severance", "Severance.S01E01.1080p.WEB-DL.MULTI.DEMO.mkv", "series", 2022, "1", "1", "1080p", "WEB-DL", "MULTI", "H.265", "tt9000005", 3),
    ("Severance", "Severance.S01E02.1080p.WEB-DL.MULTI.DEMO.mkv", "series", 2022, "1", "2", "1080p", "WEB-DL", "MULTI", "H.265", "tt9000005", 5),
    ("Interstellar", "Interstellar.2014.1080p.BluRay.MULTI.DEMO.mkv", "movie", 2014, None, None, "1080p", "BluRay", "MULTI", "H.264", "tt9000003", 12),
    ("Oppenheimer", "Oppenheimer.2023.2160p.WEB-DL.MULTI.DEMO.mkv", "movie", 2023, None, None, "2160p", "WEB-DL", "MULTI", "H.265", "tt9000009", 26),
    ("The Last of Us", "The.Last.of.Us.S01E01.1080p.WEB-DL.MULTI.DEMO.mkv", "series", 2023, "1", "1", "1080p", "WEB-DL", "MULTI", "H.265", "tt9000007", 48),
]

DEMO_ACTIVE_DOWNLOADS = [
    (
        "https://1fichier.com/?demo_active_1",
        "Blade.Runner.2049.2017.2160p.DEMO.mkv",
        "movie", "Blade Runner 2049", 2017, "tt9000002", None, None,
        "2160p", "WEB-DL", "MULTI", "H.265", "paused", None,
    ),
    (
        "https://rapidgator.com/?demo_active_2",
        "Andor.S01E03.1080p.DEMO.mkv",
        "series", "Andor", 2022, "tt9000006", "1", "3",
        "1080p", "WEB-DL", "MULTI", "H.265", "error", "Demo error: Hoster quota exceeded (503)",
    ),
]

DEMO_SCRAPED_URLS = [
    ("https://demo-source.local/catalog/movies", "success", 12, 840),
    ("https://demo-source.local/catalog/series", "success", 15, 920),
    ("https://demo-source.local/error/timeout-page-42", "failed", 25, 30012),
    ("https://demo-source.local/error/cloudflare-challenge", "failed", 60, 12450),
    ("https://demo-source.local/error/broken-selector-item", "failed", 180, 1850),
    ("https://demo-source.local/error/http-502-gateway", "failed", 360, 5020),
]


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def seed_demo_source(force: bool = False) -> int:
    db_path = DEFAULT_DB_PATH
    poster_dir = DEFAULT_POSTER_DIR
    posters = (
        sorted(f for f in os.listdir(poster_dir) if f.endswith(".jpg") and not f.startswith("."))
        if os.path.isdir(poster_dir)
        else []
    )

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        existing = conn.execute(
            "SELECT COUNT(*) FROM download_links WHERE source_name = 'Demo-Source'"
        ).fetchone()[0]
        if existing > 0 and not force:
            print(f"Demo-Source already exists ({existing} links), skipping.")
            return 0

        if force:
            conn.execute("DELETE FROM download_links WHERE source_name = 'Demo-Source'")
            conn.execute("DELETE FROM download_history WHERE filename LIKE '%DEMO%'")
            conn.execute("DELETE FROM active_downloads WHERE url LIKE '%demo_active_%'")
            conn.execute("DELETE FROM scraped_urls WHERE source_name = 'Demo-Source'")

        now = datetime.now(timezone.utc)

        for idx, (imdb, title, year, rating, plot, genres) in enumerate(DEMO_MOVIES + DEMO_SERIES):
            poster = posters[idx % len(posters)] if posters else None
            conn.execute(
                """INSERT OR REPLACE INTO media_metadata
                   (imdb_id, official_title, title_fr, year, poster_path, plot_en, plot_fr, rating, genres)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (imdb, title, title, year, poster, plot, plot, rating, genres),
            )

        inserted = 0
        for idx, (imdb, title, year, _, _, _) in enumerate(DEMO_MOVIES):
            for j, (res, qual, size_s, size_b) in enumerate([
                ("2160p", "REMUX", "42.5 GB", 45634027520),
                ("1080p", "WEB-DL", "8.4 GB", 9019431321),
            ]):
                for k, hoster in enumerate(("1fichier", "rapidgator")):
                    ts = _fmt(now - timedelta(hours=idx * 2 + j)) if idx < 3 else _fmt(now - timedelta(days=4))
                    status = "dead" if (idx == 1 and j == 1 and k == 1) else "alive"
                    conn.execute(
                        """INSERT OR REPLACE INTO download_links
                           (url, hoster, status, filename, size, size_bytes, last_checked, created_at,
                            source_name, source_url, title, raw_title, category, year, resolution, quality, codec, language, imdb_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Demo-Source', ?, ?, ?, 'movie', ?, ?, ?, 'H.265', 'MULTI', ?)""",
                        (
                            f"https://{hoster}.com/?demo_m_{idx}_{j}_{k}",
                            hoster, status,
                            f"{title.replace(' ', '.')}.{year}.{res}.{qual}.MULTI.x265.mkv",
                            size_s, size_b, ts, ts,
                            f"https://demo-source.local/movie/{imdb}",
                            title, f"{title} ({year}) {res}", year, res, qual, imdb,
                        ),
                    )
                    inserted += 1

        for idx, (imdb, title, year, _, _, _) in enumerate(DEMO_SERIES):
            for ep in range(1, 5):
                ts = _fmt(now - timedelta(hours=ep * 3)) if (idx < 2 and ep <= 2) else _fmt(now - timedelta(days=5))
                status = "dead" if (idx == 0 and ep == 4) else "alive"
                conn.execute(
                    """INSERT OR REPLACE INTO download_links
                       (url, hoster, status, filename, size, size_bytes, last_checked, created_at,
                        source_name, source_url, title, raw_title, category, year, season, episode, resolution, quality, codec, language, imdb_id)
                       VALUES (?, '1fichier', ?, ?, '2.4 GB', 2576980377, ?, ?, 'Demo-Source', ?, ?, ?, 'series', ?, '1', ?, '1080p', 'WEB-DL', 'H.265', 'MULTI', ?)""",
                    (
                        f"https://1fichier.com/?demo_s_{idx}_{ep}",
                        status,
                        f"{title.replace(' ', '.')}.S01E0{ep}.1080p.WEB-DL.MULTI.mkv",
                        ts, ts,
                        f"https://demo-source.local/series/{imdb}",
                        title, f"{title} S01E0{ep}", year, str(ep), imdb,
                    ),
                )
                inserted += 1

        for title, fname, cat, year, s, e, res, qual, lang, codec, imdb, hrs in DEMO_HISTORY:
            conn.execute(
                """INSERT INTO download_history
                   (title, filename, category, year, season, episode, resolution, quality, language, codec, download_date, is_auto, imdb_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                (title, fname, cat, year, s, e, res, qual, lang, codec, _fmt(now - timedelta(hours=hrs)), imdb),
            )

        for row in DEMO_ACTIVE_DOWNLOADS:
            conn.execute(
                """INSERT OR REPLACE INTO active_downloads
                   (url, filename, category, title, year, is_auto, imdb_id, season, episode, resolution, quality, language, codec, status, error)
                   VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )

        for url, status, mins_ago, duration_ms in DEMO_SCRAPED_URLS:
            conn.execute(
                """INSERT OR REPLACE INTO scraped_urls
                   (url, source_name, last_scraped, status, scrape_once, duration_ms)
                   VALUES (?, 'Demo-Source', ?, ?, 0, ?)""",
                (url, _fmt(now - timedelta(minutes=mins_ago)), status, duration_ms),
            )

        conn.commit()
        print(
            f"Seeded Demo-Source ({inserted} links, {len(DEMO_HISTORY)} history, "
            f"{len(DEMO_ACTIVE_DOWNLOADS)} active, {len(DEMO_SCRAPED_URLS)} scraped URLs, "
            f"{len(posters)} posters available)."
        )
        return inserted
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Seed Demo-Source if missing.")
    parser.add_argument("--force", action="store_true", help="Recreate Demo-Source even if it already exists.")
    args = parser.parse_args()
    seed_demo_source(force=args.force)
