from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _normalize_ssl_params(dsn: str) -> str:
    """libpq-style `sslmode=` / Aiven's `ssl-mode=` → asyncpg's `ssl=`.

    asyncpg (via SQLAlchemy) rejects the libpq spellings as unknown connect
    kwargs, so a provider URI pasted as-is must be rewritten. Only the query
    string is touched; an explicit `ssl=` wins over a libpq spelling."""
    parts = urlsplit(dsn)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    explicit = any(k == "ssl" for k, _ in pairs)
    out: list[tuple[str, str]] = []
    for k, v in pairs:
        if k in ("sslmode", "ssl-mode"):
            if explicit:
                continue
            k = "ssl"
        out.append((k, v))
    if (parts.hostname or "").lower().rstrip(".").endswith(".aivencloud.com"):
        # Both SQLAlchemy and direct asyncpg connections use this DSN.
        # asyncpg reads the project CA from PGSSLROOTCERT.
        out = [(k, v) for k, v in out if k != "ssl"]
        out.append(("ssl", "verify-full"))
    return urlunsplit(parts._replace(query=urlencode(out, safe="/:@")))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    database_url: str = "postgresql+asyncpg://meridian:meridian@localhost:5434/meridian"

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_dsn(cls, v: str) -> str:
        # platforms hand out postgres:// or postgresql:// DSNs (Aiven, Heroku,
        # Render); the engine wants the asyncpg dialect
        if not isinstance(v, str):
            return v
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+asyncpg://" + v[len("postgresql://"):]
        return _normalize_ssl_params(v)

    # Connections this process may hold, plus one for live prices. Two
    # releases overlap during a deploy, so twice the sum must fit the server's
    # limit (Aiven's free plan: 20, a few of them reserved).
    db_pool_size: int = 10
    db_max_overflow: int = 5
    # what the plan includes; /api/status alerts at 80%. 0 = no limit.
    database_size_limit_mb: int = 0
    # "json": one object per line, for a log service that can filter fields
    log_format: Literal["text", "json"] = "text"

    session_cookie: str = "meridian_session"
    session_max_age: int = 60 * 60 * 24 * 30
    # prod: COOKIE_SECURE=true so the session cookie only travels over HTTPS
    cookie_secure: bool = False
    start_balance_cents: int = 100_000
    # prod: CORS_ORIGINS=https://your-deployed-origin (comma-separated).
    # Exact origins only: scheme://host[:port], never "*" (credentials ride
    # along) and never a path.
    cors_origins: str = "http://localhost:3001"

    @field_validator("cors_origins")
    @classmethod
    def _exact_origins(cls, v: str) -> str:
        for origin in (o.strip() for o in v.split(",")):
            if not origin:
                continue
            parts = urlsplit(origin)
            if (parts.scheme not in ("http", "https") or not parts.hostname
                    or parts.path not in ("", "/") or parts.query or parts.fragment
                    or parts.username or parts.password or "*" in origin):
                raise ValueError(f"CORS_ORIGINS entry is not an exact origin: {origin!r}")
        return v

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]

    # OpenAPI schema + Swagger/ReDoc UIs. Off unless asked for (dev.sh does).
    expose_api_docs: bool = False
    # event backbone (relay + consumers are separate processes; the API
    # itself never touches Kafka — see docs/failure-model.md)
    kafka_bootstrap_servers: str = "localhost:9092"
    # durable market-lifecycle workflows (ROADMAP phase 3). The API only
    # contacts Temporal to request resolution; the worker owns execution.
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "meridian-lifecycle"
    # "temporal": the API signals the workflow and settlement runs in the
    # worker. "inline": settlement runs in the request (tests, no worker).
    settlement_mode: str = "temporal"
    # Redis (phase 5): rate limiting, hot-market cache, SSE tick fan-out.
    # Empty string disables all three — every consumer of this fails open,
    # so a deploy without Redis keeps working (stream falls back to
    # per-client pg LISTEN).
    redis_url: str = "redis://localhost:6399/0"
    cache_ttl_seconds: float = 2.0
    auth_requests_per_minute: int = 10
    orders_per_minute: int = 30
    market_creates_per_hour: int = 10
    market_reports_per_hour: int = 10
    # account resets sell back positions and mint the difference — keep the
    # endpoint from being hammered
    account_resets_per_hour: int = 5
    # reconciliation is three full-table ledger aggregates
    reconcile_requests_per_minute: int = 10
    # Trust X-Forwarded-For for rate limiting only when every request arrives
    # through a proxy we control that appends to it (Render's does).
    # Otherwise any client could spoof a fresh IP per request.
    trust_proxy_headers: bool = False
    # How many proxies in front of us append to X-Forwarded-For. The client
    # IP is the Nth entry from the RIGHT (entries further left are
    # client-supplied and spoofable). 1 = a single trusted proxy/load balancer.
    trusted_proxy_hops: int = 1
    # OTLP endpoint (compose publishes the collector on host port 4319) —
    # empty disables telemetry
    otlp_endpoint: str = ""
    # Intelligence layer (phase 6, ADR 0010): OpenAI-compatible chat
    # endpoint. Point at Ollama (http://localhost:11434/v1) for a free
    # local model, or any hosted API via base URL + key. Empty = off.
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "qwen3:1.7b"
    # the whole model step, retry included. Must stay under the web proxy's
    # limit (apps/web/next.config.ts), or the browser gives up first
    llm_timeout_s: float = 60.0
    intel_cache_hours: float = 12.0
    intel_requests_per_hour: int = 6
    intel_global_per_hour: int = 60
    # the spending bound with a hosted model: generations per rolling day,
    # counted in the database so a restart can't reset it
    intel_global_per_day: int = 200
    max_sse_streams: int = 100
    max_request_bytes: int = 65536
    aggregate_reads_per_minute: int = 60
    # outbox_events retention: published rows older than this are deleted in
    # batches (by the relay, or the API's own cleanup task when no relay runs)
    outbox_retention_days: float = 7.0
    outbox_cleanup_batch: int = 1000
    # the hourly outbox health line becomes a WARNING at this many rows
    outbox_warn_rows: int = 100_000
    # rows never published (no relay deployed) older than this are dropped by
    # the API cleanup task only; 0 disables. Keep it well above any relay outage.
    outbox_unpublished_retention_days: float = 0.0
    # periodic cleanup inside the API process (Render runs no relay); safe to
    # leave on with a relay too — both only delete already-published rows
    outbox_cleanup_enabled: bool = True
    # superseded by RETENTION_INTERVAL_S (one loop runs every policy); still
    # accepted so an existing .env that sets it keeps loading
    outbox_cleanup_interval_s: float = 3600.0
    # Retention (app/retention.py, docs/database-operations.md). One loop in
    # the API process runs every policy at this interval.
    retention_interval_s: float = 3600.0
    # Market lifecycle sweep (app/market_lifecycle.py): closes due markets
    # when no Temporal worker owns the timer (inline mode) and cancels
    # markets left unresolved this long after closing, refunding traders'
    # cost basis (docs/market-lifecycle.md).
    lifecycle_sweep_interval_s: float = 60.0
    market_abandon_after_days: float = 7.0
    retention_batch: int = 1000
    # AI briefs/explanations: only rows inside intel_cache_hours are read;
    # older ones are kept this long for debugging, then deleted
    intel_artifact_retention_days: float = 30.0
    # order idempotency keys: the replay window promised to clients
    idempotency_retention_hours: float = 168.0

    @field_validator("idempotency_retention_hours")
    @classmethod
    def _replay_window(cls, v: float) -> float:
        if v < 24:
            raise ValueError("IDEMPOTENCY_RETENTION_HOURS must be at least 24")
        return v

    @field_validator("market_abandon_after_days")
    @classmethod
    def _abandon_window(cls, v: float) -> float:
        if v < 1:
            raise ValueError("MARKET_ABANDON_AFTER_DAYS must be at least 1")
        return v

    @field_validator("llm_timeout_s")
    @classmethod
    def _llm_timeout(cls, v: float) -> float:
        if not 0 < v <= 240:
            raise ValueError("LLM_TIMEOUT_S must be between 0 and 240")
        return v

    @field_validator("retention_batch")
    @classmethod
    def _batch(cls, v: int) -> int:
        if not 1 <= v <= 10_000:
            raise ValueError("RETENTION_BATCH must be between 1 and 10000")
        return v

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url)

    @property
    def asyncpg_dsn(self) -> str:
        # raw asyncpg parses `sslmode=` in the DSN query; the SQLAlchemy
        # dialect form (`ssl=`) it would reject as a server param
        return self.database_url.replace("+asyncpg", "").replace("ssl=", "sslmode=")


settings = Settings()

CATEGORIES = [
    "Politics", "Economics", "Crypto", "Tech", "Science", "Culture", "Sports", "Weather",
]
