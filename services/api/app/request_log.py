"""One log line per request, an id that ties it to everything else the
request logged, and the last hour's response times and error rate.

A free host keeps no request log of its own, so this is it. Lines name the
route pattern, never the address: a URL can carry a trader's name. The id is
the edge's own (Render sends Rndr-Id, so its log explorer finds the same
request) and goes back to the caller as X-Request-ID.

The traffic window lives in this process: /api/status reads it to alert, the
hourly loop logs it, and a restart empties it. That suits the single-process
deployment; with several, the OpenTelemetry metrics are the ones to add up.
"""

import json
import logging
import re
import secrets
import time
from collections import Counter, deque
from contextvars import ContextVar
from typing import NamedTuple

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

log = logging.getLogger("meridian.request")

request_id: ContextVar[str] = ContextVar("request_id", default="-")
_EDGE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")

WINDOW_S = 3600.0
UNMATCHED = "unmatched"  # no such address
# probes would drown the visitors they stand in for
PROBES = frozenset({"/api/health", "/api/status"})
# these wait for a model or stay open: neither says the exchange is slow
AI_ROUTES = frozenset({"/api/markets/{slug}/brief", "/api/markets/{slug}/explain"})


def is_stream(route: str) -> bool:
    return route.endswith("/stream")


class Hit(NamedTuple):
    at: float
    method: str
    route: str
    status: int
    ms: float


_hits: deque[Hit] = deque(maxlen=20_000)
_model_calls: deque[tuple[float, bool]] = deque(maxlen=1_000)


def _asks_the_model(h: Hit) -> bool:
    return h.method == "POST" and h.route in AI_ROUTES


def reset_traffic() -> None:
    _hits.clear()
    _model_calls.clear()


def recent() -> list[Hit]:
    cutoff = time.monotonic() - WINDOW_S
    while _hits and _hits[0].at < cutoff:
        _hits.popleft()
    return list(_hits)


def p95(ms: list[float]) -> float:
    return sorted(ms)[int(0.95 * (len(ms) - 1))] if ms else 0.0


def traffic() -> dict[str, float]:
    """The last hour, without probes, streams, AI calls and addresses that
    don't exist: scanners send plenty, and they would dilute the shares."""
    hits = [h for h in recent() if h.route != UNMATCHED
            and not _asks_the_model(h) and not is_stream(h.route)]
    return {"requests": len(hits), "failed": sum(h.status >= 500 for h in hits),
            "p95Ms": round(p95([h.ms for h in hits]))}


def note_model_call(ok: bool) -> None:
    _model_calls.append((time.monotonic(), ok))


def model_calls() -> dict[str, int]:
    """The last hour's real attempts. Requests would mislead: a cached brief
    or a refused one never reached the provider."""
    cutoff = time.monotonic() - WINDOW_S
    calls = [ok for at, ok in _model_calls if at >= cutoff]
    return {"requests": len(calls), "failed": calls.count(False)}


def log_traffic() -> None:
    t = traffic()
    if not t["requests"]:
        return
    by_route: dict[str, list[float]] = {}
    for h in recent():
        if not is_stream(h.route):
            by_route.setdefault(f"{h.method} {h.route}", []).append(h.ms)
    slowest = sorted(((p95(ms), route) for route, ms in by_route.items()), reverse=True)[:3]
    failed = Counter(f"{h.method} {h.route}" for h in recent() if h.status >= 500).most_common(3)
    log.info("last hour: requests=%d failed=%d p95_ms=%d slowest=%s failing=%s",
             t["requests"], t["failed"], t["p95Ms"],
             ", ".join(f"{r} {ms:.0f}ms" for ms, r in slowest) or "none",
             ", ".join(f"{r} {n}x" for r, n in failed) or "none")


class RequestLogMiddleware:
    """Outermost. Pure ASGI, so streams pass through untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        edge = Headers(scope=scope).get("rndr-id", "") if settings.trust_proxy_headers else ""
        rid = edge if _EDGE_ID.fullmatch(edge) else secrets.token_hex(8)
        # not reset afterwards: the 500 handler runs outside this middleware
        # and logs the traceback under the same id. Each request has its own
        # task, so nothing leaks into the next one
        request_id.set(rid)
        status = 0

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = rid
            await send(message)

        start = time.monotonic()

        async def receive_upload() -> Message:
            """How long a visitor takes to send the body is their connection's
            speed, not ours: the clock starts again once it has arrived."""
            nonlocal start
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body"):
                start = time.monotonic()
            return message

        # only POST has a body here, and streams (GET) call receive to notice
        # that the visitor left
        upload = receive_upload if scope["method"] == "POST" else receive
        try:
            await self.app(scope, upload, send_with_id)
        except Exception:
            status = status or 500
            raise
        finally:
            ms = (time.monotonic() - start) * 1000
            # 499: the caller left before there was an answer
            self._note(scope, status or 499, ms)

    @staticmethod
    def _note(scope: Scope, status: int, ms: float) -> None:
        route = getattr(scope.get("route"), "path", UNMATCHED)
        probe = route in PROBES
        if not probe:
            _hits.append(Hit(time.monotonic(), scope["method"], route, status, ms))
        level = (logging.ERROR if status >= 500
                 else logging.DEBUG if probe else logging.INFO)
        log.log(level, "%s %s %d %.0fms", scope["method"], route, status, ms,
                extra={"fields": {"method": scope["method"], "route": route,
                                  "status": status, "ms": round(ms)}})


# ---------------------------------- format ----------------------------------


class _WithRequestId(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


# Postgres adds the values of the row it refused, which can be an email
_ROW_VALUES = re.compile(r"\nDETAIL:.*?(?=\n\[SQL:|\n\n(?:The above|During)|\Z)", re.DOTALL)


class TextFormatter(logging.Formatter):
    def formatException(self, ei) -> str:
        return _ROW_VALUES.sub("\nDETAIL: (left out)", super().formatException(ei))


class JsonFormatter(TextFormatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S") + f".{int(record.msecs):03d}Z",
            "level": record.levelname, "logger": record.name,
            "requestId": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False, default=str)


JsonFormatter.converter = time.gmtime


def setup_logging() -> None:
    """uvicorn configures only its own loggers; without this, every INFO line
    of ours (retention, lifecycle sweep, outbox health) is dropped, and the
    service log is the only monitoring a deploy without a collector has."""
    handler = logging.StreamHandler()
    handler.addFilter(_WithRequestId())
    handler.setFormatter(JsonFormatter() if settings.log_format == "json" else TextFormatter(
        "%(asctime)s %(levelname)s [%(name)s] [%(request_id)s] %(message)s"))
    logging.basicConfig(handlers=[handler])
    logging.getLogger("meridian").setLevel(logging.INFO)
    # one format for the whole process, and one line per request: ours, which
    # has the route, the time taken and the id, and leaves the address out
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    logging.getLogger("uvicorn.access").disabled = True
