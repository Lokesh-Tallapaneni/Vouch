"""The app's ASGI middleware, one module each. See app.main for the order."""

from app.middlewares.access_log import LoggingMiddleware
from app.middlewares.catch_all import CatchAllMiddleware
from app.middlewares.csp import CSPMiddleware
from app.middlewares.csrf import CSRFMiddleware
from app.middlewares.head import HeadAsGetMiddleware
from app.middlewares.proxy_fix import ProxyFix
from app.middlewares.rate_limit import RateLimitMiddleware, SlidingWindow
from app.middlewares.request_id import RequestIDMiddleware
from app.middlewares.security_headers import SecurityHeadersMiddleware

__all__ = [
    "CSPMiddleware",
    "CSRFMiddleware",
    "CatchAllMiddleware",
    "HeadAsGetMiddleware",
    "LoggingMiddleware",
    "ProxyFix",
    "RateLimitMiddleware",
    "RequestIDMiddleware",
    "SecurityHeadersMiddleware",
    "SlidingWindow",
]
