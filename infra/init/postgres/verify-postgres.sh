#!/bin/sh
# PostgreSQL role, schema and DML checks. Output: PASS|check|detail or FAIL|check|detail.
set -u

fail=0
report() {
  if [ "$1" = "PASS" ]; then
    echo "PASS|$2|$3"
  else
    echo "FAIL|$2|$3"
    fail=1
  fi
}

sql() {
  PGPASSWORD="$2" psql -X -h "$PGHOST" -p "$PGPORT" -U "$1" -d "$3" -Atqc "$4" 2>/dev/null
}

denied() {
  ! PGPASSWORD="$2" psql -X -h "$PGHOST" -p "$PGPORT" -U "$1" -d "$3" -Atqc "SELECT 1" >/dev/null 2>&1
}

app_attrs="$(sql cm_app "$PG_APP_PASSWORD" commercemind \
  "SELECT current_user || '|' || rolsuper || '|' || rolbypassrls || '|' || rolcreatedb || '|' || rolcreaterole FROM pg_roles WHERE rolname = current_user")"
case "$app_attrs" in
  cm_app\|f\|f\|f\|f|cm_app\|false\|false\|false\|false)
    report PASS "pg.app_role" "cm_app login OK; rolsuper=false, rolbypassrls=false, createdb=false, createrole=false"
    ;;
  *)
    report FAIL "pg.app_role" "unexpected role attributes: ${app_attrs:-query failed}"
    ;;
esac

if PGPASSWORD="$PG_APP_PASSWORD" psql -X -q -h "$PGHOST" -p "$PGPORT" -U cm_app -d commercemind \
  -c "CREATE TABLE commerce.cmh_app_must_not_create (id int)" >/dev/null 2>&1; then
  report FAIL "pg.app_no_ddl" "cm_app unexpectedly created a table in commerce schema"
else
  report PASS "pg.app_no_ddl" "cm_app CREATE TABLE denied in commerce schema"
fi

schema_owner="$(sql cm_migrator "$PG_MIGRATOR_PASSWORD" commercemind \
  "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'commerce'")"
if [ "$schema_owner" = "cm_migrator" ]; then
  report PASS "pg.migrator_schema_owner" "commerce schema owner is cm_migrator"
else
  report FAIL "pg.migrator_schema_owner" "commerce schema owner is ${schema_owner:-unknown}"
fi
mig_attrs="$(sql cm_migrator "$PG_MIGRATOR_PASSWORD" commercemind \
  "SELECT rolsuper || '|' || rolbypassrls FROM pg_roles WHERE rolname = 'cm_migrator'")"
case "$mig_attrs" in
  f\|f|false\|false) report PASS "pg.migrator_role" "cm_migrator login OK; rolsuper=false, rolbypassrls=false" ;;
  *) report FAIL "pg.migrator_role" "unexpected attributes: ${mig_attrs:-none}" ;;
esac

table="cmh_verify_$$"
cp_table="cmh_cp_verify_$$"
cleanup() {
  PGPASSWORD="$PG_MIGRATOR_PASSWORD" psql -X -q -h "$PGHOST" -p "$PGPORT" -U cm_migrator -d commercemind \
    -c "DROP TABLE IF EXISTS commerce.$table" >/dev/null 2>&1 || true
  PGPASSWORD="${CHECKPOINT_MIGRATOR_PASSWORD:-}" psql -X -q -h "$PGHOST" -p "$PGPORT" \
    -U "${CHECKPOINT_MIGRATOR_USER:-cm_checkpoint_migrator}" -d "${CHECKPOINT_DB:-cm_checkpoint}" \
    -c "DROP TABLE IF EXISTS public.$cp_table" >/dev/null 2>&1 || true
}
trap cleanup EXIT

if PGPASSWORD="$PG_MIGRATOR_PASSWORD" psql -X -q -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" \
  -U cm_migrator -d commercemind -c "CREATE TABLE commerce.$table (id int PRIMARY KEY, note text)" >/dev/null 2>&1; then
  report PASS "pg.migrator_ddl" "cm_migrator created temporary table in commerce schema"
  if PGPASSWORD="$PG_APP_PASSWORD" psql -X -q -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" \
    -U cm_app -d commercemind -c "INSERT INTO commerce.$table VALUES (1, 'app-write-ok')" >/dev/null 2>&1; then
    val="$(sql cm_app "$PG_APP_PASSWORD" commercemind "SELECT note FROM commerce.$table WHERE id = 1")"
    if [ "$val" = "app-write-ok" ]; then
      report PASS "pg.app_dml" "cm_app INSERT + SELECT succeeded through default privileges"
    else
      report FAIL "pg.app_dml" "cm_app read returned unexpected value"
    fi
  else
    report FAIL "pg.app_dml" "cm_app INSERT failed"
  fi
  if PGPASSWORD="$PG_APP_PASSWORD" psql -X -q -h "$PGHOST" -p "$PGPORT" -U cm_app -d commercemind \
    -c "DROP TABLE commerce.$table" >/dev/null 2>&1; then
    report FAIL "pg.app_no_drop" "cm_app unexpectedly dropped a table it does not own"
  else
    report PASS "pg.app_no_drop" "cm_app DROP TABLE denied (not owner)"
  fi
else
  report FAIL "pg.migrator_ddl" "cm_migrator could not create a table in commerce schema"
fi
if [ "$(sql "$LF_PG_USER" "$LF_PG_PASSWORD" "$LF_PG_DB" "SELECT current_database() || '|' || current_user")" = "$LF_PG_DB|$LF_PG_USER" ]; then
  report PASS "pg.langfuse_db_login" "cm_langfuse can connect to its own database"
else
  report FAIL "pg.langfuse_db_login" "cm_langfuse cannot connect to $LF_PG_DB"
fi
if PGPASSWORD="$LF_PG_PASSWORD" psql -X -h "$PGHOST" -p "$PGPORT" -U "$LF_PG_USER" -d commercemind -Atqc "SELECT 1" >/dev/null 2>&1; then
  report FAIL "pg.langfuse_denied_business_db" "cm_langfuse unexpectedly connected to commercemind"
else
  report PASS "pg.langfuse_denied_business_db" "cm_langfuse rejected on commercemind database"
fi

# --- AsyncPostgresSaver (LangGraph) checkpoint database roles & isolation ---
CP_DB="${CHECKPOINT_DB:-cm_checkpoint}"
CP_APP="${CHECKPOINT_APP_USER:-cm_checkpoint}"
CP_MIG="${CHECKPOINT_MIGRATOR_USER:-cm_checkpoint_migrator}"

cp_app_attrs="$(sql "$CP_APP" "$CHECKPOINT_APP_PASSWORD" "$CP_DB" \
  "SELECT current_user || '|' || rolsuper || '|' || rolbypassrls || '|' || rolcreatedb || '|' || rolcreaterole FROM pg_roles WHERE rolname = current_user")"
if [ "$cp_app_attrs" = "$CP_APP|f|f|f|f" ] || [ "$cp_app_attrs" = "$CP_APP|false|false|false|false" ]; then
  report PASS "pg.checkpoint_app_role" "$CP_APP login OK to $CP_DB; rolsuper=false, rolbypassrls=false, createdb=false, createrole=false"
else
  report FAIL "pg.checkpoint_app_role" "unexpected role attributes: ${cp_app_attrs:-query failed}"
fi

cp_mig_attrs="$(sql "$CP_MIG" "$CHECKPOINT_MIGRATOR_PASSWORD" "$CP_DB" \
  "SELECT current_user || '|' || rolsuper || '|' || rolbypassrls || '|' || rolcreatedb || '|' || rolcreaterole FROM pg_roles WHERE rolname = current_user")"
if [ "$cp_mig_attrs" = "$CP_MIG|f|f|f|f" ] || [ "$cp_mig_attrs" = "$CP_MIG|false|false|false|false" ]; then
  report PASS "pg.checkpoint_migrator_role" "$CP_MIG login OK to $CP_DB; rolsuper=false, rolbypassrls=false, createdb=false, createrole=false"
else
  report FAIL "pg.checkpoint_migrator_role" "unexpected role attributes: ${cp_mig_attrs:-query failed}"
fi

cp_owner="$(sql "$CP_MIG" "$CHECKPOINT_MIGRATOR_PASSWORD" "$CP_DB" \
  "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()")"
if [ "$cp_owner" = "$CP_MIG" ]; then
  report PASS "pg.checkpoint_db_owner" "database $CP_DB owner is $CP_MIG"
else
  report FAIL "pg.checkpoint_db_owner" "database $CP_DB owner is ${cp_owner:-unknown}"
fi

if PGPASSWORD="$CHECKPOINT_MIGRATOR_PASSWORD" psql -X -q -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" \
  -U "$CP_MIG" -d "$CP_DB" -c "CREATE TABLE public.$cp_table (id int PRIMARY KEY, note text)" >/dev/null 2>&1; then
  report PASS "pg.checkpoint_migrator_ddl" "$CP_MIG created temporary table in $CP_DB public schema"
  if PGPASSWORD="$CHECKPOINT_APP_PASSWORD" psql -X -q -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" \
    -U "$CP_APP" -d "$CP_DB" -c "INSERT INTO public.$cp_table VALUES (1, 'checkpoint-app-ok')" >/dev/null 2>&1; then
    cp_val="$(sql "$CP_APP" "$CHECKPOINT_APP_PASSWORD" "$CP_DB" "SELECT note FROM public.$cp_table WHERE id = 1")"
    if [ "$cp_val" = "checkpoint-app-ok" ]; then
      report PASS "pg.checkpoint_app_dml" "$CP_APP INSERT + SELECT succeeded in $CP_DB through default privileges"
    else
      report FAIL "pg.checkpoint_app_dml" "$CP_APP read returned unexpected value"
    fi
  else
    report FAIL "pg.checkpoint_app_dml" "$CP_APP INSERT failed in $CP_DB"
  fi
  if PGPASSWORD="$CHECKPOINT_APP_PASSWORD" psql -X -q -h "$PGHOST" -p "$PGPORT" \
    -U "$CP_APP" -d "$CP_DB" -c "CREATE TABLE public.${cp_table}_app (id int)" >/dev/null 2>&1; then
    report FAIL "pg.checkpoint_app_no_ddl" "$CP_APP unexpectedly created a table in $CP_DB"
  else
    report PASS "pg.checkpoint_app_no_ddl" "$CP_APP CREATE TABLE denied in $CP_DB public schema"
  fi
  if PGPASSWORD="$CHECKPOINT_APP_PASSWORD" psql -X -q -h "$PGHOST" -p "$PGPORT" \
    -U "$CP_APP" -d "$CP_DB" -c "DROP TABLE public.$cp_table" >/dev/null 2>&1; then
    report FAIL "pg.checkpoint_app_no_drop" "$CP_APP unexpectedly dropped a table it does not own"
  else
    report PASS "pg.checkpoint_app_no_drop" "$CP_APP DROP TABLE denied (not owner)"
  fi
else
  report FAIL "pg.checkpoint_migrator_ddl" "$CP_MIG could not create a table in $CP_DB public schema"
fi
cleanup
trap - EXIT

cp_tables_left="$(sql "$CP_MIG" "$CHECKPOINT_MIGRATOR_PASSWORD" "$CP_DB" \
  "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
if [ "$cp_tables_left" = "0" ]; then
  report PASS "pg.checkpoint_no_langgraph_tables" "0 tables in $CP_DB public schema (LangGraph checkpoint tables intentionally deferred)"
else
  report FAIL "pg.checkpoint_no_langgraph_tables" "unexpected tables present in $CP_DB: ${cp_tables_left:-query failed}"
fi

if denied "$CP_APP" "$CHECKPOINT_APP_PASSWORD" commercemind && \
   denied "$CP_APP" "$CHECKPOINT_APP_PASSWORD" "$LF_PG_DB" && \
   denied "$CP_MIG" "$CHECKPOINT_MIGRATOR_PASSWORD" commercemind && \
   denied "$CP_MIG" "$CHECKPOINT_MIGRATOR_PASSWORD" "$LF_PG_DB"; then
  report PASS "pg.checkpoint_isolated_from_business_and_langfuse" "$CP_APP and $CP_MIG denied on commercemind and $LF_PG_DB"
else
  report FAIL "pg.checkpoint_isolated_from_business_and_langfuse" "$CP_DB roles unexpectedly connected to commercemind or $LF_PG_DB"
fi

if denied cm_app "$PG_APP_PASSWORD" "$CP_DB" && \
   denied cm_migrator "$PG_MIGRATOR_PASSWORD" "$CP_DB" && \
   denied "$LF_PG_USER" "$LF_PG_PASSWORD" "$CP_DB"; then
  report PASS "pg.checkpoint_isolated_from_other_roles" "cm_app, cm_migrator, $LF_PG_USER denied on $CP_DB"
else
  report FAIL "pg.checkpoint_isolated_from_other_roles" "non-checkpoint roles unexpectedly connected to $CP_DB"
fi

[ "$fail" -eq 0 ]
