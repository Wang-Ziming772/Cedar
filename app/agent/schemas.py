"""All Pydantic models for structured LLM outputs — per spec §11.2.

Each model corresponds to a specific agent node that calls the LLM.
Every schema includes a complete JSON example in its docstring for
the corresponding prompt template.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# ── Intent Decision ─────────────────────────────────────────────────

class IntentDecision(BaseModel):
    """The intent classifier output.

    JSON example:
    {"intent": "knowledge_query", "standalone_question": "What is RAG?",
     "needs_fresh_information": false}
    """

    intent: Literal["knowledge_query", "summary", "comparison", "chitchat"] = Field(
        description="The classified intent of the user's message."
    )
    standalone_question: str = Field(
        description="The user's question resolved with conversation history "
                    "(anaphora resolved to explicit references)."
    )
    needs_fresh_information: bool = Field(
        description="True if the question requires current/recent information "
                    "that may not be available in the document knowledge base."
    )
    requires_document_retrieval: bool = Field(
        default=True,
        description="Whether the current team knowledge base should be searched. "
                    "False for requests answerable without team documents."
    )
    retrieval_scope: Literal["none", "focused", "document_wide"] = Field(
        default="focused",
        description="none skips the document knowledge base; focused retrieves the "
                    "best matching chunks; document_wide increases recall for a full "
                    "document summary or exhaustive list."
    )
    knowledge_policy: Literal["strict_sources", "model_primary"] = Field(
        default="model_primary",
        description="strict_sources binds document-specific claims to retrieved evidence; "
                    "model_primary allows stable general knowledge to lead the answer.",
    )
    task_type: Literal[
        "conversation", "source_lookup", "pedagogical_explanation", "analysis",
        "comparison", "summary",
    ] = Field(default="analysis")
    answer_sections: list[str] = Field(default_factory=list, max_length=12)


# ── Query Plans ─────────────────────────────────────────────────────

class DocumentQueryPlan(BaseModel):
    """Search queries for the document knowledge base.

    JSON example:
    {"queries": ["retrieval augmented generation architecture",
                 "RAG system components and pipeline"]}
    """

    queries: list[str] = Field(
        min_length=1,
        max_length=4,
        description="1-4 search queries for the document knowledge base. "
                    "Each query should explore a different angle of the question.",
    )


class WebQueryPlan(BaseModel):
    """Search queries for web search — MUST be sanitized.

    JSON example:
    {"queries": ["latest developments in retrieval augmented generation 2025",
                 "RAG evaluation benchmarks 2026"]}
    """

    queries: list[str] = Field(
        min_length=1,
        max_length=3,
        description="1-3 search queries for web search. "
                    "NEVER include partition names, user names, document filenames, "
                    "file paths, or any internal identifiers.",
    )


# ── Evidence Grading ────────────────────────────────────────────────

class EvidenceGrade(BaseModel):
    """Grading of retrieved evidence chunks.

    JSON example:
    {"relevant_evidence_ids": ["0", "2", "4"], "sufficient": true,
     "freshness_covered": true, "missing_information": []}
    """

    relevant_evidence_ids: list[str] = Field(
        description="Indices (as strings) of evidence chunks that are relevant "
                    "to answering the question. Indices refer to the ordered list "
                    "of evidence chunks provided in the prompt."
    )
    sufficient: bool = Field(
        description="True if the relevant evidence provides enough information "
                    "to fully answer the question."
    )
    freshness_covered: bool = Field(
        description="True if the evidence covers the timeliness/freshness "
                    "aspect of the question."
    )
    missing_information: list[str] = Field(
        default_factory=list,
        description="Specific topics or facts that are missing from the evidence "
                    "and needed to fully answer the question."
    )
    partial_quotes: list[str] = Field(
        default_factory=list,
        description="Only for a partly answered multi-part question. Up to two short verbatim "
                    "quotes that directly answer a requested part. Empty for background only.",
    )


class SeparatedEvidenceGrade(BaseModel):
    """One-pass grading whose IDs cannot cross document/web source arrays."""

    relevant_document_ids: list[str] = Field(
        default_factory=list,
        description="Relevant document IDs from the D-prefixed evidence list.",
    )
    relevant_web_ids: list[str] = Field(
        default_factory=list,
        description="Relevant web IDs from the W-prefixed evidence list.",
    )
    sufficient: bool
    freshness_covered: bool
    evidence_conflict: bool = False
    missing_information: list[str] = Field(default_factory=list)


# ── Answer & Citations ──────────────────────────────────────────────

class CitationItem(BaseModel):
    """A single citation linking a claim to its source.

    JSON example:
    {"source_id": "S1", "quote": "Retrieval-Augmented Generation combines retrieval "
    "with generation"}
    """

    source_id: str = Field(
        description="The source ID (e.g. 'S1', 'S2') from the context block."
    )
    quote: str = Field(
        description="The exact text from the source that supports the claim. "
                    "Must be a continuous substring of the source content."
    )


class CitationCollection(BaseModel):
    """Citation metadata extracted after the Markdown answer is complete."""

    citations: list[CitationItem] = Field(
        default_factory=list,
        description=(
            "Only citations that support source-derived claims in the completed answer."
        ),
    )


class GroundedAnswer(BaseModel):
    """The final answer with citations to sources.

    JSON example:
    {"answer": "RAG is a technique that combines information retrieval with text generation.",
     "citations": [{"source_id": "S1", "quote": "Retrieval-Augmented Generation combines..."},
                   {"source_id": "S2", "quote": "The retrieval step fetches relevant "
                   "documents..."}]}
    """

    answer: str = Field(
        description="The complete answer to the user's question. Claims specifically derived "
                    "from supplied documents or web sources must be cited; stable general "
                    "knowledge does not require a citation."
    )
    citations: list[CitationItem] = Field(
        default_factory=list,
        description="Citations linking claims in the answer to source IDs in the evidence."
    )


# ── Citation Validation ─────────────────────────────────────────────

class CitationReview(BaseModel):
    """Validation result for citations against source evidence.

    JSON example:
    {"valid": true, "unsupported_claims": [], "invalid_source_ids": []}
    """

    valid: bool = Field(
        description="True if all citations are valid (source exists and quote matches)."
    )
    unsupported_claims: list[str] = Field(
        default_factory=list,
        description="Claims in the answer that cannot be supported by any source."
    )
    invalid_source_ids: list[str] = Field(
        default_factory=list,
        description="Source IDs referenced in citations that do not exist in evidence."
    )


# ── Query Rewriting ─────────────────────────────────────────────────

class RewrittenQueries(BaseModel):
    """Rewritten search queries from missing information feedback.

    JSON example:
    {"queries": ["alternative approaches to RAG evaluation",
                 "RAG architecture without vector database"]}
    """

    queries: list[str] = Field(
        min_length=1,
        max_length=4,
        description="1-4 new search queries exploring different angles, "
                    "addressing the missing information identified in grading."
    )
