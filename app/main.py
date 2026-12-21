"""Application factory.

Wiring only. This module composes settings, lifespan and routers into an app
and does nothing else -- no configuration is read at import time and no
connection pool is built, so importing ``app.main`` is always cheap and always
safe. That is why ``create_app()`` is a factory rather than a module-level
singleton: every test import and every ``--help`` would otherwise need a
configured, reachable database.

Route surface:

    /health, /ready      unversioned operational probes (app.api.health)
    /api/v1/...          versioned JSON API           (app.api.v1)
    /                    server-rendered pages        (app.web)
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from app.api import health
from app.api.docs import register_docs_routes
from app.api.errors import handle_unexpected_error, register_exception_handlers
from app.api.v1 import router as v1
from app.core.lifespan import lifespan
from app.middlewares import (
    CatchAllMiddleware,
    CSPMiddleware,
    CSRFMiddleware,
    HeadAsGetMiddleware,
    LoggingMiddleware,
    ProxyFix,
    RateLimitMiddleware,
    RequestIDMiddleware,
    SecurityHeadersMiddleware,
    SlidingWindow,
)
from app.web import router as web
from app.web.static_files import CachedStaticFiles

APP_TITLE = "Vouch"
APP_VERSION = "0.1.0"
APP_DESCRIPTION = "A referral-path finder over a professional network, backed by CognoDB."

BASE_DIR = Path(__file__).resolve().parent


def create_app() -> FastAPI:
    """Build and wire the application."""
    app = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        description=APP_DESCRIPTION,
        lifespan=lifespan,
        # FastAPI's own /docs and /redoc load Swagger UI and ReDoc from a CDN
        # and bootstrap with inline script, all blocked by this app's CSP
        # (script-src 'self'). register_docs_routes below serves same-origin
        # replacements backed by vendored assets; /openapi.json stays.
        docs_url=None,
        redoc_url=None,
    )

    app.include_router(health.router)
    app.include_router(v1.router)
    app.include_router(web.router)
    register_exception_handlers(app)
    register_docs_routes(app)

    # Raises at startup if the directory is missing, rather than letting every
    # asset 404 until someone opens a page.
    app.mount("/static", CachedStaticFiles(directory=BASE_DIR / "static"), name="static")

    # Middleware order. Starlette makes the *last* middleware added the
    # outermost, so these are added innermost first. A request passes through
    # them in the reverse of the order below:
    #
    #   ProxyFix -> RequestID -> Logging -> SecurityHeaders -> CSP
    #     -> CatchAll -> CSRF -> RateLimit -> HeadAsGet -> routes
    #
    # CatchAll sits inside everything that adds headers or ids, so a 500 from
    # CSRF, rate limiting or a route still carries both.

    # Innermost: every layer above still sees the real HEAD method.
    app.add_middleware(HeadAsGetMiddleware)

    # A generous site-wide backstop plus a tight limit on sign-in, the one
    # endpoint where unlimited attempts are worth something to an attacker.
    app.add_middleware(
        RateLimitMiddleware,
        strategy=SlidingWindow(limit=300, window=60),
        overrides={f"{v1.API_V1_PREFIX}/auth/login": SlidingWindow(limit=20, window=60)},
    )
    # Protects every write: PATCH /api/v1/people/me and the HTML forms.
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(CatchAllMiddleware, handler=handle_unexpected_error)
    # htmx and the webfonts are vendored, so no external host appears here.
    app.add_middleware(
        CSPMiddleware,
        policy={
            "default-src": "'self'",
            "script-src": "'self'",
            "style-src": "'self'",
            "img-src": ["'self'", "data:"],
        },
    )
    # One year. Inert over plain HTTP, so local development is unaffected.
    app.add_middleware(SecurityHeadersMiddleware, hsts_max_age=31536000)
    app.add_middleware(LoggingMiddleware)
    app.add_middleware(RequestIDMiddleware)
    # Outermost, so everything inside sees the real client address and
    # scheme. Render terminates TLS and adds exactly one hop; trusting more
    # than one would let a caller choose their own rate-limit bucket by
    # forging X-Forwarded-For.
    app.add_middleware(ProxyFix, x_for=1, x_proto=1)

    return app


app = create_app()
