import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import emails, health, tasks
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.services.ai.provider import AIProviderError, AIProviderNotConfiguredError
from app.services.demo_seed import ensure_demo_user

# INFO-level by default so app.ai.orchestrator's per-call diagnostic logs
# (provider used, duration, fallback triggered, etc. -- see orchestrator.py)
# are visible on the console without extra setup; Python's root logger
# otherwise defaults to WARNING and would silently drop every success entry.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = SessionLocal()
    try:
        ensure_demo_user(db)
    finally:
        db.close()
    yield


app = FastAPI(title="Correspond API", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api")
app.include_router(emails.router, prefix="/api")
app.include_router(tasks.router, prefix="/api")


@app.exception_handler(AIProviderNotConfiguredError)
async def ai_provider_not_configured_handler(request: Request, exc: AIProviderNotConfiguredError) -> JSONResponse:
    # Configuration guidance only (which env var is missing) -- never a key
    # value or anything the provider returned -- so this one is safe to pass
    # through verbatim; it helps whoever is setting up the server.
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(AIProviderError)
async def ai_provider_error_handler(request: Request, exc: AIProviderError) -> JSONResponse:
    # .user_message is a fixed, generic string per failure category (see
    # app/services/ai/provider.py) -- never the raw SDK exception text,
    # which can echo back request/response details that aren't ours to
    # expose to the frontend. The technical detail (str(exc)) only ever
    # reaches the orchestrator's structured logs.
    return JSONResponse(status_code=502, content={"detail": exc.user_message})
