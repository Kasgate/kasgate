#!/usr/bin/env bash
# KasGate restore drill: prove the latest backup restores, in a THROWAWAY database that is dropped afterwards.
#
#   infra/ops/pg_restore_drill.sh [--dir DIR] [--db NAME] [--archive FILE] [--keep]
#                                 [--compose-project NAME [--compose-service postgres] [--env-file FILE]]
#
# Direct mode (default) connects with the libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD) or
# BACKUP_DATABASE_URL; the connecting role needs CREATEDB. Compose mode runs the tools inside the compose
# `postgres` service as POSTGRES_USER.
#
# Steps: pick the newest <db>-*.dump in DIR (or --archive), verify its .sha256, CREATE DATABASE
# kasgate_restore_drill_<stamp>_<pid>, pg_restore into it, compare every source table's row count and
# alembic_version with the restored copy, then DROP the throwaway database (also on failure, unless --keep).
# The source database is only read (SELECT counts); it is never written, dropped or restored into.
# Exit 0 only when checksum, restore, row counts and alembic_version all match.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/kasgate}"
DB=""
ARCHIVE=""
KEEP=0
PROJECT=""
SERVICE="postgres"
ENV_FILE=""

# If BACKUP_DATABASE_URL is set, split it into the libpq variables PGHOST / PGPORT / PGUSER / PGPASSWORD /
# PGDATABASE (exported), so credentials never appear on a command line (/proc/*/cmdline). Supports
# postgresql:// and postgres:// URLs, percent-encoded user/password, host:port, and ?host=/unix/socket.
urldecode() {
  local s="${1//+/ }" out="" hex
  while [[ "$s" =~ ^([^%]*)%([0-9A-Fa-f]{2})(.*)$ ]]; do
    hex="${BASH_REMATCH[2]}"
    out+="${BASH_REMATCH[1]}"
    printf -v hex '%b' "\\x${hex}"
    out+="$hex"
    s="${BASH_REMATCH[3]}"
  done
  printf '%s' "${out}${s}"
}

apply_backup_database_url() {
  local url="${BACKUP_DATABASE_URL:-}" rest query="" userinfo="" hostport db host
  [[ -n "$url" ]] || return 0
  case "$url" in
    postgresql://*|postgres://*) ;;
    *) die "BACKUP_DATABASE_URL must start with postgresql:// or postgres://" ;;
  esac
  rest="${url#*://}"
  if [[ "$rest" == *\?* ]]; then query="${rest#*\?}"; rest="${rest%%\?*}"; fi
  if [[ "$rest" == *@* ]]; then userinfo="${rest%@*}"; rest="${rest##*@}"; fi
  if [[ "$rest" == */* ]]; then db="${rest#*/}"; hostport="${rest%%/*}"; else db=""; hostport="$rest"; fi
  if [[ -n "$userinfo" ]]; then
    export PGUSER="$(urldecode "${userinfo%%:*}")"
    [[ "$userinfo" == *:* ]] && export PGPASSWORD="$(urldecode "${userinfo#*:}")"
  fi
  if [[ "$hostport" == \[*\]* ]]; then
    host="${hostport%%\]*}"; host="${host#\[}"
    [[ "$hostport" == *\]:* ]] && export PGPORT="${hostport##*\]:}"
  elif [[ "$hostport" == *:* ]]; then
    host="${hostport%%:*}"; export PGPORT="${hostport##*:}"
  else
    host="$hostport"
  fi
  [[ -n "$host" ]] && export PGHOST="$(urldecode "$host")"
  [[ -n "$db" ]] && export PGDATABASE="$(urldecode "$db")"
  local IFS='&' kv
  for kv in $query; do
    case "$kv" in
      host=*) export PGHOST="$(urldecode "${kv#host=}")" ;;
      port=*) export PGPORT="$(urldecode "${kv#port=}")" ;;
      user=*) export PGUSER="$(urldecode "${kv#user=}")" ;;
      password=*) export PGPASSWORD="$(urldecode "${kv#password=}")" ;;
      dbname=*) export PGDATABASE="$(urldecode "${kv#dbname=}")" ;;
    esac
  done
  unset BACKUP_DATABASE_URL
}

die() { printf 'pg_restore_drill: %s\n' "$*" >&2; exit 1; }
log() { printf '[%s] pg_restore_drill: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) BACKUP_DIR="${2:-}"; shift 2 ;;
    --db) DB="${2:-}"; shift 2 ;;
    --archive) ARCHIVE="${2:-}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --compose-project) PROJECT="${2:-}"; shift 2 ;;
    --compose-service) SERVICE="${2:-}"; shift 2 ;;
    --env-file) ENV_FILE="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

env_value() {
  local line
  [[ -n "$ENV_FILE" && -f "$ENV_FILE" ]] || return 0
  line="$(grep -E "^$1=" "$ENV_FILE" | tail -n 1 || true)"
  printf '%s' "${line#"$1"=}"
}

# sql DB [ARGS...] < stdin-or-args: run psql, tuples only, stop on error.
if [[ -n "$PROJECT" ]]; then
  command -v docker >/dev/null 2>&1 || die "docker is required in compose mode"
  PG_USER="${POSTGRES_USER:-$(env_value POSTGRES_USER)}"
  DB="${DB:-${POSTGRES_DB:-$(env_value POSTGRES_DB)}}"
  [[ -n "$PG_USER" && -n "$DB" ]] || die "POSTGRES_USER and POSTGRES_DB must be set (environment or --env-file)"
  COMPOSE=(docker compose -p "$PROJECT")
  [[ -n "$ENV_FILE" ]] && COMPOSE+=(--env-file "$ENV_FILE")
  sql() { local db="$1"; shift; "${COMPOSE[@]}" exec -T "$SERVICE" psql -X -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$db" "$@"; }
  restore() { "${COMPOSE[@]}" exec -T "$SERVICE" pg_restore -U "$PG_USER" --dbname="$1" --no-owner --no-privileges --exit-on-error; }
else
  command -v psql >/dev/null 2>&1 && command -v pg_restore >/dev/null 2>&1 || die "psql and pg_restore are required"
  apply_backup_database_url
  ADMIN_DB="${PGDATABASE:-postgres}"
  sql() { local db="$1"; shift; psql -X -v ON_ERROR_STOP=1 -d "$db" "$@"; }
  DB="${DB:-$ADMIN_DB}"
  restore() { pg_restore --dbname="$1" --no-owner --no-privileges --exit-on-error; }
fi
[[ "$DB" =~ ^[A-Za-z0-9_-]+$ ]] || die "database name must be letters, digits, - or _"

if [[ -z "$ARCHIVE" ]]; then
  ARCHIVE="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name "${DB}-*.dump" -printf '%T@ %p\n' 2>/dev/null | sort -n | tail -n 1 | cut -d' ' -f2-)"
  [[ -n "$ARCHIVE" ]] || die "no ${DB}-*.dump archive in ${BACKUP_DIR}"
fi
[[ -f "$ARCHIVE" ]] || die "archive not found: ${ARCHIVE}"
[[ -f "${ARCHIVE}.sha256" ]] || die "checksum file missing: ${ARCHIVE}.sha256"
# Compare the digest of $ARCHIVE itself with the digest recorded in its .sha256 file (first field). `sha256sum -c`
# would instead check whatever file name is written inside the .sha256 file.
ACTUAL_SHA="$(sha256sum -- "$ARCHIVE" | cut -d' ' -f1)"
EXPECTED_SHA="$(awk 'NR == 1 { print tolower($1) }' "${ARCHIVE}.sha256")"
[[ "$EXPECTED_SHA" =~ ^[0-9a-f]{64}$ ]] || die "checksum file is malformed: ${ARCHIVE}.sha256"
[[ "$ACTUAL_SHA" == "$EXPECTED_SHA" ]] || die "checksum mismatch for ${ARCHIVE}"
log "checksum OK: $(basename "$ARCHIVE")"

DRILL_DB="kasgate_restore_drill_$(date -u +%Y%m%d%H%M%S)_$$"
[[ "$DRILL_DB" != "$DB" ]] || die "refusing: throwaway name equals the source database"

cleanup() {
  if (( KEEP )); then log "--keep: leaving ${DRILL_DB} in place"; return; fi
  sql postgres -c "DROP DATABASE IF EXISTS \"${DRILL_DB}\"" >/dev/null 2>&1 || log "warning: could not drop ${DRILL_DB}"
  log "dropped throwaway database ${DRILL_DB}"
}
trap cleanup EXIT

sql postgres -c "CREATE DATABASE \"${DRILL_DB}\"" >/dev/null || die "cannot create the throwaway database"
log "created throwaway database ${DRILL_DB}"
restore "$DRILL_DB" <"$ARCHIVE" || die "pg_restore failed"
log "pg_restore finished"

TABLES_SQL="select table_schema || '.' || table_name from information_schema.tables where table_type = 'BASE TABLE' and table_schema not in ('pg_catalog', 'information_schema') order by 1"
count_rows() { sql "$1" -At -c "select count(*) from \"$2\".\"$3\""; }

SRC_TABLES="$(sql "$DB" -At -c "$TABLES_SQL")" || die "cannot list source tables"
DST_TABLES="$(sql "$DRILL_DB" -At -c "$TABLES_SQL")" || die "cannot list restored tables"
[[ -n "$SRC_TABLES" ]] || die "source database has no tables"
[[ "$SRC_TABLES" == "$DST_TABLES" ]] || die "table list differs between source and restored copy"

MISMATCH=0
TOTAL=0
printf '%-40s %12s %12s %s\n' table source restored result
while IFS= read -r qualified; do
  schema="${qualified%%.*}"; table="${qualified#*.}"
  a="$(count_rows "$DB" "$schema" "$table")"
  b="$(count_rows "$DRILL_DB" "$schema" "$table")"
  TOTAL=$((TOTAL + 1))
  if [[ "$a" == "$b" ]]; then result=OK; else result=MISMATCH; MISMATCH=$((MISMATCH + 1)); fi
  printf '%-40s %12s %12s %s\n' "$qualified" "$a" "$b" "$result"
done <<<"$SRC_TABLES"

SRC_ALEMBIC="$(sql "$DB" -At -c 'select version_num from alembic_version order by 1' 2>/dev/null || echo '<missing>')"
DST_ALEMBIC="$(sql "$DRILL_DB" -At -c 'select version_num from alembic_version order by 1' 2>/dev/null || echo '<missing>')"
printf '%-40s %12s %12s %s\n' alembic_version "$SRC_ALEMBIC" "$DST_ALEMBIC" "$([[ "$SRC_ALEMBIC" == "$DST_ALEMBIC" && "$SRC_ALEMBIC" != '<missing>' ]] && echo OK || echo MISMATCH)"

(( MISMATCH == 0 )) || die "${MISMATCH} table row count mismatch(es)"
[[ "$SRC_ALEMBIC" == "$DST_ALEMBIC" && "$SRC_ALEMBIC" != '<missing>' ]] || die "alembic_version differs or is missing"
log "PASS: ${TOTAL} tables and alembic_version ${SRC_ALEMBIC} match; source database ${DB} untouched"
