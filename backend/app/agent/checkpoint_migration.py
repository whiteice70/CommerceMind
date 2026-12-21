"""Independent migration for the LangGraph AsyncPostgresSaver schema.

Runs strictly under the dedicated migration role against ``cm_checkpoint``:
``await saver.setup()`` creates/updates the Saver tables, then this module
creates the small thread-ownership registry and applies explicit runtime
grants to the app role. The runtime app role never runs this module and has
no CREATE privilege.

Idempotent: rerunning setup and grants leaves existing checkpoints intact.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.agent.checkpoint import (
    CheckpointConfigurationError,
    CheckpointError,
)
from app.core.config import Settings

logger = logging.getLogger(__name__)

REQUIRED_SAVER_TABLES = (
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoint_migrations",
)
REGISTRY_TABLE = "cm_thread_owners"
REQUIRED_TABLES = (*REQUIRED_SAVER_TABLES, REGISTRY_TABLE)


class CheckpointMigrationError(CheckpointError):
    """The checkpoint migration or its grant verification failed."""


@dataclass(frozen=True)
class CheckpointMigrationResult:
    database: str
    tables: tuple[str, ...]
    schema_version: int
    app_role_can_connect: bool
    app_role_has_dml: bool
    app_role_has_ddl: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _create_migrator_pool(settings: Settings) -> AsyncConnectionPool:
    if not settings.checkpoint_migrator_password.get_secret_value():
        raise CheckpointConfigurationError(
            "CHECKPOINT_MIGRATOR_PASSWORD is required for checkpoint migration"
        )
    if settings.checkpoint_db_user == settings.checkpoint_migrator_user:
        raise CheckpointConfigurationError(
            "checkpoint app role and migrator role must be distinct"
        )
    try:
        conninfo = settings.checkpoint_migrator_conninfo()
    except ValueError as exc:
        raise CheckpointConfigurationError(str(exc)) from None
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=1,
        max_size=1,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
            "connect_timeout": settings.checkpoint_connect_timeout_sec,
        },
        open=False,
        timeout=max(settings.checkpoint_pool_timeout_sec, 5.0),
        name="cm_checkpoint_migrator",
    )


async def migrate_checkpoint(settings: Settings) -> CheckpointMigrationResult:
    """Run AsyncPostgresSaver.setup() and grant runtime DML-only privileges."""
    pool = _create_migrator_pool(settings)
    try:
        await pool.open(wait=True, timeout=max(settings.checkpoint_pool_timeout_sec, 5.0))
        async with pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT current_user AS current_user, current_database() AS database"
            )
            identity = await cursor.fetchone()
        assert identity is not None
        if identity["current_user"] != settings.checkpoint_migrator_user:
            raise CheckpointMigrationError(
                "checkpoint migration must run as the configured migrator role"
            )

        database_name = str(identity["database"])
        saver = AsyncPostgresSaver(pool)
        await saver.setup()

        app = settings.checkpoint_db_user
        migrator = settings.checkpoint_migrator_user
        async with pool.connection() as connection:
            async with connection.transaction():
                await connection.execute(
                    sql.SQL(
                        "CREATE TABLE IF NOT EXISTS public.cm_thread_owners ("
                        "thread_id text PRIMARY KEY, "
                        "tenant_id uuid NOT NULL, "
                        "created_at timestamptz NOT NULL DEFAULT now(), "
                        "CONSTRAINT cm_thread_owners_thread_id_len "
                        "CHECK (length(thread_id) BETWEEN 1 AND 160))"
                    )
                )

                statements = [
                    # Database: app may connect, never create schemas.
                    sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                        sql.Identifier(database_name)
                    ),
                    sql.SQL(
                        "REVOKE CREATE ON DATABASE {} FROM {}"
                    ).format(sql.Identifier(database_name), sql.Identifier(app)),
                    sql.SQL(
                        "GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}"
                    ).format(sql.Identifier(database_name), sql.Identifier(app)),
                    # Schema: app may use public, never create in it.
                    sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"),
                    sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(
                        sql.Identifier(app)
                    ),
                    sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                        sql.Identifier(app)
                    ),
                    # Defaults for any future migrator-owned objects.
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
                    ).format(sql.Identifier(migrator), sql.Identifier(app)),
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "GRANT USAGE, SELECT ON SEQUENCES TO {}"
                    ).format(sql.Identifier(migrator), sql.Identifier(app)),
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                        "GRANT EXECUTE ON FUNCTIONS TO {}"
                    ).format(sql.Identifier(migrator), sql.Identifier(app)),
                    # Saver runtime tables: DML only.
                    sql.SQL(
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
                        "public.checkpoints, public.checkpoint_blobs, "
                        "public.checkpoint_writes TO {}"
                    ).format(sql.Identifier(app)),
                    # Migration ledger is read-only for the runtime role.
                    sql.SQL(
                        "REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, "
                        "TRIGGER ON TABLE public.checkpoint_migrations FROM {}"
                    ).format(sql.Identifier(app)),
                    sql.SQL(
                        "GRANT SELECT ON TABLE public.checkpoint_migrations TO {}"
                    ).format(sql.Identifier(app)),
                    # Registry is append-only for the runtime role.
                    sql.SQL(
                        "GRANT SELECT, INSERT ON TABLE public.cm_thread_owners TO {}"
                    ).format(sql.Identifier(app)),
                    sql.SQL(
                        "REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER "
                        "ON TABLE public.cm_thread_owners FROM {}"
                    ).format(sql.Identifier(app)),
                    sql.SQL(
                        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}"
                    ).format(sql.Identifier(app)),
                    sql.SQL(
                        "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {}"
                    ).format(sql.Identifier(app)),
                ]
                for statement in statements:
                    await connection.execute(statement)

        async with pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "ORDER BY tablename"
            )
            tables = tuple(str(row["tablename"]) for row in await cursor.fetchall())

            cursor = await connection.execute(
                "SELECT COALESCE(MAX(v), -1) AS version FROM public.checkpoint_migrations"
            )
            version_row = await cursor.fetchone()
            schema_version = int(version_row["version"]) if version_row else -1

            cursor = await connection.execute(
                "SELECT "
                "has_database_privilege(%(app)s, current_database(), 'CONNECT') AS can_connect, "
                "has_schema_privilege(%(app)s, 'public', 'USAGE') AS can_use_schema, "
                "has_schema_privilege(%(app)s, 'public', 'CREATE') AS can_create_schema, "
                "has_database_privilege(%(app)s, current_database(), 'CREATE') AS can_create_db, "
                "has_table_privilege(%(app)s, 'public.checkpoints', 'INSERT') AS can_insert_checkpoints, "
                "has_table_privilege(%(app)s, 'public.checkpoint_writes', 'DELETE') AS can_delete_writes, "
                "has_table_privilege(%(app)s, 'public.checkpoint_blobs', 'UPDATE') AS can_update_blobs, "
                "has_table_privilege(%(app)s, 'public.checkpoint_migrations', 'SELECT') AS can_read_migrations, "
                "has_table_privilege(%(app)s, 'public.checkpoint_migrations', 'INSERT') AS can_write_migrations, "
                "has_table_privilege(%(app)s, 'public.cm_thread_owners', 'SELECT') AS can_read_registry, "
                "has_table_privilege(%(app)s, 'public.cm_thread_owners', 'INSERT') AS can_insert_registry, "
                "has_table_privilege(%(app)s, 'public.cm_thread_owners', 'UPDATE') AS can_update_registry, "
                "has_table_privilege(%(app)s, 'public.cm_thread_owners', 'DELETE') AS can_delete_registry",
                {"app": app},
            )
            privileges = await cursor.fetchone()
        assert privileges is not None

        missing = [name for name in REQUIRED_TABLES if name not in tables]
        if missing:
            raise CheckpointMigrationError(
                "checkpoint schema missing required tables: " + ", ".join(missing)
            )

        can_connect = bool(privileges["can_connect"]) and bool(
            privileges["can_use_schema"]
        )
        has_dml = all(
            [
                privileges["can_insert_checkpoints"],
                privileges["can_delete_writes"],
                privileges["can_update_blobs"],
                privileges["can_read_migrations"],
                privileges["can_read_registry"],
                privileges["can_insert_registry"],
            ]
        )
        has_ddl = any(
            [
                privileges["can_create_schema"],
                privileges["can_create_db"],
            ]
        )
        unexpected_writes = any(
            [
                privileges["can_write_migrations"],
                privileges["can_update_registry"],
                privileges["can_delete_registry"],
            ]
        )
        if not can_connect or not has_dml or has_ddl or unexpected_writes:
            raise CheckpointMigrationError(
                "runtime role grants verification failed: "
                f"connect={can_connect} dml={has_dml} ddl={has_ddl} "
                f"unexpected_writes={unexpected_writes}"
            )

        return CheckpointMigrationResult(
            database=database_name,
            tables=tables,
            schema_version=schema_version,
            app_role_can_connect=can_connect,
            app_role_has_dml=bool(has_dml),
            app_role_has_ddl=has_ddl,
        )
    finally:
        await pool.close()
