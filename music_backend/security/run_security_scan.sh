#!/usr/bin/env bash
# ===========================================================================
# Security-Scan der Music Collection API (KV Service Engineering, Übung 3)
#
#   1. frische Test-Datenbank (PostgreSQL in Docker) – NICHT die gemeinsame Supabase-DB
#   2. Tabellen anlegen (alembic) + Testdaten (scripts.seed)
#   3. Test-API auf Port 8001 starten und die Logik-Prüfung laufen lassen
#      (security/probe_logic_flaws.py – Lücken, die ZAP nicht findet)
#   4. Test-API ohne Rate Limit neu starten und OWASP ZAP (Docker) scannen lassen
#   5. Ergebnisse: security/reports/  (zap-report.html/.json/.md, logic-flaws.md, api.log)
#
# Voraussetzungen: .venv mit requirements.txt, Docker Desktop läuft, curl.
# Aufruf im Ordner music_backend:
#     chmod +x security/run_security_scan.sh     (nur einmal)
#     ./security/run_security_scan.sh
#
# Optionen (Umgebungsvariablen), z. B.  SKIP_ZAP=1 ./security/run_security_scan.sh
#   SCAN_DATABASE_URL=...  eigene Test-DB statt Docker-Postgres (z. B. zweites Supabase-Projekt)
#   API_PORT=8001          Port der Test-API (8000 bleibt für euren normalen Dev-Server frei)
#   SKIP_PROBE=1           Logik-Prüfung überspringen
#   SKIP_ZAP=1             ZAP-Scan überspringen (dann wird kein Docker für ZAP gebraucht)
#   KEEP_DB=1              Docker-Datenbank nach dem Scan nicht löschen (zum Nachschauen)
#   ZAP_IMAGE=...          Standard: zaproxy/zap-stable
#   ZAP_TARGET_URL=...     Adresse der API aus Sicht des ZAP-Containers (Sonderfälle wie WSL)
#   ZAP_PLAN=...           anderer ZAP-Plan, z. B. zap-passive-scan.yaml (nur passiver Scan, schnell)
# ===========================================================================
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash (Windows): Container-Pfade wie /zap/wrk nicht umschreiben

cd "$(dirname "$0")/.."     # -> music_backend
SECURITY_DIR="$(pwd)/security"
REPORT_DIR="$SECURITY_DIR/reports"
API_PORT="${API_PORT:-8001}"
API_URL="http://127.0.0.1:${API_PORT}"
DB_PORT="${DB_PORT:-5433}"
DB_CONTAINER="music-scan-db"
ZAP_IMAGE="${ZAP_IMAGE:-zaproxy/zap-stable}"
ZAP_PLAN="${ZAP_PLAN:-zap-api-scan.yaml}"   # z. B. ZAP_PLAN=zap-passive-scan.yaml (ohne Angriffe)
SCAN_USER="${SCAN_USER:-admin}"
STARTED_DB=0
API_PID=""

# Python aus der .venv (macOS/Linux bzw. Windows)
if [ -x .venv/bin/python ]; then PYTHON=.venv/bin/python
elif [ -x .venv/Scripts/python.exe ]; then PYTHON=.venv/Scripts/python.exe
else PYTHON=python3; fi

stop_api() {
  if [ -n "$API_PID" ]; then
    kill "$API_PID" 2>/dev/null || true
    wait "$API_PID" 2>/dev/null || true
    API_PID=""
  fi
}

cleanup() {
  stop_api
  if [ "$STARTED_DB" = "1" ] && [ "${KEEP_DB:-0}" != "1" ]; then
    docker rm -f "$DB_CONTAINER" > /dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# Test-API im Hintergrund starten (nur auf 127.0.0.1, also nicht im Netzwerk sichtbar).
# Optionales Argument: RATE_LIMIT_PER_MINUTE (ohne Argument gilt die normale Konfiguration)
start_api() {
  stop_api
  echo "==> Test-API starten: $API_URL ${1:+(RATE_LIMIT_PER_MINUTE=$1)}"
  if [ -n "${1:-}" ]; then
    DATABASE_URL="$SCAN_DATABASE_URL" RATE_LIMIT_PER_MINUTE="$1" \
      "$PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT" >> "$REPORT_DIR/api.log" 2>&1 &
  else
    DATABASE_URL="$SCAN_DATABASE_URL" \
      "$PYTHON" -m uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT" >> "$REPORT_DIR/api.log" 2>&1 &
  fi
  API_PID=$!
  for _ in $(seq 1 30); do
    if curl -fs "$API_URL/health/db" > /dev/null 2>&1; then return 0; fi
    if ! kill -0 "$API_PID" 2>/dev/null; then break; fi
    sleep 1
  done
  echo "FEHLER: Test-API startet nicht – siehe security/reports/api.log (Port $API_PORT belegt?)" >&2
  exit 1
}

mkdir -p "$REPORT_DIR"
: > "$REPORT_DIR/api.log"

if [ "${SKIP_ZAP:-0}" != "1" ] || [ -z "${SCAN_DATABASE_URL:-}" ]; then
  if ! docker info > /dev/null 2>&1; then
    echo "FEHLER: Docker läuft nicht. Docker Desktop starten (oder SCAN_DATABASE_URL + SKIP_ZAP=1 setzen)." >&2
    exit 1
  fi
fi

# --- 1. Test-Datenbank ------------------------------------------------------------
if [ -z "${SCAN_DATABASE_URL:-}" ]; then
  echo "==> Frische Test-Datenbank: Docker-Container $DB_CONTAINER (127.0.0.1:$DB_PORT)"
  docker rm -f "$DB_CONTAINER" > /dev/null 2>&1 || true
  docker run -d --name "$DB_CONTAINER" -e POSTGRES_PASSWORD=scanpass -e POSTGRES_DB=music_scan \
    -p "127.0.0.1:${DB_PORT}:5432" postgres:17-alpine > /dev/null
  STARTED_DB=1
  for _ in $(seq 1 60); do
    if docker exec "$DB_CONTAINER" pg_isready -h 127.0.0.1 -U postgres -d music_scan > /dev/null 2>&1; then break; fi
    sleep 1
  done
  SCAN_DATABASE_URL="postgresql+psycopg://postgres:scanpass@127.0.0.1:${DB_PORT}/music_scan"
elif [ -f .env ] && grep -qF "DATABASE_URL=${SCAN_DATABASE_URL}" .env; then
  echo "ABBRUCH: SCAN_DATABASE_URL ist die Datenbank aus .env – der aktive Scan würde dort Daten ändern." >&2
  exit 1
fi

# --- 2. Schema + Testdaten -----------------------------------------------------------
echo "==> Tabellen anlegen und Testdaten einfügen"
DATABASE_URL="$SCAN_DATABASE_URL" "$PYTHON" -m alembic upgrade head
DATABASE_URL="$SCAN_DATABASE_URL" "$PYTHON" -m scripts.seed

# --- 3. Logik-Prüfung (mit der normalen Konfiguration, also inkl. Rate Limit) --------
if [ "${SKIP_PROBE:-0}" != "1" ]; then
  start_api
  echo "==> Logik-Prüfung: Lücken, die ZAP nicht erkennt"
  # relativer Pfad: Windows-Python versteht Git-Bash-Pfade wie /c/Users/... nicht
  "$PYTHON" -m security.probe_logic_flaws --base-url "$API_URL" --admin "$SCAN_USER" \
    --report security/reports/logic-flaws.md || echo "WARNUNG: Logik-Prüfung mit Fehler beendet" >&2
fi

# --- 4. OWASP ZAP -----------------------------------------------------------------------
if [ "${SKIP_ZAP:-0}" != "1" ]; then
  start_api 0   # Rate Limit aus – sonst bekäme ZAP fast nur HTTP 429 zurück

  # Echte IDs für den ZAP-Plan (Pfad-Parameter wie {item_id} kann ZAP nicht erraten)
  IDS="$("$PYTHON" -m security.probe_logic_flaws --base-url "$API_URL" --print-zap-ids)"
  read -r USER_ID ITEM_ID TRACK_ID <<< "$IDS"

  # Wie erreicht der ZAP-Container die API auf 127.0.0.1 des Rechners?
  #  - Docker Desktop (Mac/Windows): über den Namen host.docker.internal
  #  - natives Docker (Linux): Container teilt das Netzwerk des Hosts (--network host)
  if docker info --format '{{.OperatingSystem}}' 2> /dev/null | grep -qi "docker desktop"; then
    ZAP_NETWORK=""
    ZAP_TARGET_URL="${ZAP_TARGET_URL:-http://host.docker.internal:${API_PORT}}"
  else
    ZAP_NETWORK="--network host"
    ZAP_TARGET_URL="${ZAP_TARGET_URL:-http://127.0.0.1:${API_PORT}}"
  fi

  # ZAP bekommt einen eigenen Arbeitsordner außerhalb des Projekts: Docker kann Ordner in
  # OneDrive/iCloud & Co. oft nicht lesen ("Cannot access file"). Reports werden danach zurückkopiert.
  ZAP_WORK="$(mktemp -d)"
  cp "$SECURITY_DIR/$ZAP_PLAN" "$ZAP_WORK/zap-api-scan.yaml"
  mkdir -p "$ZAP_WORK/reports"
  chmod -R a+rwx "$ZAP_WORK" 2>/dev/null || true   # ZAP schreibt im Container als User "zap"
  # Pfad für docker -v (Git Bash unter Windows braucht C:/... statt /c/...)
  HOST_ZAP_WORK="$ZAP_WORK"
  if (cd "$ZAP_WORK" && pwd -W) > /dev/null 2>&1; then HOST_ZAP_WORK="$(cd "$ZAP_WORK" && pwd -W)"; fi

  echo "==> OWASP ZAP: OpenAPI-Import + aktiver Scan gegen $ZAP_TARGET_URL (dauert einige Minuten)"
  set +e
  # shellcheck disable=SC2086  # $ZAP_NETWORK ist absichtlich ohne Anführungszeichen (leer oder 2 Wörter)
  docker run --rm $ZAP_NETWORK \
    -e TARGET_URL="$ZAP_TARGET_URL" \
    -e SCAN_USER="$SCAN_USER" -e USER_ID="$USER_ID" -e ITEM_ID="$ITEM_ID" -e TRACK_ID="$TRACK_ID" \
    -v "$HOST_ZAP_WORK:/zap/wrk:rw" \
    "$ZAP_IMAGE" zap.sh -cmd -autorun /zap/wrk/zap-api-scan.yaml
  ZAP_EXIT=$?
  set -e
  cp -R "$ZAP_WORK/reports/." "$REPORT_DIR/" 2>/dev/null || true
  rm -rf "$ZAP_WORK"
  case "$ZAP_EXIT" in
    0) echo "==> ZAP fertig." ;;
    2) echo "==> ZAP fertig mit Warnungen (Details oben im Log, z. B. unerwarteter Statuscode)." ;;
    *) echo "WARNUNG: ZAP endete mit Exit-Code $ZAP_EXIT – Ausgabe oben prüfen." >&2 ;;
  esac
fi

echo
echo "Ergebnisse in security/reports/:"
ls -1 "$REPORT_DIR"