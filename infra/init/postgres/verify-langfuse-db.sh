#!/bin/sh
# Prints the number of base tables in the Langfuse PostgreSQL database.
set -eu
PGPASSWORD="$LF_PG_PASSWORD" psql -X -h "$PGHOST" -p "$PGPORT" -U "$LF_PG_USER" -d "$LF_PG_DB" \
  -Atqc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
