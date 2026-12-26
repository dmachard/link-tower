import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api import browser, config, downloads, releases, rss, scan, stats, tmdb
from app.core.config import settings
from app.core.scheduler import start_scheduler
from app.db.database import init_db
from app.services import downloader
from app.services.tmdb import tmdb_service

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

os.makedirs(settings.POSTER_DIR, exist_ok=True)
os.makedirs("data/error_dumps", exist_ok=True)


async def startup() -> None:
    await init_db()
    asyncio.create_task(downloader.downloader_service.resume_active_downloads())
    if settings.APP_ROLE != "web":
        start_scheduler()
    else:
        logger.info("[MAIN] APP_ROLE=web: scheduler disabled (handled by worker container).")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await startup()
    try:
        yield
    finally:
        await tmdb_service.aclose()


app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)


def _resolve_allowed_origin(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if not origin:
        return None
    normalized = origin.rstrip("/")
    host = request.headers.get("host")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    same_origin = f"{proto}://{host}".rstrip("/") if host else None

    allowed = settings.CORS_ORIGINS or []
    if "*" in allowed:
        return "*"
    if (same_origin and normalized == same_origin) or normalized in allowed:
        return origin
    return None


@app.middleware("http")
async def add_pna_and_cors_headers(request: Request, call_next):
    origin = request.headers.get("origin")
    allow_origin = _resolve_allowed_origin(request)

    if request.method == "OPTIONS" and origin:
        if not allow_origin:
            return Response(status_code=403)
        response = Response(status_code=204)
    else:
        response = await call_next(request)

    if not allow_origin:
        return response

    response.headers["Access-Control-Allow-Origin"] = allow_origin
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS, PATCH"
    response.headers["Access-Control-Allow-Headers"] = (
        request.headers.get("access-control-request-headers") or "Content-Type, Authorization"
    )
    response.headers["Access-Control-Max-Age"] = "86400"
    response.headers["Vary"] = "Origin"

    if allow_origin != "*":
        response.headers["Access-Control-Allow-Credentials"] = "true"
        if request.headers.get("access-control-request-private-network") == "true":
            response.headers["Access-Control-Allow-Private-Network"] = "true"

    return response


@app.get("/")
async def read_root():
    index_file = Path("app/static/index.html")
    if not index_file.exists():
        return Response(status_code=404)
    content = index_file.read_text(encoding="utf-8")
    ver = settings.APP_VERSION.strip() if settings.APP_VERSION else ""
    version_str = ver if ver.startswith("v") else f"v{ver}" if ver else ""
    content = content.replace("{{APP_VERSION}}", version_str)
    return Response(
        content=content,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/manifest.json")
async def manifest():
    return FileResponse("app/static/manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
@app.get("/static/sw.js")
async def service_worker():
    sw_file = Path("app/static/sw.js")
    if not sw_file.exists():
        return Response(status_code=404)
    content = sw_file.read_text(encoding="utf-8")
    content = content.replace("{{CACHE_VERSION}}", settings.APP_VERSION)
    return Response(
        content=content,
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Service-Worker-Allowed": "/",
        },
    )


class CachedStaticFiles(StaticFiles):
    """StaticFiles with long-lived Cache-Control for immutable poster assets."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers.setdefault("Cache-Control", "public, max-age=2592000")
        return resp


class RevalidatingStaticFiles(StaticFiles):
    """Forces ETag/Last-Modified revalidation on JS/CSS modules to prevent version skew across releases."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/posters", CachedStaticFiles(directory=settings.POSTER_DIR), name="posters")
app.mount("/static/error_dumps", StaticFiles(directory="data/error_dumps"), name="error_dumps")
app.mount("/static", RevalidatingStaticFiles(directory="app/static"), name="static")

app.include_router(config.router, prefix="/api", tags=["config"])
app.include_router(downloads.router, prefix="/api", tags=["downloads"])
app.include_router(releases.router, prefix="/api", tags=["releases"])
app.include_router(scan.router, prefix="/api", tags=["scan"])
app.include_router(stats.router, prefix="/api", tags=["stats"])
app.include_router(tmdb.router, prefix="/api", tags=["tmdb"])
app.include_router(rss.router, prefix="/api", tags=["rss"])
app.include_router(browser.router, prefix="/api", tags=["browser"])


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
