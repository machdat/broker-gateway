"""Tests fuer scripts/tws_watchdog.py (Karte 53c10ff4).

Die Watchdog-Logik ist ueber injizierbare Hooks (docker_inspect, http_get,
ntfy_send, recreate) und einen explizit uebergebenen ``now`` voll testbar,
ohne Docker/Netzwerk. State liegt in einer tmp-JSON-Datei.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

# scripts/ ist kein Package - Pfad ergaenzen wie der Runner selbst.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import tws_watchdog as wd  # noqa: E402

from broker_gateway.tws import ib_errors  # noqa: E402


_NOW = datetime(2026, 6, 28, 12, 0, 0, tzinfo=timezone.utc)


# ---- Test-Doubles -------------------------------------------------------


def _stacks(*, live: bool = True, paper: bool = True) -> tuple[wd.StackConfig, ...]:
    out: list[wd.StackConfig] = []
    if live:
        out.append(
            wd.StackConfig("live", "live-tws", "http://live/v1/health", is_paper=False)
        )
    if paper:
        out.append(
            wd.StackConfig("paper", "paper-tws", "http://paper/v1/health", is_paper=True)
        )
    return tuple(out)


class _Ntfy:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[tuple[str, str, str, str | None]] = []

    def __call__(
        self, title: str, message: str, priority: str, actions: str | None = None
    ) -> bool:
        self.calls.append((title, message, priority, actions))
        return self.ok


class _Recreate:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[str] = []

    def __call__(self, stack: str) -> bool:
        self.calls.append(stack)
        return self.ok


def _inspect(mapping: dict[str, str]):
    return lambda container: mapping.get(container, "missing")


def _http(mapping: dict[str, bool]):
    return lambda url: mapping.get(url, False)


def _run(
    stacks,
    *,
    state_file: Path,
    now: datetime = _NOW,
    inspect_map: dict[str, str],
    http_map: dict[str, bool],
    ntfy: _Ntfy,
    recreate: _Recreate,
    down_threshold: int = 2,
    realert_hours: float = 6.0,
    auto_recreate_paper: bool = True,
    command_topic_url: str = "",
    version_check: "wd.VersionCheck | None" = None,
):
    return wd.run(
        stacks=stacks,
        state_file=state_file,
        now=now,
        down_threshold=down_threshold,
        realert_hours=realert_hours,
        auto_recreate_paper=auto_recreate_paper,
        docker_inspect=_inspect(inspect_map),
        http_get=_http(http_map),
        ntfy_send=ntfy,
        recreate=recreate,
        command_topic_url=command_topic_url,
        version_check=version_check,
    )


# ---- check_stack --------------------------------------------------------


class TestCheckStack:
    def test_healthy_and_gateway_ok_is_up(self) -> None:
        cfg = _stacks(paper=False)[0]
        check = wd.check_stack(
            cfg,
            docker_inspect=_inspect({"live-tws": "healthy"}),
            http_get=_http({"http://live/v1/health": True}),
        )
        assert check.up is True

    def test_unhealthy_container_is_down(self) -> None:
        cfg = _stacks(paper=False)[0]
        check = wd.check_stack(
            cfg,
            docker_inspect=_inspect({"live-tws": "unhealthy"}),
            http_get=_http({"http://live/v1/health": True}),
        )
        assert check.up is False
        assert "unhealthy" in check.reason

    def test_gateway_unreachable_is_down(self) -> None:
        cfg = _stacks(paper=False)[0]
        check = wd.check_stack(
            cfg,
            docker_inspect=_inspect({"live-tws": "healthy"}),
            http_get=_http({"http://live/v1/health": False}),
        )
        assert check.up is False
        assert "gateway" in check.reason

    def test_starting_is_treated_as_transient_up(self) -> None:
        cfg = _stacks(paper=False)[0]
        check = wd.check_stack(
            cfg,
            docker_inspect=_inspect({"live-tws": "starting"}),
            http_get=_http({"http://live/v1/health": False}),
        )
        assert check.up is True
        assert "transient" in check.reason

    def test_missing_container_is_down(self) -> None:
        cfg = _stacks(paper=False)[0]
        check = wd.check_stack(
            cfg,
            docker_inspect=_inspect({}),  # -> "missing"
            http_get=_http({"http://live/v1/health": False}),
        )
        assert check.up is False


# ---- run / process_stack ------------------------------------------------


class TestRun:
    def test_all_up_no_action(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        outcomes = _run(
            _stacks(),
            state_file=tmp_path / "s.json",
            inspect_map={"live-tws": "healthy", "paper-tws": "healthy"},
            http_map={"http://live/v1/health": True, "http://paper/v1/health": True},
            ntfy=ntfy,
            recreate=recreate,
        )
        assert all(o.up for o in outcomes)
        assert ntfy.calls == []
        assert recreate.calls == []

    def test_down_under_threshold_no_alert(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        outcomes = _run(
            _stacks(paper=False),
            state_file=tmp_path / "s.json",
            inspect_map={"live-tws": "unhealthy"},
            http_map={"http://live/v1/health": False},
            ntfy=ntfy,
            recreate=recreate,
        )
        # 1. Lauf: consecutive=1 < threshold 2 -> kein Alarm.
        assert outcomes[0].consecutive_down == 1
        assert outcomes[0].alerted is False
        assert ntfy.calls == []

    def test_live_down_reaches_threshold_alerts_no_recreate(
        self, tmp_path: Path
    ) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(paper=False)
        inspect_map = {"live-tws": "unhealthy"}
        http_map = {"http://live/v1/health": False}
        # 1. Lauf (unter Schwelle), 2. Lauf (Schwelle erreicht).
        _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
             ntfy=ntfy, recreate=recreate)
        out2 = _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                    ntfy=ntfy, recreate=recreate)
        assert out2[0].consecutive_down == 2
        assert out2[0].alerted is True
        assert recreate.calls == []  # Live wird NIE auto-recreatet
        assert ntfy.calls[-1][2] == "urgent"  # Live-Prioritaet

    def test_paper_down_reaches_threshold_recreates_and_alerts(
        self, tmp_path: Path
    ) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate(ok=True)
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
             ntfy=ntfy, recreate=recreate)
        out2 = _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                    ntfy=ntfy, recreate=recreate)
        assert out2[0].recreated is True
        assert recreate.calls == ["paper"]
        assert out2[0].alerted is True
        assert ntfy.calls[-1][2] == "high"  # Paper-Prioritaet

    def test_paper_recreate_only_once_per_episode(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate(ok=True)
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        for _ in range(4):
            _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                 ntfy=ntfy, recreate=recreate)
        # Trotz 4 Down-Laeufen nur EIN Recreate (recreated_this_episode-Latch).
        assert recreate.calls == ["paper"]

    def test_paper_recreate_failure_no_latch(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate(ok=False)  # Recreate scheitert
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        # threshold=1, damit beide Laeufe ueber der Schwelle liegen und der
        # Retry-nach-Fehlschlag (kein Latch) sichtbar wird.
        _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
             ntfy=ntfy, recreate=recreate, down_threshold=1)
        out2 = _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                    ntfy=ntfy, recreate=recreate, down_threshold=1)
        # Gescheiterter Recreate setzt KEIN Latch -> naechster Lauf versucht erneut.
        assert recreate.calls == ["paper", "paper"]
        assert out2[0].recreated is False

    def test_no_auto_recreate_paper_flag(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        for _ in range(2):
            _run(stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                 ntfy=ntfy, recreate=recreate, auto_recreate_paper=False)
        assert recreate.calls == []  # deaktiviert
        assert ntfy.calls  # aber trotzdem Alarm

    def test_realert_suppressed_within_window(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(paper=False)
        inspect_map = {"live-tws": "unhealthy"}
        http_map = {"http://live/v1/health": False}
        # Lauf 1+2 -> Alarm bei Lauf 2.
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        assert len(ntfy.calls) == 1
        # Lauf 3 nur 1h spaeter -> innerhalb 6h-Fenster, kein erneuter Alarm.
        _run(stacks, state_file=state, now=_NOW + timedelta(hours=1),
             inspect_map=inspect_map, http_map=http_map, ntfy=ntfy, recreate=recreate)
        assert len(ntfy.calls) == 1

    def test_realert_after_window(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(paper=False)
        inspect_map = {"live-tws": "unhealthy"}
        http_map = {"http://live/v1/health": False}
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        # 7h spaeter -> ausserhalb 6h-Fenster -> erneuter Alarm.
        _run(stacks, state_file=state, now=_NOW + timedelta(hours=7),
             inspect_map=inspect_map, http_map=http_map, ntfy=ntfy, recreate=recreate)
        assert len(ntfy.calls) == 2

    def test_recovery_sends_ok_and_resets(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(paper=False)
        down_inspect = {"live-tws": "unhealthy"}
        down_http = {"http://live/v1/health": False}
        # 2x down -> Alarm.
        _run(stacks, state_file=state, inspect_map=down_inspect, http_map=down_http,
             ntfy=ntfy, recreate=recreate)
        _run(stacks, state_file=state, inspect_map=down_inspect, http_map=down_http,
             ntfy=ntfy, recreate=recreate)
        # Jetzt wieder up -> recovered-Push.
        out = _run(stacks, state_file=state,
                   inspect_map={"live-tws": "healthy"},
                   http_map={"http://live/v1/health": True},
                   ntfy=ntfy, recreate=recreate)
        assert out[0].recovered is True
        assert out[0].consecutive_down == 0
        assert "WIEDER OK" in ntfy.calls[-1][0]

    def test_recovery_without_prior_alert_is_silent(self, tmp_path: Path) -> None:
        # Nur 1x down (unter Schwelle), dann up -> kein recovered-Push.
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks = _stacks(paper=False)
        _run(stacks, state_file=state, inspect_map={"live-tws": "unhealthy"},
             http_map={"http://live/v1/health": False}, ntfy=ntfy, recreate=recreate)
        out = _run(stacks, state_file=state, inspect_map={"live-tws": "healthy"},
                   http_map={"http://live/v1/health": True}, ntfy=ntfy, recreate=recreate)
        assert out[0].recovered is False
        assert ntfy.calls == []

    def test_paper_realert_text_after_recreate_latch(self, tmp_path: Path) -> None:
        # Paper recreatet (Latch), bleibt aber down -> Re-Alarm >6h spaeter
        # darf NICHT "fehlgeschlagen" sagen, sondern dass der Recreate lief.
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate(ok=True)
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        _run(stacks, state_file=state, now=_NOW, inspect_map=inspect_map,
             http_map=http_map, ntfy=ntfy, recreate=recreate)
        _run(stacks, state_file=state, now=_NOW + timedelta(hours=7),
             inspect_map=inspect_map, http_map=http_map, ntfy=ntfy, recreate=recreate)
        assert "bereits" in ntfy.calls[-1][1]
        assert recreate.calls == ["paper"]  # Latch haelt - nur 1 Recreate

    def test_recovery_push_failure_retries(self, tmp_path: Path) -> None:
        # recovered-Push schlaegt fehl -> State NICHT zuruecksetzen, naechster
        # up-Lauf versucht den Recovery-Push erneut, danach wieder still.
        state = tmp_path / "s.json"
        recreate = _Recreate()
        stacks = _stacks(paper=False)
        down_inspect = {"live-tws": "unhealthy"}
        down_http = {"http://live/v1/health": False}
        for _ in range(2):
            _run(stacks, state_file=state, inspect_map=down_inspect, http_map=down_http,
                 ntfy=_Ntfy(), recreate=recreate)
        up_inspect = {"live-tws": "healthy"}
        up_http = {"http://live/v1/health": True}
        # Recovery-Push scheitert.
        ntfy_fail = _Ntfy(ok=False)
        out1 = _run(stacks, state_file=state, inspect_map=up_inspect, http_map=up_http,
                    ntfy=ntfy_fail, recreate=recreate)
        assert out1[0].recovered is True
        assert len(ntfy_fail.calls) == 1
        # Naechster up-Lauf: Retry (State war nicht zurueckgesetzt).
        ntfy_ok = _Ntfy(ok=True)
        out2 = _run(stacks, state_file=state, inspect_map=up_inspect, http_map=up_http,
                    ntfy=ntfy_ok, recreate=recreate)
        assert out2[0].recovered is True
        assert len(ntfy_ok.calls) == 1
        # Dritter up-Lauf: State jetzt zurueckgesetzt -> still.
        ntfy_silent = _Ntfy()
        out3 = _run(stacks, state_file=state, inspect_map=up_inspect, http_map=up_http,
                    ntfy=ntfy_silent, recreate=recreate)
        assert out3[0].recovered is False
        assert ntfy_silent.calls == []


# ---- WatchdogState ------------------------------------------------------


class TestWatchdogState:
    def test_corrupt_state_file_starts_fresh(self, tmp_path: Path) -> None:
        f = tmp_path / "s.json"
        f.write_text("{ not valid json", encoding="utf-8")
        state = wd.WatchdogState.load(f)
        assert state.stacks == {}

    def test_missing_state_file_starts_fresh(self, tmp_path: Path) -> None:
        state = wd.WatchdogState.load(tmp_path / "nope.json")
        assert state.stacks == {}

    def test_save_and_reload_roundtrip(self, tmp_path: Path) -> None:
        f = tmp_path / "s.json"
        state = wd.WatchdogState()
        state.for_stack("live")["consecutive_down"] = 3
        state.save(f)
        reloaded = wd.WatchdogState.load(f)
        assert reloaded.for_stack("live")["consecutive_down"] == 3


# ---- main ---------------------------------------------------------------


class TestMain:
    def test_main_without_ntfy_url_exits_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BG_WATCHDOG_NTFY_URL", raising=False)
        assert wd.main(["--ntfy-url", ""]) == wd.EXIT_CONFIG


# ---- ops/recreate-tws.sh (Guards) ---------------------------------------


class TestRecreateScript:
    """Smoke gegen die Guard-Pfade von recreate-tws.sh (vor dem
    docker-compose-Aufruf): Live-Ablehnung + fehlendes Paper-Repo."""

    _SCRIPT = str(_REPO_ROOT / "ops" / "recreate-tws.sh")

    def _bash_or_skip(self) -> str:
        import shutil

        bash = shutil.which("bash")
        if not bash:
            pytest.skip("bash nicht verfuegbar")
        return bash

    def test_live_is_rejected(self) -> None:
        import subprocess

        bash = self._bash_or_skip()
        r = subprocess.run(
            [bash, self._SCRIPT, "live"], capture_output=True, text=True
        )
        assert r.returncode == 2
        assert "nur 'paper'" in r.stderr

    def test_missing_paper_repo_rejected(self, tmp_path: Path) -> None:
        import os
        import subprocess

        bash = self._bash_or_skip()
        env = {**os.environ, "BG_PAPER_REPO_DIR": str(tmp_path / "nope")}
        r = subprocess.run(
            [bash, self._SCRIPT, "paper"], capture_output=True, text=True, env=env
        )
        assert r.returncode == 2
        assert "nicht gefunden" in r.stderr


# ---- Live-DOWN Action-Button (Karte bd6ff0d5, AP-15) --------------------


class TestLiveDownActionButton:
    _CMD = "https://ntfy.sh/cmd-xyz"

    def _drive_live_down(
        self, state: Path, ntfy: _Ntfy, recreate: _Recreate, *, command_topic_url: str = ""
    ) -> None:
        stacks = _stacks(paper=False)
        inspect_map = {"live-tws": "unhealthy"}
        http_map = {"http://live/v1/health": False}
        for _ in range(2):  # 2 Laeufe -> Schwelle erreicht -> Alarm
            _run(
                stacks, state_file=state, inspect_map=inspect_map, http_map=http_map,
                ntfy=ntfy, recreate=recreate, command_topic_url=command_topic_url,
            )

    def test_live_down_carries_button_when_command_topic_set(
        self, tmp_path: Path
    ) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        self._drive_live_down(
            tmp_path / "s.json", ntfy, recreate, command_topic_url=self._CMD
        )
        _t, _m, prio, actions = ntfy.calls[-1]
        assert prio == "urgent"
        assert actions is not None
        assert "recreate-live" in actions
        assert self._CMD in actions
        assert "Live-tws neu starten" in actions

    def test_live_down_no_button_without_command_topic(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        self._drive_live_down(tmp_path / "s.json", ntfy, recreate)  # default ""
        assert ntfy.calls[-1][3] is None  # kein Actions-Header
        assert "DOWN" in ntfy.calls[-1][0]  # Text unveraendert

    def test_paper_down_never_carries_button(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate(ok=True)
        stacks = _stacks(live=False)
        inspect_map = {"paper-tws": "unhealthy"}
        http_map = {"http://paper/v1/health": False}
        for _ in range(2):
            _run(
                stacks, state_file=tmp_path / "s.json", inspect_map=inspect_map,
                http_map=http_map, ntfy=ntfy, recreate=recreate,
                command_topic_url=self._CMD,
            )
        # Auch bei gesetztem Command-Topic traegt der Paper-Alarm keinen Button.
        assert ntfy.calls[-1][3] is None

    def test_recovery_push_never_carries_button(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy, recreate = _Ntfy(), _Recreate()
        self._drive_live_down(state, ntfy, recreate, command_topic_url=self._CMD)
        stacks = _stacks(paper=False)
        _run(
            stacks, state_file=state, inspect_map={"live-tws": "healthy"},
            http_map={"http://live/v1/health": True}, ntfy=ntfy, recreate=recreate,
            command_topic_url=self._CMD,
        )
        assert "WIEDER OK" in ntfy.calls[-1][0]
        assert ntfy.calls[-1][3] is None  # Recovery-Push ohne Button


# ---- Versionspruefung gegen Upstream-stable (Karte BRO-0165) -------------


_ALL_UP_INSPECT = {"live-tws": "healthy", "paper-tws": "healthy"}
_ALL_UP_HTTP = {"http://live/v1/health": True, "http://paper/v1/health": True}


def _versions(local: dict[str, str | None], upstream):
    """VersionCheck-Fake; ``upstream`` ist ein Wert oder eine Exception."""

    def _upstream():
        if isinstance(upstream, Exception):
            raise upstream
        return upstream

    return wd.VersionCheck(
        local_version=lambda container: local.get(container),
        upstream_version=_upstream,
    )


def _version_calls(ntfy: _Ntfy) -> list[tuple[str, str, str, str | None]]:
    return [c for c in ntfy.calls if "Version" in c[0]]


class TestVersionCheck:
    def _run_up(self, tmp_path: Path, ntfy: _Ntfy, vc, now: datetime = _NOW):
        return _run(
            _stacks(),
            state_file=tmp_path / "s.json",
            now=now,
            inspect_map=_ALL_UP_INSPECT,
            http_map=_ALL_UP_HTTP,
            ntfy=ntfy,
            recreate=_Recreate(),
            version_check=vc,
        )

    def test_outdated_alerts_once_per_day_low_priority(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        vc = _versions({"live-tws": "10.45", "paper-tws": "10.45"}, "10.50")
        self._run_up(tmp_path, ntfy, vc)
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(minutes=15))
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(hours=11, minutes=59))
        calls = _version_calls(ntfy)
        assert len(calls) == 1
        title, message, priority, actions = calls[0]
        assert priority == "low"
        assert actions is None
        assert "live=10.45" in message and "paper=10.45" in message
        assert "stable=10.50" in message
        # Naechster Tag (UTC) -> wieder genau eine Meldung.
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(hours=12))
        assert len(_version_calls(ntfy)) == 2

    def test_equal_version_no_alert(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(
            tmp_path, ntfy, _versions({"live-tws": "10.50", "paper-tws": "10.50"}, "10.50")
        )
        assert ntfy.calls == []

    def test_local_newer_than_upstream_no_alert(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(
            tmp_path, ntfy, _versions({"live-tws": "10.54", "paper-tws": "10.50.1l"}, "10.50")
        )
        assert ntfy.calls == []

    def test_only_outdated_stack_named(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(
            tmp_path, ntfy, _versions({"live-tws": "10.50", "paper-tws": "10.45.1f"}, "10.50")
        )
        (call,) = _version_calls(ntfy)
        assert "paper=10.45.1f" in call[1]
        assert "live=" not in call[1]

    def test_patch_suffix_compares_by_letter(self) -> None:
        assert wd.parse_version("10.45.1f") < wd.parse_version("10.45.1g")
        assert wd.parse_version("10.45") < wd.parse_version("10.50")
        assert wd.parse_version("10.9") < wd.parse_version("10.10")

    @pytest.mark.parametrize("raw", ["", None, "stable", "10.", "10.x.1", "<no value>"])
    def test_unparsable_version_is_none(self, raw) -> None:
        assert wd.parse_version(raw) is None

    @pytest.mark.parametrize("upstream", [None, "", "garbage", RuntimeError("boom")])
    def test_upstream_failure_no_alert(self, tmp_path: Path, upstream) -> None:
        ntfy = _Ntfy()
        outcomes = self._run_up(
            tmp_path, ntfy, _versions({"live-tws": "10.45", "paper-tws": "10.45"}, upstream)
        )
        assert ntfy.calls == []
        assert all(o.up for o in outcomes)

    def test_local_unknown_no_alert(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(tmp_path, ntfy, _versions({}, "10.50"))
        assert ntfy.calls == []

    def test_unparsable_local_skips_only_that_stack(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(
            tmp_path, ntfy, _versions({"live-tws": "garbage", "paper-tws": "10.45"}, "10.50")
        )
        (call,) = _version_calls(ntfy)
        assert "paper=10.45" in call[1]
        assert "live=" not in call[1]

    def test_local_lookup_raises_no_alert(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()

        def _boom(container: str) -> str:
            raise RuntimeError("docker kaputt")

        vc = wd.VersionCheck(local_version=_boom, upstream_version=lambda: "10.50")
        self._run_up(tmp_path, ntfy, vc)
        assert ntfy.calls == []

    def test_failed_push_retries_same_day(self, tmp_path: Path) -> None:
        vc = _versions({"live-tws": "10.45", "paper-tws": "10.50"}, "10.50")
        failing = _Ntfy(ok=False)
        self._run_up(tmp_path, failing, vc)
        assert len(_version_calls(failing)) == 1
        ntfy = _Ntfy()
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(minutes=15))
        assert len(_version_calls(ntfy)) == 1

    def test_checks_at_most_once_per_day(self, tmp_path: Path) -> None:
        calls: list[int] = []

        def _upstream() -> str:
            calls.append(1)
            return "10.50"

        vc = wd.VersionCheck(local_version=lambda c: "10.50", upstream_version=_upstream)
        ntfy = _Ntfy()
        self._run_up(tmp_path, ntfy, vc)
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(minutes=15))
        assert len(calls) == 1
        self._run_up(tmp_path, ntfy, vc, now=_NOW + timedelta(days=1))
        assert len(calls) == 2

    def test_failed_upstream_counts_as_daily_check(self, tmp_path: Path) -> None:
        calls: list[int] = []

        def _upstream():
            calls.append(1)
            return None

        vc = wd.VersionCheck(local_version=lambda c: "10.45", upstream_version=_upstream)
        self._run_up(tmp_path, _Ntfy(), vc)
        self._run_up(tmp_path, _Ntfy(), vc, now=_NOW + timedelta(minutes=15))
        assert len(calls) == 1  # kein Haemmern auf ghcr.io im Ausfall

    def test_disabled_never_queries(self, tmp_path: Path) -> None:
        ntfy = _Ntfy()
        self._run_up(tmp_path, ntfy, None)
        assert ntfy.calls == []
        assert wd.WatchdogState.load(tmp_path / "s.json").version_check == {}

    def test_stack_alert_unaffected_by_version_alert(self, tmp_path: Path) -> None:
        state = tmp_path / "s.json"
        ntfy = _Ntfy()
        vc = _versions({"live-tws": "10.45"}, "10.50")
        for i in range(2):
            out = _run(
                _stacks(paper=False), state_file=state, now=_NOW + timedelta(minutes=15 * i),
                inspect_map={"live-tws": "unhealthy"}, http_map={},
                ntfy=ntfy, recreate=_Recreate(), version_check=vc,
            )
        assert out[0].alerted is True
        assert [c[2] for c in ntfy.calls] == ["low", "urgent"]

    def test_state_roundtrip_keeps_version_date(self, tmp_path: Path) -> None:
        f = tmp_path / "s.json"
        state = wd.WatchdogState()
        state.version_check["last_check_date"] = "2026-06-28"
        state.save(f)
        assert wd.WatchdogState.load(f).version_check == {"last_check_date": "2026-06-28"}


class TestVersionMain:
    """main() mit gefakten Default-Abfragen: Upstream-Fehler -> Exit 0."""

    def _patch(self, monkeypatch: pytest.MonkeyPatch, upstream) -> _Ntfy:
        monkeypatch.setattr(wd, "_DEFAULT_STACKS", _stacks())
        monkeypatch.setattr(wd, "_default_docker_inspect", _inspect(_ALL_UP_INSPECT))
        monkeypatch.setattr(wd, "_default_http_get", _http(_ALL_UP_HTTP))
        monkeypatch.setattr(wd, "_default_local_version", lambda c: "10.45")
        monkeypatch.setattr(wd, "_default_upstream_version", upstream)
        ntfy = _Ntfy()
        monkeypatch.setattr(wd, "_default_ntfy_send", lambda url: ntfy)
        monkeypatch.delenv("BG_WATCHDOG_VERSION_CHECK", raising=False)
        return ntfy

    def _main(self, tmp_path: Path, *extra: str) -> int:
        return wd.main(
            ["--ntfy-url", "http://ntfy/x", "--state-file", str(tmp_path / "s.json"), *extra]
        )

    def test_upstream_raises_exit_zero_no_alert(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def _boom():
            raise RuntimeError("ghcr down")

        ntfy = self._patch(monkeypatch, _boom)
        assert self._main(tmp_path) == wd.EXIT_OK
        assert ntfy.calls == []

    def test_outdated_alerts_but_exit_zero(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ntfy = self._patch(monkeypatch, lambda: "10.50")
        assert self._main(tmp_path) == wd.EXIT_OK
        assert [c[2] for c in ntfy.calls] == ["low"]

    def test_no_version_check_flag(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ntfy = self._patch(monkeypatch, lambda: "10.50")
        assert self._main(tmp_path, "--no-version-check") == wd.EXIT_OK
        assert ntfy.calls == []

    def test_env_disables_version_check(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ntfy = self._patch(monkeypatch, lambda: "10.50")
        monkeypatch.setenv("BG_WATCHDOG_VERSION_CHECK", "0")
        assert self._main(tmp_path) == wd.EXIT_OK
        assert ntfy.calls == []


def _registry_handler(*, index: bool = True, label: str | None = "10.50"):
    """httpx-MockTransport, der ghcr.io fuer _default_upstream_version spielt."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/token":
            return httpx.Response(200, json={"token": "anon"})
        assert request.headers["Authorization"] == "Bearer anon"
        if path.endswith("/manifests/stable"):
            if not index:
                return httpx.Response(200, json={"config": {"digest": "sha256:cfg"}})
            return httpx.Response(200, json={"manifests": [
                {"digest": "sha256:att", "platform": {"os": "unknown"}},
                {"digest": "sha256:img", "platform": {"os": "linux", "architecture": "amd64"}},
            ]})
        if path.endswith("/manifests/sha256:img"):
            return httpx.Response(200, json={"config": {"digest": "sha256:cfg"}})
        if path.endswith("/blobs/sha256:cfg"):
            labels = {} if label is None else {wd._VERSION_LABEL: label}
            return httpx.Response(200, json={"config": {"Labels": labels}})
        return httpx.Response(404)

    return handler


class TestDefaultUpstreamVersion:
    def _patch_client(self, monkeypatch: pytest.MonkeyPatch, handler) -> None:
        import httpx

        real_client = httpx.Client
        monkeypatch.setattr(
            wd.httpx,
            "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        )

    def test_reads_label_via_index(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_client(monkeypatch, _registry_handler())
        assert wd._default_upstream_version() == "10.50"

    def test_reads_label_single_manifest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_client(monkeypatch, _registry_handler(index=False, label="10.54"))
        assert wd._default_upstream_version() == "10.54"

    def test_missing_label_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch_client(monkeypatch, _registry_handler(label=None))
        assert wd._default_upstream_version() is None

    def test_unreachable_registry_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(wd, "_UPSTREAM_REGISTRY", "http://127.0.0.1:9")
        assert wd._default_upstream_version() is None


class TestDefaultLocalVersion:
    def _fake_run(self, monkeypatch: pytest.MonkeyPatch, stdout: str, rc: int = 0) -> list:
        import subprocess

        seen: list = []

        def _run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr="")

        monkeypatch.setattr(wd.subprocess, "run", _run)
        return seen

    def test_reads_image_label_of_container(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = self._fake_run(monkeypatch, "10.45\n")
        assert wd._default_local_version("broker-gateway-tws") == "10.45"
        assert seen[0][-1] == "broker-gateway-tws"
        assert wd._VERSION_LABEL in seen[0][3]

    @pytest.mark.parametrize(("stdout", "rc"), [("<no value>\n", 0), ("", 0), ("10.45", 1)])
    def test_missing_label_or_container_is_none(
        self, monkeypatch: pytest.MonkeyPatch, stdout: str, rc: int
    ) -> None:
        self._fake_run(monkeypatch, stdout, rc)
        assert wd._default_local_version("x") is None


class TestComposeImagePin:
    def test_tws_image_has_fixed_version_default(self) -> None:
        import re

        text = (_REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        images = re.findall(r"^\s+image:\s*(\S*ib-gateway\S*)", text, re.MULTILINE)
        assert images == ["ghcr.io/gnzsnz/ib-gateway:${BG_TWS_IMAGE_TAG:-10.50.1l}"]
        default = images[0].split(":-", 1)[1].rstrip("}")
        assert wd.parse_version(default) is not None


# ---- Log-Auswertung bei down (Karte BRO-0166) ----------------------------


def _ibc(text: str) -> str:
    return f"2026-12-17 23:16:05:123 IBC: {text}"


_SOCAT_REFUSED = [
    "2026/12/17 23:17:0%d socat[4711] E connect(5, AF=2 127.0.0.1:4002, 16): "
    "Connection refused" % i
    for i in range(5)
]

# Ausschnitt vom 19.12.2026: Login geklickt, danach nur ein titelloser
# Dialog, kein "Configuration tasks completed", danach endlos socat.
_LOG_STUCK_DIALOG = "\n".join(
    [
        ".> Starting IBC in paper mode, with params:",
        _ibc("detected frame entitled: IBKR Gateway; event=Opened"),
        _ibc("Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT"),
        _ibc("Click button: Paper Log In"),
        _ibc("detected dialog entitled: ** no title **; event=Opened"),
        _ibc("detected dialog entitled: ** no title **; event=Activated"),
        *_SOCAT_REFUSED,
    ]
)

# Derselbe Haenger mit LogStructureScope=untitled/LogStructureWhen=open:
# IBC loggt die Struktur des titellosen Dialogs samt Text.
_LOG_STUCK_DIALOG_WITH_TEXT = "\n".join(
    [
        _ibc("Click button: Log In"),
        _ibc("detected dialog entitled: ** no title **; event=Opened"),
        _ibc("Window structure for dialog entitled: ** no title **; event=Opened"),
        "",
        "null(javax.swing.JRootPane){javax.swing.JRootPane}",
        "|   null(javax.swing.JOptionPane){JOptionPane: javax.swing.JPanel[,0,0,0x0]}",
        "|   |   null(javax.swing.JLabel){JLabel: <html>The version of the application "
        "you are running, 1045.1f, is no longer supported.<br>Please download "
        "the latest version (account DU1234567).</html>}",
        "|   |   null(javax.swing.JTextField){JTextField: cborlm399}",
        "|   |   null(javax.swing.JTextPane){JTextPane: <html>",
        "  <head>",
        "",
        "  </head>",
        "  <body>Visit our website.</body>",
        "</html>",
        "}",
        "|   |   null(javax.swing.JButton){JButton: OK}",
        "",
        "",
        *_SOCAT_REFUSED,
    ]
)

_LOG_WAITING_2FA = "\n".join(
    [
        _ibc("Click button: Log In"),
        _ibc("detected dialog entitled: Second Factor Authentication; event=Opened"),
        _ibc("Second Factor Authentication dialog: selecting IB Key"),
        _ibc("Click button: OK"),
        _ibc("detected dialog entitled: Second Factor Authentication; event=Activated"),
        *_SOCAT_REFUSED,
    ]
)

# Login sauber durch, Dialoge geschlossen, Listener spaeter tot.
_LOG_INCONSPICUOUS = "\n".join(
    [
        _ibc("Click button: Log In"),
        _ibc("detected dialog entitled: Second Factor Authentication; event=Opened"),
        _ibc("detected dialog entitled: Second Factor Authentication; event=Closed"),
        _ibc("detected dialog entitled: ** no title **; event=Opened"),
        _ibc("Configuration tasks completed"),
        *_SOCAT_REFUSED,
    ]
)


def _logs(mapping: dict[str, str]):
    return lambda container: mapping.get(container, "")


def _run_with_logs(stacks, *, logs_map: dict[str, str], **kw):
    """_run mit Log-Quelle; wd.run direkt, damit docker_logs reinkommt."""
    return wd.run(
        stacks=stacks,
        state_file=kw["state_file"],
        now=kw.get("now", _NOW),
        down_threshold=kw.get("down_threshold", 2),
        realert_hours=kw.get("realert_hours", 6.0),
        auto_recreate_paper=kw.get("auto_recreate_paper", True),
        docker_inspect=_inspect(kw["inspect_map"]),
        http_get=_http(kw["http_map"]),
        ntfy_send=kw["ntfy"],
        recreate=kw["recreate"],
        docker_logs=_logs(logs_map),
    )


class TestDiagnoseLog:
    def test_stuck_dialog_without_structure(self) -> None:
        d = wd.diagnose_log(_LOG_STUCK_DIALOG)
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert d.dialog_text is None
        assert "hängt an Dialog nach Login" in d.label()

    def test_stuck_dialog_text_from_structure(self) -> None:
        d = wd.diagnose_log(_LOG_STUCK_DIALOG_WITH_TEXT)
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert d.dialog_text is not None
        assert "1045.1f, is no longer supported" in d.dialog_text
        assert "Visit our website." in d.dialog_text
        # Keine Kontonummer, kein Benutzername aus Eingabefeldern, kein HTML,
        # kein toString der JOptionPane, kein Button-Text, keine socat-Zeile.
        assert "DU1234567" not in d.dialog_text and "[Konto]" in d.dialog_text
        assert "cborlm399" not in d.dialog_text
        assert "<html>" not in d.dialog_text and "<br>" not in d.dialog_text
        assert "javax" not in d.dialog_text
        assert "OK" not in d.dialog_text.split()
        assert "socat" not in d.dialog_text

    def test_dialog_text_is_capped(self) -> None:
        long = _LOG_STUCK_DIALOG_WITH_TEXT.replace(
            "Please download", "Please download " + "x" * 600
        )
        d = wd.diagnose_log(long)
        assert len(d.dialog_text) <= wd._DIALOG_TEXT_MAX

    def test_waiting_for_2fa(self) -> None:
        d = wd.diagnose_log(_LOG_WAITING_2FA)
        assert d.kind == wd.DIAG_WAITING_2FA
        assert "wartet auf 2FA" in d.label()

    def test_2fa_closed_then_untitled_open_is_stuck(self) -> None:
        log = "\n".join(
            [
                _ibc("Click button: Log In"),
                _ibc("detected dialog entitled: Second Factor Authentication; event=Opened"),
                _ibc("detected dialog entitled: Second Factor Authentication; event=Closed"),
                _ibc("detected dialog entitled: ** no title **; event=Opened"),
            ]
        )
        assert wd.diagnose_log(log).kind == wd.DIAG_STUCK_DIALOG

    def test_untitled_closed_is_unknown(self) -> None:
        log = "\n".join(
            [
                _ibc("Click button: Log In"),
                _ibc("detected dialog entitled: ** no title **; event=Opened"),
                _ibc("detected dialog entitled: ** no title **; event=Closed"),
            ]
        )
        assert wd.diagnose_log(log).kind == wd.DIAG_UNKNOWN

    def test_inconspicuous_log_is_unknown(self) -> None:
        d = wd.diagnose_log(_LOG_INCONSPICUOUS)
        assert d.kind == wd.DIAG_UNKNOWN
        assert d.label() is None

    def test_no_login_click_is_unknown(self) -> None:
        log = _ibc("detected dialog entitled: ** no title **; event=Opened")
        assert wd.diagnose_log(log).kind == wd.DIAG_UNKNOWN
        assert wd.diagnose_log("").kind == wd.DIAG_UNKNOWN

    def test_only_segment_after_last_login_counts(self) -> None:
        # Alter Container-Lauf hing am 2FA, der juengste Login am Dialog.
        log = _LOG_WAITING_2FA + "\n" + _LOG_STUCK_DIALOG
        assert wd.diagnose_log(log).kind == wd.DIAG_STUCK_DIALOG


class TestCheckStackLogs:
    _CFG = wd.StackConfig("paper", "paper-tws", "http://paper/v1/health", is_paper=True)

    def _check(self, health: str, gateway_ok: bool, logs):
        return wd.check_stack(
            self._CFG,
            docker_inspect=_inspect({"paper-tws": health}),
            http_get=_http({"http://paper/v1/health": gateway_ok}),
            docker_logs=logs,
        )

    def test_down_reads_logs_of_tws_container(self) -> None:
        seen: list[str] = []

        def logs(container: str) -> str:
            seen.append(container)
            return _LOG_STUCK_DIALOG

        check = self._check("unhealthy", False, logs)
        assert seen == ["paper-tws"]
        assert check.diagnosis.kind == wd.DIAG_STUCK_DIALOG
        assert check.reason == "tws-Container=unhealthy; gateway /v1/health nicht erreichbar"

    @pytest.mark.parametrize(("health", "gateway_ok"), [("healthy", True), ("starting", False)])
    def test_up_or_starting_does_not_read_logs(self, health: str, gateway_ok: bool) -> None:
        seen: list[str] = []
        check = self._check(health, gateway_ok, lambda c: seen.append(c) or "")
        assert check.up is True
        assert seen == []
        assert check.diagnosis is None

    def test_log_source_raising_is_no_diagnosis(self) -> None:
        def boom(container: str) -> str:
            raise RuntimeError("docker kaputt")

        check = self._check("unhealthy", False, boom)
        assert check.up is False
        assert check.diagnosis is None

    def test_without_log_source_no_diagnosis(self) -> None:
        assert self._check("unhealthy", False, None).diagnosis is None


class TestProcessStackDiagnosis:
    """Alarmtext mit Befund, Vorbild test_live_down_reaches_threshold_alerts_no_recreate."""

    def _drive(self, tmp_path: Path, stacks, logs_map, *, runs: int = 2, ntfy=None,
               recreate=None, now: datetime = _NOW):
        ntfy = ntfy or _Ntfy()
        recreate = recreate or _Recreate()
        name = stacks[0].name
        out = None
        for i in range(runs):
            out = _run_with_logs(
                stacks, logs_map=logs_map, state_file=tmp_path / "s.json",
                now=now + timedelta(minutes=15 * i),
                inspect_map={f"{name}-tws": "unhealthy"},
                http_map={f"http://{name}/v1/health": False},
                ntfy=ntfy, recreate=recreate,
            )
        return out, ntfy, recreate

    def test_live_stuck_dialog_names_finding(self, tmp_path: Path) -> None:
        out, ntfy, recreate = self._drive(
            tmp_path, _stacks(paper=False), {"live-tws": _LOG_STUCK_DIALOG}
        )
        assert out[0].alerted is True
        assert recreate.calls == []
        _t, message, prio, _a = ntfy.calls[-1]
        assert prio == "urgent"
        assert "Befund: hängt an Dialog nach Login" in message
        assert "Manueller Recovery" in message

    def test_live_waiting_2fa_names_finding(self, tmp_path: Path) -> None:
        _out, ntfy, recreate = self._drive(
            tmp_path, _stacks(paper=False), {"live-tws": _LOG_WAITING_2FA}
        )
        assert recreate.calls == []
        assert "Befund: wartet auf 2FA" in ntfy.calls[-1][1]

    def test_dialog_text_in_alert(self, tmp_path: Path) -> None:
        _out, ntfy, _r = self._drive(
            tmp_path, _stacks(paper=False), {"live-tws": _LOG_STUCK_DIALOG_WITH_TEXT}
        )
        message = ntfy.calls[-1][1]
        assert "is no longer supported" in message
        assert "DU1234567" not in message and "cborlm399" not in message

    def test_inconspicuous_log_alert_as_before(self, tmp_path: Path) -> None:
        _out, with_logs, _r = self._drive(
            tmp_path / "a", _stacks(paper=False), {"live-tws": _LOG_INCONSPICUOUS}
        )
        before = _Ntfy()
        for i in range(2):
            _run(_stacks(paper=False), state_file=tmp_path / "b.json",
                 now=_NOW + timedelta(minutes=15 * i),
                 inspect_map={"live-tws": "unhealthy"},
                 http_map={"http://live/v1/health": False},
                 ntfy=before, recreate=_Recreate())
        assert with_logs.calls == before.calls
        assert "Befund" not in with_logs.calls[-1][1]

    def test_paper_same_finding_after_recreate_says_recreate_futile(
        self, tmp_path: Path
    ) -> None:
        # Lauf 2: Schwelle, Recreate, Alarm. Lauf 3: neuer Container haengt am
        # selben Dialog -> sofort (innerhalb des Re-Alert-Fensters) ein Alarm,
        # dass ein Recreate nicht hilft; kein zweiter Recreate.
        out, ntfy, recreate = self._drive(
            tmp_path, _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG}, runs=3
        )
        assert recreate.calls == ["paper"]
        assert len(ntfy.calls) == 2
        assert "force-recreatet" in ntfy.calls[0][1]
        assert "hilft nicht" not in ntfy.calls[0][1]
        message = ntfy.calls[1][1]
        assert "Befund: hängt an Dialog nach Login" in message
        assert "ein Recreate hilft nicht" in message
        assert out[0].alerted is True
        assert ntfy.calls[1][2] == "high"

    def test_recreate_futile_alert_only_once(self, tmp_path: Path) -> None:
        _out, ntfy, recreate = self._drive(
            tmp_path, _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG}, runs=6
        )
        assert recreate.calls == ["paper"]
        assert len(ntfy.calls) == 2  # Recreate-Alarm + einmal "hilft nicht"

    def test_recreate_futile_hint_kept_on_realert(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        self._drive(tmp_path, _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG},
                    runs=3, ntfy=ntfy, recreate=recreate)
        self._drive(tmp_path, _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG},
                    runs=1, ntfy=ntfy, recreate=recreate, now=_NOW + timedelta(hours=7))
        assert len(ntfy.calls) == 3
        assert "ein Recreate hilft nicht" in ntfy.calls[-1][1]
        assert recreate.calls == ["paper"]

    def test_paper_different_finding_after_recreate_no_futile_hint(
        self, tmp_path: Path
    ) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        self._drive(tmp_path, _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG},
                    ntfy=ntfy, recreate=recreate)
        self._drive(tmp_path, _stacks(live=False), {"paper-tws": _LOG_WAITING_2FA},
                    runs=1, ntfy=ntfy, recreate=recreate, now=_NOW + timedelta(hours=1))
        assert len(ntfy.calls) == 1  # Re-Alert-Fenster gilt wie bisher

    def test_paper_unknown_finding_after_recreate_no_futile_alert(
        self, tmp_path: Path
    ) -> None:
        _out, ntfy, _r = self._drive(
            tmp_path, _stacks(live=False), {"paper-tws": _LOG_INCONSPICUOUS}, runs=3
        )
        assert len(ntfy.calls) == 1
        assert "hilft nicht" not in ntfy.calls[0][1]

    def test_futile_push_failure_retries(self, tmp_path: Path) -> None:
        recreate = _Recreate()
        stacks, logs = _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG}
        self._drive(tmp_path, stacks, logs, recreate=recreate)
        failing = _Ntfy(ok=False)
        self._drive(tmp_path, stacks, logs, runs=1, ntfy=failing, recreate=recreate,
                    now=_NOW + timedelta(minutes=30))
        assert len(failing.calls) == 1
        ntfy = _Ntfy()
        self._drive(tmp_path, stacks, logs, runs=1, ntfy=ntfy, recreate=recreate,
                    now=_NOW + timedelta(minutes=45))
        assert len(ntfy.calls) == 1 and "hilft nicht" in ntfy.calls[0][1]

    def test_recovery_resets_futile_state(self, tmp_path: Path) -> None:
        ntfy, recreate = _Ntfy(), _Recreate()
        stacks, logs = _stacks(live=False), {"paper-tws": _LOG_STUCK_DIALOG}
        self._drive(tmp_path, stacks, logs, runs=3, ntfy=ntfy, recreate=recreate)
        _run_with_logs(stacks, logs_map=logs, state_file=tmp_path / "s.json",
                       now=_NOW + timedelta(hours=1),
                       inspect_map={"paper-tws": "healthy"},
                       http_map={"http://paper/v1/health": True},
                       ntfy=ntfy, recreate=recreate)
        st = wd.WatchdogState.load(tmp_path / "s.json").for_stack("paper")
        assert "pre_recreate_finding" not in st
        assert "futile_recreate_alerted" not in st
        # Neue Episode: wieder Recreate und wieder einmal "hilft nicht".
        self._drive(tmp_path, stacks, logs, runs=3, ntfy=ntfy, recreate=recreate,
                    now=_NOW + timedelta(hours=2))
        assert recreate.calls == ["paper", "paper"]
        assert sum("hilft nicht" in c[1] for c in ntfy.calls) == 2


class TestDefaultDockerLogs:
    def test_calls_docker_logs_tail_with_stderr_merged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        seen: list = []

        def _fake(cmd, **kw):
            seen.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, stdout="line\n", stderr=None)

        monkeypatch.setattr(wd.subprocess, "run", _fake)
        assert wd._default_docker_logs("paper-tws") == "line\n"
        cmd, kw = seen[0]
        assert cmd == ["docker", "logs", "--tail", str(wd._DOCKER_LOG_TAIL), "paper-tws"]
        assert kw["stderr"] is subprocess.STDOUT

    @pytest.mark.parametrize("fail", ["rc", "oserror"])
    def test_failure_returns_empty(self, monkeypatch: pytest.MonkeyPatch, fail: str) -> None:
        import subprocess

        def _fake(cmd, **kw):
            if fail == "oserror":
                raise OSError("no docker")
            return subprocess.CompletedProcess(cmd, 1, stdout="Error: No such container")

        monkeypatch.setattr(wd.subprocess, "run", _fake)
        assert wd._default_docker_logs("x") == ""


class TestComposeLogStructure:
    """Der command-Vorlauf in compose.yaml setzt LogStructure im Template
    (BRO-0166). Gefahren gegen ein Ersatz-Template und ein Ersatz-run.sh."""

    def _command(self) -> list[str]:
        yaml = pytest.importorskip("yaml")
        text = (_REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
        tws = yaml.safe_load(text)["services"]["tws"]
        env = dict(e.split("=", 1) for e in tws["environment"])
        assert env["LOG_STRUCTURE_SCOPE"] == "${BG_TWS_LOG_STRUCTURE_SCOPE:-untitled}"
        assert env["LOG_STRUCTURE_WHEN"] == "${BG_TWS_LOG_STRUCTURE_WHEN:-open}"
        # docker compose macht aus $$ ein $.
        return [part.replace("$$", "$") for part in tws["command"]]

    def _run(self, tmp_path: Path, *, template_exists: bool = True):
        import os
        import shutil
        import subprocess

        if not shutil.which("bash"):
            pytest.skip("bash nicht verfuegbar")
        scripts = tmp_path / "scripts"
        scripts.mkdir()
        run_sh = scripts / "run.sh"
        run_sh.write_text('#!/bin/bash\necho "TMPL=$IBC_INI_TMPL"\ncat "$IBC_INI_TMPL"\n')
        run_sh.chmod(0o755)
        tmpl = tmp_path / "config.ini.tmpl"
        if template_exists:
            tmpl.write_text(
                "# LogStructureScope=known im Kommentar bleibt\n"
                "IbLoginId=${TWS_USERID}\n"
                "LogStructureScope=known\n"
                "LogStructureWhen=never\n"
            )
        env = {
            **os.environ,
            "IBC_INI_TMPL": str(tmpl),
            "SCRIPT_PATH": str(scripts),
            "LOG_STRUCTURE_SCOPE": "untitled",
            "LOG_STRUCTURE_WHEN": "open",
        }
        return subprocess.run(
            self._command(), capture_output=True, text=True, env=env, timeout=30
        )

    def test_sets_log_structure_in_template_copy(self, tmp_path: Path) -> None:
        r = self._run(tmp_path)
        assert r.returncode == 0, r.stderr
        assert "TMPL=/tmp/ibc-config.ini.tmpl" in r.stdout
        assert "\nLogStructureScope=untitled\n" in r.stdout
        assert "\nLogStructureWhen=open\n" in r.stdout
        assert "# LogStructureScope=known im Kommentar bleibt" in r.stdout
        assert "IbLoginId=${TWS_USERID}" in r.stdout  # envsubst macht run.sh
        # Original-Template unveraendert.
        assert "LogStructureWhen=never" in (tmp_path / "config.ini.tmpl").read_text()

    def test_missing_template_still_starts_run_sh(self, tmp_path: Path) -> None:
        r = self._run(tmp_path, template_exists=False)
        assert f"TMPL={tmp_path / 'config.ini.tmpl'}" in r.stdout
        assert "Original-Template" in r.stdout


class TestDialogTextEdges:
    """Grenzen des Strukturblocks (Mutationsproben BRO-0166)."""

    def _stuck(self, *structure: str) -> wd.LogDiagnosis:
        return wd.diagnose_log(
            "\n".join(
                [
                    _ibc("Click button: Log In"),
                    _ibc("detected dialog entitled: ** no title **; event=Opened"),
                    _ibc("Window structure for dialog entitled: ** no title **; event=Opened"),
                    "",
                    *structure,
                ]
            )
        )

    def test_last_text_component_before_socat_lines(self) -> None:
        d = self._stuck(
            "null(javax.swing.JRootPane){javax.swing.JRootPane}",
            "|   null(javax.swing.JLabel){JLabel: Version no longer supported}",
            "",
            "",
            *_SOCAT_REFUSED,
        )
        assert d.dialog_text == "Version no longer supported"

    def test_duplicate_texts_once(self) -> None:
        # JOptionPane mit String-Message und das Label, das sie darstellt.
        d = self._stuck(
            "null(javax.swing.JOptionPane){JOptionPane: Version no longer supported}",
            "|   null(javax.swing.JLabel){JLabel: Version no longer supported}",
        )
        assert d.dialog_text == "Version no longer supported"

    def test_titled_structure_block_after_untitled_is_ignored(self) -> None:
        d = self._stuck(
            "|   null(javax.swing.JLabel){JLabel: Version no longer supported}",
            _ibc("Window structure for dialog entitled: Other; event=Opened"),
            "|   null(javax.swing.JLabel){JLabel: Fremdtext}",
        )
        assert d.dialog_text == "Version no longer supported"


class TestMainDiagnosis:
    def test_main_uses_docker_logs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(wd, "_DEFAULT_STACKS", _stacks(paper=False))
        monkeypatch.setattr(wd, "_default_docker_inspect", _inspect({"live-tws": "unhealthy"}))
        monkeypatch.setattr(wd, "_default_http_get", _http({}))
        monkeypatch.setattr(wd, "_default_docker_logs", _logs({"live-tws": _LOG_WAITING_2FA}))
        ntfy = _Ntfy()
        monkeypatch.setattr(wd, "_default_ntfy_send", lambda url: ntfy)
        argv = ["--ntfy-url", "http://ntfy/x", "--state-file", str(tmp_path / "s.json"),
                "--no-version-check"]
        assert wd.main(argv) == wd.EXIT_OK
        assert wd.main(argv) == wd.EXIT_DOWN
        assert "Befund: wartet auf 2FA" in ntfy.calls[-1][1]


# ---- Auto-restart path and down duration (BRO-0169) ---------------------

# Last full login of the previous days: click, 2FA, config completed.
_LOG_EARLIER_FULL_LOGIN = [
    _ibc("Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT"),
    _ibc("Click button: Log In"),
    _ibc("detected dialog entitled: Second Factor Authentication; event=Opened"),
    _ibc("detected dialog entitled: Second Factor Authentication; event=Closed"),
    _ibc("Login has completed"),
    _ibc("detected dialog entitled: [Konto] Trader Workstation Configuration; event=Opened"),
    _ibc("Configuration tasks completed"),
    _ibc("detected dialog entitled: [Konto] Trader Workstation Configuration; event=Closed"),
    _ibc("detected dialog entitled: Restart in progress; event=Opened"),
    "IBC returned exit status 0",
    "autorestart file found at /home/ibgateway/Jts/x/autorestart: authentication will not be required",
    _ibc("Starting Gateway"),
    _ibc("detected frame entitled: IBKR Gateway; event=Opened"),
    _ibc("Login dialog WINDOW_OPENED: LoginState is LOGGED_OUT"),
]

# 17.12.2026: auto restart with token, then the untitled version dialog.
_LOG_RESTART_UNTITLED = "\n".join(
    [
        *_LOG_EARLIER_FULL_LOGIN,
        _ibc("detected dialog entitled: ** no title **; event=Opened"),
        *_SOCAT_REFUSED,
    ]
)

# 14.12.2026 (Monday): auto restart with token, a dialog titled "Gateway"
# stays open, no login attempt.
_LOG_RESTART_TITLED = "\n".join(
    [
        *_LOG_EARLIER_FULL_LOGIN,
        _ibc("detected frame entitled: ; event=Opened"),
        _ibc("detected dialog entitled: Gateway; event=Opened"),
        _ibc("GATEWAY"),
        "",
        _ibc("detected dialog entitled: Gateway; event=Activated"),
        *_SOCAT_REFUSED,
    ]
)

# 20.12.2026: auto restart with token that went through.
_LOG_RESTART_OK = "\n".join(
    [
        *_LOG_EARLIER_FULL_LOGIN,
        _ibc("Login has completed"),
        _ibc("detected dialog entitled: IBKR Gateway; event=Opened"),
        _ibc("detected dialog entitled: [Konto] Trader Workstation Configuration; event=Opened"),
        _ibc("Configuration tasks completed"),
        *_SOCAT_REFUSED,
    ]
)


class TestDiagnoseLogAfterRestart:
    def test_untitled_dialog_after_restart_is_stuck(self) -> None:
        d = wd.diagnose_log(_LOG_RESTART_UNTITLED)
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert d.after_restart is True
        assert d.dialog_title is None
        assert d.label() == "hängt nach Neustart an Dialog (Dialogtext nicht im Log)"

    def test_titled_dialog_after_restart_is_stuck_with_title(self) -> None:
        # "Gateway" itself is the weekly token expiry, see TestDiagnoseTokenExpiry.
        d = wd.diagnose_log(_LOG_RESTART_TITLED.replace("entitled: Gateway;", "entitled: Notice;"))
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert d.dialog_title == "Notice"
        assert d.label() == "hängt nach Neustart an Dialog „Notice“ (Dialogtext nicht im Log)"

    def test_restart_that_completed_is_unknown(self) -> None:
        d = wd.diagnose_log(_LOG_RESTART_OK)
        assert d.kind == wd.DIAG_UNKNOWN
        assert d.label() is None

    def test_titled_dialog_text_from_structure(self) -> None:
        log = "\n".join(
            [
                *_LOG_EARLIER_FULL_LOGIN,
                _ibc("detected dialog entitled: Gateway; event=Opened"),
                _ibc("Window structure for dialog entitled: Gateway; event=Opened"),
                "",
                "null(javax.swing.JRootPane){javax.swing.JRootPane}",
                "|   null(javax.swing.JLabel){JLabel: <html>Please log in again for U7654321.</html>}",
                "|   null(javax.swing.JButton){JButton: OK}",
                "",
                *_SOCAT_REFUSED,
            ]
        )
        d = wd.diagnose_log(log)
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert d.dialog_title == "Gateway"
        assert d.dialog_text == "Please log in again for [Konto]."
        assert d.label() == 'hängt nach Neustart an Dialog „Gateway“: "Please log in again for [Konto]."'

    def test_title_with_account_number_is_redacted(self) -> None:
        log = "\n".join(
            [*_LOG_EARLIER_FULL_LOGIN, _ibc("detected dialog entitled: U7654321 Notice; event=Opened")]
        )
        d = wd.diagnose_log(log)
        assert d.dialog_title == "[Konto] Notice"
        assert "U7654321" not in d.label()

    @pytest.mark.parametrize(
        "account",
        [
            "U1234567",
            "DU1234567",
            "DUQ123456",
            "DUP123456",
            "F1234567",
            "DF1234567",
            "DI1234567",
        ],
    )
    def test_every_account_form_is_redacted_in_dialog_text(self, account: str) -> None:
        log = _LOG_STUCK_DIALOG_WITH_TEXT.replace("DU1234567", account)
        assert account in log
        d = wd.diagnose_log(log)
        assert "[Konto]" in d.dialog_text
        assert account not in d.label()

    def test_account_redaction_matches_the_service(self) -> None:
        # The watchdog runs standalone and keeps its own copy of the pattern.
        assert wd._ACCOUNT_RE.pattern == ib_errors._ACCOUNT_ID_RE.pattern

    def test_last_opened_titled_dialog_is_named(self) -> None:
        log = "\n".join(
            [
                *_LOG_EARLIER_FULL_LOGIN,
                _ibc("detected dialog entitled: First; event=Opened"),
                _ibc("detected dialog entitled: Second; event=Opened"),
                _ibc("detected dialog entitled: First; event=Closed"),
                _ibc("detected dialog entitled: First; event=Opened"),
            ]
        )
        assert wd.diagnose_log(log).dialog_title == "First"

    def test_titled_dialog_closed_after_restart_is_unknown(self) -> None:
        log = "\n".join(
            [
                *_LOG_EARLIER_FULL_LOGIN,
                _ibc("detected dialog entitled: Gateway; event=Opened"),
                _ibc("detected dialog entitled: Gateway; event=Closed"),
            ]
        )
        assert wd.diagnose_log(log).kind == wd.DIAG_UNKNOWN

    def test_titled_dialog_after_login_click_stays_unknown(self) -> None:
        # BRO-0166 behaviour after a login click is unchanged: only the
        # untitled dialog counts there.
        log = "\n".join(
            [
                _ibc("Click button: Log In"),
                _ibc("detected dialog entitled: Gateway; event=Opened"),
            ]
        )
        assert wd.diagnose_log(log).kind == wd.DIAG_UNKNOWN

    def test_login_click_after_window_is_full_login(self) -> None:
        d = wd.diagnose_log(_LOG_STUCK_DIALOG)
        assert d.after_restart is False
        assert d.label().startswith("hängt an Dialog nach Login")


class TestDownDuration:
    def _live_down(self, state: Path, ntfy: _Ntfy, now: datetime) -> None:
        _run(_stacks(paper=False), state_file=state, now=now,
             inspect_map={"live-tws": "unhealthy"}, http_map={"http://live/v1/health": False},
             ntfy=ntfy, recreate=_Recreate())

    def test_alarm_states_minutes_then_hours(self, tmp_path: Path) -> None:
        state, ntfy = tmp_path / "s.json", _Ntfy()
        for i in range(2):
            self._live_down(state, ntfy, _NOW + timedelta(minutes=15 * i))
        assert "down seit 15 min (2 Läufe," in ntfy.calls[-1][1]

        # Re-alert after 26 h of the same episode.
        self._live_down(state, ntfy, _NOW + timedelta(hours=26))
        assert "down seit 26 h (3 Läufe," in ntfy.calls[-1][1]

    def test_recovery_starts_a_new_episode(self, tmp_path: Path) -> None:
        state, ntfy = tmp_path / "s.json", _Ntfy()
        for i in range(2):
            self._live_down(state, ntfy, _NOW + timedelta(minutes=15 * i))
        _run(_stacks(paper=False), state_file=state, now=_NOW + timedelta(hours=1),
             inspect_map={"live-tws": "healthy"}, http_map={"http://live/v1/health": True},
             ntfy=ntfy, recreate=_Recreate())
        assert "down_since" not in json.loads(state.read_text())["stacks"]["live"]

        later = _NOW + timedelta(hours=30)
        for i in range(2):
            self._live_down(state, ntfy, later + timedelta(minutes=15 * i))
        assert "down seit 15 min (2 Läufe," in ntfy.calls[-1][1]

    def test_old_state_without_down_since_counts_from_this_run(self, tmp_path: Path) -> None:
        state, ntfy = tmp_path / "s.json", _Ntfy()
        state.write_text(json.dumps({"stacks": {"live": {
            "consecutive_down": 5, "last_alert": None, "recreated_this_episode": False,
        }}}))
        self._live_down(state, ntfy, _NOW)
        assert "down seit 0 min (6 Läufe," in ntfy.calls[-1][1]

    def test_unreadable_down_since_says_unknown(self) -> None:
        assert wd._down_duration({"down_since": "kaputt"}, _NOW) == "unbekannt"
        assert wd._down_duration({}, _NOW) == "unbekannt"

    @pytest.mark.parametrize(
        ("minutes", "text"),
        [(0, "0 min"), (119, "119 min"), (120, "2 h"), (179, "2 h"), (26 * 60, "26 h")],
    )
    def test_duration_switches_to_hours_at_two_hours(self, minutes: int, text: str) -> None:
        st = {"down_since": (_NOW - timedelta(minutes=minutes)).isoformat()}
        assert wd._down_duration(st, _NOW) == text

    def test_first_down_run_restarts_a_stale_episode(self, tmp_path: Path) -> None:
        # A down_since left over in a hand-edited or old state must not
        # stretch the next episode.
        state, ntfy = tmp_path / "s.json", _Ntfy()
        state.write_text(json.dumps({"stacks": {"live": {
            "consecutive_down": 0, "last_alert": None, "recreated_this_episode": False,
            "down_since": (_NOW - timedelta(days=3)).isoformat(),
        }}}))
        for i in range(2):
            self._live_down(state, ntfy, _NOW + timedelta(minutes=15 * i))
        assert "down seit 15 min (2 Läufe," in ntfy.calls[-1][1]

    def test_naive_down_since_says_unknown_instead_of_raising(self) -> None:
        naive = _NOW.replace(tzinfo=None).isoformat()
        assert wd._down_duration({"down_since": naive}, _NOW) == "unbekannt"


# ---- Weekly token expiry and automatic live recreate (BRO-0174) ----------

# Text of the dialog "Gateway" as seen on the Xvfb screenshot of 21.12.2026.
_TOKEN_EXPIRED_TEXT = (
    "Connection to server failed: The security tokens associated with your "
    "login credentials have expired (routinely) in accordance with our security "
    "protocols. Please manually enter your username and password to access IBKR "
    "Gateway."
)


def _gateway_dialog_with_text(text: str) -> str:
    """Token restart, then "Gateway" with an IBC structure block (scope unknown)."""
    return "\n".join(
        [
            *_LOG_EARLIER_FULL_LOGIN,
            _ibc("detected dialog entitled: Gateway; event=Opened"),
            _ibc("Window structure for dialog entitled: Gateway; event=Opened"),
            "",
            "null(javax.swing.JRootPane){javax.swing.JRootPane}",
            f"|   null(javax.swing.JLabel){{JLabel: <html>{text}</html>}}",
            "|   null(javax.swing.JButton){JButton: OK}",
            "",
            *_SOCAT_REFUSED,
        ]
    )


class TestDiagnoseTokenExpiry:
    def test_gateway_dialog_after_token_restart(self) -> None:
        d = wd.diagnose_log(_LOG_RESTART_TITLED)
        assert d.kind == wd.DIAG_TOKEN_EXPIRED
        assert d.dialog_text is None
        assert d.label() == (
            "Anmelde-Token bei IBKR abgelaufen (wöchentlich), "
            "Dialog „Gateway“ nach Neustart offen"
        )

    def test_path_before_found_counts_as_token(self) -> None:
        log = _LOG_RESTART_TITLED.replace(
            "autorestart file found at /home/ibgateway/Jts/x/autorestart:",
            "autorestart file /home/ibgateway/Jts/x/autorestart found:",
        )
        assert log != _LOG_RESTART_TITLED
        assert wd.diagnose_log(log).kind == wd.DIAG_TOKEN_EXPIRED

    def test_version_dialog_after_token_restart_is_not(self) -> None:
        assert wd.diagnose_log(_LOG_RESTART_UNTITLED).kind == wd.DIAG_STUCK_DIALOG

    def test_expiry_text_in_structure_block(self) -> None:
        d = wd.diagnose_log(_gateway_dialog_with_text(_TOKEN_EXPIRED_TEXT))
        assert d.kind == wd.DIAG_TOKEN_EXPIRED
        assert "have expired (routinely)" in d.dialog_text

    def test_expiry_text_behind_the_alarm_limit_counts(self) -> None:
        d = wd.diagnose_log(_gateway_dialog_with_text("x" * 400 + " " + _TOKEN_EXPIRED_TEXT))
        assert d.kind == wd.DIAG_TOKEN_EXPIRED
        assert len(d.dialog_text) == wd._DIALOG_TEXT_MAX

    @pytest.mark.parametrize(
        "text",
        [
            "Connection to server failed: Server not reachable.",
            "Your password has expired.",
            "The security tokens are invalid.",
        ],
    )
    def test_other_text_is_not(self, text: str) -> None:
        d = wd.diagnose_log(_gateway_dialog_with_text(text))
        assert d.kind == wd.DIAG_STUCK_DIALOG
        assert text in d.label()

    @pytest.mark.parametrize(
        "marker", ["autorestart file not found: full authentication will be required", None]
    )
    def test_restart_without_token_is_not(self, marker: str | None) -> None:
        lines = _LOG_RESTART_TITLED.splitlines()
        idx = next(i for i, line in enumerate(lines) if line.startswith("autorestart file"))
        lines[idx : idx + 1] = [marker] if marker else []
        assert wd.diagnose_log("\n".join(lines)).kind == wd.DIAG_STUCK_DIALOG

    def test_gateway_started_again_after_the_dialog_is_not(self) -> None:
        # The process with the dialog is gone, no new login window yet.
        log = _LOG_RESTART_TITLED + (
            "\nautorestart file found at /x: authentication will not be required"
        )
        assert wd.diagnose_log(log).kind != wd.DIAG_TOKEN_EXPIRED

    def test_completed_login_means_the_token_was_accepted(self) -> None:
        log = _LOG_RESTART_TITLED.replace(
            _ibc("GATEWAY"), _ibc("Login has completed")
        )
        assert "Login has completed" in log.split("WINDOW_OPENED")[-1]
        assert wd.diagnose_log(log).kind == wd.DIAG_STUCK_DIALOG

    def test_closed_dialog_is_not(self) -> None:
        log = _LOG_RESTART_TITLED + "\n" + _ibc("detected dialog entitled: Gateway; event=Closed")
        assert wd.diagnose_log(log).kind == wd.DIAG_UNKNOWN

    def test_full_login_with_open_2fa_is_waiting(self) -> None:
        # The recreated container: no token, login click, 2FA push.
        log = _LOG_RESTART_TITLED + "\n" + _LOG_WAITING_2FA
        assert wd.diagnose_log(log).kind == wd.DIAG_WAITING_2FA


# Monday 21.12.2026, Europe/Vienna is UTC+1. The auto restart ran at 06:00.
def _monday(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 21, hour, minute, tzinfo=ZoneInfo("Europe/Vienna")).astimezone(
        timezone.utc
    )


class _LiveRig:
    """Drives wd.run() for live with one shared event list, to check the order."""

    CMD = "https://ntfy.sh/cmd-xyz"

    def __init__(self, tmp_path: Path, *, recreate_ok: bool = True) -> None:
        self.state_file = tmp_path / "s.json"
        self.recreate_ok = recreate_ok
        self.ntfy_ok = True
        self.events: list[tuple] = []
        self.latch_on_disk: list[bool] = []
        self.paper_recreate = _Recreate()

    def _ntfy(self, title: str, message: str, priority: str, actions=None) -> bool:
        self.events.append(("ntfy", title, message, priority, actions))
        return self.ntfy_ok

    def _recreate_live(self) -> bool:
        self.latch_on_disk.append(
            bool(json.loads(self.state_file.read_text())["stacks"]["live"].get(wd._LIVE_LATCH))
        )
        self.events.append(("recreate",))
        return self.recreate_ok

    def run(
        self,
        now: datetime,
        log: str = _LOG_RESTART_TITLED,
        *,
        health: str = "unhealthy",
        enabled: bool = True,
        not_before: time = time(7, 0),
        stacks=None,
    ) -> wd.StackOutcome:
        """One watchdog run, returns the outcome; events are reset first."""
        self.events = []
        live = wd.LiveAutoRecreate(
            recreate=self._recreate_live,
            not_before=not_before,
            tz=ZoneInfo("Europe/Vienna"),
        )
        return wd.run(
            stacks=stacks or _stacks(paper=False),
            state_file=self.state_file,
            now=now,
            down_threshold=2,
            realert_hours=6.0,
            auto_recreate_paper=True,
            docker_inspect=lambda c: health,
            http_get=lambda u: health == "healthy",
            ntfy_send=self._ntfy,
            recreate=self.paper_recreate,
            command_topic_url=self.CMD,
            docker_logs=lambda c: log,
            live_recreate=live if enabled else None,
        )[0]

    @property
    def kinds(self) -> list[str]:
        return [e[0] for e in self.events]

    def morning(self) -> None:
        """06:15 to 06:45: down, alarmed at 06:30, no recreate."""
        for minute in (15, 30, 45):
            self.run(_monday(6, minute))
            assert "recreate" not in self.kinds


class TestLiveAutoRecreate:
    def test_before_the_time_alarm_with_button_no_recreate(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.run(_monday(6, 15))
        assert rig.events == []
        out = rig.run(_monday(6, 30))
        assert out.alerted is True and out.recreated is False
        ((_k, title, message, prio, actions),) = rig.events
        assert "DOWN" in title and prio == "urgent"
        assert "Befund: Anmelde-Token bei IBKR abgelaufen (wöchentlich)" in message
        assert "Automatischer Neustart ab 07:00 Uhr" in message
        assert "Früher geht es über den Knopf" in message
        assert "recreate-live" in actions and rig.CMD in actions
        rig.run(_monday(6, 59))
        assert rig.events == []

    def test_first_run_from_the_time_announces_then_recreates_once(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        out = rig.run(_monday(7, 0))
        assert rig.kinds == ["ntfy", "recreate"]
        _k, title, message, prio, actions = rig.events[0]
        assert title.isascii()  # HTTP header
        assert prio == "high" and actions is None
        assert "Anmelde-Token bei IBKR abgelaufen" in message
        assert "tws wird jetzt neu gestartet, bitte 2FA am Handy bestätigen" in message
        assert "down seit 45 min" in message
        assert out.recreated is True and out.up is False
        assert rig.latch_on_disk == [True]  # latch saved before the recreate
        assert rig.paper_recreate.calls == []

    def test_time_is_local_also_in_summer(self) -> None:
        # 05:00 UTC is 07:00 in summer, but only 06:00 in winter.
        live = wd.LiveAutoRecreate(lambda: True, time(7, 0), ZoneInfo("Europe/Vienna"))
        assert live.due(datetime(2026, 7, 6, 5, 0, tzinfo=timezone.utc)) is True
        assert live.due(datetime(2026, 7, 6, 4, 59, tzinfo=timezone.utc)) is False
        assert live.due(datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc)) is False
        assert live.due(datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc)) is True

    def test_configured_time_counts(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.run(_monday(8, 0), not_before=time(8, 30))
        rig.run(_monday(8, 15), not_before=time(8, 30))
        assert rig.kinds == ["ntfy"] and "ab 08:30 Uhr" in rig.events[0][2]
        rig.run(_monday(8, 30), not_before=time(8, 30))
        assert rig.kinds == ["ntfy", "recreate"]

    def test_threshold_still_applies_after_the_time(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.run(_monday(9, 0))
        assert rig.events == []
        rig.run(_monday(9, 15))
        assert rig.kinds == ["ntfy", "recreate"]

    def test_next_run_reports_2fa_with_button_and_no_second_recreate(
        self, tmp_path: Path
    ) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        rig.run(_monday(7, 0))
        # 07:15, inside the re-alert window of the 06:30 alarm.
        out = rig.run(_monday(7, 15), _LOG_WAITING_2FA)
        assert out.alerted is True and out.recreated is False
        ((_k, title, message, prio, actions),) = rig.events
        assert "DOWN" in title and prio == "urgent"
        assert "Befund: wartet auf 2FA" in message
        assert "Automatischer Neustart lief bereits, ein weiterer folgt nicht" in message
        assert "recreate-live" in actions
        # Then the normal re-alert window again.
        rig.run(_monday(7, 30), _LOG_WAITING_2FA)
        assert rig.events == []
        rig.run(_monday(13, 15), _LOG_WAITING_2FA)
        assert rig.kinds == ["ntfy"]

    def test_same_finding_again_in_the_episode_never_recreates_twice(
        self, tmp_path: Path
    ) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        rig.run(_monday(7, 0))
        for i in range(1, 100):  # the next day included, state from disk each time
            rig.run(_monday(7, 0) + timedelta(minutes=15 * i))
            assert "recreate" not in rig.kinds
        assert len(rig.latch_on_disk) == 1

    def test_new_episode_after_recovery_can_recreate_again(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        rig.run(_monday(7, 0))
        rig.run(_monday(7, 15), _LOG_WAITING_2FA)  # sends the follow-up alarm
        out = rig.run(_monday(7, 30), health="healthy")
        assert out.recovered is True and "WIEDER OK" in rig.events[0][1]
        st = wd.WatchdogState.load(rig.state_file).for_stack("live")
        assert wd._LIVE_LATCH not in st and wd._LIVE_FOLLOWUP_SENT not in st

        week = timedelta(days=7)
        rig.run(_monday(6, 45) + week)
        rig.run(_monday(7, 0) + week)
        assert rig.kinds == ["ntfy", "recreate"]
        # The follow-up alarm is due again as well.
        rig.run(_monday(7, 15) + week, _LOG_WAITING_2FA)
        assert rig.kinds == ["ntfy"]

    def test_starting_after_the_recreate_does_not_end_the_episode(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        rig.run(_monday(7, 0))
        out = rig.run(_monday(7, 5), health="starting")
        assert out.up is True and rig.events == []  # still booting, no "WIEDER OK"
        # Still "starting" at the next regular run: a restart loop, not up.
        out = rig.run(_monday(7, 15), health="starting")
        assert out.up is False
        assert rig.kinds == ["ntfy"] and "DOWN" in rig.events[0][1]
        rig.run(_monday(7, 30))
        assert "recreate" not in rig.kinds
        assert rig.run(_monday(7, 45), health="healthy").recovered is True

    def test_starting_without_own_recreate_as_before(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        assert rig.run(_monday(6, 50), health="starting").recovered is True

    def test_failed_recreate_alarms_at_once_and_is_not_repeated(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path, recreate_ok=False)
        rig.morning()
        out = rig.run(_monday(7, 0))
        assert rig.kinds == ["ntfy", "recreate", "ntfy"]
        assert out.recreated is False and out.alerted is True
        _k, title, message, _p, actions = rig.events[-1]
        assert "DOWN" in title and "recreate-live" in actions
        assert "Automatischer Neustart ist fehlgeschlagen, ein weiterer folgt nicht" in message
        rig.run(_monday(7, 15))
        assert rig.events == []

    def test_failed_announcement_postpones_the_recreate(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()
        rig.ntfy_ok = False
        rig.run(_monday(7, 0))
        assert "recreate" not in rig.kinds
        rig.ntfy_ok = True
        rig.run(_monday(7, 15))
        assert rig.kinds == ["ntfy", "recreate"]

    def test_unsaved_latch_means_no_recreate(self) -> None:
        def persist() -> None:
            raise OSError("disk full")

        ntfy, calls = _Ntfy(), []
        st: dict = {"down_since": _monday(6, 15).isoformat()}
        result = wd._auto_recreate_live(
            _stacks(paper=False)[0], st, now=_monday(7, 0),
            live_recreate=wd.LiveAutoRecreate(
                lambda: calls.append(1) or True, time(7, 0), timezone.utc
            ),
            ntfy_send=ntfy, persist=persist,
        )
        assert result is None
        assert calls == [] and ntfy.calls == [] and wd._LIVE_LATCH not in st

    def test_crash_during_the_recreate_keeps_the_latch(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.morning()

        def killed() -> bool:
            rig.events.append(("recreate",))
            raise KeyboardInterrupt

        rig._recreate_live = killed  # type: ignore[method-assign]
        with pytest.raises(KeyboardInterrupt):
            rig.run(_monday(7, 0))
        assert rig.kinds == ["ntfy", "recreate"]
        rig.run(_monday(7, 15))
        assert rig.kinds == ["ntfy"] and "DOWN" in rig.events[0][1]

    def test_interrupted_state_write_keeps_the_latch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # A truncated state file would load as a fresh one, without the latch.
        path = tmp_path / "s.json"
        state = wd.WatchdogState()
        state.for_stack("live")[wd._LIVE_LATCH] = "x"
        state.save(path)
        write_text = Path.write_text

        def torn(self: Path, data: str, **kw) -> int:
            write_text(self, data[:5], **kw)
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_text", torn)
        with pytest.raises(OSError):
            state.save(path)
        assert wd.WatchdogState.load(path).for_stack("live")[wd._LIVE_LATCH] == "x"

    def test_switched_off_only_alarms(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        rig.run(_monday(7, 0), enabled=False)
        rig.run(_monday(7, 15), enabled=False)
        assert rig.kinds == ["ntfy"]
        _k, _t, message, prio, actions = rig.events[0]
        assert message.endswith("Manueller Recovery nötig (2FA am Handy) - siehe Runbook.")
        assert "Automatischer Neustart" not in message
        assert prio == "urgent" and "recreate-live" in actions
        for i in range(2, 20):
            rig.run(_monday(7, 0) + timedelta(minutes=15 * i), enabled=False)
            assert rig.events == []

    @pytest.mark.parametrize(
        "log",
        [
            _LOG_WAITING_2FA,
            _LOG_STUCK_DIALOG,
            _LOG_RESTART_UNTITLED,
            _LOG_RESTART_OK,
            _LOG_INCONSPICUOUS,
            _gateway_dialog_with_text("Connection to server failed."),
            "",
        ],
    )
    def test_other_findings_never_recreate(self, tmp_path: Path, log: str) -> None:
        rig = _LiveRig(tmp_path)
        for i in range(4):
            rig.run(_monday(9, 0) + timedelta(minutes=15 * i), log)
            assert "recreate" not in rig.kinds
            if i == 1:
                assert "Manueller Recovery nötig" in rig.events[0][2]

    @pytest.mark.parametrize("health", ["missing", "exited"])
    def test_container_not_running_never_recreates(self, tmp_path: Path, health: str) -> None:
        rig = _LiveRig(tmp_path)
        for i in range(3):
            rig.run(_monday(9, 0) + timedelta(minutes=15 * i), health=health)
            assert "recreate" not in rig.kinds

    def test_paper_with_the_same_log_uses_the_paper_path(self, tmp_path: Path) -> None:
        rig = _LiveRig(tmp_path)
        for i in range(3):
            rig.run(_monday(9, 0) + timedelta(minutes=15 * i), stacks=_stacks(live=False))
            assert "recreate" not in rig.kinds
        assert rig.paper_recreate.calls == ["paper"]


class TestLiveAutoRecreateMain:
    """main() with env settings and the real script runner."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("BG_WATCHDOG_AUTO_RECREATE_LIVE", "BG_WATCHDOG_LIVE_RECREATE_FROM",
                     "BG_ALLOW_LIVE_RECREATE"):
            monkeypatch.delenv(name, raising=False)

    def _settings(self, *argv: str) -> wd.LiveAutoRecreate | None:
        return wd._live_auto_recreate(wd._build_parser().parse_args(list(argv)))

    def test_defaults_on_at_seven_in_vienna(self) -> None:
        live = self._settings()
        assert live.not_before == time(7, 0)
        assert str(live.tz) == "Europe/Vienna"
        args = wd._build_parser().parse_args([])
        assert args.live_recreate_script == _REPO_ROOT / "ops" / "recreate-tws-live.sh"
        assert args.live_recreate_script.is_file()

    @pytest.mark.parametrize(
        ("value", "on"),
        [("1", True), ("", True), ("yes", True), ("0", False), ("off", False), ("nein", False)],
    )
    def test_env_switch(self, monkeypatch: pytest.MonkeyPatch, value: str, on: bool) -> None:
        monkeypatch.setenv("BG_WATCHDOG_AUTO_RECREATE_LIVE", value)
        assert (self._settings() is not None) is on

    def test_cli_switch(self) -> None:
        assert self._settings("--no-auto-recreate-live") is None

    @pytest.mark.parametrize(
        ("value", "expected"), [("08:30", time(8, 30)), (" 6:15 ", time(6, 15)), ("", time(7, 0))]
    )
    def test_env_time(self, monkeypatch: pytest.MonkeyPatch, value: str, expected: time) -> None:
        monkeypatch.setenv("BG_WATCHDOG_LIVE_RECREATE_FROM", value)
        assert self._settings().not_before == expected

    @pytest.mark.parametrize("value", ["25:00", "sieben", "07:00  # Kommentar"])
    def test_bad_time_disables_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str
    ) -> None:
        monkeypatch.setenv("BG_WATCHDOG_LIVE_RECREATE_FROM", value)
        assert self._settings() is None
        assert "BG_WATCHDOG_LIVE_RECREATE_FROM" in capsys.readouterr().err

    def test_missing_tzdata_disables_with_warning(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def missing(key: str):
            raise ZoneInfoNotFoundError(key)

        monkeypatch.setattr(wd, "ZoneInfo", missing)
        assert self._settings() is None
        assert "tzdata" in capsys.readouterr().err

    def test_main_runs_the_script_with_opt_in(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        script = tmp_path / "recreate-live.sh"
        script.write_text(
            f'echo "allow=$BG_ALLOW_LIVE_RECREATE repo=$BG_LIVE_REPO_DIR args=$#" >> "{tmp_path}/calls"\n'
        )
        monkeypatch.setenv("BG_LIVE_REPO_DIR", "/some/live/repo")
        monkeypatch.setattr(wd, "_DEFAULT_STACKS", _stacks(paper=False))
        monkeypatch.setattr(wd, "_default_docker_inspect", _inspect({"live-tws": "unhealthy"}))
        monkeypatch.setattr(wd, "_default_http_get", _http({}))
        monkeypatch.setattr(wd, "_default_docker_logs", _logs({"live-tws": _LOG_RESTART_TITLED}))
        ntfy = _Ntfy()
        monkeypatch.setattr(wd, "_default_ntfy_send", lambda url: ntfy)
        argv = ["--ntfy-url", "http://ntfy/x", "--state-file", str(tmp_path / "s.json"),
                "--no-version-check", "--live-recreate-from", "00:00",
                "--live-recreate-script", str(script)]
        assert wd.main(argv) == wd.EXIT_OK
        assert not (tmp_path / "calls").exists()
        assert wd.main(argv) == wd.EXIT_DOWN
        assert wd.main(argv) == wd.EXIT_DOWN
        assert (tmp_path / "calls").read_text() == "allow=yes repo=/some/live/repo args=0\n"

    @pytest.mark.parametrize("body", ["exit 2\n", None])
    def test_script_failure_or_missing_script_is_false(
        self, tmp_path: Path, body: str | None
    ) -> None:
        script = tmp_path / "x.sh"
        if body is not None:
            script.write_text(body)
        assert wd._default_recreate_live(script)() is False

    @pytest.mark.skipif(os.name == "nt", reason="docker shim needs a POSIX PATH")
    def test_real_script_saves_the_log_then_recreates_once(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # ops/recreate-tws-live.sh itself, only docker is a shim.
        for name in ("bin", "repo", "crash"):
            (tmp_path / name).mkdir()
        shim = tmp_path / "bin" / "docker"
        shim.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{tmp_path}/calls"\n')
        shim.chmod(0o755)
        (tmp_path / "repo" / ".env").write_text("")
        monkeypatch.delenv("BG_ENV_FILE", raising=False)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("BG_LIVE_REPO_DIR", str(tmp_path / "repo"))
        monkeypatch.setenv("BG_CRASH_LOG_DIR", str(tmp_path / "crash"))
        assert self._settings().recreate() is True
        calls = (tmp_path / "calls").read_text().splitlines()
        assert calls[0] == "logs broker-gateway-tws"
        assert calls[1:] == ["compose --env-file .env -f compose.yaml up -d --force-recreate tws"]
        assert len(list((tmp_path / "crash").glob("tws-crash-*.log"))) == 1
