"""
HTTP security headers, request correlation IDs, and cookie-session CSRF Origin guard.

Every API response receives:
- X-Request-Id: echoed when valid ASCII correlation token, otherwise freshly minted UUID4.
- X-Content-Type-Options: nosniff
- X-Frame-Options: DENY
- Referrer-Policy: strict-origin-when-cross-origin
- Cache-Control: no-store (on API JSON endpoints unless a route sets its own, e.g. SSE)

For state-changing merchant endpoints authenticated by the session cookie, if the browser
sends an Origin header, it must match an allowed web origin.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp

from apps.api.security import SESSION_COOKIE

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class SecurityAndCorrelationMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, *, allowed_origins: Sequence[str]):
        super().__init__(app)
        self._allowed_origins = frozenset(o.rstrip("/") for o in allowed_origins)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming_id = request.headers.get("x-request-id", "").strip()
        request_id = incoming_id if _REQUEST_ID_RE.match(incoming_id) else str(uuid.uuid4())
        request.state.request_id = request_id

        if (
            request.method in _MUTATING_METHODS
            and request.url.path.startswith("/api/v1/merchant/")
            and SESSION_COOKIE in request.cookies
        ):
            origin = request.headers.get("origin", "").strip().rstrip("/")
            if origin and origin not in self._allowed_origins:
                resp: Response = JSONResponse(
                    {"detail": "Cross-origin state mutation denied"},
                    status_code=403,
                )
                self._apply_headers(request, resp, request_id)
                return resp

        response = await call_next(request)
        self._apply_headers(request, response, request_id)
        return response

    @staticmethod
    def _apply_headers(request: Request, response: Response, request_id: str) -> None:
        response.headers["X-Request-Id"] = request_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
