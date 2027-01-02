"""Unit-Tests fuer tests_paper/_dsl/* (AP-07 K3-K5).

Laufen in der Standard-tests/-Suite (kein Paper-Stack noetig), pruefen
nur die Pure-Python-Logik der DSL-Layer.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests_paper._dsl.assertions import (
    assert_money_close,
    assert_order_status_in,
    assert_side_valid,
)
from tests_paper._dsl.safety import (
    PaperSafetyError,
    assert_paper_account,
    assert_within_paper_limits,
)
from tests_paper._dsl.symbols import CONID_SAP


# ---------------------------------------------------------------------------
# safety.assert_paper_account
# ---------------------------------------------------------------------------


def test_assert_paper_account_accepts_du_prefix() -> None:
    assert assert_paper_account("DU1234567") == "DU1234567"
    assert assert_paper_account("  du1234567  ") == "du1234567"


def test_assert_paper_account_rejects_live_account() -> None:
    with pytest.raises(PaperSafetyError, match="DU-Praefix"):
        assert_paper_account("U25235077")


def test_assert_paper_account_rejects_empty() -> None:
    with pytest.raises(PaperSafetyError, match="nicht gesetzt"):
        assert_paper_account(None)
    with pytest.raises(PaperSafetyError, match="nicht gesetzt"):
        assert_paper_account("")


# ---------------------------------------------------------------------------
# safety.assert_within_paper_limits
# ---------------------------------------------------------------------------


def test_within_limits_default_ok() -> None:
    # Default: 1.00 USD pro Order, 10.00 USD kumulativ.
    assert_within_paper_limits(
        notional_usd=Decimal("0.50"),
        cumulative_notional_usd=Decimal("0.50"),
    )


def test_within_limits_per_order_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default-Per-Order-Limit ist 500 USD - darum eine grossere Order
    # fuer den Verletzungs-Test.
    monkeypatch.delenv("BG_PAPER_MAX_NOTIONAL_USD", raising=False)
    with pytest.raises(PaperSafetyError, match="Per-Order"):
        assert_within_paper_limits(
            notional_usd=Decimal("600.00"),
            cumulative_notional_usd=Decimal("600.00"),
        )


def test_within_limits_total_violation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BG_PAPER_MAX_NOTIONAL_TOTAL_USD", raising=False)
    with pytest.raises(PaperSafetyError, match="Test-Limit"):
        assert_within_paper_limits(
            notional_usd=Decimal("0.50"),
            cumulative_notional_usd=Decimal("100.00"),
        )


def test_within_limits_env_override_lifts_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BG_PAPER_MAX_NOTIONAL_USD", "100")
    monkeypatch.setenv("BG_PAPER_MAX_NOTIONAL_TOTAL_USD", "1000")
    # Keine Exception erwartet.
    assert_within_paper_limits(
        notional_usd=Decimal("50"),
        cumulative_notional_usd=Decimal("500"),
    )


# ---------------------------------------------------------------------------
# assertions.assert_money_close
# ---------------------------------------------------------------------------


def test_money_close_within_tolerance() -> None:
    assert_money_close(Decimal("100.005"), Decimal("100.00"))
    assert_money_close("100.01", 100)


def test_money_close_outside_tolerance_fails() -> None:
    with pytest.raises(AssertionError, match="Delta"):
        assert_money_close(Decimal("100.50"), Decimal("100.00"))


def test_money_close_none_fails() -> None:
    with pytest.raises(AssertionError, match="None"):
        assert_money_close(None, "100.00")


# ---------------------------------------------------------------------------
# assertions.assert_order_status_in
# ---------------------------------------------------------------------------


def test_order_status_in_accepts_match() -> None:
    assert_order_status_in("filled", ["FILLED", "cancelled"])


def test_order_status_in_rejects_mismatch() -> None:
    with pytest.raises(AssertionError, match="rejected"):
        assert_order_status_in("rejected", ["filled", "cancelled"])


def test_order_status_in_rejects_none() -> None:
    with pytest.raises(AssertionError, match="None"):
        assert_order_status_in(None, ["filled"])


# ---------------------------------------------------------------------------
# assertions.assert_side_valid
# ---------------------------------------------------------------------------


def test_side_valid_buy_sell() -> None:
    assert_side_valid("BUY")
    assert_side_valid("sell")


def test_side_valid_rejects_other() -> None:
    with pytest.raises(AssertionError, match="BUY"):
        assert_side_valid("HOLD")
    with pytest.raises(AssertionError, match="leer"):
        assert_side_valid(None)


# ---------------------------------------------------------------------------
# actions.PaperActions Konstruktor + Notional-Tracking (Smoke)
# ---------------------------------------------------------------------------


def test_paper_actions_rejects_live_account_at_init() -> None:
    from tests_paper._dsl.actions import PaperActions  # noqa: PLC0415

    class _DummyClient:
        async def post(self, *a, **k):  # pragma: no cover
            return None

    with pytest.raises(PaperSafetyError, match="DU-Praefix"):
        PaperActions(client=_DummyClient(), account_id="U25235077")  # type: ignore[arg-type]


def test_paper_actions_accepts_du_account_at_init() -> None:
    from tests_paper._dsl.actions import PaperActions  # noqa: PLC0415

    class _DummyClient:
        pass

    actions = PaperActions(
        client=_DummyClient(), account_id="DU1234567"  # type: ignore[arg-type]
    )
    assert actions.account_id == "DU1234567"
    assert actions.cumulative_notional_usd == Decimal("0")


# ---------------------------------------------------------------------------
# symbols.CONID_SAP - held against the recorded instrument search (BRO-0180)
# ---------------------------------------------------------------------------

_SAP_SEARCH_RECORDING = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "recorded"
    / "live"
    / "iserver_secdef_search__GET__7e0c1d60_01.json"
)
"""Live recording of ``GET /iserver/secdef/search?symbol=SAP`` (IBKR, 2026-04-28)."""


def _recorded_sap_search_hits() -> list[dict[str, Any]]:
    """Hits of the recorded search, without a network round trip."""
    envelope = json.loads(_SAP_SEARCH_RECORDING.read_text(encoding="utf-8"))
    # The recording really is the answer to the search term behind CONID_SAP.
    assert envelope["request"]["query"] == {"symbol": "SAP"}
    assert envelope["response"]["status_code"] == 200
    return envelope["response"]["body_json"]


def test_conid_sap_appears_in_the_recorded_search_response() -> None:
    """CONID_SAP must be a conid IBKR returns for "SAP".

    The value before BRO-0180 was unknown to IBKR (Error 200, "No security
    definition has been found"): ``GET /v1/instruments/<conid>`` answered 404
    and ``GET /v1/quotes/snapshot`` left it out, so the paper test
    ``test_snapshot_three_symbols`` failed although the service was fine.
    This guard runs in CI without a paper stack.
    """
    recorded = {str(hit.get("conid")) for hit in _recorded_sap_search_hits()}
    assert str(CONID_SAP) in recorded, (
        f"CONID_SAP={CONID_SAP} kommt in der aufgezeichneten IBKR-Suche nach "
        f"„SAP“ nicht vor - die conid ist IBKR unbekannt (Error 200)."
    )


def test_conid_sap_is_sap_se_on_ibis_not_a_namesake() -> None:
    """The conid must name SAP SE on IBIS, not a namesake from the hit list.

    The search for "SAP" also returns the sponsored ADR on NYSE, SAPUTO on TSE
    and SAPPI on JSE. Membership alone would not catch picking one of those,
    so the matched hit is pinned by company name and venue.
    """
    matches = [
        hit
        for hit in _recorded_sap_search_hits()
        if str(hit.get("conid")) == str(CONID_SAP)
    ]
    assert len(matches) == 1, (
        f"CONID_SAP={CONID_SAP} trifft in der aufgezeichneten IBKR-Suche nach "
        f"„SAP“ auf {len(matches)} Treffer statt genau einen."
    )
    assert matches[0].get("companyName") == "SAP SE"
    assert matches[0].get("description") == "IBIS"
