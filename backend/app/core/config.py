"""Environment-driven settings for the backend.

Secret values use :class:`SecretStr` so repr/logging never exposes them.
Only non-sensitive switches are modeled in health responses.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url


class Settings(BaseSettings):
    app_name: str = "CommerceMind API"
    app_version: str = "2.6.1"
    app_env: str = "development"
    model_mode: str = "fixture"
    allow_paid_llm: bool = False

    jwt_signing_key: SecretStr = SecretStr("")
    jwt_issuer: str = "commercemind-api"
    jwt_audience: str = "commercemind-web"
    access_token_ttl_sec: int = 900
    refresh_token_ttl_sec: int = 2_592_000
    bcrypt_rounds: int = 12
    auth_allowed_origins: str = "http://127.0.0.1:8080,http://localhost:8080"
    auth_cookie_secure: bool = True
    auth_cookie_samesite: str = "lax"

    pg_host: str = "postgres"
    pg_port: int = 5432
    postgres_db: str = "commercemind"
    pg_user: str = "cm_app"
    pg_app_password: SecretStr = SecretStr("")
    pg_migrator_user: str = "cm_migrator"
    pg_migrator_password: SecretStr = SecretStr("")

    database_url: SecretStr | None = None
    alembic_database_url: SecretStr | None = None

    db_pool_size: int = 10
    db_max_overflow: int = 2
    db_pool_timeout_sec: float = 5.0
    db_health_timeout_sec: float = 2.0

    # Dedicated LangGraph checkpoint database (cm_checkpoint). Runtime uses the
    # app role; only the independent migration script runs as the migrator role.
    checkpoint_db_host: str = "postgres"
    checkpoint_db_port: int = Field(default=5432, ge=1, le=65535)
    checkpoint_db: str = "cm_checkpoint"
    checkpoint_db_user: str = "cm_checkpoint"
    checkpoint_app_password: SecretStr = SecretStr("")
    checkpoint_migrator_user: str = "cm_checkpoint_migrator"
    checkpoint_migrator_password: SecretStr = SecretStr("")
    checkpoint_pool_min_size: int = Field(default=1, ge=1, le=4)
    checkpoint_pool_max_size: int = Field(default=4, ge=1, le=4)
    checkpoint_pool_timeout_sec: float = Field(default=5.0, gt=0)
    checkpoint_connect_timeout_sec: int = Field(default=5, ge=1, le=60)

    # Dedicated OTLP Span Writer role and bounded queue/pool. It never uses
    # the business cm_app engine; failures stay isolated from request pools.
    span_writer_host: str = "127.0.0.1"
    span_writer_port: int = Field(default=4319, ge=1, le=65535)
    span_writer_db_host: str = "postgres"
    span_writer_db_port: int = Field(default=5432, ge=1, le=65535)
    span_writer_db: str = "commercemind"
    span_writer_db_user: str = "cm_span_writer"
    span_writer_db_password: SecretStr = SecretStr("")
    span_writer_pool_min_size: int = Field(default=1, ge=1, le=4)
    span_writer_pool_max_size: int = Field(default=2, ge=1, le=4)
    span_writer_pool_timeout_sec: float = Field(default=2.0, gt=0, le=30)
    span_writer_connect_timeout_sec: int = Field(default=5, ge=1, le=60)
    span_writer_queue_size: int = Field(default=256, ge=1, le=10_000)
    span_writer_batch_size: int = Field(default=64, ge=1, le=500)
    span_writer_flush_interval_sec: float = Field(default=0.2, gt=0, le=5)
    span_writer_max_body_bytes: int = Field(
        default=2_000_000, ge=1024, le=32_000_000
    )

    # Shared async Redis cache. Failure degrades to coalesced origin loads and
    # never bypasses primary authorization, billing or idempotency.
    cache_host: str = "redis-cache"
    cache_port: int = Field(default=6379, ge=1, le=65535)
    cache_db: int = Field(default=0, ge=0, le=15)
    cache_password: SecretStr = SecretStr("")
    cache_connect_timeout_sec: float = Field(default=0.5, gt=0, le=5)
    cache_socket_timeout_sec: float = Field(default=0.5, gt=0, le=5)
    cache_pool_max_connections: int = Field(default=8, ge=1, le=32)
    cache_operation_queue_timeout_sec: float = Field(default=1.0, gt=0, le=5)
    cache_circuit_failure_threshold: int = Field(default=3, ge=1, le=20)
    cache_circuit_recovery_timeout_sec: float = Field(default=5.0, gt=0, le=60)
    cache_circuit_half_open_max_calls: int = Field(default=1, ge=1, le=4)
    cache_fallback_max_concurrency: int = Field(default=8, ge=1, le=64)
    cache_fallback_queue_timeout_sec: float = Field(default=1.0, gt=0, le=10)

    # Dedicated Outbox publisher system role. It reads committed outbox rows
    # across tenants and updates delivery bookkeeping only; never cm_app or DDL.
    outbox_db_host: str = "postgres"
    outbox_db_port: int = Field(default=5432, ge=1, le=65535)
    outbox_db: str = "commercemind"
    outbox_db_user: str = "cm_outbox_publisher"
    outbox_db_password: SecretStr = SecretStr("")
    outbox_pool_max_size: int = Field(default=2, ge=1, le=8)
    outbox_connect_timeout_sec: int = Field(default=5, ge=1, le=60)
    outbox_batch_size: int = Field(default=50, ge=1, le=500)
    outbox_lease_seconds: float = Field(default=30.0, gt=0, le=600)
    outbox_poll_interval_sec: float = Field(default=1.0, gt=0, le=60)
    outbox_retry_interval_sec: float = Field(default=2.0, gt=0, le=60)

    # Dedicated Worker/job system role and queue (Redis logical DB 2, separate
    # from cache DB 0) plus bounded lease/retry/recovery settings.
    job_runner_db_user: str = "cm_job_runner"
    job_runner_db_password: SecretStr = SecretStr("")
    job_runner_pool_size: int = Field(default=2, ge=1, le=8)
    job_connect_timeout_sec: float = Field(default=5.0, gt=0, le=60)
    job_lease_seconds: float = Field(default=15.0, gt=0, le=600)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_retry_backoff_sec: float = Field(default=1.0, gt=0, le=60)
    celery_broker_url: SecretStr = SecretStr("redis://redis-cache:6379/2")
    celery_result_backend: str = "rpc://"
    celery_task_always_eager: bool = False
    # BGE-M3 GPU model service and Milvus vector store (separate GPU process).
    embed_service_url: str = "http://127.0.0.1:8091"
    embed_model: str = "BAAI/bge-m3"
    embed_model_path: str = "embedding/bge-m3"
    embed_dim: int = Field(default=1024, ge=1, le=4096)
    embed_batch: int = Field(default=8, ge=1, le=64)
    embed_max_length: int = Field(default=512, ge=16, le=2048)
    embed_timeout_sec: float = Field(default=5.0, gt=0, le=60)
    embed_probe_timeout_sec: float = Field(default=2.0, gt=0, le=30)
    milvus_uri: str = "http://milvus:19530"
    milvus_token: SecretStr = SecretStr("")
    milvus_collection: str = "cm_product_vectors_v1"
    milvus_timeout_sec: float = Field(default=2.0, gt=0, le=30)
    milvus_search_limit: int = Field(default=50, ge=1, le=200)

    # Knowledge documents: originals in MinIO (cm-documents), chunks in
    # PostgreSQL, knowledge ES index and a separate Milvus collection.
    docs_s3_endpoint: str = "http://minio:9000"
    docs_s3_access_key: str = "cm-docs"
    docs_s3_secret_key: SecretStr = SecretStr("")
    docs_s3_bucket: str = "cm-documents"
    docs_s3_timeout_sec: float = Field(default=2.0, gt=0, le=30)
    knowledge_search_index: str = "cm-knowledge-v1"
    knowledge_milvus_collection: str = "cm_knowledge_vectors_v1"
    knowledge_chunk_tokens: int = Field(default=450, ge=100, le=480)
    knowledge_chunk_overlap: int = Field(default=60, ge=0, le=200)
    knowledge_max_document_bytes: int = Field(
        default=1_000_000, ge=1024, le=5_000_000
    )
    knowledge_verify_limit: int = Field(default=30, ge=1, le=50)
    knowledge_target_limit: int = Field(default=5, ge=1, le=20)
    # Public exact FAQ cache and feature switches. Semantic FAQ is explicitly
    # unsupported in V2.6.1; long-term memory is disabled by default and its
    # payloads are dropped from replayed contexts until M8-01 enables them.
    enable_semantic_faq: bool = False
    enable_long_memory: bool = False
    faq_cache_ttl_sec: int = Field(default=600, ge=1, le=600)

    # On-demand Neo4j compatibility graph and hybrid retrieval budgets.
    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("")
    neo4j_timeout_sec: float = Field(default=2.0, gt=0, le=30)
    retrieval_route_timeout_sec: float = Field(default=1.5, gt=0, le=30)
    retrieval_candidate_limit: int = Field(default=50, ge=1, le=50)
    retrieval_verify_limit: int = Field(default=30, ge=1, le=30)
    retrieval_target_limit: int = Field(default=5, ge=1, le=50)

    # Optional reranker: disabled by default; when enabled, top verified
    # candidates are reranked with timeout/OOM fallback to the RRF order.
    enable_rerank: bool = False
    rerank_service_url: str = "http://127.0.0.1:8092"
    rerank_model: str = "BAAI/bge-reranker-large"
    rerank_timeout_sec: float = Field(default=1.0, gt=0, le=10)
    rerank_probe_timeout_sec: float = Field(default=1.0, gt=0, le=10)
    rerank_top_n: int = Field(default=10, ge=1, le=10)

    # Host memory-pressure protection for background evaluation and imports.
    resource_guard_enabled: bool = True
    resource_available_floor_mb: int = Field(default=2048, ge=64, le=1_000_000)
    resource_sustained_samples: int = Field(default=3, ge=1, le=100)
    resource_recovery_samples: int = Field(default=2, ge=1, le=100)
    resource_swap_growth_mb: int = Field(default=512, ge=1, le=10_000_000)
    resource_import_max_rows: int = Field(default=500, ge=1, le=100_000)
    resource_import_pressure_rows: int = Field(default=50, ge=1, le=100_000)

    # Model gateway concurrency/paid-call switches. Defaults stay fixture and
    # paid calls disabled; API keys are optional and never logged.
    llm_global_limit: int = Field(default=4, ge=1, le=64)
    llm_tenant_limit: int = Field(default=2, ge=1, le=64)
    llm_user_limit: int = Field(default=1, ge=1, le=16)
    llm_api_key: SecretStr = SecretStr("")
    llm_fallback_api_key: SecretStr = SecretStr("")

    # Bounded guide tool loop limits (per turn) and per-call token limits.
    turn_max_input_tokens: int = Field(default=16000, ge=256, le=200000)
    turn_max_output_tokens: int = Field(default=4096, ge=64, le=100000)
    turn_max_llm_calls: int = Field(default=6, ge=1, le=20)
    turn_max_tool_calls: int = Field(default=8, ge=1, le=50)
    turn_max_retrieval_calls: int = Field(default=3, ge=1, le=20)
    turn_max_react_steps: int = Field(default=4, ge=1, le=20)
    turn_deadline_sec: float = Field(default=35.0, gt=0, le=300)
    model_call_max_input_tokens: int = Field(default=8192, ge=128, le=200000)
    model_call_max_output_tokens: int = Field(default=1024, ge=32, le=100000)
    turn_model_budget_minor: int = Field(default=120, ge=0, le=100000)

    # Elasticsearch product search (restricted cm_search role, cm-* index).
    es_url: str = "http://elasticsearch:9200"
    es_app_user: str = "cm_search"
    es_app_password: SecretStr = SecretStr("")
    search_index: str = "cm-products-v1"
    search_timeout_sec: float = Field(default=1.5, gt=0, le=10)
    search_max_candidates: int = Field(default=30, ge=1, le=50)
    search_max_results: int = Field(default=5, ge=1, le=50)
    search_enabled: bool = True
    search_candidate_cache_ttl_sec: int = Field(default=180, ge=1, le=180)
    search_vector_cache_max_sessions: int = Field(default=256, ge=1, le=256)
    search_vector_cache_ttl_sec: int = Field(default=600, ge=1, le=600)
    index_real_targets: bool = False

    # Kafka event bus (business topics are bootstrapped by infra kafka-init).
    kafka_bootstrap_servers: str = "kafka:9092"
    kafka_client_id: str = "commercemind-api"
    kafka_request_timeout_ms: int = Field(default=5000, ge=100, le=120_000)
    kafka_metadata_max_age_ms: int = Field(default=30_000, ge=1_000, le=600_000)
    kafka_send_timeout_sec: float = Field(default=5.0, gt=0, le=60)
    kafka_consumer_poll_timeout_ms: int = Field(default=500, ge=0, le=60_000)
    kafka_consumer_max_messages: int = Field(default=100, ge=1, le=1_000)
    kafka_consumer_auto_offset_reset: str = "earliest"

    # OpenTelemetry SDK -> Collector -> Span Writer. Disabled by default so
    # unit tests never attempt network export.
    telemetry_enabled: bool = False
    otel_exporter_otlp_endpoint: str = "http://127.0.0.1:4318"
    otel_service_name: str = "commercemind-api"
    otel_exporter_timeout_sec: float = Field(default=2.0, gt=0, le=30)

    # Legacy aliases kept for application compatibility. Conflicts with the
    # primary CHECKPOINT_* variables refuse startup without printing values.
    checkpoint_db_name: str | None = None
    checkpoint_db_password: SecretStr | None = None
    checkpoint_app_user: str | None = None

    model_config = SettingsConfigDict(
        env_file=None,
        case_sensitive=False,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _resolve_checkpoint_aliases(self) -> "Settings":
        fields = self.model_fields_set
        if self.checkpoint_db_name:
            if self.checkpoint_db_name != self.checkpoint_db:
                if "checkpoint_db" in fields:
                    raise ValueError(
                        "CHECKPOINT_DB conflicts with legacy CHECKPOINT_DB_NAME"
                    )
                self.checkpoint_db = self.checkpoint_db_name
        if self.checkpoint_app_user:
            if self.checkpoint_app_user != self.checkpoint_db_user:
                if "checkpoint_db_user" in fields:
                    raise ValueError(
                        "CHECKPOINT_DB_USER conflicts with legacy CHECKPOINT_APP_USER"
                    )
                self.checkpoint_db_user = self.checkpoint_app_user
        legacy_password = (
            self.checkpoint_db_password.get_secret_value()
            if self.checkpoint_db_password is not None
            else ""
        )
        app_password = self.checkpoint_app_password.get_secret_value()
        if legacy_password:
            if app_password and app_password != legacy_password:
                raise ValueError(
                    "CHECKPOINT_APP_PASSWORD conflicts with legacy CHECKPOINT_DB_PASSWORD"
                )
            self.checkpoint_app_password = SecretStr(legacy_password)
        if self.checkpoint_pool_min_size > self.checkpoint_pool_max_size:
            raise ValueError(
                "CHECKPOINT_POOL_MIN_SIZE must not exceed CHECKPOINT_POOL_MAX_SIZE"
            )
        if self.checkpoint_db_user == self.checkpoint_migrator_user:
            raise ValueError(
                "CHECKPOINT_DB_USER must differ from CHECKPOINT_MIGRATOR_USER"
            )
        if self.span_writer_pool_min_size > self.span_writer_pool_max_size:
            raise ValueError(
                "SPAN_WRITER_POOL_MIN_SIZE must not exceed SPAN_WRITER_POOL_MAX_SIZE"
            )
        if self.span_writer_db_user == self.pg_user:
            raise ValueError("SPAN_WRITER_DB_USER must differ from PG_USER")
        if self.outbox_db_user in {self.pg_user, self.pg_migrator_user}:
            raise ValueError(
                "OUTBOX_DB_USER must differ from PG_USER and PG_MIGRATOR_USER"
            )
        if not (self.neo4j_uri.startswith("bolt://") or self.neo4j_uri.startswith("neo4j://") or self.neo4j_uri.startswith("bolt+s://")):
            raise ValueError("NEO4J_URI must use bolt/neo4j scheme")
        if self.retrieval_target_limit > self.retrieval_verify_limit or self.retrieval_verify_limit > self.retrieval_candidate_limit:
            raise ValueError("retrieval limits must satisfy candidate >= verify >= target")
        if not (self.rerank_service_url.startswith("http://") or self.rerank_service_url.startswith("https://")):
            raise ValueError("RERANK_SERVICE_URL must be http(s)")
        if self.resource_import_pressure_rows > self.resource_import_max_rows:
            raise ValueError("RESOURCE_IMPORT_PRESSURE_ROWS must not exceed RESOURCE_IMPORT_MAX_ROWS")
        if self.embed_dim != 1024:
            raise ValueError("EMBED_DIM must be 1024 for BGE-M3 dense vectors")
        if not self.milvus_collection.replace("_", "").isalnum() or self.milvus_collection[0].isdigit():
            raise ValueError("MILVUS_COLLECTION must be an identifier")
        if not (self.embed_service_url.startswith("http://") or self.embed_service_url.startswith("https://")):
            raise ValueError("EMBED_SERVICE_URL must be http(s)")
        if not (self.milvus_uri.startswith("http://") or self.milvus_uri.startswith("https://")):
            raise ValueError("MILVUS_URI must be http(s)")
        if self.model_mode not in {"fixture", "live"}:
            raise ValueError("MODEL_MODE must be fixture or live")
        if not (self.llm_global_limit >= self.llm_tenant_limit >= self.llm_user_limit):
            raise ValueError("LLM limits must satisfy global >= tenant >= user")
        if self.model_call_max_input_tokens > self.turn_max_input_tokens:
            raise ValueError("MODEL_CALL_MAX_INPUT_TOKENS must not exceed TURN_MAX_INPUT_TOKENS")
        if self.model_call_max_output_tokens > self.turn_max_output_tokens:
            raise ValueError("MODEL_CALL_MAX_OUTPUT_TOKENS must not exceed TURN_MAX_OUTPUT_TOKENS")
        if self.es_app_user == "elastic":
            raise ValueError("ES_APP_USER must be the restricted search role, not elastic")
        if not isinstance(self.search_index, str) or not self.search_index.startswith("cm-") or not all(c.islower() or c.isdigit() or c == "-" for c in self.search_index):
            raise ValueError("SEARCH_INDEX must be a lowercase cm-* index name")
        if not isinstance(self.knowledge_search_index, str) or not self.knowledge_search_index.startswith("cm-") or not all(c.islower() or c.isdigit() or c == "-" for c in self.knowledge_search_index):
            raise ValueError("KNOWLEDGE_SEARCH_INDEX must be a lowercase cm-* index name")
        if self.knowledge_search_index == self.search_index:
            raise ValueError("KNOWLEDGE_SEARCH_INDEX must differ from SEARCH_INDEX")
        if not self.knowledge_milvus_collection or not self.knowledge_milvus_collection.replace("_", "").isalnum() or self.knowledge_milvus_collection[0].isdigit():
            raise ValueError("KNOWLEDGE_MILVUS_COLLECTION must be an identifier")
        if self.knowledge_milvus_collection == self.milvus_collection:
            raise ValueError("KNOWLEDGE_MILVUS_COLLECTION must differ from MILVUS_COLLECTION")
        if self.knowledge_chunk_overlap >= self.knowledge_chunk_tokens:
            raise ValueError("KNOWLEDGE_CHUNK_OVERLAP must be smaller than KNOWLEDGE_CHUNK_TOKENS")
        if self.knowledge_target_limit > self.knowledge_verify_limit:
            raise ValueError("KNOWLEDGE_TARGET_LIMIT must not exceed KNOWLEDGE_VERIFY_LIMIT")
        if self.enable_semantic_faq:
            raise ValueError(
                "ENABLE_SEMANTIC_FAQ is not supported; only exact public FAQ is available"
            )
        if self.faq_cache_ttl_sec > 600:
            raise ValueError("FAQ_CACHE_TTL_SEC must not exceed 600 seconds")
        if not self.docs_s3_bucket.startswith("cm-") or not self.docs_s3_bucket.replace("-", "").isalnum():
            raise ValueError("DOCS_S3_BUCKET must be a cm-* bucket name")
        if not (self.docs_s3_endpoint.startswith("http://") or self.docs_s3_endpoint.startswith("https://")):
            raise ValueError("DOCS_S3_ENDPOINT must be http(s)")
        if self.es_url not in ("http://elasticsearch:9200",) and not (self.es_url.startswith("http://") or self.es_url.startswith("https://")):
            raise ValueError("ES_URL must be http(s)")
        if self.job_runner_db_user != "cm_job_runner":
            raise ValueError("JOB_RUNNER_DB_USER must be cm_job_runner")
        if self.celery_broker_url.get_secret_value().startswith("redis"):
            # Queue must not share the cache's logical database.
            from urllib.parse import urlparse
            parsed = urlparse(self.celery_broker_url.get_secret_value())
            if parsed.path.strip("/") in {"", "0"}:
                raise ValueError("CELERY_BROKER_URL must use a dedicated Redis DB")
        if not self.kafka_bootstrap_list():
            raise ValueError("KAFKA_BOOTSTRAP_SERVERS must contain at least one broker")
        if self.kafka_consumer_auto_offset_reset not in {"earliest", "latest"}:
            raise ValueError(
                "KAFKA_CONSUMER_AUTO_OFFSET_RESET must be earliest or latest"
            )
        if self.cache_circuit_half_open_max_calls > self.cache_pool_max_connections:
            raise ValueError(
                "CACHE_CIRCUIT_HALF_OPEN_MAX_CALLS must not exceed CACHE_POOL_MAX_CONNECTIONS"
            )
        return self

    def sqlalchemy_url(self) -> URL:
        """Runtime application connection URL (cm_app by default)."""
        if self.database_url is not None and self.database_url.get_secret_value():
            return make_url(self.database_url.get_secret_value())
        return URL.create(
            "postgresql+asyncpg",
            username=self.pg_user,
            password=self.pg_app_password.get_secret_value() or None,
            host=self.pg_host,
            port=self.pg_port,
            database=self.postgres_db,
        )

    def migration_url(self) -> URL:
        """Migration connection URL (cm_migrator by default)."""
        if self.alembic_database_url is not None and self.alembic_database_url.get_secret_value():
            return make_url(self.alembic_database_url.get_secret_value())
        return URL.create(
            "postgresql+asyncpg",
            username=self.pg_migrator_user,
            password=self.pg_migrator_password.get_secret_value() or None,
            host=self.pg_host,
            port=self.pg_port,
            database=self.postgres_db,
        )

    def checkpoint_app_conninfo(self) -> str:
        """psycopg conninfo for the checkpoint runtime role.

        Never log or serialize the returned string: it contains the password.
        """
        password = self.checkpoint_app_password.get_secret_value()
        if not password:
            raise ValueError("CHECKPOINT_APP_PASSWORD is not configured")
        return _checkpoint_conninfo(
            host=self.checkpoint_db_host,
            port=self.checkpoint_db_port,
            dbname=self.checkpoint_db,
            user=self.checkpoint_db_user,
            password=password,
        )

    def checkpoint_migrator_conninfo(self) -> str:
        """psycopg conninfo for the independent checkpoint migration role."""
        password = self.checkpoint_migrator_password.get_secret_value()
        if not password:
            raise ValueError("CHECKPOINT_MIGRATOR_PASSWORD is not configured")
        return _checkpoint_conninfo(
            host=self.checkpoint_db_host,
            port=self.checkpoint_db_port,
            dbname=self.checkpoint_db,
            user=self.checkpoint_migrator_user,
            password=password,
        )

    def span_writer_conninfo(self) -> str:
        """psycopg conninfo for the dedicated Span Writer role.

        Never log or serialize the returned string: it contains the password.
        """
        password = self.span_writer_db_password.get_secret_value()
        if not password:
            raise ValueError("SPAN_WRITER_DB_PASSWORD is not configured")
        return _checkpoint_conninfo(
            host=self.span_writer_db_host,
            port=self.span_writer_db_port,
            dbname=self.span_writer_db,
            user=self.span_writer_db_user,
            password=password,
        )

    def job_runner_sqlalchemy_url(self) -> URL:
        """Async SQLAlchemy URL for the dedicated Worker system role."""
        password = self.job_runner_db_password.get_secret_value()
        if not password:
            raise ValueError("JOB_RUNNER_DB_PASSWORD is not configured")
        return URL.create(
            "postgresql+asyncpg",
            username=self.job_runner_db_user,
            password=password,
            host=self.pg_host,
            port=self.pg_port,
            database=self.postgres_db,
        )

    def outbox_sqlalchemy_url(self) -> URL:
        """Async SQLAlchemy URL for the dedicated Outbox publisher role.

        Never log or serialize the returned URL: it contains the password.
        """
        password = self.outbox_db_password.get_secret_value()
        if not password:
            raise ValueError("OUTBOX_DB_PASSWORD is not configured")
        return URL.create(
            "postgresql+asyncpg",
            username=self.outbox_db_user,
            password=password,
            host=self.outbox_db_host,
            port=self.outbox_db_port,
            database=self.outbox_db,
        )

    def kafka_bootstrap_list(self) -> list[str]:
        return [
            part.strip()
            for part in self.kafka_bootstrap_servers.split(",")
            if part.strip()
        ]

    def allowed_origins(self) -> frozenset[str]:
        """Trusted browser origins for cookie-authenticated auth endpoints."""
        return frozenset(
            part.strip().rstrip("/")
            for part in self.auth_allowed_origins.split(",")
            if part.strip()
        )


def _checkpoint_conninfo(
    *, host: str, port: int, dbname: str, user: str, password: str
) -> str:
    from psycopg.conninfo import make_conninfo

    return make_conninfo(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
