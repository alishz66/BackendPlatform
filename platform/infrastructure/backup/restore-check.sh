#!/usr/bin/env bash
# Backend Core Platform v4.0 — Non-Destructive PITR Restore Check (Isolated Only)
#
# Safety guards:
#   - REFUSES to run unless RESTORE_ISOLATED_NETWORK=true is explicitly set.
#   - REFUSES to restore into /var/lib/postgresql/data or LIVE_PGDATA.
#   - Never deletes previous healthy backups on failure.
#   - Forces MOCK_MODE=true so restored instances cannot send SMS/webhooks.

set -euo pipefail

STANZA="${PGBACKREST_STANZA:-platform}"
LIVE_PGDATA="${LIVE_PGDATA:-/var/lib/postgresql/data}"
RESTORE_TARGET="${RESTORE_TARGET:-/tmp/pgbackrest-restore-check}"
RESTORE_ISOLATED_NETWORK="${RESTORE_ISOLATED_NETWORK:-false}"
RECOVERY_TARGET_TIME="${RECOVERY_TARGET_TIME:-}"
DRY_RUN="${DRY_RUN:-0}"

if [[ "${RESTORE_ISOLATED_NETWORK}" != "true" ]]; then
  printf '{"event":"restore_refused","reason":"isolated_network_required"}\n' >&2
  exit 1
fi

REAL_TARGET="$(readlink -m "${RESTORE_TARGET}")"
REAL_LIVE="$(readlink -m "${LIVE_PGDATA}")"

if [[ -z "${REAL_TARGET}" || "${REAL_TARGET}" == "/" || "${REAL_TARGET}" == "${REAL_LIVE}" || "${REAL_TARGET}" == "${REAL_LIVE}/"* ]]; then
  printf '{"event":"restore_refused","reason":"target_matches_live_or_unsafe","target":"%s"}\n' "${REAL_TARGET}" >&2
  exit 1
fi

if [[ "${REAL_TARGET}" == "/var/lib/postgresql/data" || "${REAL_TARGET}" == "/var/lib/postgresql/data/"* ]]; then
  printf '{"event":"restore_refused","reason":"cannot_overwrite_default_live_pgdata"}\n' >&2
  exit 1
fi

# Prevent any accidental outbound SMS/SMTP/webhook execution in drill environment
export MOCK_MODE="true"
export SANDBOX_MODE="true"

if [[ -n "${PGBACKREST_REPO1_CIPHER_PASS_FILE:-}" && -r "${PGBACKREST_REPO1_CIPHER_PASS_FILE}" ]]; then
  PGBACKREST_REPO1_CIPHER_PASS="$(tr -d '\r\n' < "${PGBACKREST_REPO1_CIPHER_PASS_FILE}")"
  export PGBACKREST_REPO1_CIPHER_PASS
fi

RESTORE_ARGS=(
  --stanza="${STANZA}"
  --pg1-path="${REAL_TARGET}"
  --archive-mode=off
)

if [[ -n "${RECOVERY_TARGET_TIME}" ]]; then
  RESTORE_ARGS+=(--type=time "--target=${RECOVERY_TARGET_TIME}" --target-action=pause)
fi

if [[ "${DRY_RUN}" == "1" ]]; then
  printf '{"event":"restore_check_dry_run","stanza":"%s","target":"%s","mock_mode":"true"}\n' \
    "${STANZA}" "${REAL_TARGET}"
  exit 0
fi

mkdir -p "${REAL_TARGET}"
chmod 0700 "${REAL_TARGET}"

pgbackrest --stanza="${STANZA}" info
pgbackrest restore "${RESTORE_ARGS[@]}"

cat <<'EOF'
Post-restore verification checklist (Operations.md §4):
  1. Start temporary PostgreSQL strictly on an isolated network (no SMS/webhook egress).
  2. Verify roles, ownership, Alembic revision head, row counts, and financial constraints.
  3. Extract ONLY the target app DB when recovering a single product cluster.
  4. Reconcile gateway receipts after recovery target before re-enabling financial delivery.
  5. Bump Redis namespace / invalidate old OTPs, sessions, and WS tickets.
  6. Run storage-reconcile to recompute storage_quotas within the S3 Versioning grace period.
  7. Keep previous healthy backups untouched until smoke tests pass completely.
EOF
