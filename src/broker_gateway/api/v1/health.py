"""GET /v1/health - liveness plus the IBKR session state, without a token.

The endpoint always answers HTTP 200 while the service process runs, so
liveness probes that only look at the status code keep working. Since
BRO-0169 the body also says whether the IBKR session is usable:

- ``status`` is ``"ok"`` only while the auth lifecycle reports
  ``auth_status == "ok"``; otherwise it is ``"degraded"``.
- ``connected`` mirrors ``/v1/status`` (``auth_status == "ok"``).
- ``auth_status`` is the raw lifecycle value (``ok``, ``tws_down``,
  ``session_lost`` ...).

Both session fields are ``null`` when no lifecycle is wired yet (an app
without lifespan, e.g. bare test clients); ``status`` is then
``"degraded"`` as well, because nothing vouches for the session.
"""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from broker_gateway import __version__
from broker_gateway.auth_status import AuthStatus

router = APIRouter(tags=["health"])

_logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"] = Field(
        description="ok only while the IBKR session is usable, else degraded"
    )
    version: str
    connected: bool | None = Field(
        default=None,
        description="True while auth_status is ok; null if no lifecycle is wired",
    )
    auth_status: str | None = Field(
        default=None,
        description="Raw lifecycle status (ok, tws_down, session_lost, ...)",
    )


def _session_state(request: Request) -> tuple[bool | None, str | None]:
    lifecycle = getattr(request.app.state, "cp_lifecycle", None)
    if lifecycle is None:
        return None, None
    try:
        status = AuthStatus(lifecycle.snapshot().auth_status)
    except Exception:  # noqa: BLE001 - health must never answer 500
        _logger.warning("health: lifecycle snapshot failed", exc_info=True)
        return None, None
    return status is AuthStatus.OK, status.value


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    connected, auth_status = _session_state(request)
    return HealthResponse(
        status="ok" if connected is True else "degraded",
        version=__version__,
        connected=connected,
        auth_status=auth_status,
    )
