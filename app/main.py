from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from .config import get_settings
from .db import Base, SessionLocal, ensure_columns, get_engine
from .routers import admin, employee, teams
from .seed import seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
ROOT = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    Base.metadata.create_all(get_engine())
    ensure_columns()
    if s.seed_synthetic_data:
        with SessionLocal() as db:
            seed(db)
    _start_background_index()
    yield


def _start_background_index() -> None:
    """Build smart-search vectors for any documents that don't have them yet (after a deploy or a model change)."""
    from . import embeddings, knowledge
    if not embeddings.enabled() or get_settings().environment == "test":
        return

    def run():
        try:
            for _ in range(50):
                with SessionLocal() as db:
                    out = knowledge.reindex(db)
                if not out.get("embedded") or not out.get("remaining"):
                    break
        except Exception:  # noqa: BLE001
            logging.getLogger("askvknow").exception("Background smart-search indexing failed")

    import threading
    threading.Thread(target=run, name="askvknow-index", daemon=True).start()


app = FastAPI(title="AskVKnow API", version="1.0.0", lifespan=lifespan,
              description="Identity-aware HR/IT assistant API for Copilot Studio and Microsoft 365 Copilot.",
              docs_url=None if get_settings().is_production else "/docs", redoc_url=None)

if get_settings().admin_origins:
    app.add_middleware(CORSMiddleware, allow_origins=get_settings().admin_origins, allow_methods=["*"],
                       allow_headers=["Authorization", "Content-Type"], allow_credentials=False)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    if request.url.path.startswith("/api") or request.url.path.startswith("/admin/api"):
        resp.headers["Cache-Control"] = "no-store"
    else:
        resp.headers["X-Frame-Options"] = "DENY"
    return resp


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    logging.getLogger("askvknow").exception("Unhandled error on %s", request.url.path)
    return JSONResponse({"detail": "Internal error"}, status_code=500)


app.include_router(employee.router)
app.include_router(admin.router)
app.include_router(teams.router)


@app.post("/api/v1/jobs/sync", include_in_schema=False)
def scheduled_sync(request: Request):
    """Called by cron-job.org once a night with header X-Sync-Token. Starts the SharePoint sync in the background."""
    import hmac
    from . import sharepoint_sync
    want = get_settings().sync_token
    got = request.headers.get("x-sync-token", "")
    if not want or not hmac.compare_digest(want.encode(), got.encode()):
        return JSONResponse({"detail": "Forbidden"}, status_code=403)
    started = sharepoint_sync.run_in_background()
    return JSONResponse({"started": started, "detail": "Sync started" if started else "A sync is already running"},
                        status_code=202)


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


@app.get("/admin", include_in_schema=False)
def admin_ui():
    return FileResponse(ROOT / "admin_ui" / "index.html")


@app.get("/admin/config.js", include_in_schema=False)
def admin_config():
    s = get_settings()
    api_scope = f"{s.audiences[0]}/{s.required_scope}" if s.audiences else ""
    js = (f"window.ASKVKNOW_CONFIG={{clientId:{s.admin_spa_client_id!r},tenantId:{s.tenant_id!r},"
          f"apiScope:{api_scope!r},devAuth:{str(s.dev_auth).lower()}}};")
    return Response(js, media_type="application/javascript")


@app.get("/", include_in_schema=False)
def root():
    return {"app": "AskVKnow API", "health": "/healthz", "admin": "/admin"}
