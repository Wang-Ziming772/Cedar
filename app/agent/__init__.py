"""RAG agent — LangGraph-based multi-step retrieval and answer generation."""

from app.agent.graph import build_graph
from app.agent.prompts import (
    ANSWER_PROMPT,
    DIRECT_RESPONSE_PROMPT,
    DOC_QUERY_PROMPT,
    GRADE_DOC_PROMPT,
    INSUFFICIENT_TEMPLATE,
    INTENT_PROMPT,
    MERGE_GRADE_PROMPT,
    REPAIR_PROMPT,
    REWRITE_QUERY_PROMPT,
    VALIDATE_PROMPT,
    WEB_QUERY_PROMPT,
)
from app.agent.schemas import (
    CitationItem,
    CitationReview,
    DocumentQueryPlan,
    EvidenceGrade,
    GroundedAnswer,
    IntentDecision,
    RewrittenQueries,
    WebQueryPlan,
)
from app.agent.service import AgentService
from app.agent.state import Citation, EvidenceDict, RAGState

__all__ = [
    "build_graph",
    "AgentService",
    "RAGState",
    "Citation",
    "EvidenceDict",
    "IntentDecision",
    "DocumentQueryPlan",
    "WebQueryPlan",
    "EvidenceGrade",
    "CitationItem",
    "GroundedAnswer",
    "CitationReview",
    "RewrittenQueries",
    "INTENT_PROMPT",
    "DOC_QUERY_PROMPT",
    "GRADE_DOC_PROMPT",
    "REWRITE_QUERY_PROMPT",
    "WEB_QUERY_PROMPT",
    "MERGE_GRADE_PROMPT",
    "ANSWER_PROMPT",
    "VALIDATE_PROMPT",
    "REPAIR_PROMPT",
    "DIRECT_RESPONSE_PROMPT",
    "INSUFFICIENT_TEMPLATE",
]
