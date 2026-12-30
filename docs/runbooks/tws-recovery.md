# Runbook: tws-Stack-Recovery + Watchdog

**Karte:** `53c10ff4` · **Bezug:** v2.5.3 (Socket-Reconnect `6dbf3026`),
v2.5.5 (Listener-Healthcheck `c7daadee`), v2.25.0 (Session-Zustand in
`/v1/health`, Befund Dezember 2026, `BRO-0169`), v2.27.0 (Token-Ablauf und
automatischer Live-Recreate, `BRO-0174`)

Dieses Runbook deckt den Fall ab, dass ein tws-Stack
(`broker-gateway-tws` live bzw. `broker-gateway-paper-tws`) nicht mehr
mit IBKR verbunden ist, und beschreibt den automatischen Watchdog.

## 1. Symptom & Diagnose

Leitsymptom: `GET /v1/internal/health` zeigt `auth_status=tws_down`
bzw. `GET /v1/internal/tws-health` zeigt `connected=false`, oft mit
stetig steigenden `consecutive_reauth_failures`.

```bash
# Container-Health (Token-frei, primaeres Signal seit v2.5.5):
docker inspect -f '{{.State.Health.Status}}' broker-gateway-tws
#   healthy   -> IB-Gateway-API-Listener lebt
#   unhealthy -> Listener tot  = Vorfall-Zustand
#   starting  -> faehrt gerade hoch (kurz abwarten)

# Session-Zustand aus gateway-Sicht, ohne Token (seit v2.25.0, BRO-0169):
curl -s http://localhost:4000/v1/health
#   "status":"ok","connected":true             -> Session nutzbar
#   "status":"degraded","auth_status":"tws_down"     -> gateway erreicht den Listener nicht
#   "status":"degraded","auth_status":"session_lost" -> Socket offen, API nicht bereit
curl -s http://localhost:4000/metrics | grep -E '^broker_gateway_(connected|auth_status)'

# gateway-Sicht mit Detail (Token aus dem Container):
TOK=$(docker exec broker-gateway printenv BG_BOOTSTRAP_ADMIN_TOKEN)
curl -s -H "Authorization: Bearer $TOK" http://localhost:4000/v1/internal/tws-health
```

Bis v2.24 antwortete `/v1/health` auch bei `tws_down` mit `"status":"ok"`.
Ein Abnehmer wie algotrade-backtest konnte den Ausfall dort nicht sehen.

### Zwei Fehlerklassen unterscheiden

| Zustand | Ursache | Selbstheilung |
|---------|---------|---------------|
| Socket abgerissen, Listener **lebt** | TWS-Neustart, Netz-Blip | ✅ ib_async-Reconnect (v2.5.3) heilt autonom |
| IB-Gateway-Java-Prozess **tot** (Listener weg) | Crash/OOM/IBKR-Kick/Saturday-Reset | ❌ Reconnect laeuft ins Leere (kein Listener) → **force-recreate noetig** |
| Login haengt am **Versions-Dialog**, Listener kommt nie hoch | IBKR hat die laufende IB-Gateway-Version abgekuendigt | ❌ auch ein force-recreate startet dieselbe alte Version → **Versionswechsel nach Abschnitt 7** |
| Login haengt an einem **anderen Dialog** nach dem Login | je nach Dialogtext | ❌ Recreate hilft nicht → **Abschnitt 8** |
| Montag nach dem Auto-Restart: Dialog **„Gateway“**, kein 2FA-Push, Listener kommt nie hoch | wöchentlicher Ablauf des Anmelde-Tokens bei IBKR (seit 09.11.2026 jeden Montag, Dialogtext vom 21.12.2026 in Abschnitt 8) | ⚠️ ab 07:00 stößt der Watchdog den Recreate einmal selbst an, **die 2FA am Handy bleibt nötig** (seit v2.27.0, Abschnitt 3). Früher geht es über den Button im Alarm (Abschnitt 4), Hintergrund Abschnitt 5 |
| Listener **offen**, IBKR verlangt „Re-login is required“, 2FA-Push alle rund 10 min | Ursache offen, beobachtet rund 9 min nach einer vollen Anmeldung (08.12. und 16.12.2026) | ❌ Push am Handy bestätigen. `/v1/health` und Watchdog sehen diesen Zustand bisher **nicht** (Folgekarte `BRO-0170`) |

Der zweite Fall ist der Vorfall vom 22.–28.06.2026: ~6 Tage Live unbemerkt
down, weil der Listener-Prozess gestorben war und es weder Auto-Recreate
noch Alarm gab.

Die dritte Zeile ist der Vorfall vom 17.–19.12.2026: IBKR kuendigte
10.45.1f ab, beide tws-Container blieben am Versions-Dialog stehen, das
gateway loggte zwei Tage nur "TWS-Connect-Versuch fehlgeschlagen". Pruefen:

```bash
docker inspect -f '{{.Config.Image}} {{index .Config.Labels "org.opencontainers.image.version"}}' broker-gateway-tws broker-gateway-paper-tws
```

## 2. Manueller Recovery

### Paper (kein 2FA – skriptbar)

```bash
# recreate-tws.sh wechselt selbst ins Paper-Repo (BG_PAPER_REPO_DIR,
# Default /mnt/ssd/broker-gateway-paper) - von ueberall aufrufbar.
/mnt/ssd/broker-gateway/ops/recreate-tws.sh paper
# wartet NICHT auf den Healthcheck-Hochlauf; danach pruefen:
watch -n5 "docker inspect -f '{{.State.Health.Status}}' broker-gateway-paper-tws"
```

### Live (Mobile-2FA – Operator zwingend)

Der Live-Stack laeuft am Service-Konto mit Mobile-2FA; ein force-recreate
loest einen 2FA-Push aus, den **nur der Operator am Handy** bestaetigen
kann. Deshalb gibt es bewusst **keinen** automatischen Live-Recovery, mit
einer Ausnahme: beim wöchentlichen Token-Ablauf stößt der Watchdog den
Recreate einmal selbst an (Abschnitt 3, seit v2.27.0).

Seit AP-15 (v2.10.0) ist dieser Recreate im Skript
`ops/recreate-tws-live.sh` gekapselt - inklusive Pre-Recreate-Forensik
(Container-Logs vor dem Recreate sichern, siehe Abschnitt 6). Das Skript
wird nur scharf, wenn das Opt-in-Env `BG_ALLOW_LIVE_RECREATE=yes` gesetzt
ist (der ntfy-Command-Listener setzt es nach dem Bestaetigungs-Round-Trip,
der Watchdog nur beim Token-Ablauf); von der Shell aus:

```bash
BG_ALLOW_LIVE_RECREATE=yes /mnt/ssd/broker-gateway/ops/recreate-tws-live.sh
# -> 2FA-Push am Handy bestaetigen (TWOFA_DEVICE=IB Key, IBC klickt OK selbst)
# wartet NICHT auf den Healthcheck; danach connected=true verifizieren.
```

Der manuelle Mehrzeiler bleibt als Fallback (falls das Skript nicht
verfuegbar ist):

```bash
cd /mnt/ssd/broker-gateway
COMPOSE_PROJECT_NAME=broker-gateway docker compose --env-file .env \
  -f compose.yaml up -d --force-recreate tws
# -> 2FA-Push am Handy bestaetigen (TWOFA_DEVICE=IB Key, IBC klickt OK selbst)
# danach connected=true verifizieren (siehe Diagnose oben).
```

> **Genau EIN force-recreate.** Mehrfache schnelle Recreates erzeugen
> konkurrierende 2FA-Pushes, die sich gegenseitig entwerten. Nach dem
> Recreate ~60–90 s auf den 2FA-Push warten, bevor erneut versucht wird.

## 3. Watchdog (automatisch, seit Karte `53c10ff4`)

Ein systemd-Timer (`tws-watchdog.timer`, alle 15 min) ruft
`scripts/tws_watchdog.py`. Pro Stack werden zwei Token-freie Signale
geprueft (Docker-Health + `GET /v1/health`). Bei **dauerhaftem** Down
(>= `BG_WATCHDOG_DOWN_THRESHOLD` konsekutive Laeufe, Default 2 → ~30 min):

- **ntfy-Push** auf das konfigurierte Topic (aktiver Handy-Alarm),
  Re-Alarm fruehestens nach `BG_WATCHDOG_REALERT_HOURS` (Default 6 h).
- **Paper:** `ops/recreate-tws.sh paper` heilt automatisch (einmal pro
  Down-Episode; ein gescheiterter Versuch wird im naechsten Lauf erneut
  probiert).
- **Live:** nur Alarm (2FA-Constraint) → manueller Recovery nach Schritt 2.
  Einzige Ausnahme ist der wöchentliche Token-Ablauf, siehe „Automatischer
  Live-Recreate“ unten.
- **Recovery:** wird ein zuvor alarmierter Stack wieder healthy, kommt ein
  „WIEDER OK"-Push und der Zustand wird zurueckgesetzt.
- **IB-Gateway-Version** (Karte `BRO-0165`): hoechstens einmal pro Tag
  (UTC) vergleicht der Watchdog die Version der laufenden tws-Container
  mit dem aktuellen Upstream-`stable` und schickt bei Rueckstand eine
  ntfy-Meldung mit Prioritaet `low`. Kein Pull, kein Recreate, kein
  Einfluss auf den Exit-Code; Details in Abschnitt 7.
- **Befund aus dem tws-Log** (Karte `BRO-0166`): bei Down nennt der
  Alarm, ob tws auf 2FA wartet oder nach dem Login an einem Dialog hängt
  (mit Dialogtext), und nach einem erfolglosen Paper-Recreate einmal, dass
  ein Recreate nicht hilft. Seit `BRO-0169` auch nach einem Auto-Restart
  ohne Login-Klick (Montag, Versions-Dialog). Details in Abschnitt 8.
- **Ausfalldauer** (Karte `BRO-0169`): der Alarm nennt, wie lange die
  Episode schon läuft, etwa `live-tws down seit 26 h (105 Läufe, …)`.
  Ein Alarm am Montagmorgen nach dem Auto-Restart ist Routine, derselbe
  Alarm am Dienstagabend nicht. Bis v2.24 stand dort nur die Laufzahl,
  und die Alarme vom Dezember 2026 sahen aus wie die Routine.

State liegt in `/var/lib/broker-gateway/tws-watchdog-state.json`, Logs in
`/var/log/tws-watchdog.log`. Die Logzeilen tragen keine Zeitstempel. Die
Zeit eines Laufs steht im Journal (`journalctl -u tws-watchdog.service`),
dessen Starts den Zeilen im Log eins zu eins entsprechen.

Der Watchdog prüft die HTTP-Antwort von `/v1/health` (200 oder nicht),
nicht deren Inhalt. Ein `"status":"degraded"` bei laufendem Prozess ist für
ihn kein Down-Signal. Den Down erkennt er weiter am Docker-Health des
tws-Containers.

### Automatischer Live-Recreate beim Token-Ablauf

**Karte:** `BRO-0174` · **Entscheidung:** Christian, 21.12.2026

Lautet der Befund „Anmelde-Token bei IBKR abgelaufen (wöchentlich)“
(Bedingung in Abschnitt 8), stößt der Watchdog den Live-Recreate selbst an.
Für jeden anderen Live-Befund bleibt es beim reinen Alarm.

1. **Vor der eingestellten Uhrzeit** (Vorgabe 07:00 Europe/Vienna) kommt der
   Alarm mit Befund und Button wie sonst. Er nennt die Uhrzeit des
   automatischen Neustarts. Wer früher dran ist, drückt den Button.
2. **Der erste Lauf ab der Uhrzeit** schickt eine ntfy-Meldung mit Priorität
   `high` („tws wird jetzt neu gestartet, bitte 2FA am Handy bestätigen“) und
   ruft danach `ops/recreate-tws-live.sh` auf, samt Log-Sicherung und ohne den
   Bestätigungs-Round-Trip aus Abschnitt 4. Der Timer läuft zu jeder
   Viertelstunde, mit der Vorgabe kommt der Neustart also kurz nach 07:00.
3. **2FA am Handy bestätigen.** Das ist der einzige Handgriff.
4. Bleibt Live down, meldet der nächste Lauf den dann gültigen Befund, etwa
   „wartet auf 2FA“, mit Button. Ein weiterer automatischer Recreate folgt in
   dieser Down-Episode **nicht**, auch nicht am nächsten Tag. Erst nach
   „WIEDER OK“ ist er wieder möglich.

Der Merker (`live_auto_recreate_at` in der State-Datei) steht auf der Platte,
bevor der Recreate beginnt. Ein Absturz oder Neustart des Watchdogs führt
deshalb nicht zu einem zweiten Versuch. Zwei Fälle weichen vom Ablauf ab:

- **Die Ankündigung geht nicht hinaus** (ntfy nicht erreichbar): kein
  Recreate, der nächste Lauf versucht es erneut. Ohne Ankündigung rechnet
  niemand mit dem 2FA-Push, und der eine Versuch wäre verbraucht.
- **Das Skript scheitert:** Der Alarm mit Button kommt sofort, einen zweiten
  Versuch gibt es nicht. Die Fehlermeldung steht in `/var/log/tws-watchdog.log`.

Eine Uhrzeit, die sich nicht lesen lässt, und eine fehlende Zeitzone auf dem
Host schalten nur den automatischen Recreate ab. Die Alarme laufen weiter,
der Grund steht als `WARNUNG` in `/var/log/tws-watchdog.log`.

**Rechte:** `tws-watchdog.service` hat wie `tws-command-listener.service` kein
`User=`, beide laufen als root. Der Live-Recreate braucht deshalb keine
Änderung an Unit oder sudoers. Nach dem Ausrollen auf cma-pi-1 prüfen:

```bash
systemctl show -p User tws-watchdog.service tws-command-listener.service   # beide "User="
cd /mnt/ssd/broker-gateway
.venv/bin/python -c "import zoneinfo; print(zoneinfo.ZoneInfo('Europe/Vienna'))"
grep -E '^BG_(WATCHDOG_(AUTO_RECREATE_LIVE|LIVE_RECREATE_FROM)|LIVE_REPO_DIR)' /etc/default/broker-gateway-watchdog
```

### Installation auf cma-pi-1

```bash
cd /mnt/ssd/broker-gateway && git pull
# venv existiert bereits fuer doc-drift; sonst:
#   python3 -m venv .venv && .venv/bin/pip install httpx

# 1. ntfy-Topic festlegen + auf dem Handy in der ntfy-App abonnieren.
#    Topic mit Zufallssuffix waehlen (ntfy.sh-Topics sind oeffentlich).
sudo install -m 0640 -o cma -g cma /dev/null /etc/default/broker-gateway-watchdog
sudoedit /etc/default/broker-gateway-watchdog
#    Inhalt aus ops/systemd/tws-watchdog.env.example, Topic einsetzen.

# 2. Logfile + State-Verzeichnis.
sudo install -m 0640 -o cma -g cma /dev/null /var/log/tws-watchdog.log
sudo install -d -m 0750 -o root -g root /var/lib/broker-gateway

# 3. Units installieren + aktivieren.
sudo cp ops/systemd/tws-watchdog.service /etc/systemd/system/
sudo cp ops/systemd/tws-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tws-watchdog.timer

# 4. Verifikation: Probelauf + ntfy-Test.
systemctl list-timers --all | grep tws-watchdog
sudo systemctl start tws-watchdog.service     # einmaliger Lauf
tail -n 30 /var/log/tws-watchdog.log
#    Smoke-Test des Alarmwegs (ohne echten Ausfall):
curl -d "tws-watchdog Smoke-Test" "$BG_WATCHDOG_NTFY_URL"
```

### Tuning

| Env (in `/etc/default/broker-gateway-watchdog`) | Default | Wirkung |
|---|---|---|
| `BG_WATCHDOG_NTFY_URL` | – (Pflicht) | ntfy-Topic-URL |
| `BG_WATCHDOG_DOWN_THRESHOLD` | `2` | konsekutive 15-min-Laeufe vor Alarm |
| `BG_WATCHDOG_REALERT_HOURS` | `6` | Mindestabstand zwischen Alarmen |
| `BG_WATCHDOG_AUTO_RECREATE_LIVE` | `1` | `0` schaltet den automatischen Live-Recreate beim Token-Ablauf ab (CLI `--no-auto-recreate-live`) |
| `BG_WATCHDOG_LIVE_RECREATE_FROM` | `07:00` | früheste Uhrzeit dafür, `HH:MM` in Europe/Vienna (CLI `--live-recreate-from`) |
| `BG_WATCHDOG_VERSION_CHECK` | `1` | `0` schaltet die taegliche Versionspruefung ab (CLI `--no-version-check`) |

## 4. Remote-Restart Live (ntfy-Command-Loop)

**Karten:** `c3839836` / `a529e59a` / `bd6ff0d5` (AP-15) · **Bezug:** v2.10.0

Der reaktive Gegenpart zum präventiven AutoRestartTime (Abschnitt 5): kippt
Live doch in `tws_down`, kann der Operator den force-recreate **vom Handy**
auslösen, ohne SSH/Terminal. Die Pi ist nicht aus dem Internet erreichbar,
lauscht aber ausgehend auf einem ntfy-Command-Topic; ein Bestätigungs-
Round-Trip (One-Time-Nonce) sichert den Trigger ab.

> **Die 2FA bleibt der IB-Key-Tap in der IBKR-App.** Der Loop liefert nur
> Trigger + Status - er kann den Login nicht selbst abschließen. Ein
> unautorisierter Trigger kann daher keinen Schaden über einen
> überflüssigen 2FA-Push hinaus anrichten (Bedrohungsmodell:
> [`docs/04-security.md`](../04-security.md) Sektion 7.5).

### Ablauf vom Handy

1. Der **Live-DOWN-Alarm** des Watchdog (Abschnitt 3) trägt den Button
   **„Live-tws neu starten"**. Antippen -> postet `recreate-live` ins
   Command-Topic. (Manuell äquivalent: `recreate-live` ins Command-Topic
   senden.)
2. Der Listener antwortet mit einem **Bestätigungs-Push** (Nonce, ~120 s
   gültig) und einem **„Jetzt neu starten"-Button**. Antippen -> postet
   `confirm <nonce>`.
3. Der Listener führt **genau einen** `ops/recreate-tws-live.sh` aus
   (inkl. Pre-Recreate-Forensik, Abschnitt 6) und pusht „Recreate gestartet".
4. **IB-Key-Push in der IBKR-App bestätigen** - das ist die eigentliche 2FA.
5. Der Listener pollt die tws-Health und meldet **„tws wieder OK"** oder
   **„tws weiterhin down"** (dann bleibt Abschnitt 2, manueller Recovery).

Ein Cooldown (Default 300 s) unterbindet einen zweiten Trigger, solange der
erste noch läuft - genau EIN force-recreate pro Fenster (konkurrierende
2FA-Pushes vermeiden).

### Installation auf cma-pi-1

Der Listener ist ein **always-on** systemd-Dienst (kein Timer), der sich die
env-Datei mit dem Watchdog teilt.

```bash
cd /mnt/ssd/broker-gateway && git pull

# 1. Zwei getrennte ntfy-Topics festlegen (beide mit Zufallssuffix, ntfy.sh
#    ist oeffentlich) und auf dem Handy in der ntfy-App abonnieren:
#      - Status/Alarm-Topic (= BG_WATCHDOG_NTFY_URL, dort ist der Operator schon)
#      - Command-Topic (NEU, bewusst getrennt - siehe 04-security.md 7.5)
sudoedit /etc/default/broker-gateway-watchdog
#    Ergaenzen (Vorlage: ops/systemd/tws-watchdog.env.example):
#      BG_CMD_COMMAND_TOPIC_URL=https://ntfy.sh/<command-topic>
#      BG_CMD_STATUS_TOPIC_URL=https://ntfy.sh/<status-topic>
#      BG_WATCHDOG_COMMAND_TOPIC_URL=https://ntfy.sh/<command-topic>  # = BG_CMD_COMMAND_TOPIC_URL
#      BG_LIVE_REPO_DIR=/mnt/ssd/broker-gateway

# 2. Unit installieren + aktivieren (always-on, Restart=always).
sudo cp ops/systemd/tws-command-listener.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tws-command-listener.service

# 3. Verifikation / Smoke-Test (ohne echten Ausfall).
systemctl status tws-command-listener.service
journalctl -u tws-command-listener.service -f &
#    Manuellen Trigger senden -> Bestaetigungs-Push mit Button muss kommen:
curl -d "recreate-live" "$BG_CMD_COMMAND_TOPIC_URL"
#    NICHT bestaetigen, wenn kein echter Recreate gewuenscht ist - der Nonce
#    laeuft nach ~120 s ab.
```

Der Watchdog-Button erscheint nur bei gesetztem `BG_WATCHDOG_COMMAND_TOPIC_URL`
(Abschnitt 3); ohne die Var alarmiert der Watchdog wie bisher ohne Button.

## 5. Praeventiv: AutoRestartTime (taeglicher 2FA-freier Reset)

**Karte:** `387cf5c0` (AP-15) · **Bezug:** v2.10.0 (gemeinsamer Release mit
dem reaktiven Remote-Restart-Loop, ebenfalls AP-15)

Root Cause des wiederkehrenden naechtlichen Live-Ausfalls (siehe Memory
`project_live_nightly_reset_2fa`, Vorfaelle 28.06. und 30.06.2026) ist
NICHT ein Crash, sondern der taegliche IBKR-Pflicht-Logoff (~23:45 CEST),
der mangels `AutoRestartTime` in der IBC-Config eine volle
Re-Authentifizierung inklusive 2FA-Push erzwingt. Nachts bestaetigt
niemand den Push -> Timeout -> Listener bleibt tot.

### Mechanik

Das gnzsnz-Image (`ghcr.io/gnzsnz/ib-gateway:stable`) rendert die
Umgebungsvariable `AUTO_RESTART_TIME` per envsubst in
`AutoRestartTime=` in der IBC-`config.ini` (gleiche Mechanik wie
`TWOFA_DEVICE` -> `SecondFactorDevice`; verifiziert am laufenden
Live-Container, IB Gateway 10.45, `config.ini.tmpl` Sektion 4). Ist der
Wert gesetzt, fuehrt IB Gateway zur angegebenen Uhrzeit einen
Soft-Restart durch und schreibt ein **autorestart-Token**; der
folgende Re-Login nutzt dieses Token und verlangt **keine volle
Auth/kein 2FA** (Boot-Log zeigt dann `autorestart file ... found`
statt bisher `autorestart file not found: full authentication will be
required`).

`compose.yaml` setzt dafuer:

```yaml
- AUTO_RESTART_TIME=${BG_TWS_AUTO_RESTART_TIME:-}
```

Pflichtformat laut IBC-Template: `HH:MM AM/PM` mit genau einem
Leerzeichen (z. B. `06:00 AM`). Default leer = heutiges Verhalten
(keine Aenderung). Gesetzt wird der Wert **nur fuer Live** ueber
`BG_TWS_AUTO_RESTART_TIME` in `/mnt/ssd/broker-gateway/.env` — Paper
(`.env.paper`) bleibt bewusst unveraendert (Auto-Login ohne 2FA, siehe
`project_paper_login_no_2fa`), damit die gemeinsame Image-Config den
Paper-Pfad nicht anfasst. Empfohlene Uhrzeit: eine wache Tageszeit
(z. B. `06:00 AM` Europe/Vienna), damit ein evtl. doch noetiger
2FA-Push tagsueber statt nachts kommt.

Der **woechentliche** IBKR-Server-Reset (Sonntag) bleibt bewusst
2FA-pflichtig — dafuer ist `ColdRestartTime` (`TWS_COLD_RESTART`)
absichtlich NICHT gesetzt. Dieser verbleibende woechentliche Restart
wird ueber den reaktiven Remote-Trigger (Abschnitt 4, Remote-Restart
Live) bequem vom Handy ausloesbar gemacht, seit v2.27.0 stoesst ihn der
Watchdog einmal selbst an (Abschnitt 3).

**Wie der wöchentliche Fall wirklich aussieht** (Befund `BRO-0169`,
Dezember 2026): Er zeigt sich nicht am Sonntag, sondern beim ersten
Auto-Restart danach, Montag 06:00 Container-Zeit (05:00 UTC). Das Token
wird gefunden (`autorestart file … found`), danach öffnet sich ein Dialog
mit dem Titel „Gateway“. Sein Text ist seit 21.12.2026 bekannt
(Abschnitt 8): Das Token ist planmäßig abgelaufen, IBKR verlangt die volle
Anmeldung. Das ist kein Fehler. IBC schließt den Dialog nicht und versucht
keinen Login, es kommt **kein 2FA-Push**, der Listener bleibt zu. Seit 09.11.2026 lief das jeden Montag
so, bis 30.11. war es nach höchstens 2,5 h behoben, am 07.12. erst nach
27 h und am 14.12. nach 42 h. Seit v2.27.0 löst der Watchdog den Recreate
am Montag ab 07:00 einmal selbst aus (Abschnitt 3), zu tun bleibt die 2FA am
Handy. Wer nicht warten will, drückt vorher den Button im Alarm
(Abschnitt 4).

### Verifikationsstatus

**Für den täglichen Wechsel bestätigt** (04.07.2026, im Dezember 2026 an
jedem Tag außer Montag `autorestart file … found` und Login ohne 2FA).
Ein force-recreate verwirft das Token, weil `Jts` nicht als Volume
eingebunden ist. Der Login danach braucht immer die volle Anmeldung mit
2FA (`autorestart file not found: full authentication will be required`).
Prüfen nach einem Tageswechsel:

```bash
# Am naechsten Morgen nach dem konfigurierten AUTO_RESTART_TIME pruefen:
docker logs broker-gateway-tws --since 24h | grep -iE "autorestart file|full authentication|Login has completed"
# Erwartet: "autorestart file ... found" (nicht "not found"), KEIN
# 2FA-Dialog-Log, durchgehend connected=true im gateway-tws-health.
```

Bis dahin gilt weiterhin Schritt 2 (manueller Recovery) als Fallback,
falls die Nacht trotzdem in `tws_down` endet. Rollback bei Bedarf:
`BG_TWS_AUTO_RESTART_TIME` in der Pi-`.env` leeren + `tws
force-recreate` stellt den alten Zustand wieder her.

## 6. Ursachen-Forensik (fuer die Zukunft)

Der Prozesstod vom 22.06. liess sich **nicht** rekonstruieren: der
Recovery-force-recreate hat die Container-Logs des toten Containers
verworfen. Damit eine kuenftige Analyse moeglich ist, **vor** einem
Recovery-Recreate die Logs sichern:

```bash
docker logs broker-gateway-tws > /tmp/tws-crash-$(date +%Y%m%d-%H%M).log 2>&1
```

`ops/recreate-tws-live.sh` (Button im Alarm) legt diesen Dump selbst an,
als `/tmp/tws-crash-YYYYMMDD-HHMMSS.log`. Die Dumps enthalten Kontonummern
und bleiben auf dem Pi.

**Zeitzonen im tws-Log:** socat-Zeilen und alles vor `Starting Gateway`
stehen in UTC, die IBC-Zeilen danach in Container-Zeit (CET, UTC+1).
Vor dem Vergleich mit Journal und Abnehmer-Logs umrechnen.

### Befund Dezember 2026 (`BRO-0169`)

Live war dreimal lange down (Zeiten UTC, aus Journal `tws-watchdog.service`
und den Dumps):

| Phase | Zeitraum | Ursache | Behoben durch |
|-------|----------|---------|---------------|
| A | Mo 07.12. 05:30 bis Di 08.12. 08:15 | Montag-Auto-Restart (Abschnitt 5) | Recreate mit 2FA |
| B | Mo 14.12. 05:31 bis Mi 16.12. 00:00 | Montag-Auto-Restart, Dialog „Gateway“. Der Recreate am 15.12. 01:02 hing nach 2FA an einem titellosen Dialog (Text unbekannt), erst der zweite am 16.12. 00:06 kam durch | zweiter Recreate mit 2FA |
| C | Do 17.12. 05:31 bis Sa 19.12. 13:45 | IBKR kündigte 10.45.1f ab, Versions-Dialog (Abschnitt 7) | Wechsel auf 10.50.1l (`BRO-0165`) |

Danach, 16.12. 00:15 bis 04:51: Listener offen, aber „Re-login is
required“ mit 2FA-Push rund alle 10 min, nachts unbestätigt. Für den
Watchdog war das UP.

Der Watchdog hat in allen drei Phasen alarmiert, die Pushes kamen an. Sie
nannten aber weder Dauer noch Befund und sahen aus wie der Routine-Alarm
vom Montagmorgen. Das beheben die Ausfalldauer (Abschnitt 3) und der
Befund nach Auto-Restart (Abschnitt 8).

Nebenbefunde ohne Bezug zum Session-Verlust:
- **ConnectError beim Abnehmer am 17.12. 22:32:** cma-pi-2 konnte den
  Namen `cma-pi-1` von 17.12. 09:01 bis 18.12. 10:41 nicht auflösen
  (Namensauflösung auf cma-pi-2, kein Gateway-Problem).
- **Error 162 (Pacing) am 16.12.:** trat bei laufender Session auf und
  hängt nicht mit dem Session-Verlust zusammen. Ob es echtes Pacing war, ist offen, weil das Gateway damals jeden 162 außer „no data“ als Pacing meldete und den Originaltext nur ins flüchtige Container-Log schrieb (`BRO-0171`). Seit v2.26.0 trägt die Antwort den Originaltext in `error.extra.ibkr_message`, und nur ein Pacing-Text ergibt 429.

Verwandt: [`03-deployment.md`](../03-deployment.md) (Deploy/Restart),
Memory `project_live_recovery_workflow`.

## 7. IB-Gateway-Version: Pin, Wechsel, Rollback

**Karte:** `BRO-0165`

### Warum gepinnt

`compose.yaml` nennt das tws-Image mit fester Version:
`ghcr.io/gnzsnz/ib-gateway:${BG_TWS_IMAGE_TAG:-10.50.1l}`. Das ist die
einzige Stelle im Repo, an der die Version steht; je Stack ueberschreibt
`BG_TWS_IMAGE_TAG` in der `.env` (Live) bzw. `.env.paper` (Paper) den
Default. Frueher stand dort das wandernde Tag `stable`. `docker compose up`
zieht ein lokal vorhandenes Tag aber nie neu, deshalb lief bis Dezember
2026 sieben Monate lang das Image vom 17.05.2026 (10.45.1f), ohne dass es
jemand bemerkte. Als IBKR 10.45.1f am 17.12.2026 abkuendigte, blieben beide
Logins am Versions-Dialog haengen (bekannte Ausfallursache, siehe
Abschnitt 1).

Das Patch-Tag (`10.50.1l`) ist unveraenderlich; das Tag `10.50` waere
wieder ein wanderndes Tag ueber alle 10.50-Patches. Stand 19.12.2026 zeigen
`stable`, `10.50` und `10.50.1l` bei ghcr.io auf denselben Digest
(`sha256:4fd5f2c8e791…`), Label `org.opencontainers.image.version=10.50`.
`latest` ist der Beta-Kanal (10.54) und keine Referenz.

### Wann wechseln

Der Watchdog meldet einmal taeglich per ntfy (Prioritaet `low`), wenn die
Version eines tws-Containers hinter dem Upstream-`stable` liegt. Verglichen
wird das Image-Label, das gnzsnz als Major.Minor fuehrt (`10.50`);
Patch-Stande innerhalb derselben Minor-Version (10.50.1l → 10.50.1m) loesen
keine Meldung aus. Schlaegt die Abfrage bei ghcr.io fehl, gibt es keine
Meldung, und der Watchdog prueft erst am naechsten Tag wieder.

Verfuegbare Tags und den aktuellen `stable`-Digest ansehen:

```bash
TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:gnzsnz/ib-gateway:pull&service=ghcr.io" | python3 -c 'import json,sys;print(json.load(sys.stdin)["token"])')
ACCEPT="application/vnd.oci.image.index.v1+json"
curl -s -H "Authorization: Bearer $TOKEN" https://ghcr.io/v2/gnzsnz/ib-gateway/tags/list?n=2000
for tag in stable 10.50.1l; do
  curl -sI -H "Authorization: Bearer $TOKEN" -H "Accept: $ACCEPT" \
    https://ghcr.io/v2/gnzsnz/ib-gateway/manifests/$tag | grep -i docker-content-digest
done
```

Als neues Ziel das Patch-Tag nehmen, das denselben Digest wie `stable` hat.

### Ablauf Versionswechsel

Ein Versionswechsel ist immer ein bewusster Schritt des Betreibers: der
Watchdog pullt und recreatet nie, und ein Live-Recreate kostet eine
2FA-Bestaetigung. Paper zuerst, Live danach.

```bash
# 0. Voriges Tag notieren (Rollback-Ziel).
docker inspect -f '{{.Config.Image}}' broker-gateway-paper-tws broker-gateway-tws

# 1. Neue Version festlegen: im Repo den Default in compose.yaml anheben
#    (Branch + PR wie jede Aenderung, danach git pull in BEIDEN Clones
#    /mnt/ssd/broker-gateway und /mnt/ssd/broker-gateway-paper) ODER je
#    Stack BG_TWS_IMAGE_TAG=<tag> in .env (Live) / .env.paper setzen.

# 2. Image einmal ziehen (beide Stacks teilen den lokalen Image-Store).
#    Entspricht "docker compose pull tws", braucht aber keine Compose-
#    Interpolation der Pflichtvariablen aus /etc/default/broker-gateway-*.
docker pull ghcr.io/gnzsnz/ib-gateway:<tag>

# 3. Paper: das bestehende Recreate-Skript.
./ops/recreate-tws.sh paper
docker inspect -f '{{.State.Health.Status}} {{index .Config.Labels "org.opencontainers.image.version"}}' broker-gateway-paper-tws

# 4. Live: GENAU EIN Recreate mit 2FA am Handy.
BG_ALLOW_LIVE_RECREATE=yes ./ops/recreate-tws-live.sh
# -> IB Key am Handy bestaetigen, danach connected=true pruefen (Abschnitt 1).
```

`ops/recreate-tws.sh` und `ops/recreate-tws-live.sh` pullen selbst nicht:
sie starten das Image, das `compose.yaml` bzw. `BG_TWS_IMAGE_TAG` nennt
und das lokal liegt. Ein Recreate mit unveraendertem Tag startet also
dasselbe alte Image. Fehlt das neue Tag lokal, zieht `docker compose up`
es erst waehrend des Recreate; bei Live verlaengert das die Zeit bis zum
2FA-Push. Deshalb vorher ziehen.

Nach dem Wechsel in cma-infra `deploy/stacks.yml` das Image beider
tws-Container (`broker-gateway`, `broker-gateway-paper`) nachziehen.

### Rollback

Startet die neue Version nicht sauber (Container bleibt `unhealthy`,
Login-Fehler im `docker logs`), auf das vorige Tag zurueck:

```bash
# Paper: BG_TWS_IMAGE_TAG=<voriges-tag> in .env.paper, dann
./ops/recreate-tws.sh paper
# Live: BG_TWS_IMAGE_TAG=<voriges-tag> in .env, dann
BG_ALLOW_LIVE_RECREATE=yes ./ops/recreate-tws-live.sh
```

Das vorige Image liegt nach dem Wechsel noch lokal, ein Pull ist fuer den
Rollback nicht noetig. Vor `docker image prune` deshalb warten, bis die
neue Version einige Tage stabil laeuft. Auf cma-pi-1 liegt das alte
10.45.1f-Image seit 19.12.2026 zusaetzlich als
`ghcr.io/gnzsnz/ib-gateway:10.45.1f-rollback`; ein Rollback dorthin hilft
aber nur, solange IBKR die Version noch annimmt. Nach dem Rollback die
Ursache klaeren und den Default in `compose.yaml` nicht auf ein
abgekuendigtes Tag zuruecksetzen.

## 8. Gateway hängt an einem Dialog

**Karten:** `BRO-0166`, `BRO-0169`, `BRO-0174`

Leitbild: tws bleibt `unhealthy`, das Login selbst war aber erfolgreich.
Im IBC-Log (`docker logs <stack>-tws`) steht nach `Click button: Log In`
bzw. `Click button: Paper Log In` nur noch

```text
IBC: detected dialog entitled: ** no title **; event=Opened
```

danach endlos socat-Fehler `Connection refused` auf 4001/4002, und ein
`Configuration tasks completed` fehlt. `launcher.log` im Container meldet
dabei `Authentication complete`. IB Gateway wartet auf einen Klick in
einem Fenster, das niemand sieht. Ein Recreate startet dasselbe Image und
läuft in denselben Dialog (Paper-Auto-Recovery am 17.12.2026 23:15 UTC).

### Was der Watchdog meldet

Ist ein Stack down, liest `scripts/tws_watchdog.py` die letzten
20 000 Zeilen von `docker logs` des tws-Containers und ordnet den Abschnitt
nach dem letzten Login-Klick ein. Öffnet sich danach ein neues
Login-Fenster ohne Klick (`Login dialog WINDOW_OPENED`, Auto-Restart mit
Token), beginnt der Abschnitt dort (seit `BRO-0169`). Der Befund steht im
ntfy-Text:

| Befund im Alarm | Bedingung im Log |
|-----------------|------------------|
| `wartet auf 2FA (Dialog Second Factor Authentication offen)` | Dialog `Second Factor Authentication` geöffnet, nicht geschlossen |
| `hängt an Dialog nach Login: "<Dialogtext>"` | nach Login-Klick: titelloser Dialog offen, kein `Configuration tasks completed` |
| `hängt nach Neustart an Dialog: "<Dialogtext>"` | nach Auto-Restart: titelloser Dialog offen, kein `Configuration tasks completed` (17.12.2026, Versions-Dialog) |
| `Anmelde-Token bei IBKR abgelaufen (wöchentlich), Dialog „Gateway“ nach Neustart offen` | nach Auto-Restart mit Token (`autorestart file found`): Dialog „Gateway“ offen, weder `Login has completed` noch `Configuration tasks completed`. Steht der Dialogtext im Log, muss er die Ablauf-Meldung sein (seit `BRO-0174`, siehe unten) |
| `hängt nach Neustart an Dialog „<Titel>“: "<Dialogtext>"` | nach Auto-Restart: anderer betitelter Dialog offen oder „Gateway“ mit anderem Text, kein `Configuration tasks completed` |
| kein Befund, Text wie bisher | alles andere |

Gegen die acht Dumps vom 15. bis 19.12.2026 geprüft: Alle sechs aus den
Ausfällen bekommen einen Befund, der Dump nach dem erfolgreichen Wechsel
und die laufenden Container keinen.

Den Dialogtext kennt der Watchdog nur, weil IBC die Fensterstruktur
titelloser Dialoge beim Öffnen loggt: `compose.yaml` setzt dafür im
tws-Service `LOG_STRUCTURE_SCOPE=untitled` und `LOG_STRUCTURE_WHEN=open`
(Override per `BG_TWS_LOG_STRUCTURE_SCOPE`/`BG_TWS_LOG_STRUCTURE_WHEN`,
abschalten mit `BG_TWS_LOG_STRUCTURE_WHEN=never`). Das gnzsnz-Template hat
für diese beiden IBC-Einstellungen keine Variable. Deshalb ersetzt ein
`command`-Vorlauf die Zeilen in einer Kopie des Templates und startet dann
das Image-eigene `run.sh`. Die Einstellung wirkt erst nach einem Recreate
des tws-Containers. Ohne sie meldet der Watchdog
`hängt an Dialog nach Login (Dialogtext nicht im Log)`.

**Dialog „Gateway“ am Montag: Token-Ablauf.** Das Bildschirmfoto vom
21.12.2026 (Weg aus Schritt 2 unten) zeigt den Text:

> Connection to server failed: The security tokens associated with your
> login credentials have expired (routinely) in accordance with our security
> protocols. Please manually enter your username and password to access IBKR
> Gateway.

Ein Recreate verwirft das Token und führt zur vollen Anmeldung mit 2FA-Push.
Am 21.12.2026 um 11:48 war der Login danach nach 14 s abgeschlossen. Bei
diesem Befund, und nur bei diesem, recreatet der Watchdog Live selbst
(Abschnitt 3).

`untitled` erfasst betitelte Dialoge nicht, den Text von „Gateway“ kennt der
Watchdog in der Voreinstellung also nicht und schließt aus Token-Neustart und
Titel auf den Ablauf. Mit `BG_TWS_LOG_STRUCTURE_SCOPE=unknown` in der
Pi-`.env` (alle Fenster, die IBC nicht kennt) steht der Text im Log, und der
Befund gilt nur, wenn darin „security tokens“ und „expired“ vorkommen. Das
wirkt erst nach dem nächsten Recreate des Live-tws und vergrößert das Log,
deshalb bewusst kein Default.

Übernommen werden nur Texte aus Labels, Textbereichen (`JTextArea`,
`JTextPane`) und Meldungsboxen, ohne HTML und auf 300 Zeichen gekürzt. Kontonummern
(`U…`, `DU…`, `DU` mit einem Buchstaben wie `DUQ…`, `F…`, `DF…`, `DI…`) ersetzt der Watchdog durch `[Konto]`,
einzeilige Eingabefelder (`JTextField`, Passwortfelder) liest er nie.

Hängt der Paper-Container nach dem Auto-Recreate am selben Befund wie
vorher, kommt im nächsten Lauf, auch innerhalb des Re-Alarm-Fensters,
einmal pro Down-Episode ein Alarm mit dem Satz `ein Recreate hilft nicht`.
Ein weiterer Recreate folgt nicht, und der Watchdog klickt nie auf
Dialoge. Live bleibt beim reinen Alarm, außer beim Token-Ablauf (Abschnitt 3).

### Vorgehen (wie am 19.12.2026)

1. **Log lesen.** Den Befund im Alarm gegen das Log prüfen und das Log
   sichern, bevor irgendetwas recreatet wird (Abschnitt 6):

   ```bash
   docker logs --tail 300 broker-gateway-paper-tws 2>&1 | grep -v socat
   docker logs broker-gateway-paper-tws > /tmp/tws-dialog-$(date +%Y%m%d-%H%M).log 2>&1
   ```

   Steht ein Strukturblock `Window structure for dialog entitled: ** no
   title **` im Log, ist der Dialogtext dort zu lesen, weiter mit Schritt 3.

2. **Bildschirmfoto des Xvfb**, wenn der Text nicht im Log steht (etwa ein
   Container, der vor `BRO-0166` erstellt wurde). Ein Hilfscontainer im
   Netz-Namensraum des tws-Containers erreicht dessen X-Display `:1`, der
   tws-Container selbst bleibt unberührt:

   ```bash
   mkdir -p /tmp/xwd && docker run --rm --network=container:broker-gateway-paper-tws \
     -e DISPLAY=:1 -v /tmp/xwd:/out alpine \
     sh -c 'apk add --no-cache xwd >/dev/null && xwd -root -silent -out /out/screen.xwd'
   # Umwandeln nach PNG, z.B. mit ImageMagick:
   convert /tmp/xwd/screen.xwd /tmp/xwd/screen.png
   ```

   Das Bild zeigt den offenen Dialog samt Text. Die Bilder vom 19.12.2026
   liegen bei Christian unter
   `Documents/Claude/Projects/Broker-Gateway/broker-gateway/diagnose-2026-12-19`.

3. **Ursache nach Dialogtext beheben**, nicht durch weiteres Recreaten:
   - `The security tokens associated with your login credentials have
     expired (routinely)`: wöchentlicher Token-Ablauf, hier hilft genau ein
     Recreate mit 2FA (Abschnitt 3 und 4).
   - `The version of the application you are running, … is no longer
     supported`: IBKR hat die IB-Gateway-Version abgekündigt.
     Versionswechsel nach Abschnitt 7.
   - Unbekannter Text: nicht raten. Am 17.12.2026 fiel der Verdacht zuerst
     auf ein geschlossenes Paper-Konto, die Ursache war der Versions-Dialog.
     Bei Bedarf einmal per VNC-Debug-Override (Kommentar in `compose.yaml`
     beim tws-Service) hinsehen, dann Folgekarte.

4. **Verifizieren.** Nach dem Recreate muss im Log
   `Configuration tasks completed` erscheinen und der Container `healthy`
   werden (Abschnitt 1); der Watchdog schickt danach „WIEDER OK“.
