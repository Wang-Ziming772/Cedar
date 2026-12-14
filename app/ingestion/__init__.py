"""Document ingestion pipeline — loaders, normalizer, splitter, and orchestration service."""

from app.ingestion.loaders import SUPPORTED_EXTENSIONS, LoaderFactory, validate_file_signature
from app.ingestion.normalizer import compute_sha256, estimate_tokens, normalize_text
from app.ingestion.service import IngestionService
from app.ingestion.splitter import ChunkSplitter

__all__ = [
    "LoaderFactory",
    "SUPPORTED_EXTENSIONS",
    "validate_file_signature",
    "normalize_text",
    "compute_sha256",
    "estimate_tokens",
    "ChunkSplitter",
    "IngestionService",
]
