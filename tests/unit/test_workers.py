from __future__ import annotations

import pytest

from app.core.config import Settings
from app.workers.jobs import operation_for_event, target_for_event
from app.workers.kafka_helpers import broker_db_index


def test_product_events_fan_out_to_two_independent_targets():
    assert target_for_event("product.updated") == ("search_docs", "milvus_vectors")
    assert target_for_event("product.deleted") == ("search_docs", "milvus_vectors")
    assert operation_for_event("product.deleted") == "delete"
    assert operation_for_event("product.updated") == "upsert"


def test_config_rejects_wrong_runner_role():
    with pytest.raises(ValueError, match="cm_job_runner"):
        Settings(job_runner_db_user="cm_app")


def test_config_rejects_cache_redis_db_for_celery_queue():
    with pytest.raises(ValueError, match="dedicated Redis DB"):
        Settings(celery_broker_url="redis://localhost:6379/0")


def test_broker_db_index_separate_from_cache():
    assert broker_db_index("redis://:pw@redis:6379/2") == 2
    assert broker_db_index("redis://redis:6379/2") == 2
