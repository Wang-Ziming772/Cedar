"""Document service — upload, list, get, reindex, and delete with partition-scope enforcement."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
from pathlib import Path

from fastapi import BackgroundTasks, UploadFile
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import PartitionScope
from app.core.config import settings
from app.core.errors import (
    DocumentNotFoundError,
    DocumentNotReadyError,
    DuplicateDocumentError,
    FileTooLargeError,
    ForbiddenError,
    InvalidRequestError,
    KnowledgeBaseNotFoundError,
    UnsupportedFileTypeError,
    VectorStoreUnavailableError,
)
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.embeddings.profile import vector_collection
from app.ingestion.loaders import (
    SUPPORTED_EXTENSIONS,
    extension_for_mime,
    validate_file_signature,
)
from app.jobs.queue import enqueue_job
from app.verification.sources import map_legacy_chunk, register_document

# Windows-forbidden filename characters plus path separators/control bytes.
# Unicode letters are safe and should remain visible to users.
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_WINDOWS_DEVICE_STEM_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$",
    re.IGNORECASE,
)

logger = logging.getLogger(__name__)


def _sanitize_filename(name: str, max_length: int = 200) -> str:
    """Remove path separators and dangerous characters from a filename.

    Keeps the extension intact by sanitizing stem and extension separately.
    """
    basename = os.path.basename(name.replace("\\", "/")).strip()
    stem, ext = os.path.splitext(basename)
    stem = _INVALID_FILENAME_RE.sub("_", stem).strip(" ._") or "file"
    if _WINDOWS_DEVICE_STEM_RE.fullmatch(stem):
        stem = f"_{stem}"
    ext = _INVALID_FILENAME_RE.sub("_", ext).strip(" .")
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    sanitized = f"{stem}{ext}"
    if len(sanitized) > max_length:
        # Truncate stem to fit
        available = max_length - len(ext)
        stem = stem[:max(1, available)]
        sanitized = f"{stem}{ext}"
    return sanitized


def _cleanup_upload_directory(storage_dir: Path) -> None:
    """Remove only a generated partition/KB/document upload directory."""
    files_root = settings.files_path.resolve()
    resolved_dir = storage_dir.resolve()
    try:
        relative = resolved_dir.relative_to(files_root)
    except ValueError:
        logger.error("Refusing to clean upload directory outside files root: %s", storage_dir)
        return
    if len(relative.parts) != 3:
        logger.error("Refusing to clean unexpected upload directory: %s", storage_dir)
        return
    try:
        if resolved_dir.exists():
            shutil.rmtree(resolved_dir)
    except OSError:
        logger.exception("Failed to clean upload directory: %s", resolved_dir)


async def _rollback_failed_upload(db: AsyncSession, storage_dir: Path) -> None:
    try:
        await db.rollback()
    finally:
        _cleanup_upload_directory(storage_dir)


class DocumentService:
    """Async service for document management within partition scope."""

    # ── Upload ─────────────────────────────────────────────────

    @staticmethod
    async def upload(
        db: AsyncSession,
        scope: PartitionScope,
        kb_id: str,
        file: UploadFile,
        background_tasks: BackgroundTasks,
    ) -> dict:
        """Upload a document to a knowledge base.

        Steps:
        1. Validate role and knowledge base membership
        2. Validate file size, extension, MIME type
        3. Stream file to temp location while computing SHA-256
        4. Validate file signature (magic bytes)
        5. Check for duplicate by SHA-256
        6. Move to permanent storage
        7. Create Document record with status=pending
        8. Enqueue a durable ingestion job in the same transaction
        9. Return 202 with upload response
        """
        if scope.role not in ("editor", "owner"):
            raise ForbiddenError("Only editors and owners can upload documents.")

        # Validate knowledge base belongs to partition
        kb = await db.get(KnowledgeBase, kb_id)
        if kb is None or kb.partition_id != scope.partition_id:
            raise KnowledgeBaseNotFoundError(
                f"Knowledge base '{kb_id}' not found in this partition."
            )

        if not file.filename:
            raise InvalidRequestError("Uploaded file has no filename.")

        # Validate extension
        _, ext = os.path.splitext(file.filename)
        ext = ext.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise UnsupportedFileTypeError(
                f"Unsupported file extension: {ext}. "
                f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
            )

        # Validate MIME type if provided
        mime_type = file.content_type or "application/octet-stream"
        expected_ext = extension_for_mime(mime_type)
        if (
            expected_ext
            and expected_ext != ext
            and not (ext == ".md" and mime_type == "text/plain")
        ):
            raise UnsupportedFileTypeError(
                f"MIME type '{mime_type}' does not match file extension '{ext}'."
            )

        # Validate file size header if present
        if file.size is not None and file.size > settings.max_upload_mb * 1024 * 1024:
            raise FileTooLargeError(
                f"File exceeds maximum size of {settings.max_upload_mb} MB."
            )

        # Create a temp file path
        doc_id = _new_id()
        temp_dir = settings.files_path / "temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_path = temp_dir / f"{doc_id}{ext}"

        # Stream file to temp while computing SHA-256
        sha256_hash = hashlib.sha256()
        total_size = 0
        max_bytes = settings.max_upload_mb * 1024 * 1024

        try:
            with open(temp_path, "wb") as f:
                while True:
                    chunk = await file.read(8192)  # 8 KB chunks
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if total_size > max_bytes:
                        raise FileTooLargeError(
                            f"File exceeds maximum size of {settings.max_upload_mb} MB."
                        )
                    sha256_hash.update(chunk)
                    f.write(chunk)
        except FileTooLargeError:
            # Clean up temp file
            if temp_path.exists():
                temp_path.unlink()
            raise
        except Exception:
            if temp_path.exists():
                temp_path.unlink()
            raise

        file_sha256 = sha256_hash.hexdigest()

        # Validate file signature
        try:
            validate_file_signature(temp_path, ext)
        except UnsupportedFileTypeError:
            if temp_path.exists():
                temp_path.unlink()
            raise

        # Check duplicate
        existing = await db.scalar(
            select(Document).where(
                Document.partition_id == scope.partition_id,
                Document.knowledge_base_id == kb_id,
                Document.sha256 == file_sha256,
                Document.status != "deleting",
            )
        )
        if existing:
            if temp_path.exists():
                temp_path.unlink()
            raise DuplicateDocumentError(
                f"Document '{existing.original_name}' with same content already exists "
                "in this knowledge base."
            )

        # Move to permanent storage
        safe_name = _sanitize_filename(file.filename)
        storage_dir = (
            settings.files_path / scope.partition_id / kb_id / doc_id
        )
        storage_dir.mkdir(parents=True, exist_ok=True)
        final_path = storage_dir / safe_name

        shutil.move(str(temp_path), str(final_path))

        # Build relative stored path
        relative_path = str(
            final_path.relative_to(settings.files_path)
        ).replace("\\", "/")

        # Create document record
        doc = Document(
            id=doc_id,
            partition_id=scope.partition_id,
            knowledge_base_id=kb_id,
            uploaded_by=scope.user_id,
            original_name=safe_name,
            stored_path=relative_path,
            mime_type=mime_type,
            size_bytes=total_size,
            sha256=file_sha256,
            status="pending",
        )
        db.add(doc)
        try:
            await db.flush()
        except IntegrityError as exc:
            await _rollback_failed_upload(db, storage_dir)
            raise DuplicateDocumentError(
                "Document with the same content already exists in this knowledge base."
            ) from exc
        except BaseException:
            await _rollback_failed_upload(db, storage_dir)
            raise

        try:
            await register_document(db, doc)
            await enqueue_job(
                db,
                job_type="document_ingest",
                target_id=doc_id,
                partition_id=scope.partition_id,
                payload={"knowledge_base_id": kb_id},
            )
            await enqueue_job(
                db, job_type="source_index", target_id=doc_id, partition_id=scope.partition_id,
            )
            # Persist the document and its work item atomically. The parameter remains
            # accepted for API compatibility but work no longer depends on Starlette's
            # process-local BackgroundTasks lifecycle.
            await db.commit()
        except BaseException:
            await _rollback_failed_upload(db, storage_dir)
            raise
        from app.jobs.runtime import notify_job_worker

        notify_job_worker()

        return {
            "id": doc.id,
            "original_name": doc.original_name,
            "status": doc.status,
            "size_bytes": doc.size_bytes,
            "sha256": doc.sha256,
            "created_at": doc.created_at,
        }

    # ── List ────────────────────────────────────────────────────

    @staticmethod
    async def list(
        db: AsyncSession,
        scope: PartitionScope,
        q: str | None = None,
        kb_id: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List documents in the partition with optional name, KB and status filters."""
        conditions = [Document.partition_id == scope.partition_id]

        if kb_id:
            conditions.append(Document.knowledge_base_id == kb_id)
        if status:
            conditions.append(Document.status == status)
        else:
            conditions.append(Document.status != "deleting")
        if q and q.strip():
            conditions.append(Document.original_name.ilike(f"%{q.strip()}%"))

        query = (
            select(Document)
            .where(*conditions)
            .order_by(Document.created_at.desc(), Document.id.desc())
        )

        if cursor:
            cursor_item = await db.scalar(
                select(Document).where(*conditions, Document.id == cursor)
            )
            if cursor_item is None:
                return []
            query = query.where(or_(
                Document.created_at < cursor_item.created_at,
                and_(Document.created_at == cursor_item.created_at, Document.id < cursor_item.id),
            ))

        query = query.limit(limit)
        result = await db.execute(query)
        docs = result.scalars().all()

        names = dict((await db.execute(
            select(KnowledgeBase.id, KnowledgeBase.name).where(
                KnowledgeBase.partition_id == scope.partition_id,
                KnowledgeBase.id.in_({doc.knowledge_base_id for doc in docs}),
            )
        )).all()) if docs else {}
        items: list[dict] = []
        for doc in docs:
            kb_name = names.get(doc.knowledge_base_id)

            items.append({
                "id": doc.id,
                "original_name": doc.original_name,
                "knowledge_base_id": doc.knowledge_base_id,
                "knowledge_base_name": kb_name,
                "size_bytes": doc.size_bytes,
                "status": doc.status,
                "error_code": doc.error_code,
                "chunk_count": doc.chunk_count,
                "indexed_at": doc.indexed_at,
                "updated_at": doc.updated_at,
                "created_at": doc.created_at,
            })

        return items

    # ── Get ─────────────────────────────────────────────────────

    @staticmethod
    async def get(
        db: AsyncSession,
        scope: PartitionScope,
        document_id: str,
    ) -> dict:
        """Get a single document with knowledge base name."""
        doc = await db.get(Document, document_id)
        if (
            doc is None or doc.partition_id != scope.partition_id
            or doc.status == "deleting" or doc.error_code == "DELETE_CLEANUP_FAILED"
        ):
            raise DocumentNotFoundError()

        kb_name = None
        kb = await db.get(KnowledgeBase, doc.knowledge_base_id)
        if kb:
            kb_name = kb.name

        return {
            "id": doc.id,
            "original_name": doc.original_name,
            "knowledge_base_id": doc.knowledge_base_id,
            "knowledge_base_name": kb_name,
            "size_bytes": doc.size_bytes,
            "status": doc.status,
            "error_code": doc.error_code,
            "chunk_count": doc.chunk_count,
            "indexed_at": doc.indexed_at,
            "updated_at": doc.updated_at,
            "created_at": doc.created_at,
        }

    # ── Get content ─────────────────────────────────────────────

    @staticmethod
    async def get_content(
        db: AsyncSession,
        scope: PartitionScope,
        document_id: str,
        chunk_id: str | None = None,
    ) -> dict:
        """Get an indexed document chunk, scoped to the current partition."""
        doc = await db.get(Document, document_id)
        if (
            doc is None or doc.partition_id != scope.partition_id
            or doc.status == "deleting" or doc.error_code == "DELETE_CLEANUP_FAILED"
        ):
            raise DocumentNotFoundError()

        if doc.status not in ("ready",):
            raise DocumentNotReadyError(
                f"Document status is '{doc.status}', not 'ready'."
            )

        client = AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key or None,
        )
        try:
            records = []
            for collection in (vector_collection(), settings.qdrant_collection_prefix):
                if not await client.collection_exists(collection):
                    continue
                if chunk_id:
                    records = await client.retrieve(
                        collection_name=collection,
                        ids=[chunk_id],
                        with_payload=True,
                        with_vectors=False,
                    )
                else:
                    records, _ = await client.scroll(
                        collection_name=collection,
                        scroll_filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="partition_id",
                                match=models.MatchValue(value=scope.partition_id),
                            ),
                            models.FieldCondition(
                                key="document_id",
                                match=models.MatchValue(value=document_id),
                            ),
                        ]
                        ),
                        limit=100,
                        with_payload=True,
                        with_vectors=False,
                    )
                if records:
                    break
        except Exception as exc:
            raise VectorStoreUnavailableError(
                f"Unable to read indexed document content: {exc}"
            ) from exc
        finally:
            await client.close()

        doc = await db.get(Document, document_id, populate_existing=True)
        if doc is None or doc.status != "ready" or doc.partition_id != scope.partition_id:
            raise DocumentNotFoundError()
        valid_records = [
            record
            for record in records
            if (record.payload or {}).get("partition_id") == scope.partition_id
            and (record.payload or {}).get("document_id") == document_id
        ]
        if not valid_records:
            raise DocumentNotReadyError("Indexed document content is unavailable.")

        record = min(
            valid_records,
            key=lambda item: int((item.payload or {}).get("chunk_index", 0)),
        )
        payload = record.payload or {}
        content = str(payload.get("content", ""))
        span = await map_legacy_chunk(
            db, scope.partition_id, document_id, content=content,
            fingerprint=payload.get("content_sha256"), page=payload.get("page"),
        ) if chunk_id else None
        return {
            "content": content,
            "page": payload.get("page"),
            "chunk_id": str(payload.get("chunk_id", record.id)),
            "source_name": doc.original_name,
            "span_id": span.id if span else None,
            "source_version_id": span.source_version_id if span else None,
        }

    # ── Reindex ─────────────────────────────────────────────────

    @staticmethod
    async def reindex(
        db: AsyncSession,
        scope: PartitionScope,
        document_id: str,
        background_tasks: BackgroundTasks,
    ) -> None:
        """Trigger reindexing of a document. Requires editor or owner role."""
        if scope.role not in ("editor", "owner"):
            raise ForbiddenError("Only editors and owners can reindex documents.")

        doc = await db.get(Document, document_id)
        if (
            doc is None or doc.partition_id != scope.partition_id
            or doc.status == "deleting" or doc.error_code == "DELETE_CLEANUP_FAILED"
        ):
            raise DocumentNotFoundError()

        # A failed rebuild must leave an existing active index readable.
        if doc.status != "ready":
            doc.status = "pending"
        doc.error_code = None
        doc.error_message = None
        await db.flush()
        await enqueue_job(
            db,
            job_type="document_reindex",
            target_id=document_id,
            partition_id=scope.partition_id,
            payload={"knowledge_base_id": doc.knowledge_base_id},
        )
        from app.db.models.source import SourceVersion

        await register_document(db, doc)
        version_ids = await db.scalars(select(SourceVersion.id).where(
            SourceVersion.document_id == doc.id,
        ))
        for version_id in version_ids:
            await enqueue_job(
                db, job_type="source_index", target_id=version_id, partition_id=scope.partition_id,
                payload={"rebuild": True},
            )
        await db.commit()
        from app.jobs.runtime import notify_job_worker

        notify_job_worker()

    # ── Delete ──────────────────────────────────────────────────

    @staticmethod
    async def delete(
        db: AsyncSession,
        scope: PartitionScope,
        document_id: str,
        background_tasks: BackgroundTasks,
    ) -> None:
        """Mark document for deletion. Requires editor or owner role."""
        if scope.role not in ("editor", "owner"):
            raise ForbiddenError("Only editors and owners can delete documents.")

        doc = await db.get(Document, document_id)
        if doc is None or doc.partition_id != scope.partition_id:
            raise DocumentNotFoundError()

        if doc.status != "deleting":
            original_sha256 = doc.sha256
            doc.status = "deleting"
            # The uniqueness constraint intentionally remains strict for active
            # documents. Quarantining the old digest releases it immediately so
            # users can upload the same content while cleanup retries in the
            # background.
            doc.sha256 = hashlib.sha256(
                f"deleting:{document_id}:{original_sha256}".encode()
            ).hexdigest()
        else:
            original_sha256 = None
        doc.error_code = None
        doc.error_message = None
        await db.flush()
        from app.verification.source_deletion import (
            redact_document_history,
            redact_verification_history,
        )

        checkpoint_threads = await redact_document_history(db, doc)
        await redact_verification_history(db, scope.partition_id, document_id=doc.id)
        await enqueue_job(
            db,
            job_type="document_delete",
            target_id=document_id,
            partition_id=scope.partition_id,
            payload={
                "knowledge_base_id": doc.knowledge_base_id,
                "stored_path": doc.stored_path,
                "original_name": doc.original_name,
                "original_sha256": original_sha256,
                "checkpoint_threads": checkpoint_threads,
            },
        )
        await db.commit()
        from app.jobs.runtime import notify_job_worker

        notify_job_worker()


def _new_id() -> str:
    """Generate a UUID4 string."""
    import uuid
    return str(uuid.uuid4())
