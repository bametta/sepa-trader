#!/bin/sh
# Logical backup of the SEPA database, run by the db-backup service in docker-compose.yml.
# A dump at start (so also right after every deploy) and then every 24 hours. Keeps 30 days.
# Files are readable only by the owner. A dump that still fails after several retries (the database may be
# restarting during a deploy) sends a Telegram alert.
#
# Restore (into an empty database):  gunzip -c sepa_YYYYMMDD_HHMM.sql.gz | psql -U sepa -d sepa
set -u
umask 077
DIR=/backups
KEEP_DAYS=30
INTERVAL=86400
TRIES=${BACKUP_TRIES:-6}
RETRY_WAIT=${BACKUP_RETRY_WAIT:-30}

alert() {
  [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ] || return 0
  wget -q -O /dev/null --post-data "chat_id=${TELEGRAM_CHAT_ID}&text=$1" \
    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" 2>/dev/null || true
}

dump_once() {
  f="$DIR/sepa_$(date +%Y%m%d_%H%M).sql"
  # pg_dump ends every finished plain-text dump with a "dump complete" line; a cut-off dump lacks it.
  if pg_dump -h "${PGHOST:-sepa-postgres}" -U "${PGUSER:-sepa}" -d "${PGDATABASE:-sepa}" -f "$f.part" 2>/tmp/pg_err \
     && tail -n 8 "$f.part" | grep -q "PostgreSQL database dump complete" \
     && gzip -f "$f.part"; then
    mv "$f.part.gz" "$f.gz"
    echo "backup ok: $f.gz ($(wc -c < "$f.gz") bytes)"
    return 0
  fi
  rm -f "$f.part" "$f.part.gz"
  return 1
}

while true; do
  ok=0; n=1
  while :; do
    if dump_once; then ok=1; break; fi
    echo "backup attempt $n/$TRIES failed: $(tr '\n' ' ' < /tmp/pg_err 2>/dev/null | cut -c1-200)"
    if [ "$n" -ge "$TRIES" ]; then
      echo "backup FAILED after $TRIES attempts"
      alert "SEPA database backup FAILED. Check the db-backup container logs on the NAS."
      break
    fi
    n=$((n + 1)); sleep "$RETRY_WAIT"
  done
  # prune old files only after a new backup succeeded, so a run of failures never eats the good ones
  [ "$ok" = 1 ] && find "$DIR" -name 'sepa_*.sql.gz' -mtime +"$KEEP_DAYS" -delete
  sleep "$INTERVAL"
done
