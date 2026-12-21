from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import secrets
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agent import (
    StaleGoalPatchError,
    apply_shopping_patch,
    build_guide_graph,
    context_from_state,
    migrate_checkpoint,
    open_checkpoint_runtime,
    parse_patch,
)
from app.commerce import (
    BatchReferenceNotFoundError,
    CatalogService,
    ProductBatchService,
    build_product_input,
)
from app.commerce.seed import build_smoke_products
from app.core.config import Settings
from app.iam import hash_password
from app.iam.tenant import TenantContext, build_tenant_context
from app.services import (
    RequestConflictError,
    TurnResult,
    TurnService,
    TurnVersionConflictError,
)

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
BIZ_APP = "cm_app"
BIZ_MIGRATOR = "cm_migrator"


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
            "PG_MIGRATOR_USER": BIZ_MIGRATOR,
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


def _business_url(env: dict[str, str], db_name: str) -> URL:
    return URL.create(
        "postgresql+asyncpg",
        username=BIZ_APP,
        password=env["PG_APP_PASSWORD"],
        host=HOST,
        port=PORT,
        database=db_name,
    )


async def _prepare_business_database(env: dict[str, str], db_name: str) -> dict:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(BIZ_MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} TO {_ident(BIZ_APP)}"
        )
    finally:
        await admin.close()
    migrator = await asyncpg.connect(
        host=HOST,
        port=PORT,
        user=BIZ_MIGRATOR,
        password=env["PG_MIGRATOR_PASSWORD"],
        database=db_name,
        timeout=5,
    )
    try:
        await migrator.execute(f"CREATE SCHEMA commerce AUTHORIZATION {BIZ_MIGRATOR}")
        await migrator.execute(f"GRANT USAGE ON SCHEMA commerce TO {BIZ_APP}")
    finally:
        await migrator.close()
    _run_alembic(env, db_name)
    admin = await _admin_connect(env, db_name)
    try:
        async with admin.transaction():
            tenant_a = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-a', '甲店') RETURNING id"
                )
            )
            tenant_b = str(
                await admin.fetchval(
                    "INSERT INTO iam.tenants (slug, name) VALUES ('shop-b', '乙店') RETURNING id"
                )
            )
            users: dict[str, str] = {}
            for email, name in (
                ("buyer-a@example.test", "Buyer A"),
                ("operator-a@example.test", "Operator A"),
                ("buyer-b@example.test", "Buyer B"),
                ("operator-b@example.test", "Operator B"),
            ):
                users[email] = str(
                    await admin.fetchval(
                        "INSERT INTO iam.users (email, display_name, password_hash) "
                        "VALUES ($1, $2, $3) RETURNING id",
                        email,
                        name,
                        hash_password("guide-test-password", rounds=4),
                    )
                )
            for tenant_id, email, role in (
                (tenant_a, "buyer-a@example.test", "consumer"),
                (tenant_a, "operator-a@example.test", "operator"),
                (tenant_b, "buyer-b@example.test", "consumer"),
                (tenant_b, "operator-b@example.test", "operator"),
            ):
                await admin.execute(
                    "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, $3)",
                    tenant_id,
                    users[email],
                    role,
                )
    finally:
        await admin.close()
    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "buyer_a": users["buyer-a@example.test"],
        "operator_a": users["operator-a@example.test"],
        "buyer_b": users["buyer-b@example.test"],
        "operator_b": users["operator-b@example.test"],
    }


async def _seed_catalog(env: dict[str, str], db_name: str, ids: dict) -> None:
    engine = create_async_engine(_business_url(env, db_name), pool_size=2, max_overflow=0)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        catalog = CatalogService(session_factory)
        smoke = build_smoke_products()
        ctx_a = build_tenant_context(ids["tenant_a"], user_id=ids["operator_a"])
        ctx_b = build_tenant_context(ids["tenant_b"], user_id=ids["operator_b"])
        await catalog.import_products(ctx_a, smoke["shop-a"])
        await catalog.import_products(ctx_b, smoke["shop-b"])
    finally:
        await engine.dispose()


@pytest.fixture
def guide_env(isolated_test_env: dict[str, str]) -> dict:
    env = isolated_test_env
    biz_db = f"cmh_m407b_{secrets.token_hex(4)}"
    cp_db = f"cmh_m407c_{secrets.token_hex(4)}"
    ids = _run(_prepare_business_database(env, biz_db))
    try:
        _run(_prepare_checkpoint_database(env, cp_db))
        settings = _checkpoint_settings(env, cp_db)
        _run(migrate_checkpoint(settings))
        _run(_seed_catalog(env, biz_db, ids))
        yield {
            "env": env,
            "biz_db": biz_db,
            "cp_db": cp_db,
            "settings": settings,
            **ids,
        }
    finally:
        _run(_drop_database(env, cp_db))
        _run(_drop_database(env, biz_db))


@dataclass
class GuideHarness:
    engine: Any
    session_factory: Any
    runtime: Any
    graph: Any
    service: TurnService


@asynccontextmanager
async def open_guide_harness(data: dict, *, owner_id: str):
    engine = create_async_engine(
        _business_url(data["env"], data["biz_db"]),
        pool_size=4,
        max_overflow=0,
        pool_timeout=2.0,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    runtime = await open_checkpoint_runtime(data["settings"])
    graph = build_guide_graph(runtime.saver, session_factory)
    service = TurnService(
        session_factory=session_factory,
        checkpoint_runtime=runtime,
        graph=graph,
        owner_id=owner_id,
        lease_ttl_seconds=45.0,
    )
    try:
        yield GuideHarness(
            engine=engine,
            session_factory=session_factory,
            runtime=runtime,
            graph=graph,
            service=service,
        )
    finally:
        await engine.dispose()
        await runtime.aclose()


def _ctx(data: dict, tenant_key: str, user_key: str) -> TenantContext:
    return build_tenant_context(
        data[tenant_key], user_id=data[user_key], request_id="req-m407"
    )


async def _guide_state(h: GuideHarness, ctx: TenantContext, thread_id: str):
    wrapped = h.runtime.wrap(h.graph)
    snapshot = await wrapped.aget_state(
        tenant_id=ctx.tenant_id, thread_id=thread_id
    )
    return dict(snapshot.values or {}), snapshot.config["configurable"]["checkpoint_id"]


def _state_context(values: dict[str, Any]):
    return context_from_state(values.get("shopping_context"))


async def _table_counts(data: dict) -> dict[str, int]:
    admin = await _admin_connect(data["env"], data["biz_db"])
    try:
        row = await admin.fetchrow(
            "SELECT "
            "(SELECT count(*) FROM agent.runs) AS runs, "
            "(SELECT count(*) FROM agent.messages) AS messages, "
            "(SELECT count(*) FROM agent.product_batches) AS batches, "
            "(SELECT count(*) FROM catalog.products) AS products"
        )
    finally:
        await admin.close()
    return {key: int(row[key]) for key in ("runs", "messages", "batches", "products")}


async def _expire_lease(data: dict, conversation_id) -> None:
    admin = await _admin_connect(data["env"], data["biz_db"])
    try:
        await admin.execute(
            "UPDATE agent.conversations SET lease_expires_at = now() - interval '1 second' "
            "WHERE id = $1",
            conversation_id,
        )
    finally:
        await admin.close()


def _skus(reply: dict[str, Any] | None) -> list[str]:
    assert reply is not None
    return [item["sku_id"] for item in reply["batch_items"]]


def test_a01_a02_a03_rule_guide_patch_conditions_and_unlimited_budget(guide_env):
    async def scenario():
        async with open_guide_harness(guide_env, owner_id="worker-main") as h:
            ctx = _ctx(guide_env, "tenant_a", "buyer_a")
            conv = await h.service.create_conversation(ctx)

            first = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="6000 以内，写 Python"
            )
            assert first.status == "completed"
            assert first.reply is not None
            assert _skus(first.reply) == ["P01", "P02"]
            assert "P01" in first.reply["reply_text"]
            assert "P02" in first.reply["reply_text"]
            assert "P03" not in first.reply["reply_text"]
            assert first.reply["batch_items"][0]["position"] == 1
            assert first.reply["batch_items"][0]["price_minor"] == 549900
            assert first.reply["batch_items"][1]["position"] == 2
            assert first.reply["batch_items"][1]["price_minor"] == 579900
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            context = _state_context(state)
            assert context is not None
            assert context.category == "laptop"
            assert context.budget_max_minor == 600000
            assert context.usage == ["programming"]
            assert context.memory_min_gb is None
            assert context.version == 1
            assert context.pending_fields == []
            goal_id = context.goal_id

            # A01: memory patch keeps budget/usage and leaves only P02.
            second = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m2", text="内存至少 32GB"
            )
            assert second.status == "completed" and second.reply is not None
            assert _skus(second.reply) == ["P02"]
            assert "P02" in second.reply["reply_text"]
            assert "P01" not in second.reply["reply_text"]
            assert second.reply["batch_id"] != first.reply["batch_id"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            context = _state_context(state)
            assert context.goal_id == goal_id
            assert context.version == 2
            assert context.budget_max_minor == 600000
            assert context.usage == ["programming"]
            assert context.memory_min_gb == 32

            # A02: lower budget keeps usage and memory; zero matches is legal.
            third = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m3", text="再轻一点，预算改为 5000"
            )
            assert third.status == "completed" and third.reply is not None
            assert third.reply["batch_id"] is None
            assert third.reply["batch_items"] == []
            assert "暂未找到" in third.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            context = _state_context(state)
            assert context.goal_id == goal_id
            assert context.version == 3
            assert context.budget_max_minor == 500000
            assert context.usage == ["programming"]
            assert context.memory_min_gb == 32
            counts = await _table_counts(guide_env)
            assert counts["batches"] == 2 and counts["messages"] == 6

            # A03: 512GB disk is not written into budget or memory and is not
            # claimed as satisfied because catalog has no disk-spec data.
            fourth = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m4", text="要 512GB 硬盘"
            )
            assert fourth.status == "completed" and fourth.reply is not None
            assert fourth.reply["batch_id"] is None
            assert fourth.reply["batch_items"] == []
            assert "硬盘" in fourth.reply["reply_text"]
            assert "无法确认" in fourth.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            context = _state_context(state)
            assert context.goal_id == goal_id
            assert context.version == 4
            assert context.storage_min_gb == 512
            assert context.budget_max_minor == 500000
            assert context.memory_min_gb == 32
            assert context.usage == ["programming"]

            # A03: explicit unlimited clears the budget cap; other fields stay.
            fifth = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m5", text="预算不限"
            )
            assert fifth.status == "completed" and fifth.reply is not None
            assert fifth.reply["batch_id"] is None
            assert fifth.reply["batch_items"] == []
            assert "无法确认" in fifth.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            context = _state_context(state)
            assert context.goal_id == goal_id
            assert context.version == 5
            assert context.budget_max_minor is None
            assert context.budget_unlimited is True
            assert context.storage_min_gb == 512
            assert context.memory_min_gb == 32
            assert context.usage == ["programming"]
            counts = await _table_counts(guide_env)
            assert counts["runs"] == 5 and counts["messages"] == 10 and counts["batches"] == 2

    _run(scenario())


def test_a04_reference_batch_order_offline_cross_store_and_missing_reference(guide_env):
    async def scenario():
        async with open_guide_harness(guide_env, owner_id="worker-main") as h:
            ctx_a = _ctx(guide_env, "tenant_a", "buyer_a")
            ctx_op_a = _ctx(guide_env, "tenant_a", "operator_a")
            ctx_b = _ctx(guide_env, "tenant_b", "buyer_b")
            catalog = CatalogService(h.session_factory)
            batch_service = ProductBatchService(h.session_factory)

            conv_a = await h.service.create_conversation(ctx_a)
            first = await h.service.execute_turn(
                ctx_a, conv_a.id, client_message_id="m1", text="6000 以内，写 Python"
            )
            assert first.reply is not None
            assert _skus(first.reply) == ["P01", "P02"]
            original_batch = first.reply["batch_id"]
            state, _ = await _guide_state(h, ctx_a, conv_a.thread_id)
            context_before = _state_context(state)
            assert context_before is not None

            # Backend price change re-ranks current search (P02 becomes cheaper
            # than P01), but the original batch still resolves ordinal 2 -> P02.
            smoke_a = list(build_smoke_products()["shop-a"])
            p02_cheaper = dataclasses.replace(
                next(item for item in smoke_a if item.sku_id == "P02"),
                price_minor=500000,
            )
            await catalog.import_products(ctx_op_a, [p02_cheaper])
            reranked = await catalog.search_products(
                ctx_a,
                category="laptop",
                max_price_minor=600000,
                in_stock_only=True,
                limit=5,
            )
            assert [item.sku_id for item in reranked] == ["P02", "P01"]

            second = await h.service.execute_turn(
                ctx_a,
                conv_a.id,
                client_message_id="m2",
                text="第二款是什么",
                reference_batch_id=original_batch,
            )
            assert second.status == "completed" and second.reply is not None
            assert _skus(second.reply) == ["P02"]
            assert second.reply["batch_items"][0]["price_minor"] == 500000
            assert "P02" in second.reply["reply_text"]
            assert "5000.00" in second.reply["reply_text"]
            state, _ = await _guide_state(h, ctx_a, conv_a.thread_id)
            context_after_ref = _state_context(state)
            assert context_after_ref is not None
            assert context_after_ref.goal_id == context_before.goal_id
            assert context_after_ref.version == context_before.version

            # Off-shelf referenced item fails explicitly, never re-picks P01.
            p02_out = dataclasses.replace(p02_cheaper, stock_qty=0)
            await catalog.import_products(ctx_op_a, [p02_out])
            third = await h.service.execute_turn(
                ctx_a,
                conv_a.id,
                client_message_id="m3",
                text="第二款呢",
                reference_batch_id=original_batch,
            )
            assert third.status == "completed" and third.reply is not None
            assert third.reply["batch_id"] is None
            assert third.reply["batch_items"] == []
            assert "P02" in third.reply["reply_text"]
            assert "下架" in third.reply["reply_text"] or "无库存" in third.reply["reply_text"]
            state, _ = await _guide_state(h, ctx_a, conv_a.thread_id)
            context_after_out = _state_context(state)
            assert context_after_out is not None
            assert context_after_out.goal_id == context_before.goal_id
            assert context_after_out.version == context_before.version
            counts = await _table_counts(guide_env)
            assert counts["batches"] == 2 and counts["messages"] == 6

            # Missing reference batch id asks for clarification.
            fourth = await h.service.execute_turn(
                ctx_a, conv_a.id, client_message_id="m4", text="第二款"
            )
            assert fourth.status == "completed" and fourth.reply is not None
            assert fourth.reply["batch_id"] is None
            assert fourth.reply["batch_items"] == []
            assert "批次" in fourth.reply["reply_text"] or "商品卡片" in fourth.reply["reply_text"]

            # Cross-store batch reference is rejected without leaking A's products.
            conv_b = await h.service.create_conversation(ctx_b)
            cross = await h.service.execute_turn(
                ctx_b,
                conv_b.id,
                client_message_id="b1",
                text="第二款是什么",
                reference_batch_id=original_batch,
            )
            assert cross.status == "completed" and cross.reply is not None
            assert cross.reply["batch_id"] is None
            assert cross.reply["batch_items"] == []
            reply_text = cross.reply["reply_text"]
            assert "不可用" in reply_text
            for forbidden in ("P02", "P01", "5000.00", "5799", "5499"):
                assert forbidden not in reply_text
            state_b, _ = await _guide_state(h, ctx_b, conv_b.thread_id)
            assert state_b.get("shopping_context") is None
            with pytest.raises(BatchReferenceNotFoundError):
                await batch_service.get_referenced_batch(
                    ctx_b, original_batch, conversation_id=conv_b.id
                )
            conv_a2 = await h.service.create_conversation(ctx_a)
            with pytest.raises(BatchReferenceNotFoundError):
                await batch_service.get_referenced_batch(
                    ctx_a, original_batch, conversation_id=conv_a2.id
                )
            counts = await _table_counts(guide_env)
            assert counts["batches"] == 2
            assert counts["messages"] == 10

    _run(scenario())


def test_a16_category_switch_stale_patch_policy_and_no_memory_inheritance(guide_env):
    async def scenario():
        async with open_guide_harness(guide_env, owner_id="worker-main") as h:
            ctx = _ctx(guide_env, "tenant_a", "buyer_a")
            conv = await h.service.create_conversation(ctx)

            first = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="电脑 6000 元、32GB"
            )
            assert first.status == "completed" and first.reply is not None
            assert _skus(first.reply) == ["P02"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            old_context = _state_context(state)
            assert old_context is not None
            assert old_context.category == "laptop"
            assert old_context.budget_max_minor == 600000
            assert old_context.memory_min_gb == 32
            assert old_context.version == 1
            old_goal_id = old_context.goal_id
            old_version = old_context.version

            # Switching category creates a new goal and clears old fields;
            # missing budget becomes a pending field with a question.
            second = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m2", text="买鼠标"
            )
            assert second.status == "completed" and second.reply is not None
            assert second.reply["batch_id"] is None
            assert second.reply["batch_items"] == []
            assert "预算" in second.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            switched = _state_context(state)
            assert switched is not None
            assert switched.goal_id != old_goal_id
            assert switched.category == "mouse"
            assert switched.version == 1
            assert switched.budget_max_minor is None
            assert switched.budget_unlimited is False
            assert switched.memory_min_gb is None
            assert switched.storage_min_gb is None
            assert switched.usage == []
            assert switched.pending_fields == ["budget_max_minor"]

            # A concurrent stale patch prepared for the old laptop goal must
            # not pollute the new mouse goal.
            stale_patch = parse_patch(
                {"set": {"memory_min_gb": 64, "budget_max_minor": 800000}}
            )
            with pytest.raises(StaleGoalPatchError):
                apply_shopping_patch(
                    switched,
                    stale_patch,
                    expected_goal_id=old_goal_id,
                    expected_version=old_version,
                )
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            still = _state_context(state)
            assert still is not None
            assert still.goal_id == switched.goal_id
            assert still.memory_min_gb is None
            assert still.budget_max_minor is None

            # Fill the pending budget: new goal keeps 200.00 yuan and no memory.
            third = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m3", text="预算 200"
            )
            assert third.status == "completed" and third.reply is not None
            assert third.reply["batch_id"] is None
            assert "暂未找到" in third.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            budgeted = _state_context(state)
            assert budgeted is not None
            assert budgeted.goal_id == switched.goal_id
            assert budgeted.version == 2
            assert budgeted.category == "mouse"
            assert budgeted.budget_max_minor == 20000
            assert budgeted.memory_min_gb is None
            assert budgeted.usage == []
            assert budgeted.pending_fields == []

            # A temporary policy question does not clear the active goal.
            fourth = await h.service.execute_turn(
                ctx, conv.id, client_message_id="m4", text="查一下退货政策"
            )
            assert fourth.status == "completed" and fourth.reply is not None
            assert fourth.reply["batch_id"] is None
            assert "政策" in fourth.reply["reply_text"]
            state, _ = await _guide_state(h, ctx, conv.thread_id)
            after_policy = _state_context(state)
            assert after_policy is not None
            assert after_policy.goal_id == budgeted.goal_id
            assert after_policy.version == budgeted.version
            assert after_policy.category == "mouse"
            assert after_policy.budget_max_minor == 20000
            assert after_policy.pending_fields == []
            counts = await _table_counts(guide_env)
            assert counts["runs"] == 4 and counts["messages"] == 8 and counts["batches"] == 1

    _run(scenario())


def test_a05_process_restart_recovery_preserves_conditions_and_normal_followup(guide_env):
    async def scenario():
        ctx = _ctx(guide_env, "tenant_a", "buyer_a")
        async with open_guide_harness(guide_env, owner_id="worker-old") as old:
            conv = await old.service.create_conversation(ctx)
            claim = await old.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="6000 以内，写 Python"
            )
            checkpoint = await old.service.advance_graph(ctx, claim)
            assert checkpoint.state["final_ready"] is True
            assert checkpoint.state["shopping_context"]["budget_max_minor"] == 600000
            assert checkpoint.state["shopping_context"]["usage"] == ["programming"]
            assert [item["sku_id"] for item in checkpoint.state["batch_items"]] == [
                "P01",
                "P02",
            ]
            assert len(await old.service.list_messages(ctx, conv.id)) == 1
            counts = await _table_counts(guide_env)
            assert counts["messages"] == 1 and counts["batches"] == 0

        # Old process is gone; expire lease and recover in a brand-new process.
        await _expire_lease(guide_env, conv.id)
        async with open_guide_harness(guide_env, owner_id="worker-new") as new:
            recovered = await new.service.recover_turn(
                ctx,
                conv.id,
                run_id=claim.run_id,
                previous_executor_stopped=True,
            )
            assert recovered.status == "completed" and recovered.duplicate is False
            assert recovered.reply is not None
            assert _skus(recovered.reply) == ["P01", "P02"]
            assert recovered.reply["checkpoint_id"] == checkpoint.checkpoint_id
            messages = await new.service.list_messages(ctx, conv.id)
            assert [m.seq for m in messages] == [1, 2]
            assert [m.role for m in messages] == ["user", "assistant"]
            counts = await _table_counts(guide_env)
            assert counts["messages"] == 2 and counts["batches"] == 1
            state, _ = await _guide_state(new, ctx, conv.thread_id)
            context = _state_context(state)
            assert context is not None
            assert context.category == "laptop"
            assert context.budget_max_minor == 600000
            assert context.usage == ["programming"]
            assert context.version == 1

            # Ordinary follow-up needs no resume endpoint; conditions persist.
            follow = await new.service.execute_turn(
                ctx, conv.id, client_message_id="m2", text="内存至少 32GB"
            )
            assert follow.status == "completed" and follow.reply is not None
            assert _skus(follow.reply) == ["P02"]
            assert follow.run_id != recovered.run_id
            state, _ = await _guide_state(new, ctx, conv.thread_id)
            updated = _state_context(state)
            assert updated is not None
            assert updated.goal_id == context.goal_id
            assert updated.version == 2
            assert updated.budget_max_minor == 600000
            assert updated.usage == ["programming"]
            assert updated.memory_min_gb == 32
            messages = await new.service.list_messages(ctx, conv.id)
            assert [m.seq for m in messages] == [1, 2, 3, 4]
            counts = await _table_counts(guide_env)
            assert counts["messages"] == 4 and counts["batches"] == 2

    _run(scenario())


def test_a18_crash_final_checkpoint_concurrent_status_recovery_and_t2_replay(guide_env):
    async def scenario():
        ctx = _ctx(guide_env, "tenant_a", "buyer_a")
        async with open_guide_harness(guide_env, owner_id="worker-old") as old:
            conv = await old.service.create_conversation(ctx)
            claim = await old.service.claim_turn(
                ctx, conv.id, client_message_id="m1", text="6000 以内，写 Python"
            )
            checkpoint = await old.service.advance_graph(ctx, claim)
            planned_batch_id = checkpoint.state["planned_batch_id"]
            assert planned_batch_id is not None
            assert [item["sku_id"] for item in checkpoint.state["batch_items"]] == [
                "P01",
                "P02",
            ]
            # The planned batch is not committed yet and cannot be referenced.
            batch_service = ProductBatchService(old.session_factory)
            with pytest.raises(BatchReferenceNotFoundError):
                await batch_service.get_referenced_batch(
                    ctx, planned_batch_id, conversation_id=conv.id
                )
            assert len(await old.service.list_messages(ctx, conv.id)) == 1
            counts = await _table_counts(guide_env)
            assert counts["messages"] == 1 and counts["batches"] == 0

        # Forced exit after final checkpoint; expire lease before queries.
        await _expire_lease(guide_env, conv.id)
        async with open_guide_harness(guide_env, owner_id="worker-new") as new:
            statuses = await asyncio.gather(
                new.service.get_run(ctx, claim.run_id),
                new.service.get_run(ctx, claim.run_id),
            )
            for status in statuses:
                assert status.status == "running"
                assert status.completion_snapshot is None
                assert status.committed_checkpoint_id is None
            assert len(await new.service.list_messages(ctx, conv.id)) == 1
            assert (await _table_counts(guide_env))["batches"] == 0

            outcomes = await asyncio.gather(
                new.service.recover_turn(
                    ctx, conv.id, run_id=claim.run_id, previous_executor_stopped=True
                ),
                new.service.recover_turn(
                    ctx, conv.id, run_id=claim.run_id, previous_executor_stopped=True
                ),
                return_exceptions=True,
            )
            completed = [
                outcome
                for outcome in outcomes
                if isinstance(outcome, TurnResult)
                and outcome.status == "completed"
                and not outcome.duplicate
            ]
            assert len(completed) == 1
            for outcome in outcomes:
                if outcome is completed[0]:
                    continue
                if isinstance(outcome, TurnResult):
                    assert outcome.duplicate is True and outcome.status == "completed"
                else:
                    assert isinstance(outcome, TurnVersionConflictError)
            winner = completed[0]
            assert winner.reply is not None
            assert _skus(winner.reply) == ["P01", "P02"]
            assert winner.reply["batch_id"] == planned_batch_id
            assert winner.reply["checkpoint_id"] == checkpoint.checkpoint_id
            assert winner.execution_version == 2

            run = await new.service.get_run(ctx, claim.run_id)
            assert run.status == "completed"
            assert run.execution_version == 2
            assert run.checkpoint_version == 1
            assert run.recovery_count == 1
            assert run.committed_checkpoint_id == checkpoint.checkpoint_id
            assert run.response_message_id is not None
            assert run.completion_snapshot == winner.reply
            conversation = await new.service.get_conversation(ctx, conv.id)
            assert conversation.active_run_id is None
            assert conversation.execution_version == 2
            assert conversation.lease_owner is None
            messages = await new.service.list_messages(ctx, conv.id)
            assert [m.role for m in messages] == ["user", "assistant"]
            assert [m.seq for m in messages] == [1, 2]
            counts = await _table_counts(guide_env)
            assert counts["runs"] == 1 and counts["messages"] == 2 and counts["batches"] == 1

            referenced = await ProductBatchService(new.session_factory).get_referenced_batch(
                ctx, planned_batch_id, conversation_id=conv.id
            )
            assert [item["sku_id"] for item in referenced.items] == ["P01", "P02"]
            assert referenced.goal_id is not None
            state_after_recovery, checkpoint_id_after = await _guide_state(
                new, ctx, conv.thread_id
            )
            assert checkpoint_id_after == checkpoint.checkpoint_id
            assert state_after_recovery["final_ready"] is True
            assert state_after_recovery["shopping_context"]["budget_max_minor"] == 600000

            # T2 succeeded but response was lost: same id/digest returns the
            # stored snapshot without re-running model/graph or re-committing.
            replay = await new.service.execute_turn(
                ctx, conv.id, client_message_id="m1", text="6000 以内，写 Python"
            )
            assert replay.duplicate is True
            assert replay.status == "completed"
            assert replay.run_id == claim.run_id
            assert replay.reply == winner.reply
            counts_after = await _table_counts(guide_env)
            assert counts_after["messages"] == 2 and counts_after["batches"] == 1
            _, checkpoint_id_after_replay = await _guide_state(new, ctx, conv.thread_id)
            assert checkpoint_id_after_replay == checkpoint.checkpoint_id
            with pytest.raises(RequestConflictError):
                await new.service.execute_turn(
                    ctx, conv.id, client_message_id="m1", text="内存至少 32GB"
                )

    _run(scenario())
