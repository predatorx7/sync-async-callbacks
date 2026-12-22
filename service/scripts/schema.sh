#!/usr/bin/env bash
# Keeps the migrations in step with the declared schema (db/ddl.sql and
# db/functions.sql).
#
#   scripts/schema.sh check        Fails when the migrations and the declared
#                                  schema differ. CI runs this.
#   scripts/schema.sh new <name>   Writes a migration that takes a database
#                                  from the existing migrations to the
#                                  declared schema. Review it before you
#                                  commit it.
#
# Both commands apply the existing migrations to a scratch database on the
# server of DATABASE_URL, compare it with the declared schema, and drop it.
# Needs dbmate and pg-schema-diff on the PATH.
set -euo pipefail
cd "$(dirname "$0")/.."

url="${DATABASE_URL:-postgresql://callbacks:callbacks@localhost:5432/callbacks}"
query="sslmode=disable"
if [[ "$url" == *\?* ]]; then query="${url#*\?}"; fi
server="${url%%\?*}"
scratch_url="${server%/*}/schema_scratch_$$?${query}"
declared="$(mktemp -d)"

dbmate() { command dbmate --url "$scratch_url" --no-dump-schema "$@"; }

cleanup() {
  dbmate drop > /dev/null 2>&1 || true
  rm -rf "$declared"
}
trap cleanup EXIT

# Prints the SQL that takes the scratch database to the declared schema, or
# nothing when they already match.
plan() {
  # Plan validation is off because it can't rebuild this schema: it creates
  # SQL functions before the tables whose row types they return. The "new"
  # command applies the plan and compares again, which checks the same thing.
  # Indexes are built without "concurrently", because dbmate sends a migration
  # as one batch, and Postgres refuses a concurrent build inside a batch. For
  # an index on a large table, move it to its own migration by hand, with
  # "-- migrate:up transaction:false" and "create index concurrently".
  pg-schema-diff plan --disable-plan-validation --no-concurrent-index-ops \
    --from-dsn "$scratch_url" --to-dir "$declared"
}

# pg-schema-diff reads every .sql file under a directory, so it gets a copy
# that holds only the declared schema, plus the table that dbmate keeps its
# own records in.
cp db/ddl.sql db/functions.sql "$declared/"
echo "create table schema_migrations (version character varying primary key);" \
  > "$declared/zz_dbmate.sql"

dbmate up > /dev/null

case "${1:-}" in
  check)
    difference="$(plan)"
    if [[ -n "$difference" ]]; then
      echo "The migrations and the declared schema differ. To write the missing" >&2
      echo "migration, run: make migration name=<name>" >&2
      echo "$difference" >&2
      exit 1
    fi
    echo "The migrations match the declared schema."
    ;;
  new)
    name="${2:?Usage: scripts/schema.sh new <name>}"
    sql="$(plan)"
    if [[ -z "$sql" ]]; then
      echo "Nothing to do: the migrations already match the declared schema."
      exit 0
    fi
    file="db/migrations/$(date -u +%Y%m%d%H%M%S)_${name}.sql"
    {
      echo "-- migrate:up"
      echo
      echo "$sql"
      echo
      echo "-- migrate:down"
      echo
      echo "-- Write the statements that undo this migration."
    } > "$file"
    dbmate up > /dev/null
    if [[ -n "$(plan)" ]]; then
      echo "Wrote $file, but it doesn't reach the declared schema. Edit it by hand." >&2
      exit 1
    fi
    echo "Wrote $file. It applies cleanly. Review it, and write its migrate:down part."
    ;;
  *)
    echo "Usage: scripts/schema.sh check | new <name>" >&2
    exit 2
    ;;
esac
