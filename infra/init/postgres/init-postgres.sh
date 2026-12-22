#!/bin/sh
# Idempotent PostgreSQL bootstrap for CommerceMind.
# Creates roles/databases only when missing; never resets an existing password.
set -eu

CHECKPOINT_DB="${CHECKPOINT_DB:-cm_checkpoint}"
CHECKPOINT_MIGRATOR_USER="${CHECKPOINT_MIGRATOR_USER:-cm_checkpoint_migrator}"
CHECKPOINT_APP_USER="${CHECKPOINT_APP_USER:-cm_checkpoint}"
: "${CHECKPOINT_MIGRATOR_PASSWORD:?CHECKPOINT_MIGRATOR_PASSWORD is required}"
: "${CHECKPOINT_APP_PASSWORD:?CHECKPOINT_APP_PASSWORD is required}"
SPAN_WRITER_DB="${SPAN_WRITER_DB:-commercemind}"
SPAN_WRITER_DB_USER="${SPAN_WRITER_DB_USER:-cm_span_writer}"
: "${SPAN_WRITER_DB_PASSWORD:?SPAN_WRITER_DB_PASSWORD is required}"
OUTBOX_DB="${OUTBOX_DB:-commercemind}"
OUTBOX_DB_USER="${OUTBOX_DB_USER:-cm_outbox_publisher}"
: "${OUTBOX_DB_PASSWORD:?OUTBOX_DB_PASSWORD is required}"
JOB_RUNNER_DB="${JOB_RUNNER_DB:-commercemind}"
JOB_RUNNER_DB_USER="${JOB_RUNNER_DB_USER:-cm_job_runner}"
: "${JOB_RUNNER_DB_PASSWORD:?JOB_RUNNER_DB_PASSWORD is required}"

psql_run() {
  psql -X -q -v ON_ERROR_STOP=1 --no-psqlrc "$@"
}

psql_run \
  -v migrator_pw="$PG_MIGRATOR_PASSWORD" \
  -v app_pw="$PG_APP_PASSWORD" \
  -v lf_user="$LF_PG_USER" \
  -v lf_pw="$LF_PG_PASSWORD" \
  -v lf_db="$LF_PG_DB" \
  -v cp_db="$CHECKPOINT_DB" \
  -v cp_mig="$CHECKPOINT_MIGRATOR_USER" \
  -v cp_app="$CHECKPOINT_APP_USER" \
  -v cp_mig_pw="$CHECKPOINT_MIGRATOR_PASSWORD" \
  -v cp_app_pw="$CHECKPOINT_APP_PASSWORD" \
  -v sp_db="$SPAN_WRITER_DB" \
  -v sp_user="$SPAN_WRITER_DB_USER" \
  -v sp_pw="$SPAN_WRITER_DB_PASSWORD" \
  -v ob_db="$OUTBOX_DB" \
  -v ob_user="$OUTBOX_DB_USER" \
  -v ob_pw="$OUTBOX_DB_PASSWORD" \
  -v jr_db="$JOB_RUNNER_DB" \
  -v jr_user="$JOB_RUNNER_DB_USER" \
  -v jr_pw="$JOB_RUNNER_DB_PASSWORD" <<'SQL'
\connect postgres
SELECT format('CREATE ROLE cm_migrator LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'migrator_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cm_migrator')\gexec

SELECT format('CREATE ROLE cm_app LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'app_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cm_app')\gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'lf_user', :'lf_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'lf_user')\gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'lf_db', :'lf_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'lf_db')\gexec

-- AsyncPostgresSaver (LangGraph) checkpoint database + dedicated roles.
-- Creates only when missing; never resets an existing password and creates no business tables.
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'cp_mig', :'cp_mig_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'cp_mig')\gexec

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'cp_app', :'cp_app_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'cp_app')\gexec

SELECT format('CREATE DATABASE %I OWNER %I', :'cp_db', :'cp_mig')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'cp_db')\gexec

-- Dedicated least-privilege telemetry writer role; no UPDATE/DELETE/DDL.
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'sp_user', :'sp_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'sp_user')\gexec
GRANT CONNECT, TEMPORARY ON DATABASE :"sp_db" TO :"sp_user";
ALTER ROLE :"sp_user" SET statement_timeout = '5s';

-- Dedicated Outbox publisher role: reads committed events across tenants and
-- updates only delivery bookkeeping; never writes business tables.
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'ob_user', :'ob_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'ob_user')\gexec
GRANT CONNECT, TEMPORARY ON DATABASE :"ob_db" TO :"ob_user";
ALTER ROLE :"ob_user" SET statement_timeout = '5s';

-- Dedicated Celery Worker system role: tenant-scoped worker tables and
-- catalog reads; no superuser/BYPASSRLS and never used by request paths.
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'jr_user', :'jr_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'jr_user')\gexec
GRANT CONNECT, TEMPORARY ON DATABASE :"jr_db" TO :"jr_user";
ALTER ROLE :"jr_user" SET statement_timeout = '15s';

ALTER DATABASE :"cp_db" OWNER TO :"cp_mig";
REVOKE ALL ON DATABASE :"cp_db" FROM PUBLIC;
GRANT ALL ON DATABASE :"cp_db" TO cm_admin;
GRANT CONNECT, TEMPORARY ON DATABASE :"cp_db" TO :"cp_mig", :"cp_app";

ALTER DATABASE commercemind OWNER TO cm_admin;
REVOKE ALL ON DATABASE commercemind FROM PUBLIC;
GRANT ALL ON DATABASE commercemind TO cm_admin;
GRANT CONNECT, TEMPORARY ON DATABASE commercemind TO cm_migrator, cm_app;

\connect commercemind
CREATE SCHEMA IF NOT EXISTS commerce AUTHORIZATION cm_migrator;
REVOKE ALL ON SCHEMA commerce FROM PUBLIC;
GRANT ALL ON SCHEMA commerce TO cm_migrator;
GRANT USAGE ON SCHEMA commerce TO cm_app;
ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA commerce
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO cm_app;
ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA commerce
  GRANT USAGE, SELECT ON SEQUENCES TO cm_app;
ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA commerce
  GRANT EXECUTE ON FUNCTIONS TO cm_app;

\connect postgres
ALTER DATABASE :"lf_db" OWNER TO :"lf_user";
REVOKE ALL ON DATABASE :"lf_db" FROM PUBLIC;
GRANT ALL ON DATABASE :"lf_db" TO cm_admin;
GRANT CONNECT, TEMPORARY ON DATABASE :"lf_db" TO :"lf_user";

\connect :lf_db
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO :"lf_user";
GRANT ALL ON SCHEMA public TO :"lf_user";

\connect :cp_db
ALTER SCHEMA public OWNER TO pg_database_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO :"cp_app";
GRANT CREATE ON SCHEMA public TO :"cp_mig";
ALTER DEFAULT PRIVILEGES FOR ROLE :"cp_mig" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"cp_app";
ALTER DEFAULT PRIVILEGES FOR ROLE :"cp_mig" IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO :"cp_app";
ALTER DEFAULT PRIVILEGES FOR ROLE :"cp_mig" IN SCHEMA public
  GRANT EXECUTE ON FUNCTIONS TO :"cp_app";
SQL

check_login() {
  role="$1"
  pass="$2"
  db="$3"
  if ! PGPASSWORD="$pass" psql -X -h "$PGHOST" -p "$PGPORT" -U "$role" -d "$db" -Atqc "SELECT 1" >/dev/null 2>&1; then
    echo "ERROR: role '$role' cannot authenticate to database '$db'." >&2
    echo "       If the role already existed with another password, restore the original .env value." >&2
    echo "       This script never resets existing passwords and never deletes volumes." >&2
    exit 1
  fi
}

check_login cm_migrator "$PG_MIGRATOR_PASSWORD" commercemind
check_login cm_app "$PG_APP_PASSWORD" commercemind
check_login "$LF_PG_USER" "$LF_PG_PASSWORD" "$LF_PG_DB"
check_login "$CHECKPOINT_MIGRATOR_USER" "$CHECKPOINT_MIGRATOR_PASSWORD" "$CHECKPOINT_DB"
check_login "$CHECKPOINT_APP_USER" "$CHECKPOINT_APP_PASSWORD" "$CHECKPOINT_DB"
check_login "$SPAN_WRITER_DB_USER" "$SPAN_WRITER_DB_PASSWORD" "$SPAN_WRITER_DB"
check_login "$OUTBOX_DB_USER" "$OUTBOX_DB_PASSWORD" "$OUTBOX_DB"
check_login "$JOB_RUNNER_DB_USER" "$JOB_RUNNER_DB_PASSWORD" "$JOB_RUNNER_DB"

echo "PostgreSQL initialization complete (idempotent; existing passwords preserved; span writer and outbox publisher roles ready)."
