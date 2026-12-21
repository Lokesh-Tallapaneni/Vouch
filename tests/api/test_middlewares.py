"""Behaviour of app.middlewares that the endpoint tests don't reach.

Each test drives the real stack from create_app(), so it also checks the
registration order in app.main, not just each class on its own.
"""

from __future__ import annotations

import pytest
from fastapi import Form
from fastapi.testclient import TestClient

from app.api.dependencies import get_graph
from app.main import create_app
from app.middlewares.proxy_fix import ProxyFix
from tests.support.fake_graph import FakeGraph

_LOGIN = {"email": "nobody@example.com", "password": "wrong"}


def test_an_unhandled_route_error_still_carries_the_security_headers() -> None:
    app = create_app()

    @app.get("/_test/boom", include_in_schema=False)
    async def _boom() -> None:
        raise RuntimeError("boom")

    with TestClient(app) as client:
        response = client.get("/_test/boom")
    assert response.status_code == 500
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src" in response.headers["content-security-policy"]
    assert response.json()["reference"] == response.headers["x-request-id"]


def test_an_error_inside_the_csrf_and_rate_limit_layers_is_dressed_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CatchAll sits outside CSRF and rate limiting, so their failures get the
    same 500 as a route's."""

    def _broken(*_args: object) -> None:
        raise RuntimeError("limiter state corrupted")

    monkeypatch.setattr("app.middlewares.rate_limit.RateLimitMiddleware._evaluate", _broken)
    with TestClient(create_app()) as client:
        response = client.get("/health")
    assert response.status_code == 500
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.json()["reference"] == response.headers["x-request-id"]


def test_a_form_post_may_carry_the_token_in_a_field_and_the_route_still_reads_it() -> None:
    """CSRFMiddleware reads the body to find the field; the route must still
    see the whole form afterwards."""
    app = create_app()

    @app.post("/_test/echo", include_in_schema=False)
    async def _echo(note: str = Form()) -> dict[str, str]:
        return {"note": note}

    with TestClient(app) as client:
        client.get("/health")
        token = client.cookies["csrf_token"]
        response = client.post("/_test/echo", data={"csrf_token": token, "note": "hello"})
        forged = client.post("/_test/echo", data={"csrf_token": "forged", "note": "hello"})
    assert response.status_code == 200
    assert response.json() == {"note": "hello"}
    assert forged.status_code == 403


def test_the_csrf_cookie_is_secure_over_https_and_not_over_http() -> None:
    def first_cookie(base_url: str, headers: dict[str, str] | None = None) -> str:
        # A fresh client each time: the cookie is minted only for a browser
        # that doesn't have one yet.
        with TestClient(create_app(), base_url=base_url) as client:
            return client.get("/health", headers=headers).headers["set-cookie"]

    assert "Secure" in first_cookie("https://testserver")
    assert "Secure" not in first_cookie("http://testserver")
    # Render terminates TLS; ProxyFix restores the https scheme.
    assert "Secure" in first_cookie("http://testserver", {"x-forwarded-proto": "https"})


def test_a_rejected_write_still_hands_out_a_token_to_retry_with() -> None:
    with TestClient(create_app()) as client:
        response = client.patch("/api/v1/people/me", json={"title": "Principal"})
    assert response.status_code == 403
    assert "csrf_token=" in response.headers["set-cookie"]


def test_a_rate_limited_response_says_when_to_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.time", lambda: 1_700_000_000.0)
    app = create_app()
    app.dependency_overrides[get_graph] = lambda: FakeGraph()
    with TestClient(app) as client:
        client.get("/health")
        headers = {"x-csrf-token": client.cookies["csrf_token"]}
        for _ in range(20):
            client.post("/api/v1/auth/login", json=_LOGIN, headers=headers)
        limited = client.post("/api/v1/auth/login", json=_LOGIN, headers=headers)
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.headers["x-ratelimit-remaining"] == "0"


def test_sign_in_attempts_do_not_spend_the_site_wide_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.time", lambda: 1_700_000_000.0)
    app = create_app()
    app.dependency_overrides[get_graph] = lambda: FakeGraph()
    with TestClient(app) as client:
        before = int(client.get("/health").headers["x-ratelimit-remaining"])
        headers = {"x-csrf-token": client.cookies["csrf_token"]}
        for _ in range(5):
            client.post("/api/v1/auth/login", json=_LOGIN, headers=headers)
        after = int(client.get("/health").headers["x-ratelimit-remaining"])
    assert after == before - 1  # only the second /health counted


@pytest.mark.asyncio
async def test_proxy_fix_ignores_the_client_controlled_forwarded_header() -> None:
    seen: dict[str, object] = {}

    async def app(scope: dict[str, object], receive: object, send: object) -> None:
        seen.update(scope)

    scope = {
        "type": "http",
        "scheme": "http",
        "client": ("10.0.0.1", 5000),
        "headers": [
            (b"forwarded", b"for=6.6.6.6;proto=https"),
            (b"x-forwarded-for", b"1.1.1.1, 203.0.113.7"),
        ],
    }
    await ProxyFix(app, x_for=1, x_proto=1)(scope, None, None)  # type: ignore[arg-type]
    assert seen["client"] == ("203.0.113.7", 5000)
    assert seen["scheme"] == "http"


def test_head_is_answered_wherever_get_is() -> None:
    with TestClient(create_app()) as client:
        get = client.get("/health")
        head = client.head("/health")
    assert head.status_code == get.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == get.headers["content-length"]


def test_a_rejected_registration_never_echoes_the_password_back() -> None:
    with TestClient(create_app()) as client:
        client.get("/health")
        response = client.post(
            "/api/v1/auth/register",
            json={"email": "a@b.com", "password": "short-pw", "person_id": "me"},
            headers={"x-csrf-token": client.cookies["csrf_token"]},
        )
    assert response.status_code == 422
    assert "short-pw" not in response.text
    assert all(set(error) <= {"type", "loc", "msg"} for error in response.json()["detail"])
