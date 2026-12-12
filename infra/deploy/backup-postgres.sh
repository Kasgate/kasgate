#!/usr/bin/env bash
# Back up the KasGate Postgres database: compressed pg_dump archive, retention pruning, optional off-host upload.
#
#   ./backup-postgres.sh [--env-file /opt/kasgate/infra/.env.mainnet] [--dir /var/backups/kasgate-mainnet]
#                        [--retention-days 14] [--compose-project kasgate-mainnet]
#
# Reads POSTGRES_USER / POSTGRES_DB (and BACKUP_* defaults) from the env file and runs pg_dump inside the compose
# postgres container, so no database password is passed on the command line. Writes
# <dir>/<db>-<UTC timestamp>.dump (pg_dump custom format, compressed; restore with pg_restore) plus a .sha256 file.
# OFFHOST_UPLOAD_CMD (env or env file), when set, runs after each backup with the archive path as $1, e.g.
#   OFFHOST_UPLOAD_CMD='rclone copy "$1" remote:kasgate-backups/'   or   'aws s3 cp "$1" s3://bucket/kasgate/'
# Encrypt before off-host upload: let OFFHOST_UPLOAD_CMD do it, e.g.
#   OFFHOST_UPLOAD_CMD='age -r <recipient> -o "$1.age" "$1" && rclone copy "$1.age" remote:kasgate-backups/'
#   (or gpg --encrypt --recipient <key>). Keep ENCRYPTION_KEY backed up separately from the dumps.
# Restore (into a FRESH mainnet database; the chain_meta marker is inside the dump, so never restore onto testnet-10):
#   sha256sum -c <db>-<stamp>.dump.sha256
#   docker compose -p kasgate-mainnet exec -T postgres pg_restore --username=<user> --dbname=<db> --no-owner --clean --if-exists < <db>-<stamp>.dump
# Roll back a bad migration by restoring a pre-upgrade dump rather than running alembic downgrade on live data.
# Cron example (daily 03:17): 17 3 * * * /opt/kasgate/infra/deploy/backup-postgres.sh --env-file /opt/kasgate/infra/.env.mainnet
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

ENV_FILE="${INFRA_DIR}/.env.mainnet"
BACKUP_DIR_ARG=""
RETENTION_ARG=""
PROJECT_ARG=""

die() {
  printf 'backup-postgres: %s\n' "$*" >&2
  exit 1
}

log() {
  printf '[%s] backup-postgres: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    --dir) BACKUP_DIR_ARG="${2:-}"; shift 2 ;;
    --retention-days) RETENTION_ARG="${2:-}"; shift 2 ;;
    --compose-project) PROJECT_ARG="${2:-}"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage 1 ;;
  esac
done

[[ -f "$ENV_FILE" ]] || die "missing env file ${ENV_FILE}"

# Read one KEY=value from the env file without sourcing it (values are never printed).
env_value() {
  local line
  line="$(grep -E "^$1=" "$ENV_FILE" | tail -n 1 || true)"
  printf '%s' "${line#"$1"=}"
}

POSTGRES_USER="$(env_value POSTGRES_USER)"
POSTGRES_DB="$(env_value POSTGRES_DB)"
[[ -n "$POSTGRES_USER" ]] || die "POSTGRES_USER is empty in ${ENV_FILE}"
[[ -n "$POSTGRES_DB" ]] || die "POSTGRES_DB is empty in ${ENV_FILE}"
[[ "$POSTGRES_DB" =~ ^[A-Za-z0-9_-]+$ ]] || die "POSTGRES_DB must be letters, digits, - or _"

BACKUP_DIR="${BACKUP_DIR_ARG:-${BACKUP_DIR:-$(env_value BACKUP_DIR)}}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/kasgate}"
RETENTION_DAYS="${RETENTION_ARG:-${BACKUP_RETENTION_DAYS:-$(env_value BACKUP_RETENTION_DAYS)}}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
[[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] && (( RETENTION_DAYS >= 1 )) || die "retention must be a whole number of days >= 1"
COMPOSE_PROJECT="${PROJECT_ARG:-${COMPOSE_PROJECT_NAME:-kasgate-mainnet}}"
OFFHOST_UPLOAD_CMD="${OFFHOST_UPLOAD_CMD:-$(env_value OFFHOST_UPLOAD_CMD)}"

command -v docker >/dev/null 2>&1 || die "docker is required"
COMPOSE=(docker compose -p "$COMPOSE_PROJECT" --env-file "$ENV_FILE" -f "${INFRA_DIR}/docker-compose.yml")

umask 077
mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="${BACKUP_DIR}/${POSTGRES_DB}-${STAMP}.dump"
PARTIAL="${ARCHIVE}.partial"
trap 'rm -f "$PARTIAL"' EXIT

log "dumping ${POSTGRES_DB} (project ${COMPOSE_PROJECT}) to ${ARCHIVE}"
"${COMPOSE[@]}" exec -T postgres \
  pg_dump --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" --format=custom --compress=9 --no-owner \
  >"$PARTIAL"
[[ -s "$PARTIAL" ]] || die "pg_dump produced an empty archive"
mv "$PARTIAL" "$ARCHIVE"
( cd "$BACKUP_DIR" && sha256sum "$(basename "$ARCHIVE")" >"$(basename "$ARCHIVE").sha256" )
log "wrote $(du -h "$ARCHIVE" | cut -f1) archive"

if [[ -n "$OFFHOST_UPLOAD_CMD" ]]; then
  log "running off-host upload hook"
  bash -c "$OFFHOST_UPLOAD_CMD" backup-upload "$ARCHIVE" || die "off-host upload hook failed (local archive kept)"
  bash -c "$OFFHOST_UPLOAD_CMD" backup-upload "${ARCHIVE}.sha256" || die "off-host upload of the checksum failed"
fi

log "pruning archives older than ${RETENTION_DAYS} days in ${BACKUP_DIR}"
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name "${POSTGRES_DB}-*.dump" -o -name "${POSTGRES_DB}-*.dump.sha256" \) \
  -mtime +"$((RETENTION_DAYS - 1))" -print -delete
log "done"
