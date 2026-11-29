import pytest
from unittest.mock import MagicMock

from app.core.hoster import GenericHoster


def _mock_session(status: int, html: str = ""):
    class _Resp:
        def __init__(self):
            self.status = status
        async def text(self, errors="replace"):
            return html
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    sess = MagicMock()
    sess.get = MagicMock(return_value=_Resp())
    return sess


@pytest.mark.asyncio
async def test_generic_hoster_alive_dead_error():
    gh = GenericHoster({
        "name": "rapidgator",
        "domains": ["rapidgator.net"],
        "allow_redirects": False,
        "dead_if_status": [302, 404],
        "dead_if_text": ["404 File not found"],
        "error_if_text": ["turnstile"],
        "extract-filename_regex": r"Downloading:.*?<a>([^<]+)</a>",
        "extract-size_regex": r"Size:<strong>([^<]+)</strong>",
    })

    res_alive = await gh.check(
        "https://rapidgator.net/file/abc",
        _mock_session(200, "Downloading: <a>Movie.mkv</a> Size:<strong>2.0 GB</strong>"),
    )
    assert res_alive["status"] == "alive"
    assert res_alive["filename"] == "Movie.mkv"
    assert res_alive["size"] > 0

    res_dead_status = await gh.check("https://rapidgator.net/file/abc", _mock_session(302))
    assert res_dead_status["status"] == "dead"

    res_dead_pat = await gh.check("https://rapidgator.net/file/abc", _mock_session(200, "404 File not found"))
    assert res_dead_pat["status"] == "dead"

    res_err = await gh.check("https://rapidgator.net/file/abc", _mock_session(200, "cf turnstile"))
    assert res_err["status"] == "error"


@pytest.mark.asyncio
async def test_hoster_shared_semaphore_and_delay():
    from unittest.mock import AsyncMock, patch
    from app.core.hoster import Hoster, _get_global_hoster_semaphore

    assert _get_global_hoster_semaphore() is _get_global_hoster_semaphore()

    with patch("app.core.hoster.settings") as mock_settings, \
         patch("app.core.hoster.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        mock_settings.HOSTERS = [{"name": "test", "domains": ["example.com"], "enable": True}]
        mock_settings.CONCURRENT_HOSTER_CHECKS = 2
        mock_settings.HOSTER_CHECK_DELAY_SECONDS = 1.5

        h = Hoster()
        h.direct_mappers["example.com"].check = AsyncMock(
            return_value={"status": "alive", "filename": "f.mkv", "size": 10}
        )
        res = await h.check_links(["https://example.com/1", "https://example.com/2"])
        assert len(res) == 2
        assert mock_sleep.call_count == 2
        mock_sleep.assert_called_with(1.5)


@pytest.mark.asyncio
async def test_check_links_skips_recently_checked():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock, patch
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from sqlalchemy.orm import sessionmaker
    from app.db.database import Base
    from app.db.models import DownloadLink
    from app.api.downloads import check_links, CheckLinksRequest

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with Session() as db:
            now = datetime.now(timezone.utc)
            fresh = DownloadLink(
                url="https://1fichier.com/?fresh",
                hoster="1fichier",
                status="alive",
                filename="Fresh.mkv",
                last_checked=now - timedelta(hours=2),
            )
            stale = DownloadLink(
                url="https://1fichier.com/?stale",
                hoster="1fichier",
                status="alive",
                filename="Stale.mkv",
                last_checked=now - timedelta(hours=30),
            )
            db.add_all([fresh, stale])
            await db.commit()

            with patch("app.core.hoster.Hoster.check_links", new_callable=AsyncMock) as mock_check:
                mock_check.return_value = {
                    stale.url: {"status": "dead", "host": "1fichier", "filename": "Stale.mkv", "size": 0}
                }
                res = await check_links(CheckLinksRequest(urls=[fresh.url, stale.url]), db=db)

            mock_check.assert_called_once_with([stale.url])
            assert res[fresh.url]["status"] == "alive"
            assert res[fresh.url]["cached"] is True
            assert res[stale.url]["status"] == "dead"
    finally:
        await engine.dispose()



