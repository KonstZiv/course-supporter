#!/usr/bin/env bash
# Pre-migration backup for the deploy (task 8, deploy safety).
#
# Runs right before `alembic upgrade head` in .github/workflows/deploy.yml.
#   * No pending revisions (alembic current == alembic heads): logs
#     "pending migrations: none — backup skipped" and exits 0.
#   * Pending revisions: pg_dump -Fc of the prod database into
#     $BACKUP_DIR/pre-migrate-<short sha>-<UTC time>.dump (mode 600), after a
#     free-space check; then checks the file (size > 1024 B, pg_restore --list
#     reads it), keeps the $KEEP newest such dumps and prints the restore
#     command. Any failure exits 1, so the deploy stops before migrating.
#
# Runs as the deploy user (docker group, no sudo). Values of the database
# user and name are never printed: they are expanded inside the database
# container from its own environment.
#
# Every outside command can be replaced through the environment, so the
# script runs against a local Postgres without Docker:
#   ALEMBIC_CMD          prefix for alembic; "current" / "heads" is appended
#   PG_DUMP_CMD          writes a custom-format dump of the database to stdout
#   PG_RESTORE_LIST_CMD  reads a dump on stdin, lists it (pg_restore --list)
#   BACKUP_DIR           where dumps go (default /opt/course-supporter/backups)
#   GIT_SHA              commit being deployed (default: git rev-parse HEAD)
#   KEEP                 how many pre-migrate dumps to keep (default 3)
#   MIN_FREE_BYTES       free space required when no previous dump exists
#                        (default 1 GiB)
set -euo pipefail

COMPOSE_FILE_ARGS=(--env-file .env.prod -f docker-compose.prod.yaml)
DB_SERVICE="postgres-cs"
BACKUP_DIR="${BACKUP_DIR:-/opt/course-supporter/backups}"
KEEP="${KEEP:-3}"
MIN_FREE_BYTES="${MIN_FREE_BYTES:-1073741824}"
MIN_DUMP_BYTES=1024
PREFIX="pre-migrate-"

die() {
  echo "pre-migrate backup FAILED: $*" >&2
  echo "Migrations not run; prod stays on the old code and an unchanged database." >&2
  exit 1
}

alembic_cmd() {
  if [ -n "${ALEMBIC_CMD:-}" ]; then
    bash -c "$ALEMBIC_CMD $1"
  else
    docker compose "${COMPOSE_FILE_ARGS[@]}" run --rm -T app python -m alembic "$1"
  fi
}

pg_dump_cmd() {
  if [ -n "${PG_DUMP_CMD:-}" ]; then
    bash -c "$PG_DUMP_CMD"
  else
    # Single quotes: $POSTGRES_USER / $POSTGRES_DB expand inside the container.
    # shellcheck disable=SC2016
    docker compose "${COMPOSE_FILE_ARGS[@]}" exec -T "$DB_SERVICE" \
      sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
  fi
}

pg_restore_list_cmd() {
  if [ -n "${PG_RESTORE_LIST_CMD:-}" ]; then
    bash -c "$PG_RESTORE_LIST_CMD"
  else
    docker compose "${COMPOSE_FILE_ARGS[@]}" exec -T "$DB_SERVICE" pg_restore --list
  fi
}

# Revision ids, one per line, sorted: the first word of each line alembic
# prints ("<rev> (head)"). Logging goes to stderr and is left alone.
revisions() {
  local out
  out=$(alembic_cmd "$1") || die "alembic $1 failed"
  printf '%s\n' "$out" | awk 'NF && $1 ~ /^[A-Za-z0-9_]+$/ {print $1}' | sort -u
}

one_line() { printf '%s' "$1" | paste -sd ' ' -; }

# Dumps of this script, newest first, as "<path>" lines.
existing_dumps() {
  find "$BACKUP_DIR" -maxdepth 1 -type f -name "${PREFIX}*.dump" -printf '%T@ %p\n' \
    | sort -rn | cut -d' ' -f2-
}

echo "=== Pre-migration backup ==="

current=$(revisions current)
heads=$(revisions heads)
[ -n "$heads" ] || die "alembic heads printed no revision"

if [ "$current" = "$heads" ]; then
  echo "pending migrations: none — backup skipped"
  exit 0
fi
echo "pending migrations: yes (current: $(one_line "${current:-<none>}"); heads: $(one_line "$heads"))"

mkdir -p "$BACKUP_DIR" || die "cannot create $BACKUP_DIR"
# Best effort: a directory owned by someone else cannot be chmod-ed, yet the
# dump itself is still written 0600 below.
chmod 700 "$BACKUP_DIR" 2>/dev/null || echo "warning: cannot chmod 700 $BACKUP_DIR; the dump itself is still 600" >&2

previous=$(existing_dumps | sed -n 1p)
if [ -n "$previous" ]; then
  previous_size=$(stat -c %s "$previous")
  required=$((previous_size * 2))
  echo "previous dump: $previous ($previous_size B); need 2x free"
else
  required=$MIN_FREE_BYTES
  echo "no previous dump; need $required B free"
fi
free_kb=$(df -Pk "$BACKUP_DIR" | awk 'NR == 2 {print $4}')
[ -n "$free_kb" ] || die "cannot read free space of $BACKUP_DIR"
free=$((free_kb * 1024))
if [ "$free" -lt "$required" ]; then
  die "not enough free space in $BACKUP_DIR: $free B free, $required B required"
fi
echo "free space: $free B (required $required B)"

sha="${GIT_SHA:-$(git rev-parse HEAD)}"
short_sha="${sha:0:12}"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$BACKUP_DIR/${PREFIX}${short_sha}-${stamp}.dump"
partial="$target.partial"

umask 077
trap 'rm -f "$partial"' EXIT
pg_dump_cmd >"$partial" || die "pg_dump failed"

size=$(stat -c %s "$partial")
if [ "$size" -le "$MIN_DUMP_BYTES" ]; then
  die "dump is $size B (must be > $MIN_DUMP_BYTES B)"
fi
pg_restore_list_cmd <"$partial" >/dev/null || die "pg_restore --list cannot read the dump"

chmod 600 "$partial"
mv "$partial" "$target"
trap - EXIT

# Rotation: keep the $KEEP newest, the one just written included.
existing_dumps | tail -n +"$((KEEP + 1))" | while IFS= read -r old; do
  echo "rotating out: $old"
  rm -f -- "$old"
done

echo "backup: $target"
echo "size: $size B"
echo "# To restore (do NOT run as part of the deploy). Restore into a NEW database and"
echo "# swap it in only once it checks out; never drop the live one before that."
echo "#   cd /opt/course-supporter"
echo "# 1. restore the dump into a new database with another name:"
# shellcheck disable=SC2016
echo '#   docker compose --env-file .env.prod -f docker-compose.prod.yaml exec -T postgres-cs sh -c '\''createdb -U "$POSTGRES_USER" "${POSTGRES_DB}_restore"'\'
# shellcheck disable=SC2016
echo '#   docker compose --env-file .env.prod -f docker-compose.prod.yaml exec -T postgres-cs sh -c '\''pg_restore --exit-on-error --single-transaction -U "$POSTGRES_USER" -d "${POSTGRES_DB}_restore"'\'' < '"$target"
echo "# 2. check it: the table count (or key row counts) must match the live database:"
# shellcheck disable=SC2016
echo '#   docker compose --env-file .env.prod -f docker-compose.prod.yaml exec -T postgres-cs sh -c '\''for db in "$POSTGRES_DB" "${POSTGRES_DB}_restore"; do psql -U "$POSTGRES_USER" -d "$db" -Atc "SELECT count(*) FROM pg_tables WHERE schemaname = current_schema()"; done'\'
echo "# 3. only then stop the writers and swap the databases (rename, or point the app's"
echo "#    database setting at the restored one), and put the previous images back:"
echo "#   docker compose --env-file .env.prod -f docker-compose.prod.yaml stop app worker homework-worker mail-worker"
# shellcheck disable=SC2016
echo '#   docker compose --env-file .env.prod -f docker-compose.prod.yaml exec -T postgres-cs sh -c '\''psql -U "$POSTGRES_USER" -d postgres -c "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO \"${POSTGRES_DB}_old\"" -c "ALTER DATABASE \"${POSTGRES_DB}_restore\" RENAME TO \"$POSTGRES_DB\""'\'
# shellcheck disable=SC2016
echo '#   for svc in app worker homework-worker mail-worker; do if docker image inspect course-supporter-$svc:previous >/dev/null 2>&1; then docker tag course-supporter-$svc:previous course-supporter-$svc:latest; else echo "$svc: no :previous image, left as is"; fi; done'
echo "#   docker compose --env-file .env.prod -f docker-compose.prod.yaml up -d"
echo "# Writes made between this dump and the restore are lost when restoring from it."
