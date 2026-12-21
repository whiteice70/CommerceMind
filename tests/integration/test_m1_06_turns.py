from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

import asyncpg
import pytest
from langgraph.graph import END, START, StateGraph
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent import (
    CheckpointRuntime,
    migrate_checkpoint,
    open_checkpoint_runtime,
)
from app.core.config import Settings
from app.iam import hash_password
from app.iam.tenant import (
    TenantContext,
    apply_tenant_context,
    build_tenant_context,
)
from app.services import (
    ConversationAccessDeniedError,
    ConversationBusyError,
    ConversationNotFoundError,
    ExecutorNotStoppedError,
    LeaseNotExpiredError,
    ReconciliationRequiredError,
    RequestConflictError,
    TurnExecutionError,
    TurnInputError,
    TurnService,
    TurnVersionConflictError,
    compute_request_digest,
)

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
BUSINESS_APP = "cm_app"
BUSINESS_MIGRATOR = "cm_migrator"


def _run(coro):
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


def _ident(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        raise ValueError("unsafe SQL identifier in test fixture")
    return f'"{name}"'


def _checkpoint_settings(env: dict[str, str], db_name: str) -> Settings:
    return Settings(
        checkpoint_db_host=HOST,
        checkpoint_db_port=PORT,
        checkpoint_db=db_name,
        checkpoint_db_user=env["CHECKPOINT_APP_USER"],
        checkpoint_app_password=env["CHECKPOINT_APP_PASSWORD"],
        checkpoint_migrator_user=env["CHECKPOINT_MIGRATOR_USER"],
        checkpoint_migrator_password=env["CHECKPOINT_MIGRATOR_PASSWORD"],
        checkpoint_pool_min_size=1,
        checkpoint_pool_max_size=4,
        checkpoint_pool_timeout_sec=2.0,
        checkpoint_connect_timeout_sec=5,
    )


async def _admin_connect(env: dict[str, str], database: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        database=database,
        timeout=5,
    )


async def _drop_database(env: dict[str, str], db_name: str) -> None:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {_ident(db_name)} WITH (FORCE)")
    finally:
        await admin.close()


async def _prepare_checkpoint_database(env: dict[str, str], db_name: str) -> None:
    migrator = env["CHECKPOINT_MIGRATOR_USER"]
    app = env["CHECKPOINT_APP_USER"]
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(migrator)}")
        await admin.execute(f"REVOKE ALL ON DATABASE {_ident(db_name)} FROM PUBLIC")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(migrator)}, {_ident(app)}"
        )
    finally:
        await admin.close()
    admin = await _admin_connect(env, db_name)
    try:
        await admin.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
        await admin.execute(f"GRANT CREATE ON SCHEMA public TO {_ident(migrator)}")
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {_ident(app)}")
        await admin.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {_ident(migrator)} IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {_ident(app)}"
        )
    finally:
        await admin.close()


def _run_alembic(env: dict[str, str], db_name: str) -> None:
    process_env = os.environ.copy()
    for key in ("DATABASE_URL", "ALEMBIC_DATABASE_URL"):
        process_env.pop(key, None)
    process_env.update(
        {
            "PG_HOST": HOST,
            "PG_PORT": str(PORT),
            "POSTGRES_DB": db_name,
            "PG_MIGRATOR_USER": BUSINESS_MIGRATOR,
            "PG_MIGRATOR_PASSWORD": env["PG_MIGRATOR_PASSWORD"],
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "backend" / "alembic.ini"),
            "upgrade",
            "head",
        ],
        cwd=ROOT,
        env=process_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, (completed.stdout + completed.stderr)[-1400:]


async def _prepare_business_database(env: dict[str, str], db_name: str) -> dict:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(BUSINESS_MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(BUSINESS_APP)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=BUSINESS_MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {BUSINESS_MIGRATOR}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {BUSINESS_APP}")
    finally:
        await migrator.close()
    _run_alembic(env, db_name)
    admin = await _admin_connect(env, db_name)
    try:
        async with admin.transaction():
            tenant_a = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-a', '店铺 A') RETURNING id"
                )
            )
            tenant_b = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-b', '店铺 B') RETURNING id"
                )
            )
            alice = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('alice@example.test', 'Alice', $1) RETURNING id",
                    hash_password("alice-turn-password", rounds=4),
                )
            )
            bob = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('bob@example.test', 'Bob', $1) RETURNING id",
                    hash_password("bob-turn-password", rounds=4),
                )
            )
            erin = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('erin@example.test', 'Erin', $1) RETURNING id",
                    hash_password("erin-turn-password", rounds=4),
                )
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                tenant_a,
                alice,
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                tenant_a,
                erin,
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                tenant_b,
                bob,
            )
    finally:
        await admin.close()
    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "alice": alice,
        "bob": bob,
        "erin": erin,
    }


@pytest.fixture
def turn_env(isolated_test_env: dict[str, str]) -> dict:
    env = isolated_test_env
    biz_db = f"cmh_m106b_{secrets.token_hex(4)}"
    cp_db = f"cmh_m106c_{secrets.token_hex(4)}"
    _run(_prepare_business_database(env, biz_db))
    try:
        _run(_prepare_checkpoint_database(env, cp_db))
        settings = _checkpoint_settings(env, cp_db)
        _run(migrate_checkpoint(settings))
        yield {
            "env": env,
            "biz_db": biz_db,
            "cp_db": cp_db,
            "settings": settings,
            **_run(_prepare_business_database_ids(env, biz_db)),
        }
    finally:
        _run(_drop_database(env, cp_db))
        _run(_drop_database(env, biz_db))


async def _prepare_business_database_ids(env: dict[str, str], db_name: str) -> dict:
    admin = await _admin_connect(env, db_name)
    try:
        tenants = {
            row["slug"]: str(row["id"])
            for row in await admin.fetch("SELECT id, slug FROM iam.tenants")
        }
        users = {
            row["email"]: str(row["id"])
            for row in await admin.fetch("SELECT id, email FROM iam.users")
        }
    finally:
        await admin.close()
    return {
        "tenant_a": tenants["shop-a"],
        "tenant_b": tenants["shop-b"],
        "alice": users["alice@example.test"],
        "bob": users["bob@example.test"],
        "erin": users["erin@example.test"],
    }


class FixedState(TypedDict, total=False):
    run_id: str
    execution_version: int
    text: str
    client_message_id: str
    reference_batch_id: str | None
    final_ready: bool
    reply_text: str
    planned_batch_id: str | None
    batch_items: list[dict[str, Any]]
    goal_id: str | None
    degraded: bool


def make_fixed_graph(
    checkpointer,
    *,
    wait_event: asyncio.Event | None = None,
    entered_event: asyncio.Event | None = None,
    calls: list[str] | None = None,
):
    async def finalize(state: FixedState) -> dict[str, Any]:
        run_id = str(state.get("run_id"))
        if calls is not None:
            calls.append(run_id)
        if entered_event is not None:
            entered_event.set()
        if wait_event is not None:
            await wait_event.wait()
        text = str(state.get("text") or "")
        batch_id = None
        batch_items: list[dict[str, Any]] = []
        goal_id = None
        if text.startswith("batch:"):
            batch_id = str(uuid5(NAMESPACE_URL, f"cm-batch:{run_id}"))
            goal_id = str(uuid5(NAMESPACE_URL, f"cm-goal:{run_id}"))
            batch_items = [
                {
                    "sku_id": "P02",
                    "memory_gb": 32,
                    "price_minor": 579900,
                    "currency": "CNY",
                    "position": 1,
                    "source": "fixture",
                }
            ]
        return {
            "final_ready": True,
            "reply_text": f"reply:{text}",
            "planned_batch_id": batch_id,
            "batch_items": batch_items,
            "goal_id": goal_id,
            "degraded": text.startswith("[degraded]"),
        }

    builder = StateGraph(FixedState)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "finalize")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


@dataclass
class Harness:
    engine: Any
    session_factory: Any
    runtime: CheckpointRuntime
    service: TurnService
    graph: Any


def _business_url(env: dict[str, str], db_name: str) -> URL:
    return URL.create(
        "postgresql+asyncpg",
        username=BUSINESS_APP,
        password=env["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=db_name,
    )


@asynccontextmanager
async def open_harness(
    data: dict,
    *,
    owner_id: str,
    lease_ttl_seconds: float = 45.0,
    graph_builder=None,
    pool_size: int = 4,
    pool_timeout: float = 2.0,
):
    engine = create_async_engine(
        _business_url(data["env"], data["biz_db"]),
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=pool_timeout,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = await open_checkpoint_runtime(data["settings"])
    builder = graph_builder or make_fixed_graph
    graph = builder(runtime.saver)
    service = TurnService(
        session_factory=session_factory,
        checkpoint_runtime=runtime,
        graph=graph,
        owner_id=owner_id,
        lease_ttl_seconds=lease_ttl_seconds,
    )
    try:
        yield Harness(
            engine=engine,
            session_factory=session_factory,
            runtime=runtime,
            service=service,
            graph=graph,
        )
    finally:
        await engine.dispose()
        await runtime.aclose()


async def _expire_lease(data: dict, conversation_id: UUID | str) -> None:
    admin = await _admin_connect(data["env"], data["biz_db"])
    try:
        await admin.execute(
            "UPDATE agent.conversations SET lease_expires_at = now() - interval '1 second' "
            "WHERE id = $1",
            UUID(str(conversation_id)),
        )
    finally:
        await admin.close()


async def _table_counts(data: dict) -> dict[str, int]:
    admin = await _admin_connect(data["env"], data["biz_db"])
    try:
        row = await admin.fetchrow(
            "SELECT "
            "(SELECT count(*) FROM agent.conversations) AS conversations, "
            "(SELECT count(*) FROM agent.runs) AS runs, "
            "(SELECT count(*) FROM agent.messages) AS messages, "
            "(SELECT count(*) FROM agent.product_batches) AS batches"
        )
    finally:
        await admin.close()
    return {key: int(row[key]) for key in ("conversations", "runs", "messages", "batches")}


def _has_sqlstate(exc: BaseException, sqlstate: str) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "sqlstate", None) == sqlstate:
            return True
        current = current.__cause__ or current.__context__
    return False


def _ctx(data: dict, tenant_key: str, user_key: str, request_id: str = "req-test") -> TenantContext:
    return build_tenant_context(
        data[tenant_key], user_id=data[user_key], request_id=request_id
    )


def test_conversation_ownership_tenant_rls_and_server_thread(turn_env):
    async def scenario():
        async with open_harness(turn_env, owner_id="worker-main") as h:
            alice = _ctx(turn_env, "tenant_a", "alice")
            erin = _ctx(turn_env, "tenant_a", "erin")
            bob = _ctx(turn_env, "tenant_b", "bob")

            conv1 = await h.service.create_conversation(alice)
            conv2 = await h.service.create_conversation(alice)
            assert conv1.id != conv2.id
            assert conv1.thread_id.startswith("cmconv-")
            assert len(conv1.thread_id) == 39
            assert conv1.thread_id != conv2.thread_id
            assert conv1.thread_id != str(conv1.id)
            assert conv1.tenant_id == UUID(turn_env["tenant_a"])
            assert conv1.user_id == UUID(turn_env["alice"])
            assert conv1.execution_version == 0
            assert conv1.active_run_id is None
            assert conv1.lease_owner is None and conv1.lease_expires_at is None
            assert conv1.last_committed_checkpoint_id is None

            fetched = await h.service.get_conversation(alice, conv1.id)
            assert fetched.id == conv1.id and fetched.thread_id == conv1.thread_id
            listed = await h.service.list_conversations(alice)
            assert {item.id for item in listed} == {conv1.id, conv2.id}

            with pytest.raises(ConversationNotFoundError):
                await h.service.get_conversation(erin, conv1.id)
            with pytest.raises(ConversationNotFoundError):
                await h.service.get_conversation(bob, conv1.id)
            with pytest.raises(ConversationNotFoundError):
                await h.service.list_messages(erin, conv1.id)
            with pytest.raises(ConversationNotFoundError):
                await h.service.list_messages(bob, conv1.id)
            assert await h.service.list_messages(alice, conv1.id) == []
            assert await h.service.list_conversations(bob) == []

            conv_erin = await h.service.create_conversation(erin)
            assert conv_erin.tenant_id == conv1.tenant_id
            assert conv_erin.user_id == UUID(turn_env["erin"])
            assert conv_erin.thread_id not in {conv1.thread_id, conv2.thread_id}

            bob_in_tenant_a = build_tenant_context(
                turn_env["tenant_a"], user_id=turn_env["bob"]
            )
            with pytest.raises(ConversationAccessDeniedError):
                await h.service.create_conversation(bob_in_tenant_a)
            no_user = TenantContext(tenant_id=UUID(turn_env["tenant_a"]), user_id=None)
            with pytest.raises(TurnInputError):
                await h.service.create_conversation(no_user)

            # Forced RLS hides another tenant's row even with the right conversation id.
            async with h.session_factory() as session:
                async with session.begin():
                    await apply_tenant_context(session, bob)
                    hidden = (
                        await session.execute(
                            text(
                                "SELECT count(*) FROM agent.conversations WHERE id = :id"
                            ),
                            {"id": conv1.id},
                        )
                    ).scalar_one()
            async with h.session_factory() as session:
                async with session.begin():
                    await apply_tenant_context(session, alice)
                    visible = (
                        await session.execute(
                            text(
                                "SELECT count(*) FROM agent.conversations WHERE id = :id"
                            ),
                            {"id": conv1.id},
                        )
                    ).scalar_one()
            assert hidden == 0 and visible == 1

    _run(scenario())


def test_t1_t2_happy_path_transcript_snapshot_and_second_turn(turn_env):
    async def scenario():
        async with open_harness(turn_env, owner_id="worker-main") as h:
            ctx = _ctx(turn_env, "tenant_a", "alice")
            conv = await h.service.create_conversation(ctx)

            result = await h.service.execute_turn(
                ctx,
                conv.id,
                client_message_id="m1",
                text="batch: 6000以内写Python",
            )
            assert result.status == "completed"
            assert result.duplicate is False
            assert result.execution_version == 1
            assert result.conversation_id == conv.id
            reply = result.reply
            assert reply is not None
            assert reply["reply_text"] == "reply:batch: 6000以内写Python"
            batch_id = UUID(reply["batch_id"])
            goal_id = UUID(reply["goal_id"])
            assert reply["message_seq"] == 2
            assert reply["conversation_id"] == str(conv.id)
            assert reply["run_id"] == str(result.run_id)
            assert reply["checkpoint_id"]
            assert reply["degraded"] is False
            assert len(reply["batch_items"]) == 1
            assert reply["batch_items"][0]["sku_id"] == "P02"
            assert reply["batch_items"][0]["price_minor"] == 579900

            messages = await h.service.list_messages(ctx, conv.id)
            assert [m.seq for m in messages] == [1, 2]
            assert [m.role for m in messages] == ["user", "assistant"]
            assert messages[0].content == "batch: 6000以内写Python"
            assert messages[0].run_id == result.run_id
            assert messages[0].payload == {
                "client_message_id": "m1",
                "reference_batch_id": None,
            }
            assert messages[1].content == reply["reply_text"]
            assert messages[1].payload["batch_id"] == str(batch_id)
            assert messages[1].payload["checkpoint_id"] == reply["checkpoint_id"]
            assert messages[1].payload["goal_id"] == str(goal_id)
            assert str(messages[1].id) == reply["message_id"]

            run = await h.service.get_run(ctx, result.run_id)
            assert run.status == "completed"
            assert run.client_message_id == "m1"
            assert run.request_digest == compute_request_digest(
                "batch: 6000以内写Python", None
            )
            assert run.expected_execution_version == 0
            assert run.execution_version == 1
            assert run.checkpoint_version == 1
            assert run.committed_checkpoint_id == reply["checkpoint_id"]
            assert run.last_committed_checkpoint_id is None
            assert str(run.response_message_id) == reply["message_id"]
            assert run.completion_snapshot == reply
            assert run.recovery_count == 0
            assert run.completed_at is not None

            fetched = await h.service.get_conversation(ctx, conv.id)
            assert fetched.execution_version == 1
            assert fetched.active_run_id is None
            assert fetched.lease_owner is None and fetched.lease_expires_at is None
            assert fetched.last_committed_checkpoint_id == reply["checkpoint_id"]
            assert fetched.last_committed_run_id == result.run_id

            admin = await _admin_connect(turn_env["env"], turn_env["biz_db"])
            try:
                batch_row = await admin.fetchrow(
                    "SELECT id, run_id, message_id, message_seq, goal_id, items, degraded "
                    "FROM agent.product_batches WHERE id = $1",
                    batch_id,
                )
            finally:
                await admin.close()
            assert batch_row is not None
            assert str(batch_row["id"]) == str(batch_id)
            assert str(batch_row["message_id"]) == reply["message_id"]
            assert int(batch_row["message_seq"]) == 2
            assert str(batch_row["goal_id"]) == str(goal_id)
            items = json.loads(batch_row["items"]) if isinstance(batch_row["items"], str) else batch_row["items"]
            assert items[0]["sku_id"] == "P02"
            assert items[0]["position"] == 1

            wrapped = h.runtime.wrap(make_fixed_graph(h.runtime.saver))
            snapshot = await wrapped.aget_state(
                tenant_id=ctx.tenant_id, thread_id=conv.thread_id
            )
            assert snapshot.values["final_ready"] is True
            assert snapshot.values["run_id"] == str(result.run_id)
            assert snapshot.values["execution_version"] == 1
            assert snapshot.config["configurable"]["checkpoint_id"] == reply["checkpoint_id"]

            second = await h.service.execute_turn(
                ctx,
                conv.id,
                client_message_id="m2",
                text="再补充：内存至少32GB",
            )
            assert second.status == "completed"
            assert second.duplicate is False
            assert second.execution_version == 2
            assert second.run_id != result.run_id
            assert second.reply is not None
            assert second.reply["batch_id"] is None
            assert second.reply["batch_items"] == []
            assert second.reply["reply_text"] == "reply:再补充：内存至少32GB"
            assert second.reply["message_seq"] == 4

            messages = await h.service.list_messages(ctx, conv.id)
            assert [m.seq for m in messages] == [1, 2, 3, 4]
            assert [m.role for m in messages] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
            run2 = await h.service.get_run(ctx, second.run_id)
            assert run2.expected_execution_version == 1
            assert run2.execution_version == 2
            assert run2.checkpoint_version == 2
            assert run2.last_committed_checkpoint_id == reply["checkpoint_id"]
            fetched = await h.service.get_conversation(ctx, conv.id)
            assert fetched.execution_version == 2
            assert fetched.last_committed_checkpoint_id == second.reply["checkpoint_id"]
            assert fetched.active_run_id is None
            counts = await _table_counts(turn_env)
            assert counts["runs"] == 2 and counts["messages"] == 4 and counts["batches"] == 1

            page = await h.service.list_messages(ctx, conv.id, after_seq=2, limit=2)
            assert [m.seq for m in page] == [3, 4]
            with pytest.raises(TurnInputError):
                await h.service.list_messages(ctx, conv.id, after_seq=-1)
            with pytest.raises(TurnInputError):
                await h.service.list_messages(ctx, conv.id, limit=0)

    _run(scenario())


def test_single_active_busy_input_dedupe_and_completed_replay(turn_env):
    async def scenario():
        async with open_harness(turn_env, owner_id="worker-main") as h:
            ctx = _ctx(turn_env, "tenant_a", "alice")
            conv = await h.service.create_conversation(ctx)

            claim = await h.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="第一轮"
            )
            assert claim.duplicate is False
            assert claim.status == "running"
            assert claim.execution_version == 1
            assert claim.owner_id == "worker-main"
            assert claim.checkpoint_version == 1
            assert claim.thread_id == conv.thread_id

            active = await h.service.get_conversation(ctx, conv.id)
            assert active.active_run_id == claim.run_id
            assert active.execution_version == 1
            assert active.lease_owner == "worker-main"
            assert active.lease_expires_at is not None

            during = await h.service.list_messages(ctx, conv.id)
            assert [m.role for m in during] == ["user"]
            assert during[0].seq == 1

            duplicate_running = await h.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="第一轮"
            )
            assert duplicate_running.duplicate is True
            assert duplicate_running.run_id == claim.run_id
            assert duplicate_running.status == "running"
            assert duplicate_running.execution_version == 1
            assert len(await h.service.list_messages(ctx, conv.id)) == 1

            with pytest.raises(RequestConflictError) as conflict:
                await h.service.claim_turn(
                    ctx, conv.id, client_message_id="m1", text="改过的内容"
                )
            assert conflict.value.code == "CLIENT_MESSAGE_CONFLICT"
            with pytest.raises(RequestConflictError):
                await h.service.claim_turn(
                    ctx,
                    conv.id,
                    client_message_id="m1",
                    text="第一轮",
                    reference_batch_id=UUID("44444444-4444-4444-8444-444444444444"),
                )
            with pytest.raises(ConversationBusyError) as busy:
                await h.service.claim_turn(
                    ctx, conv.id, client_message_id="m2", text="另一条"
                )
            assert busy.value.code == "CONVERSATION_BUSY"
            assert (await _table_counts(turn_env))["runs"] == 1
            assert (await _table_counts(turn_env))["messages"] == 1

            checkpoint = await h.service.advance_graph(ctx, claim)
            result = await h.service.complete_turn(ctx, claim, checkpoint)
            assert result.status == "completed"
            assert result.duplicate is False
            assert result.reply is not None
            messages = await h.service.list_messages(ctx, conv.id)
            assert [m.role for m in messages] == ["user", "assistant"]
            assert messages[1].seq == 2

            replay_claim = await h.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="第一轮"
            )
            assert replay_claim.duplicate is True
            assert replay_claim.status == "completed"
            assert replay_claim.run_id == claim.run_id
            assert replay_claim.completion_snapshot == result.reply

            replay = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="第一轮"
            )
            assert replay.duplicate is True
            assert replay.status == "completed"
            assert replay.run_id == claim.run_id
            assert replay.reply == result.reply
            assert len(await h.service.list_messages(ctx, conv.id)) == 2
            assert (await _table_counts(turn_env))["runs"] == 1

            with pytest.raises(RequestConflictError):
                await h.service.execute_turn(
                    ctx, conv.id, client_message_id="m1", text="内容已变化"
                )
            assert len(await h.service.list_messages(ctx, conv.id)) == 2

            second = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m2", text="第二轮"
            )
            assert second.status == "completed"
            assert second.execution_version == 2
            assert len(await h.service.list_messages(ctx, conv.id)) == 4

    _run(scenario())


def test_concurrent_identical_requests_dedupe_to_one_execution(turn_env):
    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()

        def builder(saver):
            return make_fixed_graph(saver, wait_event=release, entered_event=entered)

        async with open_harness(
            turn_env, owner_id="worker-main", graph_builder=builder
        ) as h:
            ctx = _ctx(turn_env, "tenant_a", "alice")
            conv = await h.service.create_conversation(ctx)
            first_task = asyncio.create_task(
                h.service.execute_turn(
                    ctx, conv.id, client_message_id="same-1", text="并发同号"
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=3.0)
            second_result = await asyncio.wait_for(
                h.service.execute_turn(
                    ctx, conv.id, client_message_id="same-1", text="并发同号"
                ),
                timeout=3.0,
            )
            assert second_result.duplicate is True
            assert second_result.status == "running"
            with pytest.raises(ConversationBusyError):
                await h.service.claim_turn(
                    ctx, conv.id, client_message_id="other-1", text="并发另一条"
                )
            release.set()
            first_result = await asyncio.wait_for(first_task, timeout=3.0)
            assert first_result.status == "completed"
            assert first_result.duplicate is False
            assert second_result.run_id == first_result.run_id
            counts = await _table_counts(turn_env)
            assert counts["runs"] == 1 and counts["messages"] == 2
            messages = await h.service.list_messages(ctx, conv.id)
            assert [m.role for m in messages] == ["user", "assistant"]

    _run(scenario())


def test_simulated_wait_releases_business_connections_with_pool_of_one(turn_env):
    async def scenario():
        release = asyncio.Event()
        first_entered = asyncio.Event()
        both_entered = asyncio.Event()
        calls: list[str] = []

        def builder(saver):
            graph = StateGraph(FixedState)

            async def finalize(state: FixedState) -> dict[str, Any]:
                run_id = str(state.get("run_id"))
                calls.append(run_id)
                first_entered.set()
                if len(calls) >= 2:
                    both_entered.set()
                await release.wait()
                text_value = str(state.get("text") or "")
                batch_id = None
                batch_items: list[dict[str, Any]] = []
                goal_id = None
                if text_value.startswith("batch:"):
                    batch_id = str(uuid5(NAMESPACE_URL, f"cm-batch:{run_id}"))
                    goal_id = str(uuid5(NAMESPACE_URL, f"cm-goal:{run_id}"))
                    batch_items = [
                        {"sku_id": "P02", "price_minor": 579900, "currency": "CNY"}
                    ]
                return {
                    "final_ready": True,
                    "reply_text": f"reply:{text_value}",
                    "planned_batch_id": batch_id,
                    "batch_items": batch_items,
                    "goal_id": goal_id,
                    "degraded": False,
                }

            graph.add_node("finalize", finalize)
            graph.add_edge(START, "finalize")
            graph.add_edge("finalize", END)
            return graph.compile(checkpointer=saver)

        async with open_harness(
            turn_env,
            owner_id="worker-main",
            graph_builder=builder,
            pool_size=1,
            pool_timeout=0.3,
        ) as h:
            ctx = _ctx(turn_env, "tenant_a", "alice")
            conv1 = await h.service.create_conversation(ctx)
            conv2 = await h.service.create_conversation(ctx)

            task1 = asyncio.create_task(
                h.service.execute_turn(
                    ctx, conv1.id, client_message_id="wait-1", text="等待一"
                )
            )
            await asyncio.wait_for(first_entered.wait(), timeout=3.0)
            assert h.engine.pool.checkedout() == 0
            probe = await asyncio.wait_for(
                h.service.get_conversation(ctx, conv1.id), timeout=1.0
            )
            assert probe.active_run_id is not None and probe.execution_version == 1
            assert h.engine.pool.checkedout() == 0

            task2 = asyncio.create_task(
                h.service.execute_turn(
                    ctx, conv2.id, client_message_id="wait-2", text="等待二"
                )
            )
            await asyncio.wait_for(both_entered.wait(), timeout=3.0)
            assert len(calls) == 2
            assert not task1.done() and not task2.done()
            assert h.engine.pool.checkedout() == 0
            probe2 = await asyncio.wait_for(
                h.service.get_conversation(ctx, conv2.id), timeout=1.0
            )
            assert probe2.active_run_id is not None
            assert h.engine.pool.checkedout() == 0

            release.set()
            first, second = await asyncio.gather(task1, task2)
            assert first.status == "completed" and second.status == "completed"
            assert first.execution_version == 1 and second.execution_version == 1
            assert len(await h.service.list_messages(ctx, conv1.id)) == 2
            assert len(await h.service.list_messages(ctx, conv2.id)) == 2
            assert h.engine.pool.checkedout() == 0
            counts = await _table_counts(turn_env)
            assert counts["runs"] == 2 and counts["messages"] == 4

    _run(scenario())


def test_fixed_graph_t1_t2_crash_recovery_commits_once_and_rejects_stale_worker(turn_env):
    async def scenario():
        ctx = _ctx(turn_env, "tenant_a", "alice")
        async with open_harness(turn_env, owner_id="worker-old") as old:
            conv = await old.service.create_conversation(ctx)
            claim = await old.service.claim_turn(
                ctx,
                conv.id,
                client_message_id="m1",
                text="batch: 最终断点已落盘但T2未提交",
            )
            final_checkpoint = await old.service.advance_graph(ctx, claim)
            assert final_checkpoint.run_id == claim.run_id
            assert final_checkpoint.checkpoint_id

            # Crash after the final checkpoint but before T2: input visible, no reply.
            mid_messages = await old.service.list_messages(ctx, conv.id)
            assert [m.role for m in mid_messages] == ["user"]
            run_mid = await old.service.get_run(ctx, claim.run_id)
            assert run_mid.status == "running"
            assert run_mid.completion_snapshot is None
            assert run_mid.committed_checkpoint_id is None
            assert (await _table_counts(turn_env))["batches"] == 0

            async with open_harness(turn_env, owner_id="worker-new") as new:
                with pytest.raises(LeaseNotExpiredError):
                    await new.service.recover_turn(
                        ctx,
                        conv.id,
                        run_id=claim.run_id,
                        previous_executor_stopped=True,
                    )
                await _expire_lease(turn_env, conv.id)

                checked_owners: list[str] = []

                async def verify_stopped(owner: str) -> bool:
                    checked_owners.append(owner)
                    # The external check must run without holding a business connection.
                    assert new.engine.pool.checkedout() == 0
                    return owner == "worker-old"

                with pytest.raises(ExecutorNotStoppedError):
                    await new.service.recover_turn(
                        ctx,
                        conv.id,
                        run_id=claim.run_id,
                        previous_executor_stopped=False,
                    )
                with pytest.raises(ExecutorNotStoppedError):
                    await new.service.recover_turn(
                        ctx,
                        conv.id,
                        run_id=claim.run_id,
                        previous_executor_stopped=lambda owner: asyncio.sleep(0, False),
                    )
                unchanged = await new.service.get_conversation(ctx, conv.id)
                assert unchanged.execution_version == 1
                assert unchanged.active_run_id == claim.run_id
                assert unchanged.lease_owner == "worker-old"
                assert len(await new.service.list_messages(ctx, conv.id)) == 1

                recovered = await new.service.recover_turn(
                    ctx,
                    conv.id,
                    run_id=claim.run_id,
                    previous_executor_stopped=verify_stopped,
                )
                assert checked_owners == ["worker-old"]
                assert recovered.status == "completed"
                assert recovered.duplicate is False
                assert recovered.execution_version == 2
                assert recovered.reply is not None
                assert recovered.reply["reply_text"] == "reply:batch: 最终断点已落盘但T2未提交"
                assert recovered.reply["message_seq"] == 2
                assert recovered.reply["checkpoint_id"] == final_checkpoint.checkpoint_id

                run_done = await new.service.get_run(ctx, claim.run_id)
                assert run_done.status == "completed"
                assert run_done.expected_execution_version == 0
                assert run_done.execution_version == 2
                assert run_done.checkpoint_version == 1
                assert run_done.recovery_count == 1
                assert run_done.committed_checkpoint_id == final_checkpoint.checkpoint_id
                assert run_done.completion_snapshot == recovered.reply
                assert run_done.response_message_id is not None

                after = await new.service.get_conversation(ctx, conv.id)
                assert after.active_run_id is None
                assert after.execution_version == 2
                assert after.lease_owner is None and after.lease_expires_at is None
                assert after.last_committed_checkpoint_id == final_checkpoint.checkpoint_id

                messages = await new.service.list_messages(ctx, conv.id)
                assert [m.seq for m in messages] == [1, 2]
                assert [m.role for m in messages] == ["user", "assistant"]
                assert messages[1].content == recovered.reply["reply_text"]
                assert messages[1].payload["batch_id"] == recovered.reply["batch_id"]
                counts = await _table_counts(turn_env)
                assert counts["runs"] == 1 and counts["messages"] == 2 and counts["batches"] == 1
                admin = await _admin_connect(turn_env["env"], turn_env["biz_db"])
                try:
                    batch = await admin.fetchrow(
                        "SELECT id, message_id, message_seq FROM agent.product_batches WHERE run_id = $1",
                        claim.run_id,
                    )
                finally:
                    await admin.close()
                assert str(batch["id"]) == recovered.reply["batch_id"]
                assert str(batch["message_id"]) == recovered.reply["message_id"]
                assert int(batch["message_seq"]) == 2

                # Recovery is idempotent once the run is completed.
                replay_recovery = await new.service.recover_turn(
                    ctx, conv.id, run_id=claim.run_id, previous_executor_stopped=True
                )
                assert replay_recovery.duplicate is True
                assert replay_recovery.status == "completed"
                assert replay_recovery.reply == recovered.reply
                assert (await _table_counts(turn_env))["messages"] == 2

                # A stale worker attempting T2 with the old execution version is fenced.
                with pytest.raises(TurnVersionConflictError):
                    await old.service.complete_turn(ctx, claim, final_checkpoint)
                assert (await _table_counts(turn_env))["messages"] == 2
                assert (await _table_counts(turn_env))["batches"] == 1
                still = await new.service.get_run(ctx, claim.run_id)
                assert still.completion_snapshot == recovered.reply

                replay = await new.service.execute_turn(
                    ctx,
                    conv.id,
                    client_message_id="m1",
                    text="batch: 最终断点已落盘但T2未提交",
                )
                assert replay.duplicate is True
                assert replay.status == "completed"
                assert replay.reply == recovered.reply
                assert (await _table_counts(turn_env))["messages"] == 2
                assert (await _table_counts(turn_env))["batches"] == 1

    _run(scenario())


def test_crash_before_final_checkpoint_marks_reconciling_and_blocks_thread(turn_env):
    async def scenario():
        ctx = _ctx(turn_env, "tenant_a", "alice")
        async with open_harness(turn_env, owner_id="worker-old") as old:
            conv = await old.service.create_conversation(ctx)
            claim = await old.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="未完成最终断点"
            )
            # Simulate a crash immediately after T1, before any graph checkpoint.
            await _expire_lease(turn_env, conv.id)
            async with open_harness(turn_env, owner_id="worker-new") as new:
                with pytest.raises(ReconciliationRequiredError):
                    await new.service.recover_turn(
                        ctx,
                        conv.id,
                        run_id=claim.run_id,
                        previous_executor_stopped=True,
                    )
                run = await new.service.get_run(ctx, claim.run_id)
                assert run.status == "reconciling"
                assert run.error_code == "RECONCILIATION_REQUIRED"
                assert run.error_reason == "final_checkpoint_missing_or_invalid"
                assert run.recovery_count == 1
                assert run.execution_version == 2
                assert run.checkpoint_version == 1
                assert run.completion_snapshot is None
                assert run.committed_checkpoint_id is None

                conversation = await new.service.get_conversation(ctx, conv.id)
                assert conversation.active_run_id == claim.run_id
                assert conversation.execution_version == 2
                assert conversation.lease_owner == "worker-new"
                assert len(await new.service.list_messages(ctx, conv.id)) == 1
                assert (await _table_counts(turn_env))["batches"] == 0

                with pytest.raises(ConversationBusyError):
                    await new.service.claim_turn(
                        ctx, conv.id, client_message_id="m2", text="被阻断的新消息"
                    )
                duplicate = await new.service.claim_turn(
                    ctx, conv.id, client_message_id="m1", text="未完成最终断点"
                )
                assert duplicate.duplicate is True
                assert duplicate.status == "reconciling"
                assert duplicate.run_id == claim.run_id
                with pytest.raises(ReconciliationRequiredError):
                    await new.service.recover_turn(
                        ctx,
                        conv.id,
                        run_id=claim.run_id,
                        previous_executor_stopped=True,
                    )
                messages = await new.service.list_messages(ctx, conv.id)
                assert [m.role for m in messages] == ["user"]
                assert (await _table_counts(turn_env))["runs"] == 1
                assert (await _table_counts(turn_env))["messages"] == 1

    _run(scenario())


def test_fault_f13_checkpoint_write_failure_blocks_uncommitted_output_and_thread(turn_env):
    async def scenario():
        ctx = _ctx(turn_env, "tenant_a", "alice")
        cp_app_ident = _ident(turn_env["env"]["CHECKPOINT_APP_USER"])
        admin = await _admin_connect(turn_env["env"], turn_env["cp_db"])
        async with open_harness(turn_env, owner_id="worker-main") as h:
            conv = await h.service.create_conversation(ctx)
            baseline = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="基线"
            )
            assert baseline.status == "completed"
            assert len(await h.service.list_messages(ctx, conv.id)) == 2

            claim = await h.service.claim_turn(
                ctx, conv.id, client_message_id="m2", text="batch: 不得提交"
            )
            assert claim.execution_version == 2
            assert len(await h.service.list_messages(ctx, conv.id)) == 3
            revoked = False
            try:
                await admin.execute(
                    f"REVOKE INSERT, UPDATE, DELETE ON TABLE public.checkpoints, "
                    f"public.checkpoint_blobs, public.checkpoint_writes FROM {cp_app_ident}"
                )
                revoked = True
                with pytest.raises(TurnExecutionError) as excinfo:
                    await h.service.advance_graph(ctx, claim)
                assert _has_sqlstate(excinfo.value, "42501")
                run2 = await h.service.get_run(ctx, claim.run_id)
                assert run2.status == "running"
                assert run2.completion_snapshot is None
                assert run2.committed_checkpoint_id is None
                messages = await h.service.list_messages(ctx, conv.id)
                assert [m.seq for m in messages] == [1, 2, 3]
                assert [m.role for m in messages] == ["user", "assistant", "user"]
                assert messages[1].content == "reply:基线"
                assert messages[2].content == "batch: 不得提交"
                assert (await _table_counts(turn_env))["batches"] == 0
                conv_mid = await h.service.get_conversation(ctx, conv.id)
                assert conv_mid.active_run_id == claim.run_id
                assert conv_mid.execution_version == 2
                with pytest.raises(ConversationBusyError):
                    await h.service.claim_turn(
                        ctx, conv.id, client_message_id="m3", text="被阻止的后续消息"
                    )
                duplicate = await h.service.claim_turn(
                    ctx, conv.id, client_message_id="m2", text="batch: 不得提交"
                )
                assert duplicate.duplicate is True
                assert duplicate.status == "running"
                assert duplicate.run_id == claim.run_id
            finally:
                if revoked:
                    await admin.execute(
                        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.checkpoints, "
                        f"public.checkpoint_blobs, public.checkpoint_writes TO {cp_app_ident}"
                    )
                await admin.close()

            # Even after the checkpoint store recovers, no final marker exists for m2.
            await _expire_lease(turn_env, conv.id)
            with pytest.raises(ReconciliationRequiredError):
                await h.service.recover_turn(
                    ctx,
                    conv.id,
                    run_id=claim.run_id,
                    previous_executor_stopped=True,
                )
            run2_after = await h.service.get_run(ctx, claim.run_id)
            assert run2_after.status == "reconciling"
            messages_after = await h.service.list_messages(ctx, conv.id)
            assert [m.role for m in messages_after] == ["user", "assistant", "user"]
            assert all("不得提交" not in m.content for m in messages_after if m.role == "assistant")
            assert (await _table_counts(turn_env))["batches"] == 0
            baseline_run = await h.service.get_run(ctx, baseline.run_id)
            assert baseline_run.status == "completed"
            with pytest.raises(ConversationBusyError):
                await h.service.claim_turn(
                    ctx, conv.id, client_message_id="m4", text="仍然阻断"
                )

    _run(scenario())


def test_fault_f08_business_pool_exhaustion_is_bounded_and_recovers(turn_env):
    async def scenario():
        ctx = _ctx(turn_env, "tenant_a", "alice")
        async with open_harness(
            turn_env,
            owner_id="worker-main",
            pool_size=1,
            pool_timeout=0.25,
        ) as h:
            conv = await h.service.create_conversation(ctx)
            baseline = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="基线"
            )
            assert baseline.status == "completed"

            async with h.engine.connect() as held:
                await held.execute(text("SELECT 1"))
                assert h.engine.pool.checkedout() == 1

                started = time.monotonic()
                with pytest.raises(SATimeoutError):
                    await asyncio.wait_for(
                        h.service.get_conversation(ctx, conv.id), timeout=1.5
                    )
                elapsed_read = time.monotonic() - started
                assert 0.15 <= elapsed_read < 1.2

                started = time.monotonic()
                with pytest.raises(SATimeoutError):
                    await asyncio.wait_for(
                        h.service.claim_turn(
                            ctx, conv.id, client_message_id="m2", text="池耗尽时"
                        ),
                        timeout=1.5,
                    )
                elapsed_write = time.monotonic() - started
                assert 0.15 <= elapsed_write < 1.2
                assert h.engine.pool.checkedout() == 1

            assert h.engine.pool.checkedout() == 0
            recovered = await asyncio.wait_for(
                h.service.get_conversation(ctx, conv.id), timeout=1.0
            )
            assert recovered.active_run_id is None
            assert recovered.execution_version == 1
            counts = await _table_counts(turn_env)
            assert counts["runs"] == 1 and counts["messages"] == 2
            result = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m2", text="池恢复后"
            )
            assert result.status == "completed"
            assert result.execution_version == 2
            assert h.engine.pool.checkedout() == 0
            assert len(await h.service.list_messages(ctx, conv.id)) == 4

    _run(scenario())
