"""Request and execution contracts for the verification workbench."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.core.errors import AppError

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
RowText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=8_000)]
Outbound = Literal["model", "web_search", "web_open"]
TERMINAL_STATES = ("completed", "failed", "cancelled")
EXECUTOR_VERSION = "cedar-verification-v1"
BUDGET_LIMITS = {
    "model": 24,
    "web_search": 3,
    "web_open": 6,
    "input_tokens": 80_000,
    "output_tokens": 12_000,
    "active_seconds": 600,
}


class VerificationNotFound(AppError):  # noqa: N818
    status_code = 404
    code = "VERIFICATION_NOT_FOUND"
    message = "核验任务或报告不存在。"


class VerificationConflict(AppError):  # noqa: N818
    status_code = 409
    code = "VERIFICATION_CONFLICT"
    message = "此核验任务或报告已发生变更。"


class IdempotencyConflict(VerificationConflict):
    code = "VERIFICATION_IDEMPOTENCY_CONFLICT"
    message = "此请求标识已用于另一组核验输入。"


class RevisionConflict(VerificationConflict):
    code = "ARTIFACT_REVISION_CONFLICT"
    message = "报告已有新修订。"


class OutboundForbidden(AppError):  # noqa: N818
    code = "VERIFICATION_OUTBOUND_FORBIDDEN"
    status_code = 403
    message = "核验任务的出站操作不在授权范围内。"


class NoReadableSourcesError(AppError):
    code = "NO_READABLE_SOURCE"
    status_code = 409
    message = "所选范围内没有可读原文。请检查来源解析状态，或修改核验范围后重试。"


class ExecutionStopped(Exception):  # noqa: N818
    """The run lost its lease or was cancelled while the executor was working."""


class ExternalCallUnknown(Exception):  # noqa: N818
    """The provider may have accepted the request before the prior process exited."""


class BudgetExceeded(Exception):  # noqa: N818
    """A stored task budget cannot accommodate another reservation."""


class ProviderUnavailable(Exception):  # noqa: N818
    """The provider rejected a request or safe retry attempts are exhausted."""


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Scope(FrozenModel):
    old: Annotated[str, StringConstraints(max_length=1_000)] = ""
    new: Annotated[str, StringConstraints(max_length=1_000)] = ""


def normalized_host(value: str) -> str:
    return value.strip().lower().rstrip(".").encode("idna").decode("ascii")


def _valid_domain(value: str) -> bool:
    return len(value) <= 253 and bool(
        re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", value)
    )


def web_host(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or port not in (None, 80, 443)
        ):
            return ""
        host = normalized_host(parts.hostname)
        return host if _valid_domain(host) else ""
    except (UnicodeError, ValueError):
        return ""


class WebPolicy(FrozenModel):
    official_urls: list[Annotated[str, StringConstraints(max_length=2_048)]] = Field(
        default_factory=list, max_length=6
    )
    allow_search: bool = False
    public_terms: list[ShortText] = Field(default_factory=list, max_length=10)
    allowed_domains: list[ShortText] = Field(default_factory=list, max_length=20)

    @field_validator("official_urls")
    @classmethod
    def valid_urls(cls, values: list[str]) -> list[str]:
        if any(not web_host(value) for value in values):
            raise ValueError("官方链接须使用有效的 HTTP 或 HTTPS 地址。")
        return sorted(set(values))

    @field_validator("allowed_domains")
    @classmethod
    def valid_domains(cls, values: list[str]) -> list[str]:
        domains = sorted({normalized_host(value) for value in values})
        if any(not _valid_domain(domain) for domain in domains):
            raise ValueError("官网范围须为域名。")
        return domains

    @field_validator("public_terms")
    @classmethod
    def deduplicate_terms(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))


class RevisionRef(FrozenModel):
    artifact_id: Identifier
    revision: int = Field(ge=1)


class RunCreate(FrozenModel):
    client_request_id: Identifier
    old_source_version_id: Identifier | None = None
    new_source_version_id: Identifier | None = None
    goal: Annotated[str, StringConstraints(min_length=1, max_length=4_000)] | None = None
    old_label: ShortText | None = None
    new_label: ShortText | None = None
    as_of: date | None = None
    scope: Scope | None = None
    web_policy: WebPolicy | None = None
    allow_cloud: bool | None = None
    parent_revision: RevisionRef | None = None
    row_ids: list[Identifier] = Field(default_factory=list, max_length=100)

    @field_validator("row_ids")
    @classmethod
    def deduplicate_rows(cls, values: list[str]) -> list[str]:
        return sorted(set(values))


PaperField = Literal[
    "model", "dataset", "language", "split", "protocol", "candidates", "baseline",
    "metric", "k", "value", "unit", "direction", "conditions",
]
CellText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=350)]


class PaperComparisonCreate(FrozenModel):
    """Ordered versions are part of task identity and never alias old/new manuals."""

    task_type: Literal["paper_comparison"]
    client_request_id: Identifier
    paper_source_version_ids: list[Identifier] | None = Field(
        default=None, min_length=2, max_length=5,
    )
    goal: Annotated[str, StringConstraints(min_length=1, max_length=4_000)] | None = None
    metrics: list[ShortText] | None = Field(default=None, max_length=6)
    allow_cloud: bool | None = None
    web_policy: WebPolicy | None = None
    parent_revision: RevisionRef | None = None
    row_ids: list[Identifier] = Field(default_factory=list, max_length=100)

    @field_validator("paper_source_version_ids")
    @classmethod
    def distinct_versions(cls, values: list[str] | None) -> list[str] | None:
        if values and len(set(values)) != len(values):
            raise ValueError("每个论文版本只能选择一次。")
        return values

    @field_validator("row_ids")
    @classmethod
    def distinct_rows(cls, values: list[str]) -> list[str]:
        return sorted(set(values))


class PaperCell(FrozenModel):
    value: CellText = ""
    status: Literal["supported", "insufficient", "conflict", "unchecked", "unverified"]
    origin: Literal["excerpt", "inference", "manual", "unknown"]
    ref_ids: list[Identifier] = Field(default_factory=list, max_length=6)
    reason: str = ""


class ExperimentRow(FrozenModel):
    id: Identifier
    source_version_id: Identifier
    cells: dict[PaperField, PaperCell]
    evidence: list[dict]
    notes: RowText = ""
    status: Literal["supported", "unverified"] = "unverified"
    gaps: list[str] = Field(default_factory=list)
    needs_verification: bool = False
    basis: Literal["table", "extraction", "missing"]
    anchor: str = ""


class RowEdit(FrozenModel):
    id: Identifier
    cells: dict[PaperField, CellText] | None = None
    recommendation: RowText | None = None
    notes: RowText | None = None
    old_value: RowText | None = None
    new_value: RowText | None = None
    conditions: RowText | None = None


class RevisionEdit(FrozenModel):
    base_revision: int = Field(ge=1)
    title: ShortText | None = None
    rows: list[RowEdit] = Field(default_factory=list, max_length=300)

    @field_validator("rows")
    @classmethod
    def unique_rows(cls, values: list[RowEdit]) -> list[RowEdit]:
        if len({value.id for value in values}) != len(values):
            raise ValueError("同一行只能提交一次修改。")
        return values


@dataclass(frozen=True)
class VerificationResult:
    report: dict
    quality: Literal["verified", "partial"]
    stop_reason: str
