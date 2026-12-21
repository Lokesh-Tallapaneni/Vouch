"""Double-submit-cookie CSRF protection.

Every response to a browser that has no ``csrf_token`` cookie yet mints one.
A request with an unsafe method must echo that cookie's value back, either in
the ``X-CSRF-Token`` header (htmx and fetch, via static/js/csrf.js) or in a
``csrf_token`` form field (the plain HTML forms). A cross-site page can make
the browser send the cookie but cannot read it, so it cannot echo it.

The cookie is readable by script on purpose -- that is how csrf.js echoes it
-- and is not a credential. It is marked Secure whenever the request arrived
over https, which behind Render is decided by ProxyFix's corrected scheme.

Reading a form field means consuming the request body here. The buffered
body is replayed to the route, so the handler still sees the whole form.
"""

from __future__ import annotations

import secrets

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request, cookie_parser
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COOKIE_NAME = "csrf_token"
HEADER_NAME = "x-csrf-token"
FORM_FIELD = "csrf_token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


def _matches(candidate: object, expected: str) -> bool:
    return isinstance(candidate, str) and secrets.compare_digest(candidate, expected)


async def _buffer_body(receive: Receive) -> list[Message]:
    """Read the request body to the end, keeping every message for replay."""
    messages = []
    while True:
        message = await receive()
        messages.append(message)
        if message["type"] != "http.request" or not message.get("more_body", False):
            return messages


def _replaying(messages: list[Message], receive: Receive) -> Receive:
    """A receive callable that hands back ``messages`` first, then the real one."""
    pending = list(messages)

    async def replay() -> Message:
        return pending.pop(0) if pending else await receive()

    return replay


class CSRFMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        cookie = cookie_parser(headers.get("cookie", "")).get(COOKIE_NAME)
        if not cookie:
            send = self._minting_cookie(scope, send)

        if scope["method"] not in SAFE_METHODS:
            if not cookie:
                await self._reject(scope, receive, send, "CSRF cookie missing")
                return
            if not _matches(headers.get(HEADER_NAME), cookie):
                if not headers.get("content-type", "").startswith(_FORM_TYPES):
                    await self._reject(scope, receive, send, "CSRF token mismatch")
                    return
                messages = await _buffer_body(receive)
                form = await Request(scope, _replaying(messages, receive)).form()
                try:
                    submitted = form.get(FORM_FIELD)
                finally:
                    await form.close()
                receive = _replaying(messages, receive)  # the route reads the body again
                if not _matches(submitted, cookie):
                    await self._reject(scope, receive, send, "CSRF token mismatch")
                    return

        await self.app(scope, receive, send)

    @staticmethod
    def _minting_cookie(scope: Scope, send: Send) -> Send:
        """Wrap ``send`` so the response sets a fresh token cookie."""
        secure = "; Secure" if scope.get("scheme") == "https" else ""
        set_cookie = f"{COOKIE_NAME}={secrets.token_urlsafe(32)}; Path=/; SameSite=Lax{secure}"

        async def send_with_cookie(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).append("set-cookie", set_cookie)
            await send(message)

        return send_with_cookie

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send, detail: str) -> None:
        reference = scope.get("state", {}).get("request_id")
        response = JSONResponse({"detail": detail, "reference": reference}, status_code=403)
        await response(scope, receive, send)
