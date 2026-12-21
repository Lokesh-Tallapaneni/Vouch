"""Turn an unhandled exception into the app's own 500 response.

Starlette's built-in fallback sits outside every middleware, so a 500 from
there carries no request id and no security headers. This sits inside the
header-adding middleware and outside CSRF, rate limiting and the routes, so an
exception raised in any of those still gets a fully dressed response.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ErrorHandler = Callable[[Request, Exception], Awaitable[Response]]


class CatchAllMiddleware:
    def __init__(self, app: ASGIApp, *, handler: ErrorHandler) -> None:
        self.app = app
        self.handler = handler

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_tracking(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_tracking)
        except Exception as exc:
            if started:
                # Headers are already on the wire; all we can do is let the
                # server close the connection.
                raise
            response = await self.handler(Request(scope, receive), exc)
            await response(scope, receive, send)
