#!/usr/bin/env bash
# KasGate Postgres backup: compressed pg_dump custom-format archive + sha256 checksum + retention pruning.
#
#   infra/ops/pg_backup.sh [--dir DIR] [--retention-days N] [--db NAME]
#                          [--compose-project NAME [--compose-service postgres] [--env-file FILE]]
#
# Direct mode (default): uses the standard libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE) or
#   BACKUP_DATABASE_URL (postgresql://...). Nothing secret is passed on the command line or printed.
# Compose mode (--compose-project): runs pg_dump inside the compose `postgres` service as POSTGRES_USER.
#
# Writes <dir>/<db>-<UTC stamp>.dump (pg_dump --format=custom --compress=9) and <archive>.sha256, verifies the
# archive is non-empty and readable by pg_restore --list, then deletes archives older than the retention window.
# Exit 0 on success, non-zero on any failure (a failed dump never replaces or prunes anything).
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/kasgate}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
DB_ARG=""
PROJECT=""
SERVICE="postgres"
ENV_FILE=""

die() { printf 'pg_backup: %s\n' "$*" >&2; exit 1; }
log() { printf '[%s] pg_backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) BACKUP_DIR="${2:-}"; shift 2 ;;
    --retention-days) RETENTION_DAYS="${2:-}"; shift 2 ;;
    --db) DB_ARG="${2:-}"; shift 2 ;;
    --compose-project) PROJECT="${2:-}"; shift 2 ;;
    --compose-service) SERVICE="${2:-}"; shift 2 ;;
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] && (( RETENTION_DAYS >= 1 )) || die "retention must be a whole number of days >= 1"

env_value() {  # read KEY=value from the env file without sourcing it (values are never printed)
  local line
  [[ -n "$ENV_FILE" && -f "$ENV_FILE" ]] || return 0
  line="$(grep -E "^$1=" "$ENV_FILE" | tail -n 1 || true)"
  printf '%s' "${line#"$1"=}"
}

if [[ -n "$PROJECT" ]]; then
  command -v docker >/dev/null 2>&1 || die "docker is required in compose mode"
  PG_USER="${POSTGRES_USER:-$(env_value POSTGRES_USER)}"
  DB="${DB_ARG:-${POSTGRES_DB:-$(env_value POSTGRES_DB)}}"
  [[ -n "$PG_USER" && -n "$DB" ]] || die "POSTGRES_USER and POSTGRES_DB must be set (environment or --env-file)"
  COMPOSE=(docker compose -p "$PROJECT")
  [[ -n "$ENV_FILE" ]] && COMPOSE+=(--env-file "$ENV_FILE")
  dump() { "${COMPOSE[@]}" exec -T "$SERVICE" pg_dump --username="$PG_USER" --dbname="$DB" --format=custom --compress=9 --no-owner; }
  list() { "${COMPOSE[@]}" exec -T "$SERVICE" pg_restore --list; }
else
  command -v pg_dump >/dev/null 2>&1 || die "pg_dump is required"
  CONN=()
  [[ -n "${BACKUP_DATABASE_URL:-}" ]] && CONN=(--dbname="$BACKUP_DATABASE_URL")
  DB="${DB_ARG:-${PGDATABASE:-}}"
  if [[ -n "$DB_ARG" ]]; then CONN=(--dbname="$DB_ARG"); fi
  if [[ -z "$DB" ]]; then
    DB="$(psql "${CONN[@]}" -X -At -c 'select current_database()')" || die "cannot connect to the database"
  fi
  dump() { pg_dump "${CONN[@]}" --format=custom --compress=9 --no-owner; }
  list() { pg_restore --list; }
fi
[[ "$DB" =~ ^[A-Za-z0-9_-]+$ ]] || die "database name must be letters, digits, - or _"

umask 077
mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="${BACKUP_DIR}/${DB}-${STAMP}.dump"
PARTIAL="${ARCHIVE}.partial"
trap 'rm -f "$PARTIAL"' EXIT

log "dumping ${DB} to ${ARCHIVE}"
dump >"$PARTIAL" || die "pg_dump failed"
[[ -s "$PARTIAL" ]] || die "pg_dump produced an empty archive"
ENTRIES="$(list <"$PARTIAL" | grep -c '^[0-9]' || true)"
(( ENTRIES > 0 )) || die "archive has no restorable entries"
mv "$PARTIAL" "$ARCHIVE"
( cd "$BACKUP_DIR" && sha256sum "$(basename "$ARCHIVE")" >"$(basename "$ARCHIVE").sha256" )
log "wrote $(du -h "$ARCHIVE" | cut -f1) archive (${ENTRIES} entries) and checksum"

log "pruning archives older than ${RETENTION_DAYS} days in ${BACKUP_DIR}"
find "$BACKUP_DIR" -maxdepth 1 -type f \( -name "${DB}-*.dump" -o -name "${DB}-*.dump.sha256" \) \
  -mtime +"$((RETENTION_DAYS - 1))" -print -delete
log "done: ${ARCHIVE}"
