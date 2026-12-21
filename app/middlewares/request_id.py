"""Give every request an id, expose it as ``request.state.request_id`` and
return it in ``X-Request-ID``.

Error responses quote the same id as ``reference`` (app.api.errors), so a
user reporting a failure has something short to quote that matches a log
line. An inbound ``X-Request-ID`` is reused only when it looks like an id --
a bounded run of safe characters -- so a caller cannot push arbitrary text
into the logs through it.
"""

from __future__ import annotations

import re
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER_NAME = "X-Request-ID"
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


class RequestIDMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = Headers(scope=scope).get(HEADER_NAME)
        request_id = inbound if inbound and _SAFE_ID.fullmatch(inbound) else str(uuid.uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[HEADER_NAME] = request_id
            await send(message)

        await self.app(scope, receive, send_with_id)
