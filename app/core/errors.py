"""Structured application errors — mapped to HTTP responses in api/error_handlers.py."""

from __future__ import annotations

from uuid import uuid4


class AppError(Exception):
    """Base exception for all application errors."""

    code: str = "INTERNAL_ERROR"
    status_code: int = 500
    message: str = "An unexpected error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        request_id: str | None = None,
        details: dict | None = None,
    ) -> None:
        super().__init__(message or self.message)
        self._message = message or self.message
        self.request_id = request_id or str(uuid4())
        self.details = details or {}

    @property
    def error_message(self) -> str:
        return self._message


# ── Auth errors (401) ──────────────────────────────────────────

class AuthRequiredError(AppError):
    code = "AUTH_REQUIRED"
    status_code = 401
    message = "Authentication required."


class InvalidCredentialsError(AppError):
    code = "INVALID_CREDENTIALS"
    status_code = 401
    message = "Invalid username or password."


# ── CSRF/Forbidden errors (403) ─────────────────────────────────

class CsrfInvalidError(AppError):
    code = "CSRF_INVALID"
    status_code = 403
    message = "CSRF validation failed."


class ForbiddenError(AppError):
    code = "FORBIDDEN"
    status_code = 403
    message = "Insufficient permissions for this action."


# ── Not found errors (404) ──────────────────────────────────────

class PartitionNotFoundError(AppError):
    code = "PARTITION_NOT_FOUND"
    status_code = 404
    message = "Partition not found."


class KnowledgeBaseNotFoundError(AppError):
    code = "KNOWLEDGE_BASE_NOT_FOUND"
    status_code = 404
    message = "Knowledge base not found."


class DocumentNotFoundError(AppError):
    code = "DOCUMENT_NOT_FOUND"
    status_code = 404
    message = "Document not found."


# ── Conflict errors (409) ───────────────────────────────────────

class DuplicateDocumentError(AppError):
    code = "DUPLICATE_DOCUMENT"
    status_code = 409
    message = "Document with same SHA-256 already exists in this knowledge base."


class DocumentNotReadyError(AppError):
    code = "DOCUMENT_NOT_READY"
    status_code = 409
    message = "Document indexing is not complete."


class LastPartitionOwnerError(AppError):
    code = "LAST_PARTITION_OWNER"
    status_code = 409
    message = "Cannot remove or downgrade the last owner of a partition."


class RunInProgressError(AppError):
    code = "RUN_IN_PROGRESS"
    status_code = 409
    message = "A run is already in progress for this conversation."


class RunNotRetryableError(AppError):
    code = "RUN_NOT_RETRYABLE"
    status_code = 409
    message = "This request ID already belongs to a finished run. Submit again with a new ID."


# ── Validation errors (400) ─────────────────────────────────────

class InvalidRequestError(AppError):
    code = "INVALID_REQUEST"
    status_code = 400
    message = "Invalid request parameters."


class UnsupportedFileTypeError(AppError):
    code = "UNSUPPORTED_FILE_TYPE"
    status_code = 400
    message = "File format not supported."


class OcrRequiredError(AppError):
    code = "OCR_REQUIRED"
    status_code = 400
    message = "PDF has no extractable text — OCR required."


class ModelOutputInvalidError(AppError):
    code = "MODEL_OUTPUT_INVALID"
    status_code = 400
    message = "Model output persistently invalid."


class InvalidRetrievalModeError(AppError):
    code = "INVALID_RETRIEVAL_MODE"
    status_code = 400
    message = "Invalid retrieval mode or web search disabled."


class FileTooLargeError(AppError):
    code = "FILE_TOO_LARGE"
    status_code = 413
    message = "File exceeds maximum size."


# ── Model / provider errors (402, 429, 502, 503, 504) ──────────

class ModelBalanceInsufficientError(AppError):
    code = "MODEL_BALANCE_INSUFFICIENT"
    status_code = 402
    message = "Model account balance insufficient."


class ModelRateLimitedError(AppError):
    code = "MODEL_RATE_LIMITED"
    status_code = 429
    message = "Model rate limited."


class ModelAuthFailedError(AppError):
    code = "MODEL_AUTH_FAILED"
    status_code = 502
    message = "Model API key invalid."


class ModelRequestInvalidError(AppError):
    code = "MODEL_REQUEST_INVALID"
    status_code = 502
    message = "Model request format or parameters invalid."


class ModelOutputTruncatedError(AppError):
    code = "MODEL_OUTPUT_TRUNCATED"
    status_code = 502
    message = "Model output truncated (finish_reason=length)."


class ModelContentFilteredError(AppError):
    code = "MODEL_CONTENT_FILTERED"
    status_code = 502
    message = "Model output content filtered."


class ModelProviderError(AppError):
    code = "MODEL_PROVIDER_ERROR"
    status_code = 502
    message = "Model provider error."


class AgentExecutionError(AppError):
    code = "AGENT_EXECUTION_FAILED"
    status_code = 502
    message = "The document analysis run failed. Please try again with a new request ID."


class ModelProviderBusyError(AppError):
    code = "MODEL_PROVIDER_BUSY"
    status_code = 503
    message = "Model provider busy."


class VectorStoreUnavailableError(AppError):
    code = "VECTOR_STORE_UNAVAILABLE"
    status_code = 503
    message = "Vector store unavailable."


class WebSearchUnavailableError(AppError):
    code = "WEB_SEARCH_UNAVAILABLE"
    status_code = 503
    message = "Web search unavailable."


class RequestTimeoutError(AppError):
    code = "REQUEST_TIMEOUT"
    status_code = 504
    message = "Request timed out."


class AnswerFirstDeltaTimeoutError(RequestTimeoutError):
    code = "ANSWER_FIRST_DELTA_TIMEOUT"
    message = "等待模型首段输出超时。"


class AnswerIdleTimeoutError(RequestTimeoutError):
    code = "ANSWER_IDLE_TIMEOUT"
    message = "模型输出长时间中断，已停止接收。已显示的内容尚未核实。"


class AnswerGenerationTimeoutError(RequestTimeoutError):
    code = "ANSWER_GENERATION_TIMEOUT"
    message = "回答生成超过本次总时限，已显示的内容尚未核实。"


ANSWER_TIMEOUTS = {
    "first_delta": AnswerFirstDeltaTimeoutError,
    "idle": AnswerIdleTimeoutError,
    "generation": AnswerGenerationTimeoutError,
}
