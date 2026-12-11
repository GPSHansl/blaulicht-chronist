#!/bin/bash
# Regelmäßige Aktualisierung des Pressearchivs – für die DSM-Aufgabenplanung
# (Benutzerdefiniertes Skript, Benutzer: root):
#   bash /volume1/docker/<projektordner>/update.sh
# Optional: Anzahl Tage als Parameter, z. B. "update.sh 14"; Standard 7.
# Sonderfälle: "update.sh voll" (komplettes Archiv), "update.sh fehlende" (nur fehlende Artikel)
set -u
cd "$(dirname "$0")" || exit 1
LOG="$(pwd)/update.log"
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"

if docker compose version >/dev/null 2>&1; then DC="docker compose"; else DC="docker-compose"; fi

case "${1:-7}" in
  voll)     ARGS="voll" ;;
  fehlende) ARGS="voll --nur-fehlende" ;;
  *)        ARGS="update --tage ${1:-7}" ;;
esac

# nie zwei Läufe gleichzeitig (der erste Paperless-Abgleich dauert Tage)
if command -v flock >/dev/null 2>&1; then
  exec 9> /tmp/pressearchiv_update.lock
  if ! flock -n 9; then
    echo "$(date '+%F %T') vorheriger Lauf aktiv – übersprungen" >> "$LOG"
    exit 0
  fi
else
  echo "$(date '+%F %T') Hinweis: flock fehlt – keine Sperre gegen parallele Läufe" >> "$LOG"
fi

{
  echo "===== $(date '+%F %T') start: $ARGS"
  $DC pull -q pressearchiv-update || echo "Hinweis: Image nicht aktualisiert (offline?) – nutze vorhandenes"
  $DC run --rm pressearchiv-update $ARGS
  rc=$?
  # neue Meldungen nach Paperless-ngx spiegeln (nur wenn PL_TOKEN in .env gesetzt)
  if grep -q "^PL_TOKEN=..*" .env 2>/dev/null; then
    echo "----- $(date '+%F %T') Paperless-Abgleich"
    $DC run --rm --entrypoint python pressearchiv-update -I /app/paperless_sync.py sync ||
      echo "Paperless-Abgleich fehlgeschlagen (rc=$?)"
  fi
  echo "===== $(date '+%F %T') ende (rc=$rc)"
} >> "$LOG" 2>&1

# Log klein halten (letzte 5000 Zeilen)
tail -n 5000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
exit ${rc:-1}
