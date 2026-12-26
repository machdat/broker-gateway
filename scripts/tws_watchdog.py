#!/usr/bin/env python3
"""tws-Watchdog: erkennt einen dauerhaft toten tws-Stack, alarmiert per
ntfy-Push und heilt den Paper-Stack automatisch (Karte 53c10ff4).

Hintergrund: Der Live-tws-Stack war von ~22.06. bis 28.06.2026 unbemerkt
down (der IB-Gateway-Java-Listener im tws-Container war tot), weil es
weder Alerting noch Auto-Recovery gab. Der v2.5.3-Socket-Reconnect deckt
nur einen Socket-Abriss ab, nicht den Tod des Listener-Prozesses; der
v2.5.5-Healthcheck *erkennt* den toten Listener (Container -> unhealthy),
loest aber keine Reaktion aus.

Dieser Watchdog laeuft periodisch (systemd-Timer, analog doc-drift) und
prueft pro ueberwachtem Stack zwei Token-freie Signale:

1. **tws-Container-Health** via ``docker inspect`` - seit v2.5.5 spiegelt
   der Healthcheck den IB-Gateway-API-Listener, ``unhealthy`` ist also
   genau der Vorfall-Zustand.
2. **gateway-Erreichbarkeit** via ``GET /v1/health`` - faengt den Fall
   ab, dass der ganze gateway-Container weg ist.

Reaktion bei dauerhaftem Down (>= ``down_threshold`` konsekutive Laeufe):

- **ntfy-Push** auf das konfigurierte Topic (aktiver Handy-Alarm).
- **Paper**: ``ops/recreate-tws.sh paper`` force-recreatet den tws-
  Container (kein 2FA noetig) - genau einmal pro Down-Episode.
- **Live**: NUR Alarm. Das Live-Konto nutzt Mobile-2FA, ein
  vollautomatischer Recovery ist damit ausgeschlossen (Operator
  bestaetigt am Handy, siehe docs/runbooks/tws-recovery.md).

Zustand (konsekutive Down-Zaehler, letzter Alarm-Zeitpunkt, ob in dieser
Episode schon recreatet wurde) liegt in einer JSON-State-Datei, damit der
zustandslose Timer-Lauf Schwellen und Anti-Spam umsetzen kann.

Zusaetzlich (Karte BRO-0165) vergleicht der Watchdog hoechstens einmal pro
Tag (UTC) die IB-Gateway-Version der laufenden tws-Container (Image-Label
``org.opencontainers.image.version``) mit dem aktuellen Upstream-``stable``
bei ghcr.io und meldet einen veralteten Stand per ntfy mit Prioritaet
``low``. Hintergrund: Am 17.12.2026 kuendigte IBKR 10.45.1f ab, beide tws
blieben am Versions-Dialog haengen, ohne dass jemand die Version sah. Der
Check pullt und recreatet NIE (Live kostet 2FA, Versionswechsel ist
Operator-Entscheidung) und beeinflusst den Exit-Code nicht; schlaegt die
Upstream-Abfrage fehl, gibt es keinen Alarm.

Ist ein Stack down, liest der Watchdog ausserdem die letzten Zeilen von
``docker logs`` des tws-Containers und ordnet den Zustand ein (Karte
BRO-0166): wartet auf 2FA, haengt an einem Dialog nach dem Login (mit dem
Dialogtext, sofern IBC die Fensterstruktur loggt, siehe compose.yaml
``LOG_STRUCTURE_*``) oder unbekannt. Der ntfy-Text nennt den Befund. Haengt
der Paper-Container nach dem Auto-Recreate wieder am selben Befund, sagt
ein einmaliger Alarm, dass ein Recreate nicht hilft. Der Watchdog klickt
nie auf Dialoge und recreatet deswegen nicht zusaetzlich.

Exit-Codes (fuer systemd-Sichtbarkeit, analog doc-drift):
- ``0`` - alle ueberwachten Stacks up (oder Down noch unter Schwelle).
- ``1`` - mindestens ein Stack dauerhaft down (Alarm ausgeloest).
- ``3`` - Konfigurations-/Voraussetzungsfehler (z.B. ntfy-URL fehlt).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # noqa: S404 - docker/recreate-Aufruf ist beabsichtigt
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (_REPO_ROOT, _REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import httpx  # noqa: E402

EXIT_OK = 0
EXIT_DOWN = 1
EXIT_CONFIG = 3

_DEFAULT_STATE_FILE = Path("/var/lib/broker-gateway/tws-watchdog-state.json")
_DEFAULT_DOWN_THRESHOLD = 2  # konsekutive Laeufe, bevor alarmiert wird
_DEFAULT_REALERT_HOURS = 6.0  # erneuter Alarm fruehestens nach N Stunden
_DEFAULT_RECREATE_SCRIPT = _REPO_ROOT / "ops" / "recreate-tws.sh"
_HTTP_TIMEOUT_S = 8.0
_DOCKER_TIMEOUT_S = 15.0
_RECREATE_TIMEOUT_S = 180.0
# Zeilen aus ``docker logs --tail``. Grosszuegig, weil nach einem Haenger
# socat-Fehlerzeilen den Login-Abschnitt nach oben schieben (BRO-0166).
_DOCKER_LOG_TAIL = 20000
_DIALOG_TEXT_MAX = 300
_STRUCTURE_MAX_LINES = 400  # Obergrenze fuer einen IBC-Strukturblock

# Upstream-Referenz fuer die Versionspruefung (BRO-0165). Anonymer Pull-
# Token von ghcr.io, kein Zugangsdatum von uns.
_UPSTREAM_REGISTRY = "https://ghcr.io"
_UPSTREAM_REPO = "gnzsnz/ib-gateway"
_UPSTREAM_TAG = "stable"
_VERSION_LABEL = "org.opencontainers.image.version"
_MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class WatchdogError(RuntimeError):
    """Konfigurations- oder Voraussetzungsfehler im Watchdog."""


@dataclass(frozen=True)
class StackConfig:
    """Statische Beschreibung eines ueberwachten Stacks."""

    name: str  # "live" | "paper"
    tws_container: str  # Docker-Container-Name des tws-Service
    health_url: str  # GET .../v1/health
    is_paper: bool  # nur Paper wird auto-recreatet (kein 2FA)


# Default-Topologie auf cma-pi-1 (siehe ops/build-gateway.sh).
_DEFAULT_STACKS: tuple[StackConfig, ...] = (
    StackConfig(
        name="live",
        tws_container="broker-gateway-tws",
        health_url="http://localhost:4000/v1/health",
        is_paper=False,
    ),
    StackConfig(
        name="paper",
        tws_container="broker-gateway-paper-tws",
        health_url="http://localhost:4001/v1/health",
        is_paper=True,
    ),
)


@dataclass
class StackCheck:
    """Ergebnis eines einzelnen Stack-Checks."""

    stack: str
    up: bool
    tws_health: str  # "healthy" | "unhealthy" | "starting" | "missing" | "error"
    gateway_ok: bool
    reason: str
    diagnosis: "LogDiagnosis | None" = None  # nur bei down und mit Log-Quelle


@dataclass
class StackOutcome:
    """Was fuer einen Stack in diesem Lauf passiert ist (fuer Tests/Report)."""

    stack: str
    up: bool
    consecutive_down: int
    alerted: bool = False
    recreated: bool = False
    recovered: bool = False
    reason: str = ""


@dataclass
class WatchdogState:
    """Persistenter Zustand pro Stack zwischen den Timer-Laeufen."""

    # stack -> {"consecutive_down": int, "last_alert": iso|None,
    #           "recreated_this_episode": bool}
    stacks: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Versionspruefung (BRO-0165): {"last_check_date": "YYYY-MM-DD"|None}
    version_check: dict[str, Any] = field(default_factory=dict)

    def for_stack(self, name: str) -> dict[str, Any]:
        return self.stacks.setdefault(
            name,
            {"consecutive_down": 0, "last_alert": None, "recreated_this_episode": False},
        )

    @classmethod
    def load(cls, path: Path) -> "WatchdogState":
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, ValueError, OSError):
            # Korrupter State darf den Watchdog nicht lahmlegen - frisch starten.
            return cls()
        stacks = raw.get("stacks") if isinstance(raw, dict) else None
        version_check = raw.get("version_check") if isinstance(raw, dict) else None
        return cls(
            stacks=stacks if isinstance(stacks, dict) else {},
            version_check=version_check if isinstance(version_check, dict) else {},
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"stacks": self.stacks, "version_check": self.version_check},
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )


# Typ-Aliase fuer die injizierbaren Hooks (Tests reichen Fakes rein).
DockerInspectFn = Callable[[str], str]
HttpGetFn = Callable[[str], bool]
NtfySendFn = Callable[..., bool]  # (title, message, priority, actions=None) -> ok
RecreateFn = Callable[[str], bool]  # (stack_name) -> ok
DockerLogsFn = Callable[[str], str]  # (container) -> letzte Log-Zeilen
LocalVersionFn = Callable[[str], "str | None"]  # (container) -> Label oder None
UpstreamVersionFn = Callable[[], "str | None"]  # () -> Label von stable oder None


# ---- Signal-Erfassung ---------------------------------------------------


def _default_docker_inspect(container: str) -> str:
    """Liefert den Health-Status eines Containers via ``docker inspect``.

    Rueckgaben: "healthy" | "unhealthy" | "starting" | "none" | "missing".
    "none" = Container laeuft, hat aber keinen Healthcheck (sollte hier
    nicht vorkommen, wird wie up behandelt). "missing" = Container existiert
    nicht / Docker-Fehler.
    """
    try:
        proc = subprocess.run(  # noqa: S603
            [
                "docker",
                "inspect",
                "-f",
                "{{if .State.Health}}{{.State.Health.Status}}"
                "{{else}}{{.State.Status}}{{end}}",
                container,
            ],
            capture_output=True,
            text=True,
            timeout=_DOCKER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return "missing"
    if proc.returncode != 0:
        return "missing"
    status = proc.stdout.strip().lower()
    return status or "missing"


def _default_http_get(url: str) -> bool:
    """True, wenn ``GET url`` mit HTTP 200 antwortet."""
    try:
        resp = httpx.get(url, timeout=_HTTP_TIMEOUT_S)
    except httpx.HTTPError:
        return False
    return resp.status_code == 200


def _default_docker_logs(container: str) -> str:
    """Letzte Zeilen von ``docker logs`` (stdout und stderr zusammen).

    Leerer Text, wenn der Container fehlt oder Docker nicht antwortet.
    """
    try:
        proc = subprocess.run(  # noqa: S603
            ["docker", "logs", "--tail", str(_DOCKER_LOG_TAIL), container],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=_DOCKER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout


# ---- Log diagnosis (BRO-0166, BRO-0169) ---------------------------------

DIAG_WAITING_2FA = "waiting_2fa"
DIAG_STUCK_DIALOG = "stuck_dialog"
DIAG_UNKNOWN = "unknown"

_NO_TITLE = "** no title **"  # IBC SwingUtils.NO_TITLE
_2FA_TITLE = "Second Factor Authentication"
_LOGIN_CLICK_RE = re.compile(r"Click button: (?:Paper )?Log In\b")
# Login window of a fresh Gateway start. On the auto-restart path with a
# token IBC never clicks "Log In", so this line is the only start marker
# of the current login (BRO-0169: 14.12. and 17.12.2026 were missed).
_LOGIN_WINDOW = "Login dialog WINDOW_OPENED"
_CONFIG_DONE = "Configuration tasks completed"
_DIALOG_EVENT_RE = re.compile(r"IBC: detected dialog entitled: (.*?); event=(\w[\w ]*)")
_STRUCTURE_START_RE = re.compile(
    r"IBC: Window structure for dialog entitled: (.*?); event="
)
# One component of the IBC structure dump, e.g.
# "|   null(javax.swing.JLabel){JLabel: <html>The version ...</html>}".
# The text may span several lines (JTextPane yields HTML), so it ends only
# before the next component or at the end of the block. Text components
# only; JTextField/JPasswordField deliberately not (user input).
_COMPONENT_START = r"^[|\s]*\S*\([\w.$]+\)\{"
_STRUCTURE_TEXT_RE = re.compile(
    _COMPONENT_START
    + r"(?:\[Disabled\])?(?:JLabel|JTextPane|JTextArea|JOptionPane): (.*?)\}[ \t]*"
    + r"(?=\n" + _COMPONENT_START[1:] + r"|\Z)",
    re.MULTILINE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
# Account IDs never reach the ntfy text. Same pattern as _ACCOUNT_ID_RE in
# broker_gateway/tws/ib_errors.py, copied because this script runs standalone.
_ACCOUNT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:DU[A-Z]?|DF|DI|U|F)\d{5,}(?![A-Za-z0-9])"
)


@dataclass(frozen=True)
class LogDiagnosis:
    """Classification of the tws state from the IBC log."""

    kind: str  # DIAG_WAITING_2FA | DIAG_STUCK_DIALOG | DIAG_UNKNOWN
    dialog_text: str | None = None
    # BRO-0169: title of a titled dialog (None for untitled ones) and
    # whether the segment starts at a Gateway restart without a login click.
    dialog_title: str | None = None
    after_restart: bool = False

    def label(self) -> str | None:
        """Text for the ntfy alarm; None if unknown (alarm as before)."""
        if self.kind == DIAG_WAITING_2FA:
            return "wartet auf 2FA (Dialog Second Factor Authentication offen)"
        if self.kind == DIAG_STUCK_DIALOG:
            where = "nach Neustart an Dialog" if self.after_restart else "an Dialog nach Login"
            title = f" „{self.dialog_title}“" if self.dialog_title else ""
            if self.dialog_text:
                return f'hängt {where}{title}: "{self.dialog_text}"'
            return f"hängt {where}{title} (Dialogtext nicht im Log)"
        return None


def _clean_dialog_text(raw: str) -> str:
    text = _HTML_TAG_RE.sub(" ", raw.replace("<br>", " "))
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = _ACCOUNT_RE.sub("[Konto]", " ".join(text.split()))
    if len(text) > _DIALOG_TEXT_MAX:
        text = text[: _DIALOG_TEXT_MAX - 1].rstrip() + "…"
    return text


def _dialog_text(lines: list[str], title: str = _NO_TITLE) -> str | None:
    """Text of the last logged dialog with this title, else None."""
    start = None
    for i, line in enumerate(lines):
        m = _STRUCTURE_START_RE.search(line)
        if m and m.group(1) == title:
            start = i
    if start is None:
        return None
    block: list[str] = []
    for line in lines[start + 1 : start + 1 + _STRUCTURE_MAX_LINES]:
        if "IBC: " in line:
            break  # the next IBC message ends the structure block
        block.append(line)
    # The block ends with the last component ("...}"); whatever follows
    # (blank lines, socat errors) is not part of it.
    while block and not block[-1].rstrip().endswith("}"):
        block.pop()
    texts: list[str] = []
    for m in _STRUCTURE_TEXT_RE.finditer("\n".join(block).strip("\n")):
        raw = m.group(1).strip()
        # A JOptionPane with a component as message only yields its toString.
        if not raw or re.match(r"^[\w.$]+\[", raw):
            continue
        cleaned = _clean_dialog_text(raw)
        if cleaned and cleaned not in texts:
            texts.append(cleaned)
    if not texts:
        return None
    return _clean_dialog_text(" ".join(texts))


def diagnose_log(log_text: str) -> LogDiagnosis:
    """Classify the state after the start of the most recent login.

    The start is the last login click or, if a new login window opened
    after it, that window (auto restart with token and no click, BRO-0169).

    - dialog "Second Factor Authentication" open -> waiting for 2FA.
    - untitled dialog open and no "Configuration tasks completed"
      -> stuck at a dialog (text from the IBC structure dump).
    - after a restart without a click, a titled dialog that stayed open
      without "Configuration tasks completed" -> stuck at that dialog.
    - otherwise unknown.
    """
    lines = log_text.splitlines()
    login_idx = None
    after_restart = False
    for i, line in enumerate(lines):
        if _LOGIN_CLICK_RE.search(line):
            login_idx, after_restart = i, False
        elif _LOGIN_WINDOW in line:
            login_idx, after_restart = i, True
    if login_idx is None:
        return LogDiagnosis(DIAG_UNKNOWN)
    segment = lines[login_idx + 1 :]

    open_dialogs: dict[str, bool] = {}
    config_done = False
    for line in segment:
        if _CONFIG_DONE in line:
            config_done = True
        m = _DIALOG_EVENT_RE.search(line)
        if not m:
            continue
        title, event = m.group(1), m.group(2).strip()
        if event == "Opened":
            open_dialogs.pop(title, None)  # keep the order of the last opening
            open_dialogs[title] = True
        elif event == "Closed":
            open_dialogs[title] = False

    if open_dialogs.get(_2FA_TITLE):
        return LogDiagnosis(DIAG_WAITING_2FA)
    if config_done:
        return LogDiagnosis(DIAG_UNKNOWN)
    if open_dialogs.get(_NO_TITLE):
        return LogDiagnosis(
            DIAG_STUCK_DIALOG, _dialog_text(segment), after_restart=after_restart
        )
    still_open = [title for title, is_open in open_dialogs.items() if is_open]
    if after_restart and still_open:
        title = still_open[-1]
        return LogDiagnosis(
            DIAG_STUCK_DIALOG,
            _dialog_text(segment, title),
            dialog_title=_clean_dialog_text(title),
            after_restart=True,
        )
    return LogDiagnosis(DIAG_UNKNOWN)


def check_stack(
    config: StackConfig,
    *,
    docker_inspect: DockerInspectFn,
    http_get: HttpGetFn,
    docker_logs: DockerLogsFn | None = None,
) -> StackCheck:
    """Prueft einen Stack ueber beide Signale.

    Down = tws-Container nicht (healthy|none|running) ODER gateway nicht
    erreichbar. "starting" gilt NICHT als down (Container faehrt gerade
    hoch); erst ein verharrendes unhealthy ueber mehrere Laeufe loest aus.
    Bei down und gesetztem ``docker_logs`` wird das tws-Log eingeordnet.
    """
    health = docker_inspect(config.tws_container)
    gateway_ok = http_get(config.health_url)

    tws_ok = health in ("healthy", "none", "running")
    tws_transient = health == "starting"

    if tws_ok and gateway_ok:
        return StackCheck(config.name, True, health, gateway_ok, "ok")
    if tws_transient:
        # Container faehrt hoch - noch nicht als Down werten.
        return StackCheck(
            config.name, True, health, gateway_ok, "tws startet (transient)"
        )

    reasons = []
    if not tws_ok:
        reasons.append(f"tws-Container={health}")
    if not gateway_ok:
        reasons.append("gateway /v1/health nicht erreichbar")
    diagnosis = None
    if docker_logs is not None:
        try:
            diagnosis = diagnose_log(docker_logs(config.tws_container))
        except Exception as exc:  # noqa: BLE001 - Zusatzbefund, nie eskalieren
            print(
                f"WARNUNG: tws-Log nicht auswertbar ({type(exc).__name__}).",
                file=sys.stderr,
            )
    return StackCheck(
        config.name, False, health, gateway_ok, "; ".join(reasons), diagnosis
    )


# ---- Aktionen -----------------------------------------------------------


def _default_ntfy_send(
    ntfy_url: str,
) -> NtfySendFn:
    """Baut einen ntfy-Sender, der gegen ``ntfy_url`` postet."""

    def _send(
        title: str, message: str, priority: str, actions: str | None = None
    ) -> bool:
        headers = {
            "Title": title,
            "Priority": priority,  # "urgent" | "high" | "default" | "low"
            "Tags": "warning,broker-gateway",
        }
        if actions:
            headers["Actions"] = actions
        try:
            resp = httpx.post(
                ntfy_url,
                content=message.encode("utf-8"),
                headers=headers,
                timeout=_HTTP_TIMEOUT_S,
            )
        except httpx.HTTPError as exc:
            print(f"WARNUNG: ntfy-Push fehlgeschlagen: {exc}", file=sys.stderr)
            return False
        if resp.status_code not in (200, 201):
            print(
                f"WARNUNG: ntfy antwortete mit Status {resp.status_code}",
                file=sys.stderr,
            )
            return False
        return True

    return _send


def _default_recreate(script_path: Path) -> RecreateFn:
    """Baut einen Recreate-Runner, der ``ops/recreate-tws.sh <stack>`` ruft."""

    def _run(stack_name: str) -> bool:
        if not script_path.is_file():
            print(
                f"WARNUNG: Recreate-Skript {script_path} nicht gefunden.",
                file=sys.stderr,
            )
            return False
        try:
            proc = subprocess.run(  # noqa: S603
                ["bash", str(script_path), stack_name],
                capture_output=True,
                text=True,
                timeout=_RECREATE_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"WARNUNG: Recreate fehlgeschlagen: {exc}", file=sys.stderr)
            return False
        if proc.returncode != 0:
            print(
                f"WARNUNG: Recreate exit={proc.returncode}: {proc.stderr.strip()}",
                file=sys.stderr,
            )
            return False
        return True

    return _run


def _recreate_live_action(command_topic_url: str) -> str:
    """ntfy-Actions-Header: ein Button, der 'recreate-live' ins Command-Topic
    postet - der tws-command-listener startet danach den Bestaetigungs-Round-
    Trip. Button-Label bewusst umlautfrei (HTTP-Header)."""
    return (
        f"http, Live-tws neu starten, {command_topic_url}, "
        f"method=POST, body=recreate-live, clear=true"
    )


# ---- Versionspruefung (BRO-0165) ----------------------------------------


def _default_local_version(container: str) -> str | None:
    """IB-Gateway-Version eines Containers aus dem Image-Label.

    Der Container erbt die Image-Labels in ``.Config.Labels``. None, wenn
    der Container fehlt oder das Label nicht gesetzt ist.
    """
    try:
        proc = subprocess.run(  # noqa: S603
            [
                "docker",
                "inspect",
                "-f",
                f'{{{{index .Config.Labels "{_VERSION_LABEL}"}}}}',
                container,
            ],
            capture_output=True,
            text=True,
            timeout=_DOCKER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = proc.stdout.strip()
    if proc.returncode != 0 or not value or value == "<no value>":
        return None
    return value


def _default_upstream_version() -> str | None:
    """Version-Label des Upstream-``stable`` bei ghcr.io.

    Weg: anonymer Pull-Token -> Manifest (bei Multi-Arch-Index das erste
    linux-Image, die Attestations haben os=unknown) -> Config-Blob ->
    Label. Jeder Fehler ergibt None, nie eine Exception nach aussen.
    """
    try:
        with httpx.Client(timeout=_HTTP_TIMEOUT_S, follow_redirects=True) as client:
            token_resp = client.get(
                f"{_UPSTREAM_REGISTRY}/token",
                params={
                    "scope": f"repository:{_UPSTREAM_REPO}:pull",
                    "service": "ghcr.io",
                },
            )
            token_resp.raise_for_status()
            headers = {
                "Authorization": f"Bearer {token_resp.json()['token']}",
                "Accept": _MANIFEST_ACCEPT,
            }
            base = f"{_UPSTREAM_REGISTRY}/v2/{_UPSTREAM_REPO}"
            manifest_resp = client.get(f"{base}/manifests/{_UPSTREAM_TAG}", headers=headers)
            manifest_resp.raise_for_status()
            manifest = manifest_resp.json()
            if "manifests" in manifest:
                image_digest = next(
                    m["digest"]
                    for m in manifest["manifests"]
                    if m.get("platform", {}).get("os") == "linux"
                )
                manifest_resp = client.get(
                    f"{base}/manifests/{image_digest}", headers=headers
                )
                manifest_resp.raise_for_status()
                manifest = manifest_resp.json()
            config_resp = client.get(
                f"{base}/blobs/{manifest['config']['digest']}", headers=headers
            )
            config_resp.raise_for_status()
            value = config_resp.json()["config"]["Labels"][_VERSION_LABEL]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, StopIteration) as exc:
        # Kein Token/Header im Text: nur der Fehlertyp.
        print(
            f"WARNUNG: Upstream-Versionsabfrage fehlgeschlagen ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return None
    return str(value).strip() or None


def parse_version(value: str | None) -> tuple[tuple[int, str], ...] | None:
    """Zerlegt '10.50' / '10.45.1f' in vergleichbare Teile.

    Jeder Punkt-Teil ist Zahl plus optionaler Buchstaben-Suffix:
    '1f' -> (1, 'f'). None, wenn der Wert nicht in dieses Schema passt.
    """
    if not value:
        return None
    parts: list[tuple[int, str]] = []
    for chunk in value.strip().split("."):
        match = re.fullmatch(r"(\d+)([a-z]*)", chunk, re.IGNORECASE)
        if match is None:
            return None
        parts.append((int(match.group(1)), match.group(2).lower()))
    return tuple(parts)


@dataclass(frozen=True)
class VersionCheck:
    """Injizierbare Abfragen der Versionspruefung (Tests reichen Fakes rein)."""

    local_version: LocalVersionFn
    upstream_version: UpstreamVersionFn


@dataclass
class VersionOutcome:
    """Ergebnis der Versionspruefung eines Laufs."""

    checked: bool = False  # heute schon geprueft -> False
    upstream: str | None = None
    outdated: dict[str, str] = field(default_factory=dict)  # stack -> lokal
    alerted: bool = False


def check_image_version(
    stacks: tuple[StackConfig, ...],
    state: WatchdogState,
    *,
    now: datetime,
    version_check: VersionCheck,
    ntfy_send: NtfySendFn,
) -> VersionOutcome:
    """Vergleicht hoechstens einmal pro Tag (UTC) lokal gegen Upstream-stable.

    Meldet per ntfy mit Prioritaet ``low``, wenn mindestens ein Stack eine
    aeltere Version faehrt. Upstream nicht abfragbar oder unlesbar -> kein
    Alarm. Ein fehlgeschlagener Push laesst den Tag offen, damit der
    naechste Lauf die Meldung nachholt.
    """
    today = now.astimezone(timezone.utc).date().isoformat()
    vc = state.version_check
    outcome = VersionOutcome()
    if vc.get("last_check_date") == today:
        return outcome
    outcome.checked = True

    try:
        upstream = version_check.upstream_version()
    except Exception as exc:  # noqa: BLE001 - Abfrage darf nie eskalieren
        print(
            f"WARNUNG: Upstream-Versionsabfrage fehlgeschlagen ({type(exc).__name__}).",
            file=sys.stderr,
        )
        upstream = None
    upstream_parsed = parse_version(upstream)
    if upstream_parsed is None:
        print(f"[version] Upstream {_UPSTREAM_TAG} nicht ermittelbar - kein Vergleich.")
        vc["last_check_date"] = today
        return outcome
    outcome.upstream = upstream

    local_versions: dict[str, str] = {}
    for config in stacks:
        try:
            local = version_check.local_version(config.tws_container)
        except Exception:  # noqa: BLE001
            local = None
        local_parsed = parse_version(local)
        if local is None or local_parsed is None:
            print(f"[version] {config.name}: lokale Version nicht ermittelbar.")
            continue
        local_versions[config.name] = local
        if local_parsed < upstream_parsed:
            outcome.outdated[config.name] = local

    print(
        f"[version] Upstream {_UPSTREAM_TAG}={upstream}, lokal "
        + (", ".join(f"{k}={v}" for k, v in local_versions.items()) or "unbekannt")
    )
    if not outcome.outdated:
        vc["last_check_date"] = today
        return outcome

    stacks_text = ", ".join(f"{k}={v}" for k, v in outcome.outdated.items())
    sent = ntfy_send(
        "broker-gateway: IB-Gateway-Version veraltet",
        f"tws laeuft auf aelterer IB-Gateway-Version ({stacks_text}), "
        f"Upstream {_UPSTREAM_TAG}={upstream}. IBKR kuendigt alte Versionen "
        "ab, danach haengt der Login am Versions-Dialog. Wechsel bewusst "
        "planen: BG_TWS_IMAGE_TAG anheben, docker compose pull tws, Recreate "
        "(Runbook tws-recovery.md, Versionswechsel).",
        "low",
    )
    if sent:
        vc["last_check_date"] = today
        outcome.alerted = True
    return outcome


# ---- Kern-Logik ---------------------------------------------------------


def _should_alert(
    stack_state: dict[str, Any], now: datetime, realert_hours: float
) -> bool:
    """True, wenn (erstmals die Schwelle erreicht) ODER (Re-Alert faellig)."""
    last_alert_raw = stack_state.get("last_alert")
    if not last_alert_raw:
        return True
    try:
        last_alert = datetime.fromisoformat(last_alert_raw)
        if last_alert.tzinfo is None:
            # Defensiv gegen manuell editierte naive Timestamps - der
            # Watchdog selbst schreibt immer UTC-aware.
            last_alert = last_alert.replace(tzinfo=timezone.utc)
        elapsed_h = (now - last_alert).total_seconds() / 3600.0
    except (TypeError, ValueError):
        return True
    return elapsed_h >= realert_hours


def _down_duration(st: dict[str, Any], now: datetime) -> str:
    """Duration of the down episode for the alarm text, e.g. "26 h" or "45 min"."""
    try:
        since = datetime.fromisoformat(st["down_since"])
        elapsed = now - since  # naive vs. aware raises TypeError
    except (KeyError, TypeError, ValueError):
        return "unbekannt"
    minutes = max(0, int(elapsed.total_seconds() // 60))
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60} h"


def process_stack(
    config: StackConfig,
    check: StackCheck,
    state: WatchdogState,
    *,
    now: datetime,
    down_threshold: int,
    realert_hours: float,
    auto_recreate_paper: bool,
    ntfy_send: NtfySendFn,
    recreate: RecreateFn,
    command_topic_url: str = "",
) -> StackOutcome:
    """Update the state and trigger alarm/recreate for one stack."""
    st = state.for_stack(config.name)

    if check.up:
        recovered = st.get("consecutive_down", 0) >= down_threshold
        reset = True
        if recovered:
            sent = ntfy_send(
                f"broker-gateway {config.name}: tws WIEDER OK",
                f"Der {config.name}-tws-Stack ist wieder healthy.",
                "default",
            )
            # Push failed -> do NOT reset the state, so the next run tries
            # the recovery push again (like the down alarm, which sets
            # last_alert only on success).
            reset = sent
        if reset:
            st["consecutive_down"] = 0
            st["last_alert"] = None
            st["recreated_this_episode"] = False
            st.pop("down_since", None)
            st.pop("pre_recreate_finding", None)
            st.pop("futile_recreate_alerted", None)
        return StackOutcome(
            stack=config.name, up=True,
            consecutive_down=int(st.get("consecutive_down", 0)),
            recovered=recovered, reason=check.reason,
        )

    # --- stack is down ---
    st["consecutive_down"] = int(st.get("consecutive_down", 0)) + 1
    consecutive = st["consecutive_down"]
    # BRO-0169: the alarm states the duration, so a 26 h outage does not
    # read like the routine one of the same morning. State files from
    # before this change have no down_since; the episode then counts from
    # this run.
    if consecutive == 1 or not st.get("down_since"):
        st["down_since"] = now.isoformat()
    outcome = StackOutcome(
        stack=config.name, up=False, consecutive_down=consecutive, reason=check.reason,
    )

    if consecutive < down_threshold:
        # Still below the threshold - count only, no alarm (guard against blips).
        return outcome

    finding = check.diagnosis.kind if check.diagnosis else DIAG_UNKNOWN
    label = check.diagnosis.label() if check.diagnosis else None

    # Threshold reached: heal paper (once per episode), then/otherwise alarm.
    if config.is_paper and auto_recreate_paper and not st.get(
        "recreated_this_episode"
    ):
        if recreate(config.name):
            st["recreated_this_episode"] = True
            st["pre_recreate_finding"] = finding
            outcome.recreated = True

    # If the recreated container shows the same finding as before the
    # recreate, a recreate does not help (BRO-0166). One alarm per episode
    # says so, even inside the re-alert window.
    recreate_futile = (
        not outcome.recreated
        and bool(st.get("recreated_this_episode"))
        and finding != DIAG_UNKNOWN
        and st.get("pre_recreate_finding") == finding
    )
    futile_due = recreate_futile and not st.get("futile_recreate_alerted")

    if futile_due or _should_alert(st, now, realert_hours):
        prio = "urgent" if not config.is_paper else "high"
        if outcome.recreated:
            action = "Paper-tws wurde automatisch force-recreatet."
        elif not config.is_paper:
            action = "Manueller Recovery nötig (2FA am Handy) - siehe Runbook."
        elif recreate_futile:
            action = (
                "Auto-Recreate lief bereits, der neue Container zeigt denselben "
                "Befund - ein Recreate hilft nicht, bitte manuell prüfen "
                "(Runbook tws-recovery.md, Gateway hängt an einem Dialog)."
            )
        elif st.get("recreated_this_episode"):
            # A recreate already ran in this episode (latch) but did not
            # help - do NOT report it as 'failed', or the operator looks in
            # the wrong place (the cause lies deeper, e.g. a stuck login).
            action = "Auto-Recreate lief bereits, tws bleibt down - bitte manuell prüfen."
        else:
            action = "Auto-Recreate nicht möglich/fehlgeschlagen - bitte prüfen."
        # Only the live DOWN alarm (manual recovery) carries the one-tap
        # button that posts 'recreate-live' to the command topic - and only
        # if a command topic is configured. Paper and recovery pushes stay
        # without a button (paper heals itself, recovery needs no action).
        actions = (
            _recreate_live_action(command_topic_url)
            if command_topic_url and not config.is_paper
            else None
        )
        finding_text = f" Befund: {label}." if label else ""
        sent = ntfy_send(
            f"broker-gateway {config.name}: tws DOWN",
            f"{config.name}-tws down seit {_down_duration(st, now)} "
            f"({consecutive} Läufe, {check.reason}).{finding_text} {action}",
            prio,
            actions,
        )
        if sent:
            st["last_alert"] = now.isoformat()
            outcome.alerted = True
            if recreate_futile:
                st["futile_recreate_alerted"] = True

    return outcome


def run(
    *,
    stacks: tuple[StackConfig, ...],
    state_file: Path,
    now: datetime,
    down_threshold: int,
    realert_hours: float,
    auto_recreate_paper: bool,
    docker_inspect: DockerInspectFn,
    http_get: HttpGetFn,
    ntfy_send: NtfySendFn,
    recreate: RecreateFn,
    command_topic_url: str = "",
    version_check: VersionCheck | None = None,
    docker_logs: DockerLogsFn | None = None,
) -> list[StackOutcome]:
    """Fuehrt einen Watchdog-Lauf ueber alle Stacks aus.

    ``version_check`` None schaltet die taegliche Versionspruefung ab,
    ``docker_logs`` None die Log-Auswertung bei down.
    """
    state = WatchdogState.load(state_file)
    outcomes: list[StackOutcome] = []
    for config in stacks:
        check = check_stack(
            config,
            docker_inspect=docker_inspect,
            http_get=http_get,
            docker_logs=docker_logs,
        )
        outcome = process_stack(
            config,
            check,
            state,
            now=now,
            down_threshold=down_threshold,
            realert_hours=realert_hours,
            auto_recreate_paper=auto_recreate_paper,
            ntfy_send=ntfy_send,
            recreate=recreate,
            command_topic_url=command_topic_url,
        )
        outcomes.append(outcome)
        status = "UP" if outcome.up else f"DOWN (x{outcome.consecutive_down})"
        flags = []
        if outcome.alerted:
            flags.append("alerted")
        if outcome.recreated:
            flags.append("recreated")
        if outcome.recovered:
            flags.append("recovered")
        suffix = f" [{','.join(flags)}]" if flags else ""
        finding = check.diagnosis.label() if check.diagnosis else None
        finding_suffix = f" - Befund: {finding}" if finding else ""
        print(f"[{config.name}] {status}: {outcome.reason}{finding_suffix}{suffix}")
    if version_check is not None:
        try:
            check_image_version(
                stacks, state, now=now, version_check=version_check, ntfy_send=ntfy_send
            )
        except Exception as exc:  # noqa: BLE001 - Zusatzcheck, nie eskalieren
            print(
                f"WARNUNG: Versionspruefung abgebrochen ({type(exc).__name__}).",
                file=sys.stderr,
            )
    state.save(state_file)
    return outcomes


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tws_watchdog",
        description=(
            "Watchdog fuer die tws-Stacks: alarmiert per ntfy bei dauerhaftem "
            "Down und force-recreatet den Paper-tws automatisch."
        ),
    )
    p.add_argument(
        "--ntfy-url",
        default=os.environ.get("BG_WATCHDOG_NTFY_URL", ""),
        help="ntfy-Topic-URL (z.B. https://ntfy.sh/<topic>). Env: BG_WATCHDOG_NTFY_URL.",
    )
    p.add_argument(
        "--state-file",
        type=Path,
        default=Path(os.environ.get("BG_WATCHDOG_STATE_FILE", str(_DEFAULT_STATE_FILE))),
        help=f"State-JSON-Pfad (default {_DEFAULT_STATE_FILE}).",
    )
    p.add_argument(
        "--down-threshold",
        type=int,
        default=int(os.environ.get("BG_WATCHDOG_DOWN_THRESHOLD", _DEFAULT_DOWN_THRESHOLD)),
        help=f"Konsekutive Down-Laeufe vor Alarm (default {_DEFAULT_DOWN_THRESHOLD}).",
    )
    p.add_argument(
        "--realert-hours",
        type=float,
        default=float(os.environ.get("BG_WATCHDOG_REALERT_HOURS", _DEFAULT_REALERT_HOURS)),
        help=f"Re-Alert fruehestens nach N Stunden (default {_DEFAULT_REALERT_HOURS}).",
    )
    p.add_argument(
        "--no-auto-recreate-paper",
        action="store_true",
        help="Paper-Auto-Recreate deaktivieren (nur alarmieren).",
    )
    p.add_argument(
        "--recreate-script",
        type=Path,
        default=_DEFAULT_RECREATE_SCRIPT,
        help=f"Pfad zu recreate-tws.sh (default {_DEFAULT_RECREATE_SCRIPT}).",
    )
    p.add_argument(
        "--command-topic-url",
        default=os.environ.get("BG_WATCHDOG_COMMAND_TOPIC_URL", ""),
        help=(
            "Optionales ntfy-Command-Topic (= BG_CMD_COMMAND_TOPIC_URL des "
            "Listeners). Gesetzt -> der Live-DOWN-Alarm traegt einen "
            "'Live-tws neu starten'-Button. Leer -> kein Button (Default). "
            "Env: BG_WATCHDOG_COMMAND_TOPIC_URL."
        ),
    )
    p.add_argument(
        "--no-version-check",
        action="store_true",
        default=os.environ.get("BG_WATCHDOG_VERSION_CHECK", "1").strip() == "0",
        help=(
            "Taegliche IB-Gateway-Versionspruefung gegen Upstream-stable "
            "abschalten. Env: BG_WATCHDOG_VERSION_CHECK=0."
        ),
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.ntfy_url:
        print(
            "VORAUSSETZUNG FEHLT: --ntfy-url bzw. BG_WATCHDOG_NTFY_URL ist leer.",
            file=sys.stderr,
        )
        return EXIT_CONFIG

    outcomes = run(
        stacks=_DEFAULT_STACKS,
        state_file=args.state_file,
        now=datetime.now(timezone.utc),
        down_threshold=args.down_threshold,
        realert_hours=args.realert_hours,
        auto_recreate_paper=not args.no_auto_recreate_paper,
        docker_inspect=_default_docker_inspect,
        http_get=_default_http_get,
        docker_logs=_default_docker_logs,
        ntfy_send=_default_ntfy_send(args.ntfy_url),
        recreate=_default_recreate(args.recreate_script),
        command_topic_url=args.command_topic_url,
        version_check=None
        if args.no_version_check
        else VersionCheck(
            local_version=_default_local_version,
            upstream_version=_default_upstream_version,
        ),
    )
    any_down = any(
        (not o.up) and o.consecutive_down >= args.down_threshold for o in outcomes
    )
    return EXIT_DOWN if any_down else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
