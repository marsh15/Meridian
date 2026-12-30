import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.exceptions import HTTPException

from app.config import settings
from app.error_log import record_error, route_of
from app.fanout import tick_hub
from app.http_security import DEFAULTS, SecurityHeadersMiddleware
from app.market_lifecycle import lifecycle_loop
from app.redis import close_redis
from app.request_log import RequestLogMiddleware, request_id, setup_logging
from app.retention import retention_loop
from app.routers import auth, intel, ledger, markets, status, stream, users
from app.schema_gate import wait_for_migration
from app.telemetry import setup_telemetry


async def _once_migrated(loop: Callable[[], Awaitable[None]]) -> None:
    await wait_for_migration()
    await loop()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # nothing listens until this returns (deploy/entrypoint.sh)
    await wait_for_migration(give_up_on_outage=True)
    # one pg LISTEN → Redis PUBLISH bridge per process; SSE clients
    # subscribe to Redis instead of holding Postgres connections (ADR 0009)
    await tick_hub.start()
    # sessions, AI artifacts, idempotency keys and (when enabled) the
    # published outbox are bounded even with no relay or worker (Render)
    # due markets close and abandoned ones are refunded without a worker
    tasks = [asyncio.create_task(_once_migrated(loop))
             for loop in (retention_loop, lifecycle_loop)]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await tick_hub.stop()
        await close_redis()


setup_logging()

log = logging.getLogger("meridian.api")

# Schema and docs UIs only when explicitly enabled (EXPOSE_API_DOCS=true).
_docs = settings.expose_api_docs
app = FastAPI(
    title="Meridian API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

setup_telemetry(app)

app.add_middleware(SecurityHeadersMiddleware)
# The browser normally reaches the API same-origin through the Next rewrite;
# CORS only matters for an explicitly listed other origin. Exact origins,
# and only the methods and headers the web client actually sends.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Idempotency-Key"],
    expose_headers=["Retry-After", "X-Request-ID"],
)
# added last, so it is the outermost and times all of the above
app.add_middleware(RequestLogMiddleware)

app.include_router(auth.router)
app.include_router(markets.router)
app.include_router(stream.router)
app.include_router(ledger.router)
app.include_router(users.router)
app.include_router(intel.router)
app.include_router(status.router)


# Starlette's class, which FastAPI's extends: unknown routes raise it too
@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
    # exc.headers carries things like Retry-After on 429s
    return JSONResponse(
        status_code=exc.status_code, content={"error": exc.detail}, headers=exc.headers
    )


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception) -> JSONResponse:
    # Runs in Starlette's outermost error middleware: tracebacks, SQL and
    # driver messages go to the log only, never to the client.
    log.error("unhandled error on %s", route_of(request), exc_info=exc)
    await record_error(request, exc)
    return JSONResponse(
        status_code=500, content={"error": "Internal server error."},
        # sent past the request-log middleware, which adds this elsewhere
        headers={**dict(DEFAULTS), "X-Request-ID": request_id.get()},
    )


# SQLSTATEs that mean "this value cannot be stored or compared": a NUL byte or
# lone surrogate in text, an id past the column's range, broken JSON
_BAD_VALUE = {"22000", "22003", "22021", "22P02", "22P05"}


@app.exception_handler(DBAPIError)
async def database_error(request: Request, exc: DBAPIError) -> JSONResponse:
    """One rule for every route instead of a check per parameter."""
    if getattr(exc.orig, "sqlstate", None) in _BAD_VALUE:
        # not the driver's message: it quotes the value
        log.warning("rejected value on %s: SQLSTATE %s", route_of(request), exc.orig.sqlstate)
        return JSONResponse(status_code=400, content={"error": "Invalid request."})
    raise exc


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": "Invalid request."})
