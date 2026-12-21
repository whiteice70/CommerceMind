from __future__ import annotations

from uuid import UUID

import pytest
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

from app.agent import (
    AuthorizedGraph,
    CheckpointAccessDeniedError,
    CheckpointConfigurationError,
    InvalidThreadIdError,
    MissingTenantContextError,
    ThreadKey,
    build_thread_key,
    create_checkpoint_pool,
)
from app.core.config import Settings

TENANT_A = "11111111-1111-4111-8111-111111111111"
TENANT_B = "22222222-2222-4222-8222-222222222222"


def _clear_checkpoint_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "CHECKPOINT_DB",
        "CHECKPOINT_DB_NAME",
        "CHECKPOINT_DB_USER",
        "CHECKPOINT_APP_USER",
        "CHECKPOINT_APP_PASSWORD",
        "CHECKPOINT_DB_PASSWORD",
        "CHECKPOINT_MIGRATOR_USER",
        "CHECKPOINT_MIGRATOR_PASSWORD",
        "CHECKPOINT_POOL_MIN_SIZE",
        "CHECKPOINT_POOL_MAX_SIZE",
        "CHECKPOINT_POOL_TIMEOUT_SEC",
        "CHECKPOINT_CONNECT_TIMEOUT_SEC",
    ):
        monkeypatch.delenv(key, raising=False)


def test_checkpoint_defaults_match_design(monkeypatch):
    _clear_checkpoint_env(monkeypatch)
    settings = Settings()
    assert settings.checkpoint_db_host == "postgres"
    assert settings.checkpoint_db_port == 5432
    assert settings.checkpoint_db == "cm_checkpoint"
    assert settings.checkpoint_db_user == "cm_checkpoint"
    assert settings.checkpoint_migrator_user == "cm_checkpoint_migrator"
    assert settings.checkpoint_pool_min_size == 1
    assert settings.checkpoint_pool_max_size == 4
    assert settings.checkpoint_db_user != settings.checkpoint_migrator_user


def test_legacy_db_name_alias_used_when_primary_unset():
    settings = Settings(checkpoint_db_name="cm_checkpoint_legacy")
    assert settings.checkpoint_db == "cm_checkpoint_legacy"


def test_legacy_db_name_conflict_refuses_startup():
    with pytest.raises(ValidationError) as excinfo:
        Settings(checkpoint_db="cm_primary", checkpoint_db_name="cm_legacy")
    message = str(excinfo.value)
    assert "CHECKPOINT_DB conflicts with legacy CHECKPOINT_DB_NAME" in message


def test_legacy_password_alias_used_and_masked():
    legacy_secret = "legacy-checkpoint-secret-0123456789"
    settings = Settings(checkpoint_db_password=legacy_secret)
    assert settings.checkpoint_app_password.get_secret_value() == legacy_secret
    assert legacy_secret not in str(settings)
    assert legacy_secret not in repr(settings)


def test_dual_password_conflict_refuses_startup_without_leaking_values():
    primary_secret = "primary-checkpoint-secret-AAAAAAAAAA"
    legacy_secret = "legacy-checkpoint-secret-BBBBBBBBBBBB"
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            checkpoint_app_password=primary_secret,
            checkpoint_db_password=legacy_secret,
        )
    message = str(excinfo.value)
    assert "CHECKPOINT_APP_PASSWORD conflicts with legacy CHECKPOINT_DB_PASSWORD" in message
    assert primary_secret not in message
    assert legacy_secret not in message


def test_equal_primary_and_legacy_password_are_accepted():
    same_secret = "same-checkpoint-secret-0123456789"
    settings = Settings(
        checkpoint_app_password=same_secret,
        checkpoint_db_password=same_secret,
    )
    assert settings.checkpoint_app_password.get_secret_value() == same_secret
    assert same_secret not in repr(settings)


def test_legacy_app_user_alias_applied_and_conflict_rejected():
    alias_settings = Settings(checkpoint_app_user="cm_checkpoint_runtime")
    assert alias_settings.checkpoint_db_user == "cm_checkpoint_runtime"
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            checkpoint_db_user="cm_runtime_primary",
            checkpoint_app_user="cm_runtime_alias",
        )
    assert "CHECKPOINT_DB_USER conflicts with legacy CHECKPOINT_APP_USER" in str(
        excinfo.value
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"checkpoint_pool_min_size": 0},
        {"checkpoint_pool_max_size": 5},
        {"checkpoint_pool_min_size": 3, "checkpoint_pool_max_size": 2},
        {"checkpoint_pool_min_size": 1, "checkpoint_pool_max_size": 8},
    ],
)
def test_checkpoint_pool_bounds_are_bounded_by_design(kwargs):
    with pytest.raises(ValidationError):
        Settings(**kwargs)


def test_app_and_migrator_roles_must_be_distinct():
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            checkpoint_db_user="cm_same_role",
            checkpoint_migrator_user="cm_same_role",
        )
    assert "must differ" in str(excinfo.value)


def test_conninfo_requires_explicit_password_and_never_echoes_it():
    with pytest.raises(ValueError) as excinfo:
        Settings().checkpoint_app_conninfo()
    assert "CHECKPOINT_APP_PASSWORD" in str(excinfo.value)

    secret = "conninfo-secret-0123456789abcdef"
    settings = Settings(
        checkpoint_db_host="127.0.0.1",
        checkpoint_db_port=15499,
        checkpoint_db="cm_test_checkpoint",
        checkpoint_db_user="cm_test_app",
        checkpoint_app_password=secret,
        checkpoint_migrator_user="cm_test_migrator",
        checkpoint_migrator_password=secret + "-mig",
    )
    app = conninfo_to_dict(settings.checkpoint_app_conninfo())
    assert app["host"] == "127.0.0.1"
    assert app["port"] == "15499"
    assert app["dbname"] == "cm_test_checkpoint"
    assert app["user"] == "cm_test_app"
    assert app["password"] == secret
    assert secret not in repr(settings)

    migrator = conninfo_to_dict(settings.checkpoint_migrator_conninfo())
    assert migrator["user"] == "cm_test_migrator"
    assert migrator["dbname"] == "cm_test_checkpoint"
    assert secret + "-mig" not in repr(settings)


def test_pool_creation_requires_password_and_valid_bounds():
    with pytest.raises(CheckpointConfigurationError) as excinfo:
        create_checkpoint_pool(Settings())
    assert "CHECKPOINT_APP_PASSWORD" in str(excinfo.value)

    settings = Settings(
        checkpoint_app_password="pool-secret-0123456789",
        checkpoint_pool_min_size=1,
        checkpoint_pool_max_size=4,
        checkpoint_pool_timeout_sec=1.0,
    )
    pool = create_checkpoint_pool(settings)
    try:
        assert pool.min_size == 1
        assert pool.max_size == 4
        kwargs = pool.kwargs
        assert kwargs["autocommit"] is True
        from psycopg.rows import dict_row

        assert kwargs["row_factory"] is dict_row
    finally:
        # The pool was never opened; close is a no-op but releases resources.
        import asyncio

        asyncio.run(pool.close())


@pytest.mark.parametrize("tenant_id", [None, "", "   ", "not-a-uuid"])
def test_missing_or_invalid_tenant_context_is_rejected(tenant_id):
    with pytest.raises(MissingTenantContextError) as excinfo:
        build_thread_key(tenant_id, "conv-1")
    assert excinfo.value.code == "checkpoint_tenant_context_missing"


@pytest.mark.parametrize(
    "thread_id",
    ["", " ", "has space", "colon:not-started?", "x" * 161, "..", "ümlaut"],
)
def test_invalid_thread_ids_are_rejected(thread_id):
    with pytest.raises(InvalidThreadIdError) as excinfo:
        build_thread_key(TENANT_A, thread_id)
    assert excinfo.value.code == "checkpoint_invalid_thread_id"


def test_thread_key_is_tenant_qualified_and_deterministic():
    first = build_thread_key(TENANT_A, "conv-0001")
    second = build_thread_key(UUID(TENANT_A), "conv-0001")
    other = build_thread_key(TENANT_B, "conv-0001")
    assert first == second
    assert first != other
    assert first.scoped_thread_id == second.scoped_thread_id
    assert first.scoped_thread_id != other.scoped_thread_id
    assert first.scoped_thread_id != "conv-0001"
    assert UUID(TENANT_A).hex in first.scoped_thread_id
    assert UUID(TENANT_B).hex in other.scoped_thread_id
    assert first.thread_id == "conv-0001"


class _FakeAuthorizer:
    def __init__(self) -> None:
        self.keys: list[ThreadKey] = []

    async def authorize(
        self, tenant_id, thread_id, *, request_id=None, actor_user_id=None
    ) -> ThreadKey:
        key = build_thread_key(tenant_id, thread_id)
        self.keys.append(key)
        return key


class _RecordingGraph:
    def __init__(self) -> None:
        self.configs: list[dict] = []
        self.inputs: list[dict] = []

    async def ainvoke(self, input, config, **kwargs):
        self.inputs.append(input)
        self.configs.append(config)
        return {"echo": input}

    async def aget_state(self, config):
        self.configs.append(config)
        return {"config": config}


def _create_authorized_wrapper(graph, tenant_id=TENANT_A, thread_id="conv-1"):
    authorizer = _FakeAuthorizer()

    async def invoke(config=None):
        wrapper = AuthorizedGraph(graph, authorizer=authorizer)
        return await wrapper.ainvoke(
            {"budget_minor": 100}, tenant_id=tenant_id, thread_id=thread_id, config=config
        )

    return invoke, authorizer


def test_authorized_graph_uses_only_tenant_scoped_thread_id():
    import asyncio

    graph = _RecordingGraph()
    invoke, authorizer = _create_authorized_wrapper(graph)
    result = asyncio.run(invoke())
    assert result == {"echo": {"budget_minor": 100}}
    assert len(graph.configs) == 1
    expected = build_thread_key(TENANT_A, "conv-1").scoped_thread_id
    assert graph.configs[0]["configurable"]["thread_id"] == expected
    assert graph.configs[0]["configurable"]["thread_id"] != "conv-1"
    assert authorizer.keys == [build_thread_key(TENANT_A, "conv-1")]


def test_authorized_graph_rejects_caller_supplied_thread_id_and_skips_graph():
    import asyncio

    graph = _RecordingGraph()
    invoke, _authorizer = _create_authorized_wrapper(graph)
    with pytest.raises(CheckpointAccessDeniedError):
        asyncio.run(
            invoke(config={"configurable": {"thread_id": "attacker-chosen-thread"}})
        )
    assert graph.configs == []


def test_authorized_graph_preserves_safe_config_and_requires_tenant():
    import asyncio

    graph = _RecordingGraph()
    invoke, _authorizer = _create_authorized_wrapper(graph)
    asyncio.run(invoke(config={"recursion_limit": 5, "configurable": {"tag": "x"}}))
    assert graph.configs[0]["recursion_limit"] == 5
    assert graph.configs[0]["configurable"]["tag"] == "x"
    assert "thread_id" in graph.configs[0]["configurable"]

    missing_invoke, _ = _create_authorized_wrapper(
        _RecordingGraph(), tenant_id=None, thread_id="conv-1"
    )
    with pytest.raises(MissingTenantContextError):
        asyncio.run(missing_invoke())
