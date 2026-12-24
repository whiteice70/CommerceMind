"""Retrieval building blocks: BGE-M3 backend, remote embedding guard, Milvus."""
from .bge_m3 import (
    EMBED_DIM,
    MAX_BATCH,
    MAX_INPUT_TOKENS,
    BgeM3Embedder,
    EmbeddingBackendError,
    EmbeddingOOMError,
    EmbeddingVectors,
)
from .embedding import (
    BatchEmbeddingOutcome,
    EmbeddingError,
    EmbeddingGuard,
    EmbeddingResult,
    EmbeddingTimeoutError,
    EmbeddingUnavailableError,
    RemoteEmbeddingClient,
    validate_vector,
)
from .graph import (
    CompatibilityOutcome,
    GraphError,
    GraphTimeoutError,
    GraphUnavailableError,
    Neo4jGraphStore,
)
from .retrieval import (
    HybridSearchRequest,
    HybridSearchResult,
    HybridSearchService,
    RouteStatus,
    reciprocal_rank_fusion,
)
from .milvus import (
    MilvusError,
    MilvusTimeoutError,
    MilvusUnavailableError,
    MilvusVectorStore,
    VectorHit,
    VectorSearchResult,
    VectorSearchService,
)
from .rerank import (
    MAX_RERANK_DOCUMENTS,
    HttpReranker,
    RerankError,
    RerankGuard,
    RerankOOMError,
    RerankOutcome,
    RerankResult,
    RerankTimeoutError,
    RerankUnavailableError,
)
from .resources import (
    MemorySample,
    ResourceGuard,
    ResourcePressureError,
    default_memory_probe,
)
from .vector_cache import (
    MAX_SESSIONS_DEFAULT,
    QUERY_PREPROCESS_VERSION,
    TTL_SECONDS_DEFAULT,
    QueryVectorCache,
    is_sensitive_query,
    normalize_query_text,
    query_fingerprint,
    validate_session_id,
)

__all__ = [
    "BatchEmbeddingOutcome", "BgeM3Embedder", "EMBED_DIM", "EmbeddingBackendError",
    "EmbeddingError", "EmbeddingGuard", "EmbeddingOOMError", "EmbeddingResult",
    "EmbeddingTimeoutError", "EmbeddingUnavailableError", "EmbeddingVectors",
    "MAX_BATCH", "MAX_INPUT_TOKENS", "MilvusError", "MilvusTimeoutError",
    "MilvusUnavailableError", "MilvusVectorStore", "RemoteEmbeddingClient",
    "VectorHit", "VectorSearchResult", "VectorSearchService", "validate_vector",
    "CompatibilityOutcome", "GraphError", "GraphTimeoutError", "GraphUnavailableError",
    "Neo4jGraphStore", "HybridSearchRequest", "HybridSearchResult", "HybridSearchService",
    "RouteStatus", "reciprocal_rank_fusion",
    "MAX_RERANK_DOCUMENTS", "HttpReranker", "RerankError", "RerankGuard",
    "RerankOOMError", "RerankOutcome", "RerankResult", "RerankTimeoutError",
    "RerankUnavailableError", "MemorySample", "ResourceGuard",
    "ResourcePressureError", "default_memory_probe",
    "MAX_SESSIONS_DEFAULT", "QUERY_PREPROCESS_VERSION", "TTL_SECONDS_DEFAULT",
    "QueryVectorCache", "is_sensitive_query", "normalize_query_text",
    "query_fingerprint", "validate_session_id",
]
