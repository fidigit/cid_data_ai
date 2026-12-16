from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from app.api.routes import router
from app.api.mcp import router as mcp_router
from app.api.chatgpt_oauth import router as chatgpt_router
from app.services.mcp_cache import purge
from app.api.auth_routes import get_current_user, router as auth_router
from app.api.usage_routes import router as usage_router
from app.core.config import get_settings
from app.database import SessionLocal, init_db
from app.services.auth import SessionPrincipal, bootstrap_superadmin
from app.version import VERSION


def _page(request: Request, filename: str) -> Response:
    headers = {"Cache-Control": "no-store"}
    if request.query_params.getlist("v") != [VERSION]:
        # Keep the estimate ID and any other parameters on the same origin.
        target = request.url.include_query_params(v=VERSION)
        return RedirectResponse(f"{target.path}?{target.query}", status_code=307, headers=headers)
    html = (Path(__file__).parent / "web" / filename).read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__APP_VERSION__", VERSION), headers=headers)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    with SessionLocal() as db:
        bootstrap_superadmin(db, get_settings())
    async def clean_cache():
        while True:
            await asyncio.to_thread(purge)
            await asyncio.sleep(300)
    task = asyncio.create_task(clean_cache())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def create_app() -> FastAPI:
    app = FastAPI(title="来查", version=VERSION, lifespan=lifespan)
    app.include_router(chatgpt_router)
    app.include_router(mcp_router)
    app.include_router(auth_router)
    app.include_router(usage_router)
    app.include_router(router)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        return response

    @app.get("/healthz", tags=["system"])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        return _page(request, "index.html")

    @app.get("/assets/dm-sans.woff2", include_in_schema=False)
    def dm_sans() -> FileResponse:
        return FileResponse(Path(__file__).parent / "web" / "dm-sans-latin-wght-normal.woff2", media_type="font/woff2")

    @app.get("/assets/laicha.svg", include_in_schema=False)
    def tab_icon() -> FileResponse:
        return FileResponse(Path(__file__).parent / "web" / "laicha.svg", media_type="image/svg+xml")

    @app.get("/assets/date-range-picker.js", include_in_schema=False)
    def date_range_picker_asset() -> FileResponse:
        return FileResponse(
            Path(__file__).parent / "web" / "date-range-picker.js",
            media_type="application/javascript",
        )

    @app.get("/admin/usage", include_in_schema=False)
    def usage_page(
        request: Request,
        _: SessionPrincipal = Depends(get_current_user),
    ) -> Response:
        return _page(request, "usage.html")

    return app


app = create_app()
