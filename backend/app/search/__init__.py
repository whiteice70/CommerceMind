"""Search recall services."""
from .candidate_cache import (
    CANDIDATE_CACHE_FORMAT_VERSION,
    CANDIDATE_TTL_SECONDS,
    SearchCandidateCache,
    build_candidate_cache_key,
    candidate_cache_scope,
    validate_candidate_payload,
)
from .elastic import (
    ElasticKnowledgeSearch,
    ElasticProductSearch,
    SearchBackendError,
    SearchOutcome,
    build_index_mapping,
    build_knowledge_index_mapping,
    build_knowledge_search_query,
    build_search_query,
)
from .model import escape_like, extract_model_hint, normalize_model
from .readiness import (
    JOB_TARGETS,
    ReadinessUnavailable,
    ScopeSnapshot,
    ScopeVersionTracker,
    scope_for_category,
    snapshot_to_dict,
)

__all__ = [
    "CANDIDATE_CACHE_FORMAT_VERSION",
    "CANDIDATE_TTL_SECONDS",
    "JOB_TARGETS",
    "ElasticKnowledgeSearch",
    "ElasticProductSearch",
    "ReadinessUnavailable",
    "ScopeSnapshot",
    "ScopeVersionTracker",
    "SearchBackendError",
    "SearchCandidateCache",
    "SearchOutcome",
    "build_candidate_cache_key",
    "build_index_mapping",
    "build_knowledge_index_mapping",
    "build_knowledge_search_query",
    "build_search_query",
    "candidate_cache_scope",
    "escape_like",
    "extract_model_hint",
    "normalize_model",
    "scope_for_category",
    "snapshot_to_dict",
    "validate_candidate_payload",
]
