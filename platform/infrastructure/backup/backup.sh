#!/usr/bin/env bash
# Backend Core Platform v4.0 — pgBackRest Backup Runner (UTC, Non-Overlapping)
# Usage: ./backup.sh [full|diff|incr|verify]
# Env:
#   PGBACKREST_STANZA (default: platform)
#   PGBACKREST_REPO1_CIPHER_PASS_FILE (optional secret file path)
#   DRY_RUN=1 (validate arguments without writing backup)

set -euo pipefail

STANZA="${PGBACKREST_STANZA:-platform}"
BACKUP_TYPE="${1:-diff}"
LOCK_FILE="${BACKUP_LOCK_FILE:-/tmp/pgbackrest-${STANZA}.lock}"
DRY_RUN="${DRY_RUN:-0}"

case "${BACKUP_TYPE}" in
  full|diff|incr|verify) ;;
  *)
    printf '{"event":"backup_error","reason":"invalid_type","type":"%s"}\n' "${BACKUP_TYPE}" >&2
    exit 2
    ;;
esac

if [[ -n "${PGBACKREST_REPO1_CIPHER_PASS_FILE:-}" && -r "${PGBACKREST_REPO1_CIPHER_PASS_FILE}" ]]; then
  PGBACKREST_REPO1_CIPHER_PASS="$(tr -d '\r\n' < "${PGBACKREST_REPO1_CIPHER_PASS_FILE}")"
  export PGBACKREST_REPO1_CIPHER_PASS
fi

exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  printf '{"event":"backup_skipped","reason":"lock_held","stanza":"%s"}\n' "${STANZA}"
  exit 0
fi

START_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

if [[ "${DRY_RUN}" == "1" ]]; then
  printf '{"event":"backup_dry_run","stanza":"%s","type":"%s","started_at":"%s"}\n' \
    "${STANZA}" "${BACKUP_TYPE}" "${START_UTC}"
  exit 0
fi

if [[ "${BACKUP_TYPE}" == "verify" ]]; then
  pgbackrest --stanza="${STANZA}" check
else
  pgbackrest --stanza="${STANZA}" --type="${BACKUP_TYPE}" backup
fi

pgbackrest --stanza="${STANZA}" info --output=json > /tmp/pgbackrest-last-info.json
END_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

printf '{"event":"backup_ok","stanza":"%s","type":"%s","started_at":"%s","finished_at":"%s"}\n' \
  "${STANZA}" "${BACKUP_TYPE}" "${START_UTC}" "${END_UTC}"
