"""Answer HEAD wherever GET is answered.

FastAPI routes a HEAD request only to routes that list it, so without this
every page and probe answers HEAD with 405 -- which breaks uptime monitors and
link checkers that use HEAD. Here a HEAD request runs as a GET and the body is
dropped, so the status and headers (Content-Length included) are exactly the
GET's, as RFC 9110 section 9.3.2 asks.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class HeadAsGetMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "HEAD":
            await self.app(scope, receive, send)
            return

        async def send_without_body(message: Message) -> None:
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, send_without_body)
