"""Exception handlers.

One place turns a VouchError into a response, so adding a failure mode means
adding an exception class and nothing else. The internal message is logged; the
user sees ``user_message``, which by construction says what happened and what to
do next -- never a stack trace, a driver class name, or a Cypher fragment.

Registering on the base :class:`~app.core.exceptions.VouchError` catches every
subclass, including ones defined outside ``app.core.exceptions`` (an account
service, say): Starlette looks a handler up along the raised exception's MRO.

Three handlers are registered on the app: ``VouchError``, Starlette's
``HTTPException`` (which FastAPI's own subclasses and the router's 404/405
use) and ``RequestValidationError``. The fourth, for anything unexpected, is
``handle_unexpected_error``, which ``app.main`` installs through
``CatchAllMiddleware`` rather than as an ``Exception`` handler: Starlette runs
an ``Exception`` handler outside every middleware, where the response would
lose its request id and security headers.

Every response also carries ``reference``: the id ``RequestIDMiddleware``
already minted for the request, so a user hitting an error has something
short to quote when reporting it, and a log line can be traced back to the
exact request that triggered it.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from app.core.exceptions import VouchError
from app.core.logging import get_logger

log = get_logger("errors")

#: Headings for the HTML error page. A person needs to know whether the thing
#: they asked for is missing, whether they are allowed to see it, or whether
#: the app itself is having trouble -- three different next actions. 503 is
#: called out by name because on a free-tier instance it is the likeliest
#: failure and the one that fixes itself.
_HEADINGS: dict[int, str] = {
    401: "Sign in to continue",
    403: "That request was blocked",
    404: "Not found",
    409: "That already exists",
    422: "Check that form",
    503: "The database is unreachable",
}


def _error_body(detail: object, request: Request) -> dict[str, object]:
    """Shared shape for every error response: what happened, and what to quote.

    The reference is ``None`` rather than an ``AttributeError`` if
    ``RequestIDMiddleware`` was somehow never registered, so a misconfigured
    middleware stack degrades to no reference instead of a second, unrelated
    500 while handling the first one.
    """
    return {"detail": detail, "reference": _reference(request)}


def _reference(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def _wants_html(request: Request) -> bool:
    """True when this request came from a browser navigation.

    An error on ``/api/v1/...`` should stay JSON -- that is the contract a
    client is coding against. An error on a page a person clicked to should
    be a page. Without this split, a failing navigation renders the JSON
    body as plain text in the viewport, which is how "graceful error
    handling when the database is unreachable" turns into a wall of
    ``{"detail": ...}``.

    Decided on the ``Accept`` header rather than the path: htmx sends
    ``text/html`` too, so a fragment request correctly gets markup it can
    swap in, and a `fetch()` asking for JSON gets JSON from the same route.
    """
    return "text/html" in request.headers.get("accept", "")


def _render(request: Request, *, status: int, heading: str, message: object) -> Response:
    """One error, in whichever form the caller asked for.

    Imports the web layer's Jinja environment lazily. These handlers are
    registered app-wide (they serve ``/api/v1`` and the HTML pages alike),
    so reaching the templates is deliberate rather than a layering slip --
    but a module-level import would run at import time for API-only
    consumers too, and the lazy call keeps ``app.api`` importable without
    dragging templates in.
    """
    if not _wants_html(request):
        return JSONResponse(_error_body(message, request), status_code=status)

    from app.web.templating import templates

    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "current_account": None,
            "current_account_name": None,
            "heading": heading,
            "message": message,
            "reference": _reference(request),
        },
        status_code=status,
    )


async def handle_vouch_error(request: Request, exc: VouchError) -> Response:
    """Map a deliberate application error to its status code.

    Severity, not uniformity, decides the log level: a 404 is routine traffic
    and would just add noise at ``error`` level; a 5xx means something this
    application was supposed to prevent happened anyway, and needs the same
    attention an unhandled exception gets.
    """
    if exc.status_code >= 500:
        log.error("%s on %s: %s", type(exc).__name__, request.url.path, exc)
    else:
        log.info("%s on %s", type(exc).__name__, request.url.path)
    return _render(
        request,
        status=exc.status_code,
        heading=_HEADINGS.get(exc.status_code, "Something went wrong"),
        message=exc.user_message,
    )


async def handle_http_exception(request: Request, exc: HTTPException) -> Response:
    """Keep a framework exception's own status code, detail and headers.

    Covers ``require_account``'s deliberate 401, the router's 404 for an
    unknown path and 405 for a wrong method, so those get the app's error
    envelope (and, for a browser, the HTML error page) instead of
    Starlette's bare ``{"detail": ...}``.
    """
    if exc.status_code >= 500:
        log.error("%s on %s: %s", type(exc).__name__, request.url.path, exc.detail)
    else:
        log.info("%s on %s", type(exc).__name__, request.url.path)
    detail = exc.detail or "Error"
    if _wants_html(request):
        response = _render(
            request,
            status=exc.status_code,
            heading=_HEADINGS.get(exc.status_code, "Something went wrong"),
            message=detail,
        )
        response.headers.update(exc.headers or {})
        return response
    return JSONResponse(
        _error_body(detail, request), status_code=exc.status_code, headers=exc.headers
    )


async def handle_validation_error(request: Request, exc: RequestValidationError) -> Response:
    """A malformed request: 422 with the per-field list, always as JSON.

    The list is structured data a client codes against, so it stays JSON even
    for a browser. Each entry keeps only ``type``, ``loc`` and ``msg``:
    pydantic also attaches ``input``, the rejected value itself, which for a
    too-short password on ``/auth/register`` would send the password straight
    back in the response body.
    """
    log.info("%s on %s", type(exc).__name__, request.url.path)
    errors = [
        {key: error[key] for key in _VALIDATION_ERROR_KEYS if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(_error_body(jsonable_encoder(errors), request), status_code=422)


_VALIDATION_ERROR_KEYS = ("type", "loc", "msg")


async def handle_unexpected_error(request: Request, exc: Exception) -> Response:
    """Catch-all. Logs the real cause, tells the user nothing about internals.

    An unhandled exception reaching here is a bug, so it is logged with a full
    traceback -- but the response body must never carry it, because it would
    leak the schema, the driver version and the file layout. This handler is a
    safety net, not a place to be clever: the message is a fixed string, never
    the exception interpolated into the response.
    """
    log.exception("unhandled error on %s", request.url.path)
    return _render(
        request,
        status=500,
        heading="Something went wrong",
        message="Something went wrong on our side.",
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Wire the handlers onto the app. Call once, from create_app().

    The catch-all is not registered here: see the module docstring and
    ``app.main``.
    """
    app.add_exception_handler(VouchError, handle_vouch_error)  # type: ignore[arg-type]
    app.add_exception_handler(HTTPException, handle_http_exception)  # type: ignore[arg-type]
    app.add_exception_handler(
        RequestValidationError,
        handle_validation_error,  # type: ignore[arg-type]
    )
