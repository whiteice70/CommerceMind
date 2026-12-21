from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

import asyncpg
import httpx
import pytest
from langgraph.graph import END, START, StateGraph
from pydantic import SecretStr
from sqlalchemy.engine import URL

from app.agent import migrate_checkpoint
from app.commerce import ProductBatchService
from app.commerce.seed import DEFAULT_SMOKE_PASSWORD, seed_smoke
from app.core.config import Settings
from app.iam import hash_password
from app.main import create_app
from app.services import ChatStreamManager, TurnService

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
PORT = int(os.environ.get("PG_TEST_PORT", "15432"))
ADMIN = "cm_admin"
BIZ_APP = "cm_app"
BIZ_MIGRATOR = "cm_migrator"
ORIGIN = "https://testserver"

ALICE_PASSWORD = "alice-chat-password-01"
SMOKE_PASSWORD = DEFAULT_SMOKE_PASSWORD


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


def _app_settings(env: dict[str, str], data: dict) -> Settings:
    return Settings(
        app_env="test",
        pg_host=HOST,
        pg_port=PORT,
        postgres_db=data["biz_db"],
        pg_user=BIZ_APP,
        pg_app_password=SecretStr(env["PG_APP_PASSWORD"]),
        jwt_signing_key=SecretStr(secrets.token_urlsafe(56)),
        jwt_issuer="commercemind-api",
        jwt_audience="commercemind-web",
        access_token_ttl_sec=900,
        refresh_token_ttl_sec=3600,
        bcrypt_rounds=4,
        auth_allowed_origins=ORIGIN,
        auth_cookie_secure=True,
        auth_cookie_samesite="lax",
        checkpoint_db_host=HOST,
        checkpoint_db_port=PORT,
        checkpoint_db=data["cp_db"],
        checkpoint_db_user=env["CHECKPOINT_APP_USER"],
        checkpoint_app_password=SecretStr(env["CHECKPOINT_APP_PASSWORD"]),
        checkpoint_migrator_user=env["CHECKPOINT_MIGRATOR_USER"],
        checkpoint_migrator_password=SecretStr(env["CHECKPOINT_MIGRATOR_PASSWORD"]),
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


async def _prepare_business_database(env: dict[str, str], db_name: str) -> dict:
    admin = await _admin_connect(env, "postgres")
    try:
        await admin.execute(f"CREATE DATABASE {_ident(db_name)} OWNER {_ident(BIZ_MIGRATOR)}")
        await admin.execute(
            f"GRANT CONNECT, TEMPORARY ON DATABASE {_ident(db_name)} "
            f"TO {_ident(BIZ_APP)}"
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
    admin_url = URL.create(
        "postgresql+asyncpg",
        username=ADMIN,
        password=env["PG_ADMIN_PASSWORD"],
        host=HOST,
        port=PORT,
        database=db_name,
    )
    await seed_smoke(admin_url, password=SMOKE_PASSWORD)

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
        async with admin.transaction():
            alice = str(
                await admin.fetchval(
                    "INSERT INTO iam.users (email, display_name, password_hash) "
                    "VALUES ('alice@example.test', 'Alice', $1) RETURNING id",
                    hash_password(ALICE_PASSWORD, rounds=4),
                )
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                UUID(tenants["shop-a"]),
                UUID(alice),
            )
            await admin.execute(
                "INSERT INTO iam.memberships (tenant_id, user_id, role) VALUES ($1, $2, 'consumer')",
                UUID(tenants["shop-b"]),
                UUID(alice),
            )
    finally:
        await admin.close()
    return {
        "tenant_a": tenants["shop-a"],
        "tenant_b": tenants["shop-b"],
        "buyer_a": users["buyer-a@example.test"],
        "buyer_a2": users["buyer-a2@example.test"],
        "buyer_b": users["buyer-b@example.test"],
        "alice": alice,
    }


@pytest.fixture
def chat_env(isolated_test_env: dict[str, str]) -> dict:
    env = isolated_test_env
    biz_db = f"cmh_m404b_{secrets.token_hex(4)}"
    cp_db = f"cmh_m404c_{secrets.token_hex(4)}"
    ids = _run(_prepare_business_database(env, biz_db))
    try:
        _run(_prepare_checkpoint_database(env, cp_db))
        _run(
            migrate_checkpoint(
                _checkpoint_settings(env, cp_db)
            )
        )
        data = {"env": env, "biz_db": biz_db, "cp_db": cp_db, **ids}
        data["settings"] = _app_settings(env, data)
        yield data
    finally:
        _run(_drop_database(env, cp_db))
        _run(_drop_database(env, biz_db))


def _parse_sse(body: bytes) -> list[dict[str, Any]]:
    text = body.decode("utf-8")
    frames: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        fields: dict[str, str] = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            key, sep, value = line.partition(":")
            if not sep:
                continue
            value = value[1:] if value.startswith(" ") else value
            fields[key] = value
        frames.append(
            {
                "id": int(fields["id"]),
                "event": fields["event"],
                "data": json.loads(fields["data"]),
            }
        )
    return frames


async def _login(
    client: httpx.AsyncClient,
    email: str,
    password: str,
    tenant_id: str | None = None,
) -> str:
    body: dict[str, str] = {"email": email, "password": password}
    if tenant_id is not None:
        body["tenant_id"] = tenant_id
    response = await client.post(
        "/api/v1/auth/login", json=body, headers={"Origin": ORIGIN}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create_conversation(client: httpx.AsyncClient, token: str) -> str:
    response = await client.post("/api/v1/conversations", headers=_auth(token))
    assert response.status_code == 201, response.text
    return response.json()["conversation_id"]


async def _db_counts(data: dict) -> dict[str, int]:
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


def test_chat_http_contract_history_snapshots_and_isolation(chat_env):
    async def scenario():
        app = create_app(chat_env["settings"])
        async with app.router.lifespan_context(app):
            assert app.state.chat_stream_manager is not None
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN
            ) as client:
                anonymous = await client.post("/api/v1/conversations")
                assert anonymous.status_code == 401
                assert anonymous.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
                bad_token = await client.post(
                    "/api/v1/conversations",
                    headers={"Authorization": "Bearer not-a-token"},
                )
                assert bad_token.status_code == 401
                assert bad_token.json()["error"]["code"] == "INVALID_ACCESS_TOKEN"

                token_a = await _login(
                    client,
                    "buyer-a@example.test",
                    SMOKE_PASSWORD,
                    chat_env["tenant_a"],
                )
                created = await client.post(
                    "/api/v1/conversations", headers=_auth(token_a)
                )
                assert created.status_code == 201
                assert created.headers["cache-control"] == "no-store"
                body = created.json()
                cid = body["conversation_id"]
                assert set(body) == {"conversation_id", "created_at"}
                assert "thread_id" not in created.text
                assert "cmconv-" not in created.text

                empty = await client.get(
                    f"/api/v1/conversations/{cid}/messages", headers=_auth(token_a)
                )
                assert empty.status_code == 200
                assert empty.json() == {
                    "conversation_id": cid,
                    "messages": [],
                    "has_more": False,
                    "next_after_seq": 0,
                }
                invalid_page = await client.get(
                    f"/api/v1/conversations/{cid}/messages?after_seq=-1",
                    headers=_auth(token_a),
                )
                assert invalid_page.status_code == 422
                assert invalid_page.json()["error"]["code"] == "VALIDATION_ERROR"

                # Consumers never supply thread/tenant ids, and unknown fields are rejected.
                extra_field = await client.post(
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json={
                        "conversation_id": cid,
                        "client_message_id": "bad1",
                        "text": "6000 以内，写 Python",
                        "thread_id": "cmconv-00000000000000000000000000000000",
                    },
                )
                assert extra_field.status_code == 422
                assert extra_field.json()["error"]["code"] == "VALIDATION_ERROR"
                blank = await client.post(
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json={
                        "conversation_id": cid,
                        "client_message_id": "bad2",
                        "text": "   ",
                    },
                )
                assert blank.status_code == 422
                assert blank.json()["error"]["code"] == "TURN_INPUT_INVALID"
                assert (await _db_counts(chat_env))["runs"] == 0

                payload1 = {
                    "conversation_id": cid,
                    "client_message_id": "m1",
                    "text": "6000 以内，写 Python",
                }
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json=payload1,
                ) as response:
                    assert response.status_code == 200
                    content_type = response.headers["content-type"]
                    assert content_type.startswith("text/event-stream")
                    assert "charset=utf-8" in content_type.lower()
                    assert response.headers["cache-control"] == "no-cache, no-store"
                    assert response.headers["x-accel-buffering"] == "no"
                    assert response.headers["x-request-id"]
                    raw = await response.aread()
                frames = _parse_sse(raw)
                assert [frame["id"] for frame in frames] == list(
                    range(1, len(frames) + 1)
                )
                assert [frame["event"] for frame in frames] == [
                    "start",
                    "status",
                    "message",
                    "products",
                    "done",
                ]
                start, status, message, products, done = (f["data"] for f in frames)
                assert start["conversation_id"] == cid
                assert start["run_id"]
                assert status["stage"] == "checking_products"
                assert "6000" in message["text"]
                assert message["message_seq"] == 2
                assert products["batch_id"]
                assert products["message_seq"] == 2
                items = products["items"]
                assert [item["sku_id"] for item in items] == ["P01", "P02"]
                assert [item["position"] for item in items] == [1, 2]
                assert [item["price_minor"] for item in items] == [549900, 579900]
                assert all(item["currency"] == "CNY" for item in items)
                assert all(isinstance(item["price_minor"], int) for item in items)
                assert [item["memory_gb"] for item in items] == [16, 32]
                assert done == {
                    "run_id": start["run_id"],
                    "conversation_id": cid,
                    "status": "completed",
                    "message_id": message["message_id"],
                    "message_seq": 2,
                    "batch_id": products["batch_id"],
                    "degraded": False,
                }
                first_batch_id = products["batch_id"]
                first_run_id = start["run_id"]
                assert (await _db_counts(chat_env)) == {
                    "conversations": 1,
                    "runs": 1,
                    "messages": 2,
                    "batches": 1,
                }

                # A historical snapshot keeps the price shown at delivery time.
                admin = await _admin_connect(chat_env["env"], chat_env["biz_db"])
                try:
                    await admin.execute(
                        "UPDATE catalog.products SET price_minor = 599900, version = version + 1 "
                        "WHERE tenant_id = $1 AND sku_id = 'P01'",
                        UUID(chat_env["tenant_a"]),
                    )
                finally:
                    await admin.close()
                history = await client.get(
                    f"/api/v1/conversations/{cid}/messages", headers=_auth(token_a)
                )
                assert history.status_code == 200
                history_body = history.json()
                assert [m["seq"] for m in history_body["messages"]] == [1, 2]
                assert [m["role"] for m in history_body["messages"]] == [
                    "user",
                    "assistant",
                ]
                assert history_body["messages"][0]["client_message_id"] == "m1"
                first_snapshot = history_body["messages"][1]["snapshot"]
                assert first_snapshot["batch_id"] == first_batch_id
                assert first_snapshot["historical"] is True
                assert [i["price_minor"] for i in first_snapshot["items"]] == [
                    549900,
                    579900,
                ]
                assert first_snapshot["message_seq"] == 2
                assert first_snapshot["run_id"] == first_run_id
                assert "checkpoint" not in json.dumps(history_body)

                # Follow-up uses the committed batch order; missing batch asks for clarity.
                missing_ref = {
                    "conversation_id": cid,
                    "client_message_id": "m2a",
                    "text": "第二款是什么",
                }
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json=missing_ref,
                ) as response:
                    assert response.status_code == 200
                    missing_frames = _parse_sse(await response.aread())
                assert [f["event"] for f in missing_frames] == [
                    "start",
                    "status",
                    "question",
                    "done",
                ]
                assert "批次" in missing_frames[2]["data"]["text"]
                assert missing_frames[-1]["data"]["batch_id"] is None

                payload2 = {
                    "conversation_id": cid,
                    "client_message_id": "m2b",
                    "text": "第二款是什么",
                    "reference_batch_id": first_batch_id,
                }
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json=payload2,
                ) as response:
                    assert response.status_code == 200
                    frames2 = _parse_sse(await response.aread())
                assert [f["event"] for f in frames2] == [
                    "start",
                    "status",
                    "message",
                    "products",
                    "done",
                ]
                second_products = frames2[3]["data"]
                assert [i["sku_id"] for i in second_products["items"]] == ["P02"]
                assert second_products["items"][0]["price_minor"] == 579900
                assert second_products["message_seq"] == 6

                # Pagination across the committed history is stable by seq.
                page = await client.get(
                    f"/api/v1/conversations/{cid}/messages?after_seq=1&limit=2",
                    headers=_auth(token_a),
                )
                assert page.status_code == 200
                page_body = page.json()
                assert [m["seq"] for m in page_body["messages"]] == [2, 3]
                assert page_body["has_more"] is True
                assert page_body["next_after_seq"] == 3
                tail = await client.get(
                    f"/api/v1/conversations/{cid}/messages?after_seq=6&limit=50",
                    headers=_auth(token_a),
                )
                assert tail.json()["messages"] == []
                assert tail.json()["has_more"] is False
                assert tail.json()["next_after_seq"] == 6

                # Completed replay returns one stable JSON snapshot and never re-runs.
                before_replay = await _db_counts(chat_env)
                replay = await client.post(
                    "/api/v1/chat/stream", headers=_auth(token_a), json=payload1
                )
                assert replay.status_code == 200
                assert replay.headers["content-type"].startswith("application/json")
                assert replay.headers["cache-control"] == "no-store"
                replay_body = replay.json()
                assert replay_body["status"] == "completed"
                assert replay_body["duplicate"] is True
                assert replay_body["run_id"] == first_run_id
                replay_snapshot = replay_body["snapshot"]
                assert replay_snapshot["batch_id"] == first_batch_id
                assert replay_snapshot["message_seq"] == 2
                assert replay_snapshot["user_message_seq"] == 1
                assert replay_snapshot["reply_text"] == message["text"]
                assert [i["price_minor"] for i in replay_snapshot["items"]] == [
                    549900,
                    579900,
                ]
                again = await client.post(
                    "/api/v1/chat/stream", headers=_auth(token_a), json=payload1
                )
                assert again.status_code == 200
                assert again.json() == replay_body
                assert (await _db_counts(chat_env)) == before_replay

                conflict = await client.post(
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json={**payload1, "text": "6000 以内，写 Python 或 Java"},
                )
                assert conflict.status_code == 409
                conflict_body = conflict.json()["error"]
                assert conflict_body["code"] == "CLIENT_MESSAGE_CONFLICT"
                assert conflict_body["request_id"] == conflict.headers["x-request-id"]
                assert (await _db_counts(chat_env)) == before_replay

                run = await client.get(
                    f"/api/v1/runs/{first_run_id}", headers=_auth(token_a)
                )
                assert run.status_code == 200
                assert run.json()["status"] == "completed"
                assert run.json()["snapshot"] == replay_snapshot

                # Other users in the same store and other stores see nothing.
                token_a2 = await _login(
                    client,
                    "buyer-a2@example.test",
                    SMOKE_PASSWORD,
                    chat_env["tenant_a"],
                )
                token_b = await _login(
                    client,
                    "buyer-b@example.test",
                    SMOKE_PASSWORD,
                    chat_env["tenant_b"],
                )
                for token in (token_a2, token_b):
                    hidden_history = await client.get(
                        f"/api/v1/conversations/{cid}/messages",
                        headers=_auth(token),
                    )
                    assert hidden_history.status_code == 404
                    assert (
                        hidden_history.json()["error"]["code"]
                        == "CONVERSATION_NOT_FOUND"
                    )
                    hidden_run = await client.get(
                        f"/api/v1/runs/{first_run_id}", headers=_auth(token)
                    )
                    assert hidden_run.status_code == 404
                    assert hidden_run.json()["error"]["code"] == "RUN_NOT_FOUND"
                    hidden_stream = await client.post(
                        "/api/v1/chat/stream",
                        headers=_auth(token),
                        json={
                            "conversation_id": cid,
                            "client_message_id": "intruder",
                            "text": "6000 以内，写 Python",
                        },
                    )
                    assert hidden_stream.status_code == 404
                assert (await _db_counts(chat_env)) == before_replay

    _run(scenario())


def test_reference_batch_cross_store_is_denied_and_missing_is_clarified(chat_env):
    async def scenario():
        app = create_app(chat_env["settings"])
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN
            ) as client:
                token_a = await _login(
                    client, "buyer-a@example.test", SMOKE_PASSWORD, chat_env["tenant_a"]
                )
                token_b = await _login(
                    client, "buyer-b@example.test", SMOKE_PASSWORD, chat_env["tenant_b"]
                )
                conv_a = await _create_conversation(client, token_a)
                conv_b = await _create_conversation(client, token_b)

                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json={
                        "conversation_id": conv_a,
                        "client_message_id": "a1",
                        "text": "6000 以内，写 Python",
                    },
                ) as response:
                    assert response.status_code == 200
                    frames_a = _parse_sse(await response.aread())
                batch_a = next(
                    f["data"] for f in frames_a if f["event"] == "products"
                )
                assert [i["sku_id"] for i in batch_a["items"]] == ["P01", "P02"]

                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_b),
                    json={
                        "conversation_id": conv_b,
                        "client_message_id": "b1",
                        "text": "6000 以内，写 Python",
                    },
                ) as response:
                    assert response.status_code == 200
                    frames_b = _parse_sse(await response.aread())
                batch_b = next(
                    f["data"] for f in frames_b if f["event"] == "products"
                )
                assert [i["sku_id"] for i in batch_b["items"]] == ["P01"]
                assert batch_b["items"][0]["price_minor"] == 399900

                # Store B cannot reference store A's batch; response leaks nothing.
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_b),
                    json={
                        "conversation_id": conv_b,
                        "client_message_id": "b2",
                        "text": "第二款是什么",
                        "reference_batch_id": batch_a["batch_id"],
                    },
                ) as response:
                    assert response.status_code == 200
                    cross_frames = _parse_sse(await response.aread())
                assert [f["event"] for f in cross_frames] == [
                    "start",
                    "status",
                    "question",
                    "done",
                ]
                cross_text = cross_frames[2]["data"]["text"]
                assert "不可用" in cross_text
                assert "P02" not in cross_text and "5499" not in cross_text
                assert cross_frames[-1]["data"]["batch_id"] is None

                # Store A's own user asking without a batch is clarified, never global latest.
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token_a),
                    json={
                        "conversation_id": conv_a,
                        "client_message_id": "a2",
                        "text": "第二款是什么",
                    },
                ) as response:
                    assert response.status_code == 200
                    ambiguous = _parse_sse(await response.aread())
                assert "question" in [f["event"] for f in ambiguous]
                assert "products" not in [f["event"] for f in ambiguous]
                assert ambiguous[-1]["event"] == "done"
                assert "批次" in ambiguous[2]["data"]["text"]

    _run(scenario())


class SlowState(TypedDict, total=False):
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


def _slow_graph(saver, started: asyncio.Event, release: asyncio.Event):
    async def finalize(state: SlowState) -> dict[str, Any]:
        started.set()
        await release.wait()
        run_id = str(state.get("run_id"))
        return {
            "final_ready": True,
            "reply_text": "延迟完成的第二款 P02",
            "planned_batch_id": str(uuid5(NAMESPACE_URL, f"cm-batch:{run_id}")),
            "batch_items": [
                {
                    "position": 1,
                    "sku_id": "P02",
                    "title": "甲店 P02 32GB 编程本",
                    "price_minor": 579900,
                    "currency": "CNY",
                    "memory_gb": 32,
                    "source": "fixture",
                }
            ],
            "goal_id": str(uuid5(NAMESPACE_URL, f"cm-goal:{run_id}")),
            "degraded": False,
        }

    builder = StateGraph(SlowState)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "finalize")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=saver)


def test_f14a_stream_disconnect_running_202_and_same_id_replay(chat_env):
    async def scenario():
        app = create_app(chat_env["settings"])
        async with app.router.lifespan_context(app):
            runtime = app.state.checkpoint_runtime
            session_factory = app.state.db_session_factory
            started = asyncio.Event()
            release = asyncio.Event()
            graph = _slow_graph(runtime.saver, started, release)
            service = TurnService(
                session_factory=session_factory,
                checkpoint_runtime=runtime,
                graph=graph,
                owner_id="worker-slow",
                lease_ttl_seconds=45.0,
            )
            await app.state.chat_stream_manager.aclose()
            app.state.turn_service = service
            app.state.chat_stream_manager = ChatStreamManager(service)
            app.state.batch_service = ProductBatchService(session_factory)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN
            ) as client:
                token = await _login(
                    client, "buyer-a@example.test", SMOKE_PASSWORD, chat_env["tenant_a"]
                )
                cid = await _create_conversation(client, token)
                payload = {
                    "conversation_id": cid,
                    "client_message_id": "slow-1",
                    "text": "6000 以内，写 Python",
                }
                # A streaming client starts the turn, then drops its connection
                # while the graph is still waiting. The detached task must keep
                # ownership of the run and complete after the client is gone.
                stream_task = asyncio.create_task(
                    client.post("/api/v1/chat/stream", headers=_auth(token), json=payload)
                )
                await asyncio.wait_for(started.wait(), 5)
                assert not stream_task.done()
                running = await client.post(
                    "/api/v1/chat/stream", headers=_auth(token), json=payload
                )
                assert running.status_code == 202
                assert running.headers["content-type"].startswith("application/json")
                assert running.headers["cache-control"] == "no-store"
                run_id = running.json()["run_id"]
                assert running.headers["location"] == f"/api/v1/runs/{run_id}"
                running_body = running.json()
                assert running_body == {
                    "conversation_id": cid,
                    "run_id": run_id,
                    "status": "running",
                    "duplicate": True,
                }
                stream_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await stream_task
                await asyncio.sleep(0.05)

                different_text = await client.post(
                    "/api/v1/chat/stream",
                    headers=_auth(token),
                    json={**payload, "text": "预算 5000"},
                )
                assert different_text.status_code == 409
                assert (
                    different_text.json()["error"]["code"]
                    == "CLIENT_MESSAGE_CONFLICT"
                )

                busy = await client.post(
                    "/api/v1/chat/stream",
                    headers=_auth(token),
                    json={
                        "conversation_id": cid,
                        "client_message_id": "other-msg",
                        "text": "内存至少 32GB",
                    },
                )
                assert busy.status_code == 409
                assert busy.json()["error"]["code"] == "CONVERSATION_BUSY"

                run_running = await client.get(
                    f"/api/v1/runs/{run_id}", headers=_auth(token)
                )
                assert run_running.status_code == 200
                running_payload = run_running.json()
                assert running_payload["status"] == "running"
                assert running_payload["snapshot"] is None

                partial_history = await client.get(
                    f"/api/v1/conversations/{cid}/messages", headers=_auth(token)
                )
                assert [m["role"] for m in partial_history.json()["messages"]] == [
                    "user"
                ]
                assert partial_history.json()["messages"][0]["content"] == payload["text"]
                assert (await _db_counts(chat_env)) == {
                    "conversations": 1,
                    "runs": 1,
                    "messages": 1,
                    "batches": 0,
                }

                release.set()
                completed_payload = None
                for _ in range(150):
                    check = await client.get(
                        f"/api/v1/runs/{run_id}", headers=_auth(token)
                    )
                    assert check.status_code == 200
                    if check.json()["status"] == "completed":
                        completed_payload = check.json()
                        break
                    await asyncio.sleep(0.02)
                assert completed_payload is not None
                snapshot = completed_payload["snapshot"]
                assert completed_payload["run_id"] == run_id
                assert completed_payload["execution_version"] == 1
                assert snapshot["reply_text"] == "延迟完成的第二款 P02"
                assert snapshot["message_seq"] == 2
                assert snapshot["user_message_seq"] == 1
                assert snapshot["batch_id"]
                assert [i["sku_id"] for i in snapshot["items"]] == ["P02"]
                assert snapshot["items"][0]["price_minor"] == 579900

                replay = await client.post(
                    "/api/v1/chat/stream", headers=_auth(token), json=payload
                )
                assert replay.status_code == 200
                assert replay.headers["content-type"].startswith("application/json")
                replay_body = replay.json()
                assert replay_body["status"] == "completed"
                assert replay_body["duplicate"] is True
                assert replay_body["run_id"] == run_id
                assert replay_body["snapshot"] == snapshot
                replay_again = await client.post(
                    "/api/v1/chat/stream", headers=_auth(token), json=payload
                )
                assert replay_again.status_code == 200
                assert replay_again.json() == replay_body
                assert (await _db_counts(chat_env)) == {
                    "conversations": 1,
                    "runs": 1,
                    "messages": 2,
                    "batches": 1,
                }
                history = await client.get(
                    f"/api/v1/conversations/{cid}/messages", headers=_auth(token)
                )
                msgs = history.json()["messages"]
                assert [(m["seq"], m["role"]) for m in msgs] == [
                    (1, "user"),
                    (2, "assistant"),
                ]
                assert msgs[1]["snapshot"]["batch_id"] == snapshot["batch_id"]
                assert [i["sku_id"] for i in msgs[1]["snapshot"]["items"]] == ["P02"]

    _run(scenario())


def test_sse_error_event_is_terminal_redacted_and_has_no_partial_output(chat_env):
    async def scenario():
        app = create_app(chat_env["settings"])
        async with app.router.lifespan_context(app):
            runtime = app.state.checkpoint_runtime
            session_factory = app.state.db_session_factory

            class BoomState(TypedDict, total=False):
                run_id: str
                execution_version: int
                text: str

            async def boom(state: BoomState) -> dict[str, Any]:
                raise RuntimeError("secret stack detail /srv/internal.py:99")

            builder = StateGraph(BoomState)
            builder.add_node("boom", boom)
            builder.add_edge(START, "boom")
            builder.add_edge("boom", END)
            graph = builder.compile(checkpointer=runtime.saver)
            service = TurnService(
                session_factory=session_factory,
                checkpoint_runtime=runtime,
                graph=graph,
                owner_id="worker-boom",
            )
            await app.state.chat_stream_manager.aclose()
            app.state.turn_service = service
            app.state.chat_stream_manager = ChatStreamManager(service)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN
            ) as client:
                token = await _login(
                    client, "buyer-a@example.test", SMOKE_PASSWORD, chat_env["tenant_a"]
                )
                cid = await _create_conversation(client, token)
                async with client.stream(
                    "POST",
                    "/api/v1/chat/stream",
                    headers=_auth(token),
                    json={
                        "conversation_id": cid,
                        "client_message_id": "err-1",
                        "text": "6000 以内，写 Python",
                    },
                ) as response:
                    assert response.status_code == 200
                    request_id = response.headers["x-request-id"]
                    raw = await response.aread()
                assert b"secret stack detail" not in raw
                assert b"/srv/internal" not in raw
                frames = _parse_sse(raw)
                assert [f["event"] for f in frames] == ["start", "status", "error"]
                assert frames[-1]["event"] == "error"
                assert "done" not in [f["event"] for f in frames]
                error = frames[-1]["data"]
                assert error == {
                    "code": "TURN_EXECUTION_FAILED",
                    "message": "导购执行暂时失败，请稍后重试",
                    "request_id": request_id,
                    "retryable": True,
                }
                history = await client.get(
                    f"/api/v1/conversations/{cid}/messages", headers=_auth(token)
                )
                assert [m["role"] for m in history.json()["messages"]] == ["user"]
                counts = await _db_counts(chat_env)
                assert counts["runs"] == 1 and counts["messages"] == 1
                assert counts["batches"] == 0

    _run(scenario())


def test_chat_returns_503_when_checkpoint_runtime_is_not_configured(chat_env):
    async def scenario():
        settings = Settings(
            app_env="test",
            pg_host=HOST,
            pg_port=PORT,
            postgres_db=chat_env["biz_db"],
            pg_user=BIZ_APP,
            pg_app_password=SecretStr(chat_env["env"]["PG_APP_PASSWORD"]),
            jwt_signing_key=SecretStr(secrets.token_urlsafe(56)),
            auth_allowed_origins=ORIGIN,
            auth_cookie_secure=True,
            bcrypt_rounds=4,
            checkpoint_db_host=HOST,
            checkpoint_db_port=PORT,
            checkpoint_db="cmh_missing_checkpoint_db",
            checkpoint_db_user=chat_env["env"]["CHECKPOINT_APP_USER"],
            checkpoint_app_password=SecretStr(""),
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=ORIGIN
            ) as client:
                token = await _login(
                    client, "buyer-a@example.test", SMOKE_PASSWORD, chat_env["tenant_a"]
                )
                response = await client.post(
                    "/api/v1/conversations", headers=_auth(token)
                )
                assert response.status_code == 503
                error = response.json()["error"]
                assert error["code"] == "CHAT_NOT_CONFIGURED"
                assert error["retryable"] is True
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-request-id"] == error["request_id"]

    _run(scenario())
