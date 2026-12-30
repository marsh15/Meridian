# Meridian — single-machine production image (docs/deploy.md).
# One container runs both halves on the same loopback:
#   uvicorn app.main:app on 127.0.0.1:8393  (API + SSE)
#   Next standalone node server on 0.0.0.0:3000 (edge; /api/* rewrites to 8393)
# Kafka/Temporal are intentionally not part of this profile — the API runs
# SETTLEMENT_MODE=inline and SSE uses one shared pg LISTEN (single instance).
#
# The runtime base is node (the standalone web server needs it); the API's
# Python is a uv-managed CPython copied in at a fixed path so the venv's
# interpreter symlink and script shebangs stay valid.

# ---------- stage 1: workspace deps (pnpm, cached by lockfile) ----------
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS web-deps
WORKDIR /repo
RUN corepack enable
COPY pnpm-lock.yaml pnpm-workspace.yaml package.json ./
COPY apps/web/package.json apps/web/package.json
COPY packages/contracts/package.json packages/contracts/package.json
RUN pnpm install --frozen-lockfile --ignore-scripts

# ---------- stage 2: Next standalone build ----------
FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS web-build
WORKDIR /repo
RUN corepack enable
COPY --from=web-deps /repo ./
COPY apps/web apps/web
COPY packages/contracts packages/contracts
# The /api/* rewrite in next.config.ts is resolved here, at build time, and
# baked into the standalone server: MERIDIAN_API_URL is read now, not at
# container start. Unset, it targets the API loopback (127.0.0.1:8393) that
# the entrypoint binds, which is what this image needs
# The site's own address, for link previews on prerendered pages (Render passes
# service env vars as build args). Unset only means localhost in those tags.
ARG RENDER_EXTERNAL_URL=""
ARG CORS_ORIGINS=""
RUN pnpm --filter meridian-web exec next build

# ---------- stage 3: API venv (uv-managed python, final paths) ----------
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS api-deps
# pinned like every other tool in this file: release-phase migrations must
# not depend on whenever the image was last built
COPY --from=ghcr.io/astral-sh/uv:0.12.19@sha256:04d046b13e60d6bcec73cbc5e1cad25d680dea90c8573340950a0ac2d1aef424 /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_COMPILE_BYTECODE=1
# bytecode is compiled here, at build time: without it every cold start
# compiled ~2,000 dependency modules before uvicorn could bind, minutes on
# a 0.1-CPU free-tier box
RUN uv python install 3.13
WORKDIR /srv/api
COPY services/api/pyproject.toml services/api/uv.lock ./
RUN uv sync --frozen --no-dev --no-editable

# ---------- runtime ----------
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e
WORKDIR /srv

COPY --from=api-deps /opt/uv-python /opt/uv-python
COPY --from=api-deps /srv/api/.venv /srv/api/.venv
COPY services/api /srv/api
ENV PATH="/srv/api/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1
# the venv arrives precompiled (UV_COMPILE_BYTECODE above); the app's own
# modules get the same treatment
RUN python -m compileall -q /srv/api/app

# standalone preserves the workspace layout (tracing root = repo root):
# server.js lands at /srv/web/apps/web/server.js with the pnpm store at
# /srv/web/node_modules — keep it exactly as generated
COPY --from=web-build /repo/apps/web/.next/standalone /srv/web
COPY --from=web-build /repo/apps/web/.next/static /srv/web/apps/web/.next/static

COPY deploy/entrypoint.sh /srv/entrypoint.sh

# least privilege: both servers run as a dedicated non-root user (the
# entrypoint and children inherit it) that can read and execute /srv but
# not write it, so a compromised process can't rewrite the app's code,
# venv or bundle. Root keeps ownership; only Next's runtime cache (image
# optimizer, fetch cache) is writable.
# COPY keeps the checkout's modes, which a strict umask can make unreadable,
# so they are set here, but only on files that need it: a recursive chown or
# chmod stores a second copy of every file it visits, changed or not.
RUN groupadd -r app && useradd -r -g app -d /nonexistent -s /usr/sbin/nologin app \
 && find /srv /opt/uv-python \( ! -user root -o ! -group root \) -exec chown -h root:root {} + \
 && find /srv /opt/uv-python ! -type l \( \
      \( \( -type d -o -perm /111 \) ! -perm 755 \) -o \( ! -type d ! -perm /111 ! -perm 644 \) \
    \) -exec chmod u=rwX,go=rX {} + \
 && chmod 0755 /srv/entrypoint.sh \
 && mkdir -p /srv/web/apps/web/.next/cache \
 && chown app:app /srv/web/apps/web/.next/cache
USER app

# goes through the Next server's /api/* rewrite to the API loopback, so it
# proves both halves are actually serving. Same port the entrypoint binds:
# the platform's PORT when injected (Render: 10000), else 3000. The 10s
# timeout is for the probe's own node boot, ~5s at 0.1 CPU
HEALTHCHECK --interval=30s --timeout=10s --start-period=25s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:' + (process.env.PORT || 3000) + '/api/health').then(r => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"

EXPOSE 3000
ENTRYPOINT ["/srv/entrypoint.sh"]
