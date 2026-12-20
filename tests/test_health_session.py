"""GET /v1/health exposes the IBKR session state without a token (BRO-0169).

Before BRO-0169 the endpoint answered ``{"status": "ok"}`` even while the
TWS lifecycle reported ``tws_down``; consumers such as algotrade-backtest
could not see the outage without an admin token.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
from fastapi import FastAPI

from broker_gateway.api.v1.health import router as health_router
from broker_gateway.auth_status import AuthStatus
from broker_gateway.tws.lifecycle import TWSLifecycle, TWSLifecycleCpAdapter


def _tws_client(*, connected: bool, ready: bool, connect_raises: BaseException | None = None) -> MagicMock:
    client = MagicMock()
    client.is_connected = MagicMock(return_value=connected)
    client.connect = AsyncMock(side_effect=connect_raises) if connect_raises else AsyncMock()
    client.disconnect = AsyncMock()
    client.client_id = 7
    client._ib = SimpleNamespace(client=SimpleNamespace(isReady=lambda: ready))
    return client


def _app(lifecycle: object | None) -> FastAPI:
    app = FastAPI()
    app.include_router(health_router, prefix="/v1")
    if lifecycle is not None:
        app.state.cp_lifecycle = lifecycle
    return app


async def _get_health(app: FastAPI) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        return await ac.get("/v1/health")


async def test_health_does_not_report_tws_down_as_ok() -> None:
    tws = TWSLifecycle(
        _tws_client(connected=False, ready=False, connect_raises=ConnectionRefusedError()),
        max_connect_failures=1,
    )
    await tws.tick_once()
    assert tws.status is AuthStatus.TWS_DOWN

    response = await _get_health(_app(TWSLifecycleCpAdapter(tws)))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] != "ok"
    assert body["connected"] is False
    assert body["auth_status"] == "tws_down"


async def test_health_ok_while_session_is_ready() -> None:
    tws = TWSLifecycle(_tws_client(connected=True, ready=True))
    await tws.tick_once()
    assert tws.status is AuthStatus.OK

    body = (await _get_health(_app(TWSLifecycleCpAdapter(tws)))).json()

    assert body["status"] == "ok"
    assert body["connected"] is True
    assert body["auth_status"] == "ok"


async def test_health_reports_session_lost_as_degraded() -> None:
    # Listener open, API handshake not ready (typical during an IBC restart).
    tws = TWSLifecycle(_tws_client(connected=True, ready=False))
    await tws.tick_once()
    assert tws.status is AuthStatus.SESSION_LOST

    body = (await _get_health(_app(TWSLifecycleCpAdapter(tws)))).json()

    assert body["status"] == "degraded"
    assert body["connected"] is False
    assert body["auth_status"] == "session_lost"


async def test_health_survives_a_failing_snapshot() -> None:
    broken = MagicMock()
    broken.snapshot = MagicMock(side_effect=RuntimeError("boom"))

    response = await _get_health(_app(broken))

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["connected"] is None
    assert response.json()["auth_status"] is None


async def test_health_rejects_unknown_auth_status_without_500() -> None:
    odd = MagicMock()
    odd.snapshot = MagicMock(return_value=SimpleNamespace(auth_status="not-a-status"))

    response = await _get_health(_app(odd))

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["auth_status"] is None


async def test_health_without_lifecycle_logs_no_snapshot_warning(caplog) -> None:
    # No lifecycle is the normal state of an app without lifespan, not a
    # failure: it must not show up as a failed snapshot in the log.
    caplog.set_level("WARNING", logger="broker_gateway.api.v1.health")

    body = (await _get_health(_app(None))).json()

    assert body["connected"] is None
    assert not [r for r in caplog.records if "snapshot failed" in r.getMessage()]
