"""The physical vector namespace for a single embedding space."""

from hashlib import sha256

from app.core.config import settings


def embedding_profile() -> str:
    parts = (
        settings.embedding_provider,
        settings.embedding_base_url if settings.embedding_provider != "none" else "",
        settings.embedding_model,
        str(settings.embedding_dimension),
        str(settings.embedding_normalize),
    )
    return sha256("\n".join(parts).encode()).hexdigest()[:20]


def vector_collection(*, verification: bool = False, profile: str | None = None) -> str:
    prefix = settings.qdrant_collection_prefix
    namespace = f"{prefix}_verification" if verification else prefix
    return f"{namespace}_e_{profile or embedding_profile()}"
