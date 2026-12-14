"""Unit tests for error classes and HTTP status mapping."""

from __future__ import annotations

import pytest

from app.core.errors import (
    AppError,
    AuthRequiredError,
    CsrfInvalidError,
    DocumentNotFoundError,
    DuplicateDocumentError,
    FileTooLargeError,
    ForbiddenError,
    InvalidCredentialsError,
    KnowledgeBaseNotFoundError,
    LastPartitionOwnerError,
    ModelAuthFailedError,
    ModelBalanceInsufficientError,
    ModelOutputInvalidError,
    ModelOutputTruncatedError,
    ModelProviderBusyError,
    ModelProviderError,
    ModelRateLimitedError,
    OcrRequiredError,
    PartitionNotFoundError,
    RequestTimeoutError,
    RunInProgressError,
    UnsupportedFileTypeError,
    VectorStoreUnavailableError,
    WebSearchUnavailableError,
)


class TestErrorStatusCodes:
    """Test that each error maps to the correct HTTP status."""

    @pytest.mark.parametrize(
        "error_class,expected_code,expected_status",
        [
            (AuthRequiredError, "AUTH_REQUIRED", 401),
            (InvalidCredentialsError, "INVALID_CREDENTIALS", 401),
            (CsrfInvalidError, "CSRF_INVALID", 403),
            (ForbiddenError, "FORBIDDEN", 403),
            (PartitionNotFoundError, "PARTITION_NOT_FOUND", 404),
            (KnowledgeBaseNotFoundError, "KNOWLEDGE_BASE_NOT_FOUND", 404),
            (DocumentNotFoundError, "DOCUMENT_NOT_FOUND", 404),
            (DuplicateDocumentError, "DUPLICATE_DOCUMENT", 409),
            (LastPartitionOwnerError, "LAST_PARTITION_OWNER", 409),
            (RunInProgressError, "RUN_IN_PROGRESS", 409),
            (ModelOutputInvalidError, "MODEL_OUTPUT_INVALID", 400),
            (ModelBalanceInsufficientError, "MODEL_BALANCE_INSUFFICIENT", 402),
            (ModelRateLimitedError, "MODEL_RATE_LIMITED", 429),
            (ModelAuthFailedError, "MODEL_AUTH_FAILED", 502),
            (ModelOutputTruncatedError, "MODEL_OUTPUT_TRUNCATED", 502),
            (ModelProviderError, "MODEL_PROVIDER_ERROR", 502),
            (ModelProviderBusyError, "MODEL_PROVIDER_BUSY", 503),
            (VectorStoreUnavailableError, "VECTOR_STORE_UNAVAILABLE", 503),
            (WebSearchUnavailableError, "WEB_SEARCH_UNAVAILABLE", 503),
            (RequestTimeoutError, "REQUEST_TIMEOUT", 504),
            (FileTooLargeError, "FILE_TOO_LARGE", 413),
            (UnsupportedFileTypeError, "UNSUPPORTED_FILE_TYPE", 400),
            (OcrRequiredError, "OCR_REQUIRED", 400),
        ],
    )
    def test_error_mapping(self, error_class, expected_code, expected_status):
        """Each error class should have correct code and status."""
        error = error_class()
        assert error.code == expected_code
        assert error.status_code == expected_status

    def test_custom_message(self):
        """Error should accept custom message."""
        error = ForbiddenError("Custom access denied message")
        assert error.error_message == "Custom access denied message"

    def test_request_id_auto_generated(self):
        """Each error should auto-generate a request_id."""
        error = AppError()
        assert error.request_id is not None
        assert len(error.request_id) == 36  # UUID v4
