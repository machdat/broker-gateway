# 03 — Deployment

Lebende Anleitung, wie `broker-gateway` betrieben wird. Single Source of
Truth für: Deploy-Targets, Pfad-Konventionen, Compose-Layout,
Deploy-Workflow, Healthchecks, Restart-Disziplin, Tooling-Stolpersteine
und Rollback.

> Architektur-Hintergrund (warum zwei Container, warum Singular-Halter
> usw.) lebt in [`docs/02-architecture.md`](02-architecture.md).
> Login-Detail (Browser-2FA, SSH-Tunnel) lebt im Runbook
> [`docs/runbooks/cpgateway-login.md`](runbooks/cpgateway-login.md).

**Stand:** v2.0.0, 2026-05-09. **TWS-Backend ist Default seit Karte 5
Hard-Cutover.** Die Sektionen 3 (Compose-Layout) und 8 (2FA-Lifecycle)
unten beschreiben noch den frueheren cpgateway-Pfad — sie gelten
weiterhin als Roll-Back-Referenz. Der aktuelle Default-Stack
(`gnzsnz/ib-gateway` mit fester Version + IBC + `ib_async`) ist im neuen
[Section 3a unten](#3a-aktueller-tws-stack-v200) zusammengefasst und
in `compose.yaml` direkt sichtbar.

## Inhalt

1. [Deploy-Targets](#1-deploy-targets)
2. [Pfad-Konventionen](#2-pfad-konventionen)
3. [Compose-Layout](#3-compose-layout)
3a. [Aktueller TWS-Stack (v2.0.0)](#3a-aktueller-tws-stack-v200)
4. [Deploy-Workflow](#4-deploy-workflow)
5. [Healthchecks und Verifikation](#5-healthchecks-und-verifikation)
6. [Restart-Disziplin](#6-restart-disziplin)
7. [Tooling-Hinweise](#7-tooling-hinweise)
8. [2FA-Lifecycle bei cpgateway](#8-2fa-lifecycle-bei-cpgateway)
9. [ENV-Variablen Live vs Paper](#9-env-variablen-live-vs-paper)
10. [Rollback](#10-rollback)
11. [Offene Fragen](#11-offene-fragen)

---

## 1. Deploy-Targets

| Stack | Host | Compose-Project-Name | Status |
|---|---|---|---|
| **Live (dediziertes Service-Konto, seit Cutover 2026-06-08; davor U25235077)** | `cma-pi-1` | `broker-gateway` (Default) | **deployed v2.0.0**, TWS-Backend, in Betrieb |
| **Paper (dediziertes IBKR-Paper-Konto)** | `cma-pi-1` | `broker-gateway-paper` | TWS-Backend, in Betrieb |

Live-Stack ist Single-Owner der IBKR-Trading-Session — siehe
Architektur-Dok Sektion 3.1. Es gibt **eine** Live-Instanz pro Konto.

Paper-Stack ist als zweite, parallel laufende Instanz mit IBKR-Paper-
Konto geplant. Der Code-Pfad ist identisch zum Live-Stack — der
einzige Unterschied liegt in `.env` (Paper-Account-ID `DU…`,
eigener Compose-Project-Name, eigene Volumes/Ports).

## 2. Pfad-Konventionen

| Stack | Repo-Pfad auf Host | Recordings | Logs | Notes |
|---|---|---|---|---|
| Live | `/mnt/ssd/broker-gateway` | `tests/fixtures/recorded/live/` (gitignored im Container, eingecheckt im Repo nur als Snapshot) | `var/cpgateway/logs/` (Volume) + `BG_LOG_DIR` falls gesetzt | SSD wegen Recording- und Log-Durchsatz |
| Paper (geplant) | `/mnt/ssd/broker-gateway-paper` (oder zweiter Host) | `var/recordings-paper/` als Bind-Mount nach `tests/fixtures/recorded/paper/` | analog mit eigenem Verzeichnis | siehe AP-06 |

`var/cpgateway/logs/` wird als Bind-Mount in den `cpgateway`-Container
gemountet. UID/GID des Container-Users `cpgw` muss zur Host-User-UID
passen (Default 1000:1000 = `cma:cma` auf cma-pi-1) — sonst gehören
Logs einem im Host nicht existierenden User. Override per Build-Args
`CPGW_UID`/`CPGW_GID` aus `.env`. Prüfen mit `id cma`.

## 3a. Aktueller TWS-Stack (v2.0.0)

Seit Karte 5 (Hard-Cutover, 2026-05-09) ist der TWS-Backend-Pfad der
Default-Stack:

```
gateway     : Image broker-gateway:2.0.0     extern 4000 (live) / 4001 (paper)
tws         : Image gnzsnz/ib-gateway:10.50.1l VNC 127.0.0.1:5906/5905 -> 5900
cpgateway   : Image broker-cpgateway:1.0.3   nur unter Profile cp-legacy
```

- `gateway` (FastAPI) `depends_on tws: condition: service_healthy`.
  `BG_BACKEND=tws`, `BG_TWS_HOST=tws`, `BG_TWS_PORT=4004` (paper) bzw.
  `4003` (live).
- `tws` (gnzsnz/ib-gateway, Tag per `BG_TWS_IMAGE_TAG`, Default in
  `compose.yaml`; Versionswechsel und Rollback in
  [`runbooks/tws-recovery.md`](runbooks/tws-recovery.md) Abschnitt 7)
  startet IB Gateway 10.x + IBC + Xvfb headless. IBC fuehrt den Login durch und klickt die Configure-Settings
  (TWS_ACCEPT_INCOMING=accept, READ_ONLY_API=yes, BYPASS_WARNING=yes).
  socat-Forward von 4001/4002 auf 4003/4004 macht den TWS-Socket fuer
  den gateway-Container erreichbar.
- `cpgateway` ist nicht mehr Default-aktiv. Profile `cp-legacy` zieht
  ihn nur, wenn `ops/rollback-to-cp.sh --env={live,paper}` ausgefuehrt
  wird (Notfall-Pfad).

**Live-2FA:** Bei Container-Recreate muss der Operator via VNC die
2FA-Methode "IB" anwaehlen und am Handy zweimal die Push-Bestaetigung
geben. Details in der Auto-Memory `project_live_2fa_gnzsnz_pattern`.
Paper (cborlm399) hat kein 2FA und laeuft skriptbar durch.

**Cutover-Skripte:** `ops/cutover-tws.sh --env={live,paper}` (auf TWS)
und `ops/rollback-to-cp.sh --env={live,paper}` (zurueck auf cpgateway).

**Folgekarten:** Nach 30 Tagen stabiler TWS-Operations werden die
Code-/Compose-Reste fuer den cp-Pfad in einer eigenen Karte komplett
entfernt (`src/broker_gateway/cp/*`, `ops/cpgateway/`,
`Dockerfile.cpgateway`, `compose.cp-legacy.yaml`, `ops/auto-login/`).
Persistenz fuer `/home/ibgateway/Jts` (heute ephemeral) und
Order-Submission-Pfad (READ_ONLY_API=no) sind separate Karten.

## 3. Compose-Layout

> **Hinweis 2026-05-09:** Diese Sektion beschreibt das **frühere**
> cpgateway-Layout. Es gilt nur noch als Roll-Back-Referenz — der
> aktuelle Default-Stack ist in [3a](#3a-aktueller-tws-stack-v200)
> oben.

Stack besteht aus zwei Services in `compose.yaml`:

```
gateway     : Image broker-gateway:1.11.0       extern  4000  intern 8000
cpgateway   : Image broker-cpgateway:1.0.3      kein-extern (nur intern)  5000
```

- `gateway` (FastAPI / uvicorn) wartet via
  `depends_on: condition: service_healthy` auf `cpgateway`.
- `cpgateway` ist nicht extern publiziert. Externer Zugriff für den
  Browser-2FA-Login ausschließlich über SSH-Reverse-Tunnel.
- Compose-Healthcheck am `cpgateway` akzeptiert HTTP 401 als „lebendig,
  aber unauth" — das ist der Normalzustand vor dem Login.
- Beim Versions-Bump `image:`-Tag des gateway in `compose.yaml`
  mitziehen (Image-Tag = Version aus `pyproject.toml`);
  `tests/test_version.py` wird sonst rot (BRO-0168).

Konfiguration des CP-Gateways selbst (listenPort, listenSsl=false) liegt
in [`ops/cpgateway/conf.yaml`](../ops/cpgateway/conf.yaml). Tarball
`clientportal.gw.tar.gz` wird **nicht** versioniert — nur die
SHA256-Prüfsumme in [`ops/cpgateway/clientportal.gw.tar.gz.sha256`](../ops/cpgateway/clientportal.gw.tar.gz.sha256)
ist eingecheckt; siehe [`ops/cpgateway/README.md`](../ops/cpgateway/README.md)
für den Bezug.

## 4. Deploy-Workflow

### 4.1 Aktueller Stand: Direct-to-main

CI ist noch nicht aufgesetzt. Bis dahin gilt die Übergangsregel aus
`CLAUDE.md`: **direkt auf `main` committen**, kein PR-Zwang. Sobald
CI steht, wird auf Branch + PR umgestellt.

Schritte für eine funktionale Änderung:

```bash
# 1. lokal
pytest                          # gruene Suite
git add <files>
git commit                      # Version-Bump in pyproject.toml + README mitcommitten
git push origin main            # autonom, sobald Karte freigegeben (Memory-Regel)

# 2. auf cma-pi-1
ssh cma@cma-pi-1
cd /mnt/ssd/broker-gateway
git pull
./ops/build-gateway.sh          # build + drift-acceptance + up -d gateway
docker compose ps gateway       # Healthcheck-Status pruefen
```

`ops/build-gateway.sh` (siehe [`ops/build-gateway.sh`](../ops/build-gateway.sh))
fasst die drei Schritte zusammen:

1. `docker compose build gateway`
2. `scripts/check_mock_drift.py --build-acceptance` — Build bricht ab,
   wenn Mock-Fixture und Live-Antwort divergieren.
3. `docker compose up -d gateway`

**Notfall-Bypass:** `SKIP_ACCEPTANCE=1 ./ops/build-gateway.sh` —
nur für begründete Doku-only-Notfälle.

### 4.2 Doku-only-Karten

Karten ohne Code-Wirkung haben `deployment_required=false`. Sie werden
gepusht, aber **kein** `ops/build-gateway.sh` läuft, und der Service
wird nicht neu gestartet. Beispiele: AP-09-Karten (Architektur-/Deploy-
/Security-/API-/Glossar-Doku), Skill-Updates, Skript-only-Erweiterungen
unter `scripts/` ohne Service-Bindung.

### 4.3 cpgateway-Image-Update

Wenn der `cpgateway`-Tarball oder das `Dockerfile.cpgateway` ändert
(z.B. neuer IBKR-Tarball):

```bash
ssh cma@cma-pi-1
cd /mnt/ssd/broker-gateway
git pull
docker compose build cpgateway
docker compose up -d cpgateway
# Browser-Login erforderlich (Container-Restart kicked die Session)
```

Anschließend Login-Runbook: [`docs/runbooks/cpgateway-login.md`](runbooks/cpgateway-login.md).

### 4.4 systemd-Units (Drift-Detection)

Die systemd-Units in `ops/systemd/` (`doc-drift.timer`,
`doc-drift.service`) werden **nicht** automatisch deployed — die
Installation auf cma-pi-1 ist eine bewusste Aktion mit echtem
KanPrompt-API-Key. Anleitung: [`ops/systemd/README.md`](../ops/systemd/README.md).

## 5. Healthchecks und Verifikation

| Endpoint | Zweck | Erwartung |
|---|---|---|
| `GET http://localhost:4000/v1/health` | Liveness und Session-Zustand, kein Auth | HTTP 200 mit `"status":"ok"`, `"connected":true`, `"auth_status":"ok"`. Bei verlorener Session `"status":"degraded"` und der Rohwert, etwa `"auth_status":"tws_down"` |
| `GET http://localhost:4000/v1/internal/health` (admin-Bearer) | IBKR-Auth-Status, Tickle-Age, Subscription-Count | `cp_reachable: true`, `session_status: "ok"`, `last_tickle` < 60 s alt |
| `GET http://localhost:4000/metrics` | Prometheus-Scrape | Metriken-Bytes, darunter `broker_gateway_connected 1.0` |
| `docker compose ps gateway` | Compose-Healthcheck | `healthy` |
| `docker compose ps cpgateway` | Compose-Healthcheck | `healthy` (HTTP 401 zählt als lebendig) |

Verifikation nach Deploy:

```bash
# auf cma-pi-1
docker compose ps
curl -s http://localhost:4000/v1/health | jq .
curl -s -H "Authorization: Bearer $BG_BOOTSTRAP_ADMIN_TOKEN" \
     http://localhost:4000/v1/internal/health | jq .
```

Bei `auth_lost` antwortet jeder Business-Endpunkt mit `503` +
`Retry-After: 30`. Recovery-Job versucht bis zu 3× `reauthenticate`,
sonst muss manuell der Login-Runbook durchgespielt werden.

### 5.1 tws-Healthcheck spiegelt den API-Listener (seit v2.5.5)

`docker compose ps tws` → `healthy` belegt seit v2.5.5 (Karte
`c7daadee`), dass der **tatsächliche IB-Gateway-API-Listener** lebt —
nicht mehr nur der socat-Forward-Port.

Hintergrund: gnzsnz forwardet die TWS-Socket-API per socat von intern
`4001`/`4002` auf `4003`/`4004`. Der frühere Healthcheck testete nur
den Forward-Port (`bash -c 'exec 3<>/dev/tcp/127.0.0.1/${BG_TWS_PORT}'`).
socat akzeptiert die TCP-Verbindung dort aber **auch dann**, wenn das
Backend (IB-Gateway-API) tot ist und der Forward beim Durchreichen
`Connection refused` bekommt. Folge: `healthy` trotz toter API-Session.
Am 2026-06-21 blieb so ein Live-Ausfall rund **9 Stunden unbemerkt**
(im tws-Log lief durchgehend socat-`Connection refused`-Spam, der
Container meldete trotzdem `healthy`).

Der neue Healthcheck prüft per `grep` einen LISTEN-Socket (Status `0A`)
auf dem internen API-Port — und zwar in **beiden** Kernel-Tabellen
`/proc/net/tcp` (IPv4) und `/proc/net/tcp6` (IPv6). Je nach JVM-Stack
bindet IB Gateway den Port auf den IPv6-Wildcard oder auf IPv4-`127.0.0.1`
(der gnzsnz-socat-Forward reicht zum IPv4-Loopback durch, ein IPv4-Bind
ist also möglich); die Prüfung beider Tabellen ist robust gegen beide
Fälle und verhindert einen false-`unhealthy`-Deadlock beim Start. Der
Port leitet sich aus der Container-ENV `TRADING_MODE` ab:

| `TRADING_MODE` | API-Port | Hex in `/proc/net/tcp6` |
|---|---|---|
| `live` | 4001 | `0FA1` |
| `paper` | 4002 | `0FA2` |

Damit deckt sich `docker inspect --format '{{.State.Health.Status}}'`
des tws-Containers jetzt mit dem `connected`-Feld aus
`GET /v1/internal/tws-health`: ist der API-Listener tot, meldet der
Healthcheck `unhealthy` statt fälschlich `healthy`. Der socat-Forward
selbst bleibt unverändert (der `/v1`-Vertrag ist unberührt).

Toleranz-Parameter: `interval 30s`, `retries 5` (= 150 s Puffer, federt
das tägliche IBC-Auto-Restart-Fenster ab), `start_period 300s` (deckt
den ~2-min-Kaltstart von IB Gateway/IBC inkl. Live-2FA-Wartefenster;
vorher fehlte `start_period` ganz). Eine Änderung am Healthcheck wird
erst nach einem `tws`-Container-Recreate wirksam (Config-Hash) — auf
Live also gekoppelt an das nächste 2FA-Fenster.

## 6. Restart-Disziplin

| Anlass | `gateway`-Restart? | `cpgateway`-Restart? | Login? |
|---|---|---|---|
| Code-Änderung in `src/` | **Ja** (über `ops/build-gateway.sh`) | nein | nein |
| `pyproject.toml`-Bump (deps) | **Ja** | nein | nein |
| `compose.yaml`-Image-Tag-Bump | **Ja** | nein | nein |
| `Dockerfile.cpgateway` oder Tarball ändert | nein | **Ja** | **Ja** |
| Doku-only (`docs/`, `README.md`, `CLAUDE.md`, `CHANGELOG.md`) | nein | nein | nein |
| Skript-only (`scripts/`, `ops/systemd/`) ohne Service-Bindung | nein | nein | nein |
| ENV-Variable in `.env` ändert | **Ja** (compose-restart genügt) | nein, sofern `cpgateway`-Werte unverändert | nein |
| Host-Reboot (cma-pi-1) | automatisch (`restart: unless-stopped`) | automatisch | **Ja** |

Karten setzen das `deployment_required`-Flag in KanPrompt entsprechend:
- `true` (Default bei Code-Änderungen) → Pi-Deploy nötig.
- `false` (Doku/Skill/Skript-only) → kein Restart.

### 6.1 TWS-Recovery-Workflow (force-recreate nach Saturday-Reset)

Symptom: `/v1/internal/tws-health` antwortet mit `connected=false` oder
`/v1/internal/health` liefert `auth_status=session_lost`/`tws_down`. Tritt
typischerweise nach dem IB-Saturday-Reset auf (IBKR resettet die
Authentifizierungssession sonntags früh) oder wenn der `tws`-Container
seine TCP-Verbindung zum Broker verliert, ohne dass der Heartbeat das
sauber detektiert hat. Memory `project_live_recovery_workflow`.

> **Seit Karte `53c10ff4`:** Ein systemd-Watchdog (`tws-watchdog.timer`,
> alle 15 min) alarmiert bei dauerhaftem `tws_down` per **ntfy-Push** aufs
> Handy und **heilt den Paper-Stack automatisch** (`ops/recreate-tws.sh
> paper`, kein 2FA). Der Live-Stack wird nur alarmiert (Mobile-2FA →
> manueller Recovery, siehe unten). Einzige Ausnahme seit v2.27.0
> (`BRO-0174`): Beim wöchentlichen Token-Ablauf am Montag stößt der Watchdog
> ab 07:00 Europe/Vienna genau einen Live-Recreate selbst an, die 2FA am Handy
> bleibt nötig. Schalter und Uhrzeit (`BG_WATCHDOG_AUTO_RECREATE_LIVE`,
> `BG_WATCHDOG_LIVE_RECREATE_FROM`) stehen in
> `/etc/default/broker-gateway-watchdog`. Wirksam wird das mit dem `git pull`
> im Live-Clone `/mnt/ssd/broker-gateway`, ein neues Service-Image oder eine
> geänderte Unit braucht es nicht. Vollständige Diagnose, beide
> Recovery-Pfade und die Watchdog-Installation:
> **[`runbooks/tws-recovery.md`](runbooks/tws-recovery.md)**.

**Nicht** `docker compose restart tws` benutzen — IBC startet zwar IB
Gateway neu, behält aber die abgelaufenen Lockfiles und Login-Caches,
und der erste Login schlägt mit `Already logged in elsewhere` oder
`Session expired` fehl. Stattdessen einen kompletten Force-Recreate:

```bash
# Auf cma-pi-1, im Repo-Verzeichnis (Live: /mnt/ssd/broker-gateway,
# Paper: /mnt/ssd/broker-gateway-paper).
ssh cma@cma-pi-1
cd /mnt/ssd/broker-gateway

# Force-Recreate des tws-Containers (entsorgt Lockfiles + Caches).
docker compose up -d --force-recreate --no-deps tws

# 2FA am Handy bestätigen — IBC triggert den Login innerhalb von
# 30–60 s, der "IB Key"-Dialog erscheint in der IBKR-Mobile-App.
# Memory project_live_2fa_gnzsnz_pattern: TWOFA_DEVICE=IB Key ist
# in compose.yaml fest eingestellt, IBC klickt OK selbst — Operator
# nur noch am Handy bestätigen.

# Seit v2.5.3 (Karte 6dbf3026) reconnectet die API nach einem TWS-
# Socket-Abriss autonom: der Heartbeat-Loop erkennt den toten Socket
# und baut den ib_async-Client im Recovery-Intervall (Default 10 s, ENV
# BG_TWS_RECOVERY_SEC) selbst neu auf - tws-health wird ohne Eingriff
# wieder connected=true. Seit v2.5.4 (Karte 568adcf0) wird der Abriss
# auch im ruhigen OK-Zustand schon innerhalb eines Recovery-Intervalls
# erkannt (statt erst beim naechsten regulaeren Heartbeat nach bis zu
# 60 s): der OK-Wait pollt is_connected() in Schritten von
# BG_TWS_RECOVERY_SEC und bricht bei totem Socket sofort ab. Messung
# Paper: connected=true rund 10-15 s nach TWS-Port-offen (vorher rund
# 44 s). Der folgende gateway-Restart ist daher nur noch OPTIONAL, um
# den Reconnect sofort statt nach max. einem Recovery-Intervall
# auszuloesen:
docker compose restart gateway

# Verifikation:
curl -s http://localhost:4000/v1/internal/tws-health \
    -H "Authorization: Bearer $BG_BOOTSTRAP_ADMIN_TOKEN" | jq .
# erwartet: connected=true, paper=false (Live) bzw. true (Paper)
curl -s http://localhost:4000/v1/internal/health \
    -H "Authorization: Bearer $BG_BOOTSTRAP_ADMIN_TOKEN" | jq .auth_status
# erwartet: "ok"
```

Paper-Stack analog mit `cd /mnt/ssd/broker-gateway-paper`,
Port 4001, `--env=paper`. Paper hat kein 2FA — der Login läuft
skriptbar durch (Memory `project_paper_login_no_2fa`). Bekanntes
Ärgernis: Paper-TWS hat seit Mai 2026 einen Listener-Drift, bei dem
nach dem Force-Recreate kein Java-API-Port 4002 erscheint (Memory
`project_paper_tws_listener_drift`). Live-Stack ist davon unberührt.

### 6.2 Session-Konflikt bei konkurrierender Anmeldung

Symptom: `tws-health` meldet `connected=false` und der IBC-Log zeigt
einen offenen Dialog **"Existing session detected"**, der nicht
weiterläuft. (Bis v2.5.4 blieb der `tws`-Container in diesem Zustand
`healthy`, weil der socat-Forward-Port lebte; seit v2.5.5 — Sektion 5.1
— spiegelt der Healthcheck den API-Listener, sodass ein durch den Dialog
blockierter, nie geöffneter API-Port als `unhealthy` erscheint.) Auslöser ist eine **zweite
Anmeldung am selben IBKR-Konto** — typischerweise der Operator, der das
Paper-Konto parallel im Browser oder in der IBKR-App öffnet.
IBKR erlaubt pro Konto nur eine Trading-Session; bei Konkurrenz zeigt IB
Gateway beiden Seiten einen Auswahldialog.

Seit v2.5.2 (Karte `234923e9`) beantwortet IBC diesen Dialog
**automatisch**, gesteuert über die IBC-Option `ExistingSessionDetectedAction`.
Sie wird per ENV gesetzt:

```
EXISTING_SESSION_DETECTED_ACTION=${BG_TWS_EXISTING_SESSION_ACTION:-primary}
```

Der Wert wird vom gnzsnz-Image per envsubst in die IBC-`config.ini`
(Zeile 329) gerendert — gleiche Mechanik wie `TWOFA_DEVICE`. **Default
`primary`** gilt für **beide Stacks** (Live und Paper); Override je Stack
über `BG_TWS_EXISTING_SESSION_ACTION` in der jeweiligen `.env`.

| Wert | Verhalten der broker-gateway-Session |
|---|---|
| `primary` (Default) | Behält die Hoheit: kann von keiner neuen Session verdrängt werden; wird sie manuell beendet, **reconnectet sie automatisch**. Empfohlen für den Service. |
| `secondary` | Weicht jeder anderen Session und terminiert selbst. |
| `manual` | IBC nimmt keine Aktion — der alte Hang-Zustand (Login bleibt stehen). |
| `primaryoverride` | Wie `primary`, kann aber von einer neuen `primary`-Session verdrängt werden. |

**Wirksam wird die Änderung erst nach einem `tws`-Container-Recreate**
(die ENV greift beim IBC-`config.ini`-Rendering), nicht durch einen
reinen `gateway`-Restart. Vor v2.5.2 war bei einem Session-Konflikt ein
manueller Container-Restart nach Beenden der Fremd-Session nötig.

Verifikation, dass der Wert in der laufenden config.ini steht:

```bash
docker exec broker-gateway-paper-tws \
    grep ExistingSessionDetectedAction /home/ibgateway/ibc/config.ini
# erwartet: ExistingSessionDetectedAction=primary
```

## 7. Tooling-Hinweise

### 7.1 Bash-Hook blockiert cma-pi-1 direkt

Auf Windows-Hosts (Claude-Code-Setup auf dem Laptop) blockiert ein
SessionStart-Hook direkte Befehle gegen `cma-pi-1`. Workaround: alle
SSH-Calls über **PowerShell** statt Bash absetzen oder mit
`! ssh …`-Prefix vom User-Prompt aus, damit der Hook nicht greift.

Praktisch heißt das: `ssh cma@cma-pi-1 'docker compose …'` aus einem
PowerShell-Fenster oder via Run-in-Background-Patterns. Die
Auto-Memory-Notiz `feedback_bash_hook_cma_pi_1` ist die Quelle für
diesen Workaround.

### 7.2 docker exec gegen Browser-Login

Auf dem Host kein Bedarf für SSH-Tunnel — direkte `curl`-Calls gegen
`http://localhost:5000/v1/api/...` reichen. Vom Laptop aus geht das
nur über den SSH-Reverse-Tunnel (Login-Runbook).

### 7.3 Drift-Check außerhalb des Builds

Manueller Probelauf von `scripts/check_mock_drift.py` ohne Acceptance-
Gate:

```bash
python scripts/check_mock_drift.py --base-url http://localhost:5000/v1/api
```

Bedingt warme IBKR-Session (`authenticated: true`).

## 8. 2FA-Lifecycle bei cpgateway

Volle Anleitung im Login-Runbook: [`docs/runbooks/cpgateway-login.md`](runbooks/cpgateway-login.md).

Zusammenfassung der Trigger, die einen Re-Login erzwingen:

| Anlass | Re-Login? |
|---|---|
| `docker compose restart cpgateway` | **Ja** — neue Session, kein gespeichertes Cookie |
| Image-Rebuild + `up -d cpgateway` | **Ja** |
| Reboot des Hosts | **Ja** |
| `gateway`-Service neu gestartet, `cpgateway` läuft weiter | nein |
| `competing: true` im `/iserver/auth/status` (paralleler Login von Mobile-App) | **Ja**, sobald die andere Session beendet ist |
| Tickle scheitert > 3× in Folge | **Ja** — Service kippt auf `auth_lost` |
| `gateway` antwortet `503` mit `Retry-After`, `auth_lost` im Internal-Health | **Ja** |

**Reauth nach Pause** ist als eigenes Runbook konsolidiert:
[`docs/runbooks/cpgateway-session-resume.md`](runbooks/cpgateway-session-resume.md).
Kurz: erst `POST /iserver/reauthenticate`, dann Drift-Check 2× mit
90 s Warmup-Pause; Browser-2FA erst bei zweimaligem Misserfolg.

Troubleshooting bei sechs typischen Fehlerbildern:
[`docs/runbooks/cpgateway-troubleshooting.md`](runbooks/cpgateway-troubleshooting.md).

## 9. ENV-Variablen Live vs Paper

`.env.example` (eingecheckt) ist Vorlage — `.env` selbst liegt nur
lokal und ist gitignored. Anlegen auf neuem Host:

```bash
cp .env.example .env
python3 -c 'import secrets; print("BG_BOOTSTRAP_ADMIN_TOKEN=" + secrets.token_urlsafe(32))' >> .env
sed -i '/^BG_BOOTSTRAP_ADMIN_TOKEN=$/d' .env
```

| Variable | Default | Live | Paper (geplant) |
|---|---|---|---|
| `BG_STACK_KIND` | (Pflicht, kein Default) | `live` | `paper` |
| `BG_BOOTSTRAP_ADMIN_TOKEN` | leer | Pflicht (32-Byte URL-safe) | Pflicht, eigener Wert |
| `BG_CP_BASE_URL` | `http://cpgateway:5000` | Default OK | `http://cpgateway-paper:5001` (geplant) |
| `BG_CP_TICKLE_INTERVAL_S` | `60` | Default | Default |
| `CPGW_UID` / `CPGW_GID` | `1000` | Default für `cma`-User | analog |
| `BG_TOKEN_FILE` | leer (Memory) | optional, z.B. `/var/lib/broker-gateway/tokens.json` | analog mit eigenem Pfad |
| `BG_LOG_DIR` | leer (stdout) | gesetzt für File-Sinks | analog |
| `BG_LOG_LEVEL`, `BG_LOG_ROTATE_*`, `BG_LOG_INBOUND_BODIES` | siehe README | optional | optional |
| `BG_CP_RECORD_DIR` | leer | leer im Default; setzen für Recording-Sessions | gesetzt fest auf `var/recordings-paper/` (geplant AP-06) |
| `BG_PAPER_TESTS_DISABLED` | `false` | n/a (Hard-Guard 1 verbietet Paper-Vars im Live-Stack) | Kill-Switch für Paper-Test-Suiten |
| `BG_PAPER_AUTO_LOGIN` | `0` | **muss leer / `0` sein** (Hard-Guard 1 → Startup-Fail) | `0` (Default) oder `1` (Phase B aktivieren) |
| `BG_PAPER_USERNAME` | leer | **muss leer sein** (Hard-Guard 1b) | Paper-Account, z.B. `cborlm399` |
| `BG_PAPER_PASSWORD` | leer | **muss leer sein** | Paper-Passwort |

`BG_STACK_KIND` ist **Pflicht** seit v1.28.0. Fehlt der Wert oder
enthält er etwas anderes als `live`/`paper`, bricht der Lifespan-Start
mit `ConfigError` ab. `ops/build-gateway.sh` exportiert ihn defensiv
abhängig vom `--env=`-Schalter, sodass auch eine `.env`-Datei ohne
expliziten `BG_STACK_KIND`-Eintrag funktioniert.

Compose-Project-Name unterscheidet die Stacks im selben Host-Docker-
Daemon. Paper-Plan: `COMPOSE_PROJECT_NAME=broker-gateway-paper` in der
Paper-`.env`, dann `docker compose --env-file .env up -d` schreibt
einen separaten Container-Namespace.

### 9.1 Auto-Login-Credentials auf cma-pi-1

**Pfad:** `/etc/default/broker-gateway-paper` (Mode `0600`, root:root).

```bash
# Auf dem Pi, einmalig nach v1.28.0-Deploy:
sudo install -m 0600 -o root -g root /dev/null /etc/default/broker-gateway-paper
sudo tee /etc/default/broker-gateway-paper >/dev/null <<'EOF'
BG_PAPER_USERNAME=cborlm399
BG_PAPER_PASSWORD=<aus passwort-manager>
BG_PAPER_AUTO_LOGIN=0
EOF
```

`BG_PAPER_AUTO_LOGIN=0` als Default lässt das Trigger-Skeleton im
no-op-Modus — Phase B aktiviert es per Update auf `1` zusammen mit
dem Sidecar-Image-Build. Das build-gateway.sh-Skript (Phase B) liest
diese Datei und reicht die Werte als Env-File an
`docker compose up gateway` weiter; im Live-Stack wird die Datei
nicht eingelesen (Hard-Guard 3).

## 10. Rollback

### 10.1 Code-Rollback

```bash
ssh cma@cma-pi-1
cd /mnt/ssd/broker-gateway
git log --oneline -5
git reset --hard <vorheriger-Commit>
./ops/build-gateway.sh
```

`git reset --hard` ist akzeptabel auf cma-pi-1, weil dort keine
parallelen Branches gehalten werden. Lokal **niemals** ohne
ausdrückliche Bestätigung des Users — Datenverlust-Risiko bei lokaler
Arbeit.

### 10.2 Image-Rollback (kein git-Revert nötig)

Wenn das Vor-Image noch im lokalen Docker-Cache liegt:

```bash
docker compose down gateway
docker tag broker-gateway:<previous> broker-gateway:1.11.0   # oder image:-Tag in compose.yaml temporaer aendern
docker compose up -d gateway
```

### 10.3 cpgateway-Tarball-Rollback

Vorhergehende Tarball-Version wieder einchecken (oder lokal vorhalten),
SHA256 in `ops/cpgateway/clientportal.gw.tar.gz.sha256` zurückrollen,
dann `docker compose build cpgateway` + Login-Runbook.

### 10.4 Recordings-Vorhalte

`tests/fixtures/recorded/live/` ist eingecheckt und enthält die
kanonischen Mock-Fixtures (Sektion 9.2 in `02-architecture.md`).
Drift-Detection (Sektion 9.3 dort) erkennt, wenn Live-Antwort und
Fixture divergieren — das ist Auslöser für ein gezieltes
Re-Recording, nicht für ein Rollback.

## 11. Offene Fragen

- **Paper-Stack-Host:** AP-06 Karte 1 muss klären, ob der Paper-Stack
  auf cma-pi-1 koexistiert (zweiter Compose-Project-Name + Port 4001/5001)
  oder auf einem zweiten Host läuft.
- **CI-Übergang:** Direct-to-main bleibt aktuell. Sobald CI/CD steht
  (GitHub Actions oder lokal auf cma-pi-1), wird auf Branch + PR
  umgestellt — diese Doku ist dann zu aktualisieren.
- **Externer TLS-Endpunkt:** intern HTTP über Tailscale ist Stand;
  ein externer öffentlicher Endpunkt mit TLS (Caddy / Nginx) ist
  nicht entschieden.
- **Token-Datei-Pfad:** `BG_TOKEN_FILE` für Persistenz-Pfad ist im
  Code optional; ein verbindliches Default-Layout für cma-pi-1 ist
  nicht festgelegt (Memory in `tokens.json` ist heute der IST-Stand).

---

*Lebt mit dem Service. Karten mit Deploy-Wirkung aktualisieren dieses
Dokument oder verweisen explizit auf eine Sektion, die zu pflegen ist.*
