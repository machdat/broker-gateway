"""Observability tests: structured logs + Prometheus /metrics."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from broker_gateway.auth.models import (
    SCOPE_ADMIN_ALL,
    SCOPE_PORTFOLIO_READ,
    Token,
)
from broker_gateway.auth.store import InMemoryTokenStore, generate_token_value
from broker_gateway.cp.client import CPGatewayClient
from broker_gateway.cp.lifecycle import AuthLifecycle
from broker_gateway.main import create_app
from broker_gateway.metrics import BrokerGatewayMetrics


_ADMIN_VALUE = "obs-admin-token-aaaaaaaaaaaaaaaaa"


@pytest.fixture
def store() -> InMemoryTokenStore:
    s = InMemoryTokenStore()
    s.put(Token(value=_ADMIN_VALUE, caller_id="bootstrap-admin", scopes=[SCOPE_ADMIN_ALL]))
    return s


@pytest.fixture
async def cp_client(cp_gateway_mock) -> CPGatewayClient:
    client = CPGatewayClient(base_url=cp_gateway_mock.base_url)
    yield client
    await client.aclose()


@pytest.fixture
async def lifecycle(cp_client: CPGatewayClient) -> AuthLifecycle:
    lc = AuthLifecycle(cp_client, tickle_interval_s=10.0, reauth_max_retries=1, reauth_backoff_s=0.0)
    yield lc
    await lc.stop()


# ---- Metrics endpoint ----


async def test_metrics_endpoint_returns_prometheus_text(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
) -> None:
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    # Required families:
    assert "broker_gateway_requests_total" in body
    assert "broker_gateway_request_latency_seconds" in body
    assert "broker_gateway_session_age_seconds" in body
    assert "broker_gateway_subscription_count" in body
    assert "broker_gateway_throttle_extra_wait_seconds" in body
    assert "broker_gateway_pacing_violations_total" in body


async def test_requests_counter_increments(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
) -> None:
    metrics = BrokerGatewayMetrics()
    application = create_app(store=store, lifecycle=lifecycle, metrics=metrics)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            for _ in range(3):
                await ac.get("/v1/health")

    body = metrics.render().decode("utf-8")
    # At least 3 OK requests on /v1/health (200, scope=- because unauthenticated).
    health_lines = [
        ln for ln in body.splitlines()
        if ln.startswith("broker_gateway_requests_total{")
        and 'path="/v1/health"' in ln
        and 'status="200"' in ln
    ]
    assert health_lines, body
    # The value is the last number on the line.
    value = float(health_lines[0].rsplit(" ", 1)[-1])
    assert value >= 3.0


async def test_latency_histogram_populated(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
) -> None:
    metrics = BrokerGatewayMetrics()
    application = create_app(store=store, lifecycle=lifecycle, metrics=metrics)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            await ac.get("/v1/health")

    body = metrics.render().decode("utf-8")
    assert "broker_gateway_request_latency_seconds_bucket{" in body
    assert 'path="/v1/health"' in body


# ---- Auth information in the log + no token value ----


async def test_log_contains_caller_id_but_not_token_value(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    psm_token = generate_token_value()
    store.put(Token(value=psm_token, caller_id="psm", scopes=[SCOPE_PORTFOLIO_READ]))
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            await ac.get(
                "/v1/portfolio/U25235077",
                headers={"Authorization": f"Bearer {psm_token}"},
            )

    captured = capsys.readouterr().out
    # At least one line should contain http_request.
    request_lines = [ln for ln in captured.splitlines() if '"event": "http_request"' in ln]
    assert request_lines, captured

    # Check required fields:
    payload = json.loads(request_lines[-1])
    assert payload["event"] == "http_request"
    assert payload["caller_id"] == "psm"
    assert "portfolio:read" in payload["scopes"]
    assert payload["status"] == 200
    assert "latency_ms" in payload
    assert "request_id" in payload

    # The token value must NEVER show up in the log.
    assert psm_token not in captured


async def test_log_caller_id_none_when_unauthenticated(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            await ac.get("/v1/health")  # /v1/health ist offen

    captured = capsys.readouterr().out
    request_lines = [ln for ln in captured.splitlines() if '"event": "http_request"' in ln]
    assert request_lines
    payload = json.loads(request_lines[-1])
    assert payload["caller_id"] is None
    assert payload["scopes"] == []


async def test_response_has_request_id_header(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
) -> None:
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.get("/v1/health")
    assert "x-request-id" in response.headers
    assert len(response.headers["x-request-id"]) >= 16


# ---- Body logging (AP-05 card 2) ----


def _last_http_request_event(captured: str) -> dict:
    lines = [ln for ln in captured.splitlines() if '"event": "http_request"' in ln]
    assert lines, captured
    return json.loads(lines[-1])


async def test_body_logging_includes_response_body_for_json_path(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    """JSON path: response_body appears as a parsed structure, request_body
    stays None for a GET without a body."""
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.get("/v1/health")

    payload = _last_http_request_event(capsys.readouterr().out)
    assert payload["request_headers"] is not None
    assert payload["response_headers"] is not None
    assert payload["request_body"] is None
    assert payload["response_streaming"] is False
    assert payload["response_body"] == response.json()
    assert payload["response_body"]["status"] == "ok"


async def test_body_logging_includes_request_body_for_post(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    """POST with JSON body: request_body is logged 1:1 as a parsed structure."""
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.post(
                "/v1/auth/token",
                headers={"Authorization": f"Bearer {_ADMIN_VALUE}"},
                json={"caller_id": "psm-test", "scopes": [SCOPE_PORTFOLIO_READ]},
            )

    assert response.status_code == 201
    payload = _last_http_request_event(capsys.readouterr().out)
    assert payload["request_body"] == {
        "caller_id": "psm-test",
        "scopes": [SCOPE_PORTFOLIO_READ],
    }


async def test_body_logging_validation_error_path(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    """422 path: request_body is kept, response_body contains the error object."""
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.post(
                "/v1/auth/token",
                headers={"Authorization": f"Bearer {_ADMIN_VALUE}"},
                json={"caller_id": "psm-test", "scopes": ["does:not:exist"]},
            )

    assert response.status_code == 422
    payload = _last_http_request_event(capsys.readouterr().out)
    assert payload["status"] == 422
    assert payload["request_body"] == {
        "caller_id": "psm-test",
        "scopes": ["does:not:exist"],
    }
    assert isinstance(payload["response_body"], dict)
    assert "error" in payload["response_body"]


async def test_body_logging_never_leaks_authorization_header(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
) -> None:
    """Authorization, Cookie, X-API-Key, X-Auth-Token are filtered - also
    when the request comes with a bearer token."""
    psm_token = generate_token_value()
    store.put(Token(value=psm_token, caller_id="psm", scopes=[SCOPE_PORTFOLIO_READ]))
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            await ac.get(
                "/v1/portfolio/U25235077",
                headers={
                    "Authorization": f"Bearer {psm_token}",
                    "Cookie": "csrftoken=should-not-appear",
                    "X-API-Key": "leaked-key",
                    "X-Auth-Token": "leaked-auth",
                },
            )

    captured = capsys.readouterr().out
    payload = _last_http_request_event(captured)
    request_header_keys = {k.lower() for k in payload["request_headers"]}
    assert "authorization" not in request_header_keys
    assert "cookie" not in request_header_keys
    assert "x-api-key" not in request_header_keys
    assert "x-auth-token" not in request_header_keys

    # Belt and braces: no secret value shows up anywhere in the capsys output.
    assert psm_token not in captured
    assert "csrftoken" not in captured
    assert "leaked-key" not in captured
    assert "leaked-auth" not in captured


async def test_body_logging_disabled_via_env(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BG_LOG_INBOUND_BODIES=off drops body and header fields; metadata stays."""
    monkeypatch.setenv("BG_LOG_INBOUND_BODIES", "off")
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            await ac.get("/v1/health")

    payload = _last_http_request_event(capsys.readouterr().out)
    # Metadata must stay unchanged.
    for key in (
        "request_id", "method", "path", "status",
        "latency_ms", "caller_id", "scopes", "idempotency_key",
    ):
        assert key in payload, f"Metadaten-Feld {key} fehlt bei BODIES=off"
    # Body/header fields must NOT be in the event.
    for key in (
        "request_body", "request_headers",
        "response_body", "response_headers", "response_streaming",
    ):
        assert key not in payload, f"Feld {key} darf bei BODIES=off nicht erscheinen"


async def test_endpoint_still_receives_body_after_middleware_read(
    store: InMemoryTokenStore,
    lifecycle: AuthLifecycle,
    cp_gateway_mock,
) -> None:
    """Stream replacement: the downstream endpoint still reads the full body.
    Proof: POST /v1/auth/token creates successfully (201) - had the
    middleware read consumed the body, Pydantic would raise 422 because
    caller_id/scopes are required."""
    application = create_app(store=store, lifecycle=lifecycle)
    transport = httpx.ASGITransport(app=application)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        async with application.router.lifespan_context(application):
            response = await ac.post(
                "/v1/auth/token",
                headers={"Authorization": f"Bearer {_ADMIN_VALUE}"},
                json={"caller_id": "stream-replace-test", "scopes": [SCOPE_PORTFOLIO_READ]},
            )

    assert response.status_code == 201, (
        f"Endpunkt hat den Body nicht gesehen - Stream-Replacement defekt: {response.text}"
    )
    body = response.json()
    assert body["caller_id"] == "stream-replace-test"


async def test_sse_response_marked_as_streaming(
    capsys: pytest.CaptureFixture,
) -> None:
    """An SSE endpoint yields response_streaming=true and no response_body.

    Runs against a minimal FastAPI mock app with a generic text/event-stream
    endpoint. The test only checks that ObservabilityMiddleware marks a
    streaming response as such and buffers no body - any SSE source will do.
    """
    from fastapi import FastAPI
    from starlette.responses import StreamingResponse

    from broker_gateway.metrics import BrokerGatewayMetrics
    from broker_gateway.middleware.observability import ObservabilityMiddleware

    sse_app = FastAPI()
    sse_app.add_middleware(ObservabilityMiddleware, metrics=BrokerGatewayMetrics())

    @sse_app.get("/sse")
    async def sse() -> StreamingResponse:
        async def gen():
            yield b": ping\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    transport = httpx.ASGITransport(app=sse_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/sse")
        await response.aread()

    payload = _last_http_request_event(capsys.readouterr().out)
    assert payload["response_streaming"] is True
    assert payload["response_body"] is None
    assert "text/event-stream" in payload["response_headers"]["content-type"]


# ---- Session state as metrics (BRO-0169) ----


def _render_with_status(status) -> str:
    from types import SimpleNamespace

    from broker_gateway.metrics import make_live_collector

    metrics = BrokerGatewayMetrics()
    metrics.attach_live_collector(
        make_live_collector(
            lifecycle_snapshot=lambda: SimpleNamespace(auth_status=status, session_age_s=None),
            subscription_count=lambda: 0,
            throttle_metrics=lambda: {},
        )
    )
    return metrics.render().decode("utf-8")


def _sample(body: str, prefix: str) -> float:
    lines = [ln for ln in body.splitlines() if ln.startswith(prefix + " ")]
    assert len(lines) == 1, body
    return float(lines[0].rsplit(" ", 1)[-1])


@pytest.mark.parametrize(
    ("status", "expected"),
    [("ok", 1.0), ("tws_down", 0.0), ("session_lost", 0.0), ("reauth_pending", 0.0)],
)
def test_connected_gauge_follows_auth_status(status: str, expected: float) -> None:
    from broker_gateway.auth_status import AuthStatus

    body = _render_with_status(AuthStatus(status))

    assert _sample(body, "broker_gateway_connected") == expected


def test_auth_status_gauge_is_a_state_set() -> None:
    from broker_gateway.auth_status import AuthStatus

    body = _render_with_status(AuthStatus.TWS_DOWN)

    for value in AuthStatus:
        expected = 1.0 if value is AuthStatus.TWS_DOWN else 0.0
        assert _sample(body, f'broker_gateway_auth_status{{status="{value.value}"}}') == expected
