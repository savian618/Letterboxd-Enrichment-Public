#!/usr/bin/env bash
set -euo pipefail
operation="$1"
if [[ "$operation" == dry-run ]]; then
  working_directory="$(mktemp -d)"
  trap 'rm -rf -- "$working_directory"' EXIT
  export FILM_ENGINE_DATABASE="$working_directory/dry-run.sqlite"
  python -m film_engine restore
  python -m film_engine --dry-run validate --endpoints
  python -m film_engine --dry-run sync
  exit
fi

[[ "$DATABASE_BACKUP_LOCATION" == drive:* ]] || {
  echo "Scheduled runs require a configured Drive snapshot."
  exit 1
}
python -m film_engine restore
status=0
case "$operation" in
  full-import)
    python -m film_engine import --legacy --drive
    python -m film_engine sync || status=$?
    ;;
  incremental-sync) python -m film_engine sync || status=$? ;;
  full-enrichment) python -m film_engine enrich --full || status=$? ;;
  metadata-refresh) python -m film_engine enrich || status=$? ;;
  analytics-rebuild) python -m film_engine rank ;;
  sheets-sync) python -m film_engine rank; python -m film_engine publish; exit ;;
  *) exit 64 ;;
esac
if [[ "$status" == 1 ]]; then
  python -m film_engine backup
  exit 1
fi
python -m film_engine recommend
python -m film_engine validate
python -m film_engine backup
python -m film_engine publish
exit "$status"
