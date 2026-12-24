"""FastAPI application factory for CommerceMind V2.6.1."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
import logging

from fastapi.responses import JSONResponse

from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.errors import install_error_handlers
from app.agent import (
    FixtureGuideProvider,
    GatewayGuideModelClient,
    ToolLoopLimits,
    build_guide_graph,
    open_checkpoint_runtime,
)
from app.commerce import CatalogService, ProductBatchService, ProductDetailCache
from app.core.config import Settings, get_settings
from app.model_gateway import LocalConcurrencyGate, ModelGateway, ModelLedger
from app.knowledge import (
    KnowledgeIndexer,
    KnowledgeRetrievalService,
    KnowledgeService,
    PublicFAQService,
    S3DocumentStore,
)
from app.observability import ApiTelemetry
from app.rag import (
    EmbeddingGuard,
    HttpReranker,
    HybridSearchService,
    MilvusVectorStore,
    Neo4jGraphStore,
    QueryVectorCache,
    RemoteEmbeddingClient,
    RerankGuard,
    ResourceGuard,
)
from app.search import (
    ElasticKnowledgeSearch,
    ElasticProductSearch,
    ScopeVersionTracker,
    SearchCandidateCache,
)
from app.iam import (
    AuthService,
    CsrfTokenService,
    JwtTokenService,
    TokenConfigurationError,
)
from app.infrastructure.cache import AsyncRedisCache
from app.infrastructure.db import (
    check_database_ready,
    create_db_engine,
    create_session_factory,
)
from app.services import ChatStreamManager, TurnService

logger = logging.getLogger(__name__)

_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API application without connecting to external services."""
    active_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = create_db_engine(active_settings)
        session_factory = create_session_factory(engine)
        app.state.db_engine = engine
        app.state.db_session_factory = session_factory
        app.state.settings = active_settings
        app.state.auth_service = None
        app.state.csrf_service = None
        app.state.token_service = None
        app.state.checkpoint_runtime = None
        app.state.turn_service = None
        app.state.chat_stream_manager = None
        app.state.batch_service = None
        try:
            token_service = JwtTokenService.from_settings(active_settings)
            csrf_service = CsrfTokenService(active_settings.jwt_signing_key)
            app.state.token_service = token_service
            app.state.csrf_service = csrf_service
            app.state.auth_service = AuthService(
                session_factory=session_factory,
                token_service=token_service,
                refresh_ttl_seconds=active_settings.refresh_token_ttl_sec,
                password_rounds=active_settings.bcrypt_rounds,
            )
        except TokenConfigurationError:
            # Health/live stays available; auth endpoints return 503 until configured.
            app.state.auth_service = None
            app.state.csrf_service = None
            app.state.token_service = None
        app.state.telemetry = ApiTelemetry(active_settings)
        app.state.cache = AsyncRedisCache.from_settings(active_settings)
        app.state.product_detail_cache = ProductDetailCache(
            session_factory,
            app.state.cache,
            env=active_settings.app_env,
        )
        app.state.product_search = ElasticProductSearch.from_settings(active_settings)
        app.state.embedding_client = RemoteEmbeddingClient.from_settings(active_settings)
        app.state.embedding_guard = EmbeddingGuard(
            app.state.embedding_client,
            batch_size=active_settings.embed_batch,
            probe_timeout_sec=active_settings.embed_probe_timeout_sec,
        )
        app.state.vector_store = MilvusVectorStore.from_settings(active_settings)
        app.state.knowledge_vector_store = MilvusVectorStore(
            uri=active_settings.milvus_uri,
            collection=active_settings.knowledge_milvus_collection,
            token=active_settings.milvus_token.get_secret_value(),
            timeout_sec=active_settings.milvus_timeout_sec,
            dim=active_settings.embed_dim,
        )
        app.state.graph_store = Neo4jGraphStore.from_settings(active_settings)
        try:
            app.state.document_store = S3DocumentStore.from_settings(active_settings)
        except ValueError:
            app.state.document_store = None
        app.state.knowledge_search = ElasticKnowledgeSearch.from_settings(active_settings)
        app.state.knowledge_service = KnowledgeService(
            session_factory,
            app.state.document_store,
            chunk_max_tokens=active_settings.knowledge_chunk_tokens,
            chunk_overlap_tokens=active_settings.knowledge_chunk_overlap,
            max_document_bytes=active_settings.knowledge_max_document_bytes,
        )
        app.state.knowledge_indexer = KnowledgeIndexer(
            knowledge=app.state.knowledge_service,
            es_search=app.state.knowledge_search,
            embedding_guard=app.state.embedding_guard,
            vector_store=app.state.knowledge_vector_store,
        )
        app.state.knowledge_retrieval = KnowledgeRetrievalService(
            knowledge=app.state.knowledge_service,
            es_search=app.state.knowledge_search,
            embedding_guard=app.state.embedding_guard,
            vector_store=app.state.knowledge_vector_store,
            route_timeout_sec=active_settings.retrieval_route_timeout_sec,
            candidate_limit=active_settings.retrieval_candidate_limit,
            verify_limit=active_settings.knowledge_verify_limit,
            target_limit=active_settings.knowledge_target_limit,
        )
        app.state.public_faq = PublicFAQService(
            knowledge=app.state.knowledge_service,
            cache=app.state.cache,
            env=active_settings.app_env,
            ttl_seconds=active_settings.faq_cache_ttl_sec,
        )
        app.state.query_vector_cache = QueryVectorCache(
            max_sessions=active_settings.search_vector_cache_max_sessions,
            ttl_seconds=active_settings.search_vector_cache_ttl_sec,
        )
        app.state.scope_readiness = ScopeVersionTracker(session_factory)
        app.state.candidate_cache = SearchCandidateCache(
            app.state.cache,
            env=active_settings.app_env,
            ttl_seconds=active_settings.search_candidate_cache_ttl_sec,
        )
        resource_guard = (
            ResourceGuard(
                available_floor_mb=active_settings.resource_available_floor_mb,
                sustained_samples=active_settings.resource_sustained_samples,
                recovery_samples=active_settings.resource_recovery_samples,
                swap_growth_mb=active_settings.resource_swap_growth_mb,
                max_import_rows=active_settings.resource_import_max_rows,
                pressure_import_rows=active_settings.resource_import_pressure_rows,
            )
            if active_settings.resource_guard_enabled
            else None
        )
        app.state.resource_guard = resource_guard
        guide_reranker = None
        if active_settings.enable_rerank:
            rerank_adapter = HttpReranker.from_settings(active_settings)
            guide_reranker = RerankGuard(
                rerank_adapter,
                timeout_sec=active_settings.rerank_timeout_sec,
                probe_timeout_sec=active_settings.rerank_probe_timeout_sec,
                top_n=active_settings.rerank_top_n,
                enabled=True,
                resource_guard=resource_guard,
                on_oom=app.state.embedding_guard.note_failure,
            )
        app.state.reranker = guide_reranker
        app.state.hybrid_search = HybridSearchService(
            catalog=CatalogService(session_factory, resource_guard=resource_guard),
            es_search=app.state.product_search,
            embedding_guard=app.state.embedding_guard,
            vector_store=app.state.vector_store,
            graph_store=app.state.graph_store,
            route_timeout_sec=active_settings.retrieval_route_timeout_sec,
            candidate_limit=active_settings.retrieval_candidate_limit,
            verify_limit=active_settings.retrieval_verify_limit,
            target_limit=active_settings.retrieval_target_limit,
            vector_cache=app.state.query_vector_cache,
            candidate_cache=app.state.candidate_cache,
            readiness=app.state.scope_readiness,
            reranker=guide_reranker,
            embedding_model=active_settings.embed_model,
            index_name=active_settings.search_index,
            vector_collection=active_settings.milvus_collection,
        )
        try:
            checkpoint_runtime = await open_checkpoint_runtime(active_settings)
            app.state.checkpoint_runtime = checkpoint_runtime
            guide_model_client = None
            if active_settings.model_mode == "fixture":
                ledger = ModelLedger(session_factory)
                gateway = ModelGateway(
                    ledger,
                    gate=LocalConcurrencyGate(
                        global_limit=active_settings.llm_global_limit,
                        tenant_limit=active_settings.llm_tenant_limit,
                        user_limit=active_settings.llm_user_limit,
                    ),
                    model_mode=active_settings.model_mode,
                    allow_paid_llm=active_settings.allow_paid_llm,
                )
                guide_model_client = GatewayGuideModelClient(
                    ledger,
                    gateway,
                    FixtureGuideProvider(),
                    None,
                    budget_minor=active_settings.turn_model_budget_minor,
                )
                app.state.model_ledger = ledger
                app.state.model_gateway = gateway
            app.state.guide_model_client = guide_model_client
            guide_graph = build_guide_graph(
                checkpoint_runtime.saver,
                session_factory,
                model_client=guide_model_client,
                tool_limits=ToolLoopLimits(
                    max_react_steps=active_settings.turn_max_react_steps,
                    max_model_calls=active_settings.turn_max_llm_calls,
                    max_tool_calls=active_settings.turn_max_tool_calls,
                    max_retrieval_calls=active_settings.turn_max_retrieval_calls,
                    turn_max_input_tokens=active_settings.turn_max_input_tokens,
                    turn_max_output_tokens=active_settings.turn_max_output_tokens,
                    model_input_tokens=active_settings.model_call_max_input_tokens,
                    model_output_tokens=active_settings.model_call_max_output_tokens,
                    deadline_sec=active_settings.turn_deadline_sec,
                ),
                hybrid_search=app.state.hybrid_search,
                knowledge_retrieval=app.state.knowledge_retrieval,
                knowledge_service=app.state.knowledge_service,
                faq_service=app.state.public_faq,
                long_memory_enabled=active_settings.enable_long_memory,
            )
            turn_service = TurnService(
                session_factory=session_factory,
                checkpoint_runtime=checkpoint_runtime,
                graph=guide_graph,
                owner_id=f"api-{uuid4().hex}",
            )
            app.state.turn_service = turn_service
            app.state.batch_service = ProductBatchService(session_factory)
            app.state.chat_stream_manager = ChatStreamManager(turn_service)
        except Exception as exc:  # noqa: BLE001 - keep live/ready independent
            # Chat endpoints return 503 while checkpoint/graph is not configured.
            logger.warning(
                "chat graph unavailable at startup: %s", type(exc).__name__
            )
            app.state.checkpoint_runtime = None
            app.state.turn_service = None
            app.state.chat_stream_manager = None
            app.state.batch_service = None
        try:
            yield
        finally:
            manager = getattr(app.state, "chat_stream_manager", None)
            if manager is not None:
                await manager.aclose()
            runtime = getattr(app.state, "checkpoint_runtime", None)
            if runtime is not None:
                await runtime.aclose()
            telemetry = getattr(app.state, "telemetry", None)
            if telemetry is not None:
                telemetry.shutdown()
            search = getattr(app.state, "product_search", None)
            if search is not None:
                await search.aclose()
            knowledge_search = getattr(app.state, "knowledge_search", None)
            if knowledge_search is not None:
                await knowledge_search.aclose()
            vector_store = getattr(app.state, "vector_store", None)
            if vector_store is not None:
                await vector_store.close()
            knowledge_vector_store = getattr(app.state, "knowledge_vector_store", None)
            if knowledge_vector_store is not None:
                await knowledge_vector_store.close()
            document_store = getattr(app.state, "document_store", None)
            if document_store is not None:
                await document_store.aclose()
            reranker = getattr(app.state, "reranker", None)
            if reranker is not None:
                await reranker.aclose()
            graph_store = getattr(app.state, "graph_store", None)
            if graph_store is not None:
                await graph_store.close()
            embedding_client = getattr(app.state, "embedding_client", None)
            if embedding_client is not None:
                await embedding_client.aclose()
            cache = getattr(app.state, "cache", None)
            if cache is not None:
                await cache.aclose()
            await engine.dispose()

    app = FastAPI(
        title=active_settings.app_name,
        version=active_settings.app_version,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = (
            incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        )
        request.state.request_id = request_id
        telemetry = getattr(request.app.state, "telemetry", None)
        if telemetry is not None and telemetry.enabled:
            with telemetry.server_span(
                method=request.method,
                path=request.url.path,
                request_id=request_id,
            ) as span:
                response = await call_next(request)
                route = request.scope.get("route")
                route_path = getattr(route, "path", None)
                telemetry.set_http_result(
                    span,
                    method=request.method,
                    route_path=route_path,
                    status_code=response.status_code,
                )
        else:
            response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        if request.url.path == "/api/v1/auth" or request.url.path.startswith(
            "/api/v1/auth/"
        ):
            response.headers["Cache-Control"] = "no-store"
        return response

    install_error_handlers(app)
    app.include_router(auth_router)
    app.include_router(chat_router)

    @app.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def ready(request: Request) -> JSONResponse:
        engine = getattr(request.app.state, "db_engine", None)
        if engine is not None and await check_database_ready(
            engine, active_settings.db_health_timeout_sec
        ):
            return JSONResponse(status_code=200, content={"status": "ready"})
        return JSONResponse(status_code=503, content={"status": "not_ready"})

    return app
