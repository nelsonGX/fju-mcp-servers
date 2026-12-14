"""A shared-secret gate for the HTTP transport.

These servers return grades and other personal records, so the HTTP endpoint
refuses to start without a secret unless explicitly told otherwise.
"""

from __future__ import annotations

import hmac
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Receive, Scope, Send


class BearerGate:
    """Reject HTTP requests that lack `Authorization: Bearer <secret>`.

    A `?key=<secret>` query parameter is also accepted, for clients that can
    only be given a URL.
    """

    def __init__(self, app: ASGIApp, secret: str) -> None:
        if not secret:
            raise ValueError("BearerGate needs a non-empty secret")
        self.app = app
        self._secret = secret.encode()

    def _ok(self, candidate: str | None) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate.encode(), self._secret)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        if not self._ok(token):
            query = parse_qs(scope.get("query_string", b"").decode())
            key = (query.get("key") or [None])[0]
            if not self._ok(key):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)
