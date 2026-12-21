"""L1 paper_readonly: auth and health smoke tests (AP-08 K1).

When these three tests pass, the paper stack is deployed correctly, the
session is alive and the account ID belongs to the paper universe (DU
prefix or whitelist).
"""
from __future__ import annotations

import pytest

from tests_paper._dsl.safety import assert_paper_account


pytestmark = pytest.mark.paper_readonly


async def test_internal_health_returns_authenticated(
    paper_http_client,
) -> None:
    response = await paper_http_client.get("/v1/internal/health")
    assert response.status_code == 200
    body = response.json()
    # Live schema (verified against broker-gateway-paper 1.23.0):
    # auth_status instead of session_status, session_age_s instead of _seconds.
    assert body.get("auth_status") == "ok"
    assert body.get("cp_reachable") is True
    assert body.get("accounts_initialized") is True
    session_age = body.get("session_age_s")
    if session_age is not None:
        assert float(session_age) >= 0.0


async def test_internal_health_account_id_is_paper(
    paper_account_id,
) -> None:
    """internal/health has no account_id field at the moment; the DU
    whitelist is checked against the ``BG_PAPER_ACCOUNT_ID`` env fixture
    instead (the same source the DSL layer uses)."""
    assert_paper_account(paper_account_id)


async def test_public_health_no_auth_needed(paper_base_url) -> None:
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(base_url=paper_base_url, timeout=10.0) as c:
        response = await c.get("/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body.get("status") == "ok"
    assert "version" in body
    # BRO-0169: session state without a token, ok only while usable.
    assert body.get("connected") is True
    assert body.get("auth_status") == "ok"
