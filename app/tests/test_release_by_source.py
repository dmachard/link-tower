import time
from unittest.mock import patch
import pytest
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.models import DownloadLink, MediaMetadata, ScrapedURL
from app.services.release_service import ReleaseService


@pytest.mark.asyncio
async def test_by_source_lightweight_and_detail():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    p = patch("app.services.release_service.settings")
    mock_settings = p.start()
    mock_settings.SCRAPER_SOURCES = [{"name": "SrcA", "enabled": True}]
    mock_settings.SCAN_INTERVAL_MINUTES = 60
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            ReleaseService.invalidate_cache()
            now = datetime.now(timezone.utc)
            old_time = now - timedelta(days=5)

            async_db.add(ScrapedURL(url="https://src1.test/index", source_name="SrcA", last_scraped=now))
            async_db.add_all([
                MediaMetadata(imdb_id="tt0000001", official_title="Test Movie", year=2025, poster_path="tt0000001.jpg"),
                MediaMetadata(imdb_id="tt0000002", official_title="Test Series", year=2024, poster_path="tt0000002.jpg"),
            ])
            async_db.add_all([
                DownloadLink(
                    url="https://1f.test/m1", hoster="1fichier", status="alive",
                    filename="Test.Movie.2025.1080p.mkv", size="4.2 GB", size_bytes=4200000000,
                    last_checked=now, source_name="SrcA", title="Test Movie",
                    category="movie", year=2025, resolution="1080p", imdb_id="tt0000001"
                ),
                DownloadLink(
                    url="https://1f.test/m2", hoster="1fichier", status="alive",
                    filename="Test.Movie.2025.720p.mkv", size="2.1 GB", size_bytes=2100000000,
                    created_at=old_time, last_checked=old_time, source_name="SrcA", title="Test Movie",
                    category="movie", year=2025, resolution="720p", imdb_id="tt0000001"
                ),
                DownloadLink(
                    url="https://1f.test/s1", hoster="1fichier", status="alive",
                    filename="Test.Series.S01E01.1080p.mkv", size="1.5 GB", size_bytes=1500000000,
                    last_checked=now, source_name="SrcA", title="Test Series",
                    category="series", year=2024, season="1", episode="1", resolution="1080p", imdb_id="tt0000002"
                ),
                DownloadLink(
                    url="https://1f.test/dead", hoster="1fichier", status="dead",
                    filename="Dead.Movie.mkv", size="1 GB", size_bytes=1000000000,
                    last_checked=now, source_name="SrcA", title="Dead Movie",
                    category="movie", year=2025, resolution="1080p"
                ),
            ])
            await async_db.commit()

            # 1. All categories: returns lightweight rows without resolutions
            res = await ReleaseService.get_releases_by_source(async_db, recent=False)
            assert len(res["rows"]) == 2
            by_cat = {r["category"]: r for r in res["rows"]}
            assert set(by_cat.keys()) == {"movie", "series"}

            movie_item = next(i for i in by_cat["movie"]["items"] if i["title"] == "Test Movie")
            dead_item = next(i for i in by_cat["movie"]["items"] if i["title"] == "Dead Movie")
            assert movie_item["resolutions"] is None
            assert movie_item["all_count"] == 2
            assert movie_item["new_count"] == 1
            assert movie_item["poster_path"] == "tt0000001.jpg"
            assert dead_item["all_count"] == 0
            assert by_cat["movie"]["total_items"] == 2
            assert by_cat["movie"]["new_items"] == 1
            assert by_cat["movie"]["alive_links"] == 2
            assert by_cat["movie"]["dead_links"] == 1

            # 2. Category filter returns only requested category
            movies_only = await ReleaseService.get_releases_by_source(async_db, category="movie", recent=False)
            assert len(movies_only["rows"]) == 1
            assert movies_only["rows"][0]["category"] == "movie"

            # 3. Detail endpoint loads full resolutions + is_new flags + dead links on demand
            async_db.add(DownloadLink(
                url="https://1f.test/m_dead", hoster="1fichier", status="dead",
                filename="Test.Movie.2025.480p.mkv", size="800 MB", size_bytes=800000000,
                created_at=old_time, last_checked=now, source_name="SrcA", title="Test Movie",
                category="movie", year=2025, resolution="480p", imdb_id="tt0000001"
            ))
            await async_db.commit()

            detail = await ReleaseService.get_release_detail(async_db, imdb_id="tt0000001")
            assert set(detail["resolutions"].keys()) == {"1080p", "720p", "480p"}
            assert detail["resolutions"]["1080p"][0]["sub_releases"][0]["is_new"] is True
            assert detail["resolutions"]["720p"][0]["sub_releases"][0]["is_new"] is False
            assert detail["resolutions"]["480p"][0]["sub_releases"][0]["parts"][0]["status"] == "dead"

            # 4. Cache hit + invalidation
            cached = await ReleaseService.get_releases_by_source(async_db, recent=False)
            assert cached is res
            ReleaseService.invalidate_cache()
            refetched = await ReleaseService.get_releases_by_source(async_db, recent=False)
            assert refetched is not res
    finally:
        p.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_by_source_performance_large_dataset():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    p = patch("app.services.release_service.settings")
    mock_settings = p.start()
    mock_settings.SCRAPER_SOURCES = [{"name": f"Src{i}", "enabled": True} for i in range(6)]
    mock_settings.SCAN_INTERVAL_MINUTES = 60
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            now = datetime.now(timezone.utc)
            async_db.add(ScrapedURL(url="https://perf.test/index", source_name="Src0", last_scraped=now))

            # Bulk insert 20,000 links across 6 sources (movies + multi-episode series)
            metas = [
                MediaMetadata(imdb_id=f"tt{1000000 + i}", official_title=f"Title {i}", year=2025, poster_path=f"tt{1000000 + i}.jpg")
                for i in range(400)
            ]
            async_db.add_all(metas)

            links = []
            for i in range(20000):
                src_idx = i % 6
                is_series = ((i // 6) % 2 == 1)
                title_idx = i % 400
                links.append(DownloadLink(
                    url=f"https://1f.test/perf/{i}",
                    hoster="1fichier",
                    status="alive",
                    filename=f"Title.{title_idx}.{i}.1080p.mkv",
                    size="2 GB",
                    size_bytes=2000000000,
                    last_checked=now - timedelta(seconds=i),
                    source_name=f"Src{src_idx}",
                    title=f"Title {title_idx}",
                    category="series" if is_series else "movie",
                    year=2025,
                    season="1" if is_series else None,
                    episode=str((i % 50) + 1) if is_series else None,
                    resolution="1080p",
                    imdb_id=f"tt{1000000 + title_idx}",
                ))
            async_db.add_all(links)
            await async_db.commit()

            ReleaseService.invalidate_cache()
            t0 = time.perf_counter()
            all_res = await ReleaseService.get_releases_by_source(async_db, recent=False)
            t_all = time.perf_counter() - t0
            assert len(all_res["rows"]) == 12
            assert t_all < 0.5, f"by-source all too slow: {t_all:.3f}s"

            ReleaseService.invalidate_cache()
            t0 = time.perf_counter()
            mov_res = await ReleaseService.get_releases_by_source(async_db, category="movie", recent=False)
            t_mov = time.perf_counter() - t0
            assert len(mov_res["rows"]) == 6
            assert t_mov < 0.5, f"by-source movie too slow: {t_mov:.3f}s"

            ReleaseService.invalidate_cache()
            t0 = time.perf_counter()
            ser_res = await ReleaseService.get_releases_by_source(async_db, category="series", recent=False)
            t_ser = time.perf_counter() - t0
            assert len(ser_res["rows"]) == 6
            assert t_ser < 0.5, f"by-source series too slow: {t_ser:.3f}s"

            t0 = time.perf_counter()
            detail = await ReleaseService.get_release_detail(async_db, imdb_id="tt1000001")
            t_det = time.perf_counter() - t0
            assert detail["count"] > 0
            assert t_det < 0.2, f"detail too slow: {t_det:.3f}s"

            print(f"\n[PERF 20k rows] all={t_all*1000:.1f}ms movie={t_mov*1000:.1f}ms series={t_ser*1000:.1f}ms detail={t_det*1000:.1f}ms")
    finally:
        p.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_ignore_releases_hides_and_prevents_reinsert():
    from app.api.releases import ignore_releases, DeleteRequest
    from app.core.link import LinkManager
    from sqlalchemy import select
    from unittest.mock import AsyncMock

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    p = patch("app.services.release_service.settings")
    mock_settings = p.start()
    mock_settings.SCRAPER_SOURCES = [{"name": "SrcA", "enabled": True}]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            link = DownloadLink(
                url="https://1fichier.com/?ignoreme",
                hoster="1fichier",
                status="alive",
                filename="Saison.1.rar",
                title="Saison 1 rar",
                category="series",
                source_name="SrcA",
            )
            async_db.add(link)
            await async_db.commit()
            await async_db.refresh(link)

            res = await ignore_releases(DeleteRequest(ids=[link.id]), db=async_db)
            assert res == {"ok": True, "ignored": 1}

            by_src = await ReleaseService.get_releases_by_source(async_db, recent=False)
            assert by_src["rows"] == []

            lm = LinkManager()
            lm.hoster.check_links = AsyncMock(return_value={
                link.url: {"status": "alive", "host": "1fichier", "filename": "Saison.1.rar", "size": 100}
            })
            await lm.check_links(async_db, [link.url], "https://src", "SrcA", force=True)
            row = (await async_db.execute(select(DownloadLink).where(DownloadLink.id == link.id))).scalar_one()
            assert row.status == "ignored"
    finally:
        p.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_by_source_loads_poster_for_local_imdb_id():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    p = patch("app.services.release_service.settings")
    mock_settings = p.start()
    mock_settings.SCRAPER_SOURCES = [{"name": "SrcA", "enabled": True}]
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            meta = MediaMetadata(
                imdb_id="local_mon_film",
                official_title="Mon Film",
                year=2025,
                poster_path="posters/local_mon_film.jpg",
            )
            link = DownloadLink(
                url="https://1fichier.com/?localposter",
                hoster="1fichier",
                status="alive",
                filename="Mon.Film.2025.1080p.mkv",
                title="Mon Film",
                year=2025,
                category="movie",
                source_name="SrcA",
                imdb_id="local_mon_film",
            )
            async_db.add_all([meta, link])
            await async_db.commit()

            ReleaseService.invalidate_cache()
            res = await ReleaseService.get_releases_by_source(async_db, recent=False)
            assert res["rows"][0]["items"][0]["poster_path"] == "posters/local_mon_film.jpg"
    finally:
        p.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_grouped_releases_source_scoped_counts_and_date():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            now = datetime.now(timezone.utc)
            old_dt = now - timedelta(days=30)
            old_link = DownloadLink(
                url="https://1fichier.com/?old-src1",
                hoster="1fichier",
                status="alive",
                filename="Gotham.Knights.S01E01.1080p.mkv",
                title="Gotham Knights",
                year=2023,
                category="series",
                source_name="1Fichier-Dir",
                imdb_id="tt16418896",
                created_at=old_dt,
                last_checked=old_dt,
            )
            new_other_src = DownloadLink(
                url="https://1fichier.com/?new-quickscan",
                hoster="1fichier",
                status="alive",
                filename="Gotham.Knights.S01E02.1080p.mkv",
                title="Gotham Knights",
                year=2023,
                category="series",
                source_name="Quick-Scan",
                imdb_id="tt16418896",
                created_at=now,
                last_checked=now,
            )
            async_db.add_all([old_link, new_other_src])
            await async_db.commit()

            res = await ReleaseService.get_grouped_releases(
                async_db, source="1Fichier-Dir", category="series", recent=False
            )
            item = res["items"][0]
            assert item["new_count"] == 0
            assert item["all_count"] == 1
            assert item["last_updated"].startswith(old_dt.strftime("%Y-%m-%d"))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_release_detail_works_for_local_imdb_id_with_year_mismatch():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            meta = MediaMetadata(
                imdb_id="local_penny_dreadful_integrale",
                official_title="Penny Dreadful INTEGRALE",
                year=2014,
            )
            link = DownloadLink(
                url="https://1fichier.com/?penny",
                hoster="1fichier",
                status="alive",
                filename="Penny.Dreadful.INTEGRALE.1080p.mkv",
                title="Penny Dreadful INTEGRALE",
                year=None,
                category="series",
                source_name="Quick-Scan",
                imdb_id="local_penny_dreadful_integrale",
            )
            async_db.add_all([meta, link])
            await async_db.commit()

            detail = await ReleaseService.get_release_detail(
                async_db, imdb_id="local_penny_dreadful_integrale"
            )
            assert detail["count"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_batch_queries_eliminate_n_plus_one():
    from sqlalchemy import event
    from app.api.stats import get_sources_dashboard, _STATS_CACHE

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as async_db:
            now = datetime.now(timezone.utc)
            for i in range(15):
                src = f"Source_{i % 5}"
                is_local = (i % 3 == 0)
                imdb_id = f"local_item_{i}" if is_local else f"tt99000{i:02d}"
                if not is_local:
                    async_db.add(MediaMetadata(imdb_id=imdb_id, official_title=f"Movie {i}", year=2025))
                async_db.add(ScrapedURL(url=f"https://src{i % 5}.test/p{i}", source_name=src, last_scraped=now))
                async_db.add(DownloadLink(
                    url=f"https://1f.test/b/{i}",
                    hoster="1fichier",
                    status="alive",
                    filename=f"Movie.{i}.2025.1080p.mkv",
                    title=f"Movie {i}",
                    year=2025,
                    category="movie",
                    resolution="1080p",
                    source_name=src,
                    last_checked=now,
                    imdb_id=imdb_id,
                ))
            await async_db.commit()

            sql_count = 0

            def _count_queries(_conn, _cursor, statement, *_args):
                nonlocal sql_count
                if statement.lstrip().upper().startswith("SELECT"):
                    sql_count += 1

            event.listen(engine.sync_engine, "before_cursor_execute", _count_queries)
            try:
                res = await ReleaseService.get_grouped_releases(async_db, page=1, limit=20)
                assert len(res["items"]) == 15
                assert all(item["count"] == 1 for item in res["items"])
                # Threshold (1) + count (1) + groups (1) + batch links (1) <= 5 queries (instead of 15 + 4 = 19)
                assert sql_count <= 5, f"Expected batched queries <= 5, got {sql_count}"

                sql_count = 0
                _STATS_CACHE.clear()
                dash = await get_sources_dashboard(db=async_db)
                assert len(dash["sources"]) >= 5
                # Constant <= 4 queries regardless of source count (instead of 1 + 3*N)
                assert sql_count <= 4, f"Expected dashboard queries <= 4, got {sql_count}"
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _count_queries)
    finally:
        await engine.dispose()


