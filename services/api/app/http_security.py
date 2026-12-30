"""Response headers every API response carries unless the route set them.

Pure ASGI (not BaseHTTPMiddleware) so SSE streams pass through untouched
and client disconnects still cancel the stream task.

Cache-Control defaults to no-store: most responses depend on the session
cookie (me, portfolio, orders), and a shared cache or the browser's
back/forward cache must never replay one viewer's data to another. Routes
that want caching set their own header (the SSE stream sets no-cache).
"""

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

DEFAULTS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
)


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in DEFAULTS:
                    if name not in headers:
                        headers[name] = value
            await send(message)

        if scope["method"] == "POST":
            headers = Headers(scope=scope)
            media = headers.get("content-type", "").partition(";")[0].strip().lower()
            if (media or "origin" in headers or "sec-fetch-site" in headers) and (
                media != "application/json"
            ):
                response = JSONResponse({"error": "Use application/json."}, status_code=415)
                await response(scope, receive, send_with_headers)
                return

            # Enforce the cap before FastAPI parses JSON, even without Content-Length.
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > settings.max_request_bytes:
                    response = JSONResponse({"error": "Request too large."}, status_code=413)
                    await response(scope, receive, send_with_headers)
                    return
                body.extend(chunk)
                if not message.get("more_body"):
                    break

            original_receive = receive
            pending = True

            async def replay() -> Message:
                nonlocal pending
                if pending:
                    pending = False
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await original_receive()

            receive = replay
        await self.app(scope, receive, send_with_headers)
