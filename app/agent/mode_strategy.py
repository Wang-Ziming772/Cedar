"""Validated work-mode profiles and the fail-safe staged rollout gate."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from app.core.config import settings

RetrievalMode = Literal["documents", "fallback", "hybrid"]
AnswerDetail = Literal["standard", "detailed", "exhaustive"]

_RETRIEVAL_MODES = frozenset({"documents", "fallback", "hybrid"})


@dataclass(frozen=True, slots=True)
class ModeProfile:
    """Complete product semantics plus the reversible legacy adapter fields."""

    mode: RetrievalMode
    answer_scope: Literal["focused", "complete", "research"]
    source_policy: Literal[
        "document_bound",
        "claim_routed",
        "document_anchored_synthesis",
    ]
    web_policy: Literal["never", "gap_or_freshness", "active_verification"]
    model_knowledge_policy: Literal[
        "reasoning_only",
        "stable_and_reasoning",
        "research_synthesis",
    ]
    minimum_document_ratio: float
    evidence_gate: Literal["strict", "adaptive", "corroborated"]
    corroboration_policy: Literal[
        "none",
        "when_conflicting",
        "key_external_facts",
    ]
    unsupported_behavior: Literal[
        "document_gap",
        "limited_answer",
        "show_uncertainty",
    ]
    answer_structure: tuple[str, ...]
    risk_review_level: Literal["strict", "standard", "research"]

    # Adapter fields drive the graph while the release gate is enabled.  The
    # separate legacy functions remain available when the gate is disabled.
    require_document_retrieval: bool | None
    minimum_retrieval_scope: Literal["none", "focused"]
    forced_knowledge_policy: Literal["strict_sources", "model_primary"] | None
    allow_model_primary_direct: bool
    web_after_document_retrieval: bool
    web_on_document_gap: bool
    web_for_freshness: bool
    answer_detail_floor: AnswerDetail


def _build_mode_profiles() -> dict[str, ModeProfile]:
    mixed_source_ratio = settings.hybrid_min_document_token_ratio
    return {
        "documents": ModeProfile(
            mode="documents",
            answer_scope="focused",
            source_policy="document_bound",
            web_policy="never",
            model_knowledge_policy="reasoning_only",
            minimum_document_ratio=1.0,
            evidence_gate="strict",
            corroboration_policy="none",
            unsupported_behavior="document_gap",
            answer_structure=(
                "direct_conclusion",
                "document_evidence",
                "document_gaps",
            ),
            risk_review_level="strict",
            require_document_retrieval=True,
            minimum_retrieval_scope="focused",
            forced_knowledge_policy="strict_sources",
            allow_model_primary_direct=False,
            web_after_document_retrieval=False,
            web_on_document_gap=False,
            web_for_freshness=False,
            answer_detail_floor="standard",
        ),
        "fallback": ModeProfile(
            mode="fallback",
            answer_scope="complete",
            source_policy="claim_routed",
            web_policy="gap_or_freshness",
            model_knowledge_policy="stable_and_reasoning",
            minimum_document_ratio=mixed_source_ratio,
            evidence_gate="adaptive",
            corroboration_policy="when_conflicting",
            unsupported_behavior="limited_answer",
            answer_structure=(
                "core_conclusion",
                "document_evidence",
                "general_or_external_context",
                "cautions_and_actions",
            ),
            risk_review_level="standard",
            require_document_retrieval=None,
            minimum_retrieval_scope="none",
            forced_knowledge_policy=None,
            allow_model_primary_direct=True,
            web_after_document_retrieval=False,
            web_on_document_gap=False,
            web_for_freshness=True,
            answer_detail_floor="detailed",
        ),
        "hybrid": ModeProfile(
            mode="hybrid",
            answer_scope="research",
            source_policy="document_anchored_synthesis",
            web_policy="active_verification",
            model_knowledge_policy="research_synthesis",
            minimum_document_ratio=mixed_source_ratio,
            evidence_gate="corroborated",
            corroboration_policy="key_external_facts",
            unsupported_behavior="show_uncertainty",
            answer_structure=(
                "executive_summary",
                "problem_decomposition",
                "document_evidence",
                "external_verification",
                "consensus_and_conflicts",
                "limitations",
                "synthesis",
                "actions",
            ),
            risk_review_level="research",
            require_document_retrieval=True,
            minimum_retrieval_scope="focused",
            forced_knowledge_policy=None,
            allow_model_primary_direct=False,
            web_after_document_retrieval=True,
            web_on_document_gap=False,
            web_for_freshness=True,
            answer_detail_floor="exhaustive",
        ),
    }


_MODE_PROFILES = _build_mode_profiles()


def validate_mode_profiles(profiles: Mapping[str, ModeProfile]) -> None:
    """Reject incomplete or internally inconsistent profile registries."""
    if set(profiles) != _RETRIEVAL_MODES:
        raise ValueError("Mode profiles must contain exactly documents, fallback, and hybrid")
    for mode, profile in profiles.items():
        if profile.mode != mode:
            raise ValueError(f"Mode profile key {mode!r} does not match {profile.mode!r}")
        if not 0.0 <= profile.minimum_document_ratio <= 1.0:
            raise ValueError(
                f"{mode}.minimum_document_ratio must be between 0.0 and 1.0"
            )
        if not profile.answer_structure:
            raise ValueError(f"{mode}.answer_structure must not be empty")


def mode_profile(mode: str) -> ModeProfile:
    """Return the validated profile for one persisted retrieval mode."""
    validate_mode_profiles(_MODE_PROFILES)
    if mode not in _RETRIEVAL_MODES:
        raise ValueError(f"Unsupported retrieval mode: {mode!r}")
    return _MODE_PROFILES[cast(RetrievalMode, mode)]


MODE_STRATEGY_V2_AVAILABLE = True


def mode_strategy_runtime(
    *,
    requested: bool | None = None,
    available: bool = MODE_STRATEGY_V2_AVAILABLE,
) -> dict[str, Any]:
    """Report the active strategy without allowing an incomplete V2 path."""
    wants_v2 = (
        settings.agent_mode_strategy_v2_enabled
        if requested is None
        else requested
    )
    active = wants_v2 and available
    if active:
        try:
            validate_mode_profiles(_MODE_PROFILES)
        except ValueError:
            active = False
    status = "v2" if active else "legacy_fallback" if wants_v2 else "legacy"
    return {
        "status": status,
        "healthy": True,
        "required": False,
        "requested": wants_v2,
        "available": available,
        "active": active,
        "fallback": "legacy" if wants_v2 and not active else None,
    }


def active_mode_profile(
    mode: str,
    *,
    requested: bool | None = None,
) -> ModeProfile | None:
    """Return an active profile, or ``None`` for the immediate legacy fallback."""
    if not mode_strategy_runtime(requested=requested)["active"]:
        return None
    return mode_profile(mode)


def resolve_answer_detail(
    mode: str,
    requested_detail: str,
    *,
    requested: bool | None = None,
) -> AnswerDetail:
    """Apply an active profile's minimum depth without weakening user intent."""
    depth_rank: dict[str, int] = {
        "standard": 0,
        "detailed": 1,
        "exhaustive": 2,
    }
    if requested_detail not in depth_rank:
        raise ValueError(f"Unsupported answer detail: {requested_detail!r}")
    profile = active_mode_profile(mode, requested=requested)
    if profile is None:
        return cast(AnswerDetail, requested_detail)
    if depth_rank[profile.answer_detail_floor] > depth_rank[requested_detail]:
        return profile.answer_detail_floor
    return cast(AnswerDetail, requested_detail)
