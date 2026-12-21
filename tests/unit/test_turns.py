from __future__ import annotations

from uuid import UUID

import pytest

from app.services.turns import (
    CheckpointStateInvalidError,
    TurnExecutionError,
    TurnInputError,
    compute_request_digest,
    normalize_turn_request,
    parse_final_state,
)

RUN_ID = "33333333-3333-4333-8333-333333333333"
BATCH_ID = "44444444-4444-4444-8444-444444444444"
GOAL_ID = "55555555-5555-4555-8555-555555555555"


def test_digest_is_stable_and_covers_text_and_reference():
    first = compute_request_digest("预算6000", None)
    second = compute_request_digest("预算6000", None)
    assert first == second
    assert len(first) == 64
    assert int(first, 16) >= 0
    assert compute_request_digest("预算6000", None) != compute_request_digest("预算5000", None)
    assert compute_request_digest("预算6000", None) != compute_request_digest(
        "预算6000", BATCH_ID
    )
    assert compute_request_digest("预算6000", BATCH_ID) == compute_request_digest(
        "预算6000", UUID(BATCH_ID)
    )
    assert compute_request_digest("中文 ✓", None) != compute_request_digest("中文", None)


def test_client_message_id_is_dedupe_key_not_request_digest():
    first = normalize_turn_request(client_message_id="m1", text="same")
    second = normalize_turn_request(client_message_id="m2", text="same")
    assert first.digest == second.digest
    assert first.client_message_id != second.client_message_id


def test_normalize_valid_request_without_reference():
    request = normalize_turn_request(client_message_id="m1", text="你好")
    assert request.client_message_id == "m1"
    assert request.text == "你好"
    assert request.reference_batch_id is None
    assert request.digest == compute_request_digest("你好", None)


def test_normalize_valid_request_with_reference_batch():
    request = normalize_turn_request(
        client_message_id="msg_1.a-b:c",
        text="第二款呢",
        reference_batch_id=BATCH_ID,
    )
    assert request.reference_batch_id == UUID(BATCH_ID)
    assert request.digest == compute_request_digest("第二款呢", BATCH_ID)
    assert isinstance(request.reference_batch_id, UUID)


@pytest.mark.parametrize(
    "client_message_id",
    ["", " ", "has space", "slash/id", "m" * 129, None, 123],
)
def test_normalize_rejects_invalid_client_message_id(client_message_id):
    with pytest.raises(TurnInputError):
        normalize_turn_request(client_message_id=client_message_id, text="hello")


@pytest.mark.parametrize(
    "text",
    ["", "   ", "\t\n", "bad\x00text", "x" * 8001, None],
)
def test_normalize_rejects_invalid_text(text):
    with pytest.raises(TurnInputError):
        normalize_turn_request(client_message_id="m1", text=text)


def test_normalize_rejects_invalid_reference_batch_id():
    with pytest.raises(TurnInputError):
        normalize_turn_request(
            client_message_id="m1", text="hello", reference_batch_id="not-a-uuid"
        )


def test_normalize_accepts_eight_thousand_characters():
    request = normalize_turn_request(client_message_id="m1", text="x" * 8000)
    assert len(request.text) == 8000


def test_parse_final_state_accepts_minimal_text_reply():
    output = parse_final_state(
        {
            "final_ready": True,
            "run_id": RUN_ID,
            "execution_version": 3,
            "reply_text": "普通澄清",
        },
        expected_run_id=RUN_ID,
        expected_checkpoint_version=3,
    )
    assert output.reply_text == "普通澄清"
    assert output.batch_id is None
    assert output.batch_items == []
    assert output.goal_id is None
    assert output.degraded is False


def test_parse_final_state_accepts_batch_and_goal_snapshot():
    items = [{"sku_id": "P02", "price_minor": 579900, "currency": "CNY"}]
    output = parse_final_state(
        {
            "final_ready": True,
            "run_id": RUN_ID,
            "execution_version": 2,
            "reply_text": "给你两款",
            "planned_batch_id": BATCH_ID,
            "batch_items": items,
            "goal_id": GOAL_ID,
            "degraded": True,
        },
        expected_run_id=RUN_ID,
        expected_checkpoint_version=2,
    )
    assert output.batch_id == UUID(BATCH_ID)
    assert output.batch_items == items
    assert output.goal_id == UUID(GOAL_ID)
    assert output.degraded is True


def test_parse_final_state_copies_batch_items():
    items = [{"sku_id": "P01", "price_minor": 100}]
    state = {
        "final_ready": True,
        "run_id": RUN_ID,
        "execution_version": 1,
        "reply_text": "ok",
        "planned_batch_id": BATCH_ID,
        "batch_items": items,
    }
    output = parse_final_state(state)
    items[0]["price_minor"] = 999
    assert output.batch_items[0]["price_minor"] == 100


@pytest.mark.parametrize("state", [None, {}, {"final_ready": False}, "not-a-map"])
def test_parse_final_state_rejects_non_final_or_missing_state(state):
    with pytest.raises(CheckpointStateInvalidError):
        parse_final_state(state)


def _final_state(**overrides):
    state = {
        "final_ready": True,
        "run_id": RUN_ID,
        "execution_version": 4,
        "reply_text": "ok",
    }
    state.update(overrides)
    return state


def test_parse_final_state_rejects_run_marker_mismatch():
    with pytest.raises(CheckpointStateInvalidError) as excinfo:
        parse_final_state(
            _final_state(), expected_run_id="66666666-6666-4666-8666-666666666666"
        )
    assert "run marker" in str(excinfo.value)
    with pytest.raises(CheckpointStateInvalidError):
        parse_final_state(_final_state(run_id=None))


@pytest.mark.parametrize("version", [3, 5, "4", True, None, 4.0])
def test_parse_final_state_rejects_checkpoint_version_mismatch(version):
    with pytest.raises(CheckpointStateInvalidError):
        parse_final_state(
            _final_state(execution_version=version),
            expected_checkpoint_version=4,
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"reply_text": ""},
        {"reply_text": "   "},
        {"reply_text": "x" * 16001},
        {"reply_text": None},
        {"reply_text": "bad\x00reply"},
        {"planned_batch_id": "not-a-uuid"},
        {"goal_id": "not-a-uuid"},
        {"batch_items": "not-a-list"},
        {"batch_items": [1]},
        {"batch_items": [{"bad": object()}]},
        {"batch_items": [{"value": float("nan")}]},
        {"batch_items": [{"sku_id": "P01"}]},
        {"degraded": "yes"},
        {"degraded": 1},
    ],
)
def test_parse_final_state_rejects_invalid_output_fields(overrides):
    with pytest.raises(CheckpointStateInvalidError):
        parse_final_state(_final_state(**overrides))


def test_parse_final_state_allows_empty_batch_with_batch_id():
    output = parse_final_state(
        _final_state(planned_batch_id=BATCH_ID, batch_items=[])
    )
    assert output.batch_id == UUID(BATCH_ID)
    assert output.batch_items == []


def test_turn_error_codes_are_stable():
    error = TurnExecutionError()
    assert error.code == "TURN_EXECUTION_FAILED"
    assert error.http_status == 503
    assert str(error) == "TURN_EXECUTION_FAILED"
    assert TurnInputError( code="X").code == "X"
