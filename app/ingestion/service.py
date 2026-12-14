"""Ingestion service — orchestrates document loading, normalization, splitting, and indexing.

Coordinates the full pipeline:
    load → normalize → split → embed & index (Qdrant + BM25) → update status
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select, update

from app.core.config import settings
from app.db.models.document import Document
from app.db.session import async_session
from app.ingestion.loaders import LoaderFactory
from app.ingestion.splitter import ChunkSplitter

logger = logging.getLogger(__name__)


class IngestionService:
    """Orchestrates the document ingestion pipeline.

    All methods operate on document_id and manage their own DB sessions internally
    so they can be called as background tasks.
    """

    # ── Ingest ─────────────────────────────────────────────────

    @staticmethod
    async def ingest_document(document_id: str) -> None:
        """Full ingestion pipeline for a single document.

        Steps:
        1. Load document with format-specific loader
        2. Normalize extracted text
        3. Split into chunks
        4. Embed and index chunks in Qdrant + BM25
        5. Update document status to ready

        On error, sets document status to failed with error details.
        """
        async with async_session() as db:
            try:
                doc = await db.get(Document, document_id)
                if doc is None:
                    logger.error(f"Document {document_id} not found during ingestion.")
                    return
                if doc.status == "deleting" or doc.error_code == "DELETE_CLEANUP_FAILED":
                    return
                previous_index = doc.status == "ready"

                if not previous_index:
                    claimed = await db.scalar(update(Document)
                        .where(Document.id == document_id, _not_deleted())
                        .values(status="indexing").returning(Document.id))
                    if claimed is None:
                        return
                    await db.commit()

                # Load
                file_path = settings.files_path / doc.stored_path
                if not file_path.exists():
                    raise FileNotFoundError(f"File not found at {file_path}")

                _, ext = os.path.splitext(doc.original_name)
                loader = LoaderFactory.get_loader(extension=ext)
                segments = await loader.load(file_path)

                if not segments:
                    raise ValueError("No text content extracted from document.")

                # Split
                splitter = ChunkSplitter()
                if ext.lower() == ".pdf":
                    chunks = splitter.split_pages(segments)
                else:
                    chunks = splitter.split_segments(segments)

                if not chunks:
                    raise ValueError("No indexable text chunks extracted from document.")

                # A document is ready only after both vector and sparse indexes
                # were written successfully.
                from app.ingestion.indexer import Indexer

                indexer = Indexer()
                indexed_chunks = [
                    {
                        "content": c["text"],
                        "chunk_index": c["chunk_index"],
                        "page": c.get("page"),
                        "section": c.get("section"),
                        "token_count": c["token_count"],
                    }
                    for c in chunks
                ]
                try:
                    try:
                        await indexer.index_document(doc, indexed_chunks)
                    except Exception:
                        if not previous_index:
                            try:
                                await indexer.delete_document_points(
                                    partition_id=doc.partition_id,
                                    document_id=doc.id,
                                    knowledge_base_id=doc.knowledge_base_id,
                                )
                            except Exception:
                                logger.exception("Failed to clean a partial document index.")
                        raise
                finally:
                    await indexer.close()

                logger.info(
                    f"Ingested {document_id}: {len(chunks)} chunks, "
                    f"{sum(c['token_count'] for c in chunks)} estimated tokens."
                )

                # Mark as ready
                await db.execute(update(Document)
                    .where(Document.id == document_id, _not_deleted())
                    .values(
                        status="ready", indexed_at=datetime.now(UTC), error_code=None,
                        error_message=None, chunk_count=len(chunks),
                        page_count=len(segments) if ext.lower() == ".pdf" else None,
                    ))
                await db.commit()

            except Exception as exc:
                logger.exception(f"Ingestion failed for document {document_id}: {exc}")
                await db.rollback()
                # Re-fetch in a fresh session to update status
                await _set_failed(document_id, exc)
                raise

    # ── Reindex ────────────────────────────────────────────────

    @staticmethod
    async def reindex_document(document_id: str) -> None:
        """Reindex compatibility points while retaining the previous readable copy."""
        logger.info(f"Reindexing document {document_id}")
        await IngestionService.ingest_document(document_id)

    # ── Delete ─────────────────────────────────────────────────

    @staticmethod
    async def delete_document(document_id: str) -> None:
        """Delete a document: remove vectors, delete file from storage, remove DB record."""
        async with async_session() as db:
            try:
                doc = await db.get(Document, document_id)
                if doc is None:
                    logger.warning(f"Document {document_id} not found during deletion.")
                    return

                # Delete vectors from Qdrant + BM25
                from app.ingestion.indexer import Indexer
                from app.retrieval.verification import delete_document_generations
                from app.verification.sources import _checked_path

                indexer = Indexer()
                try:
                    await indexer.delete_document_points(
                        partition_id=doc.partition_id,
                        document_id=doc.id,
                        knowledge_base_id=doc.knowledge_base_id,
                    )
                finally:
                    await indexer.close()
                await delete_document_generations(db, doc.partition_id, document_id=doc.id)

                # Delete file from storage
                file_path = _checked_path(doc.stored_path, doc.partition_id)
                file_path.unlink(missing_ok=True)
                frozen_dir = _checked_path(
                    f"{doc.partition_id}/{doc.knowledge_base_id}/{doc.id}/.verification",
                    doc.partition_id,
                )
                expected_frozen_dir = (
                    settings.files_path.resolve() / doc.partition_id / doc.knowledge_base_id
                    / doc.id / ".verification"
                )
                if frozen_dir == expected_frozen_dir and frozen_dir.is_dir():
                    shutil.rmtree(frozen_dir)

                # Remove parent directory if empty
                parent_dir = file_path.parent
                try:
                    if parent_dir.exists() and not any(parent_dir.iterdir()):
                        parent_dir.rmdir()
                        # Try to clean up grandparent (kb dir)
                        grandparent = parent_dir.parent
                        if grandparent.exists() and not any(grandparent.iterdir()):
                            grandparent.rmdir()
                        # Try to clean up great-grandparent (partition dir)
                        great_grandparent = grandparent.parent
                        if great_grandparent.exists() and not any(great_grandparent.iterdir()):
                            great_grandparent.rmdir()
                except OSError:
                    pass  # best effort cleanup

                # Delete from DB
                await db.delete(doc)
                await db.flush()
                from app.verification.source_deletion import delete_empty_sources

                await delete_empty_sources(db, doc.partition_id, kb_id=doc.knowledge_base_id)
                await db.commit()
                logger.info(f"Deleted document {document_id}")

            except Exception as exc:
                logger.exception(f"Deletion failed for document {document_id}: {exc}")
                await db.rollback()
                raise

    @staticmethod
    async def delete_knowledge_base(partition_id: str, kb_id: str) -> None:
        """Delete a KB's vector/sparse indexes, files, and database record."""
        from app.db.models.knowledge_base import KnowledgeBase
        from app.ingestion.indexer import Indexer
        from app.retrieval.verification import delete_document_generations
        from app.verification.source_deletion import (
            purge_checkpoints,
            redact_document_history,
            redact_verification_history,
        )

        async with async_session() as db:
            kb = await db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.id == kb_id,
                    KnowledgeBase.partition_id == partition_id,
                )
            )
            if kb is None:
                return

            documents = await db.scalars(select(Document).where(
                Document.knowledge_base_id == kb_id, Document.partition_id == partition_id,
            ))
            threads: set[str] = set()
            for document in documents:
                document.status = "deleting"
                threads.update(await redact_document_history(db, document))
            await redact_verification_history(db, partition_id, kb_id=kb_id)
            await db.commit()
            await purge_checkpoints(sorted(threads))

            indexer = Indexer()
            try:
                await indexer.delete_knowledge_base_points(partition_id, kb_id)
            except Exception:
                logger.exception("Knowledge base index cleanup failed for %s", kb_id)
                raise
            finally:
                await indexer.close()
            await delete_document_generations(db, partition_id, kb_id=kb_id)

            files_root = settings.files_path.resolve()
            expected_directory = files_root / partition_id / kb_id
            kb_directory = expected_directory.resolve()
            if (
                kb_directory != expected_directory
                or kb_directory.parent.parent != files_root
            ):
                raise ValueError("Invalid knowledge base storage directory.")
            if kb_directory.exists():
                shutil.rmtree(kb_directory)

            await db.delete(kb)
            await db.commit()
            logger.info("Deleted knowledge base %s", kb_id)

    # ── Scan and recover ───────────────────────────────────────

    @staticmethod
    async def scan_and_recover() -> None:
        """Find documents stuck in pending/indexing/deleting states and resume processing.

        Called at application startup. Documents in:
        - 'pending' → re-trigger ingestion
        - 'indexing' → re-trigger ingestion (may have been interrupted)
        - 'deleting' → finish deletion
        """
        async with async_session() as db:
            # Pending documents
            pending_result = await db.execute(
                select(Document).where(Document.status == "pending")
            )
            pending_docs = pending_result.scalars().all()

            # Indexing documents (stuck mid-indexing)
            indexing_result = await db.execute(
                select(Document).where(Document.status == "indexing")
            )
            indexing_docs = indexing_result.scalars().all()

            # Deleting documents
            deleting_result = await db.execute(
                select(Document).where(Document.status == "deleting")
            )
            deleting_docs = deleting_result.scalars().all()

        total = len(pending_docs) + len(indexing_docs) + len(deleting_docs)
        if total > 0:
            logger.info(
                f"Recovery scan: {len(pending_docs)} pending, "
                f"{len(indexing_docs)} indexing, {len(deleting_docs)} deleting"
            )

        # Re-ingest pending and stuck-indexing documents (serial to avoid overwhelming Qdrant)
        for doc in [*pending_docs, *indexing_docs]:
            logger.info(f"Recovering: ingesting document {doc.id}")
            await IngestionService.ingest_document(doc.id)

        # Finish deletion for stuck-deleting documents
        for doc in deleting_docs:
            logger.info(f"Recovering: deleting document {doc.id}")
            await IngestionService.delete_document(doc.id)


async def _set_failed(document_id: str, exc: Exception) -> None:
    """Update a document's status to 'failed' with error details."""
    async with async_session() as db:
        try:
            doc = await db.get(Document, document_id)
            if doc is not None:
                await db.execute(update(Document)
                    .where(Document.id == document_id, _not_deleted())
                    .values(
                        status="ready" if doc.status == "ready" else "failed",
                        error_code=_map_error_code(type(exc).__name__),
                        error_message=(str(exc) or "Unknown error")[:500],
                    ))
                await db.commit()
        except Exception as inner:
            logger.exception(f"Failed to update error state for {document_id}: {inner}")
            await db.rollback()


_ERROR_CODE_MAP: dict[str, str] = {
    "FileNotFoundError": "FILE_NOT_FOUND",
    "OcrRequiredError": "OCR_REQUIRED",
    "UnsupportedFileTypeError": "UNSUPPORTED_FORMAT",
    "ValueError": "EXTRACTION_FAILED",
    "UnicodeDecodeError": "ENCODING_ERROR",
    "MemoryError": "FILE_TOO_LARGE",
}


def _map_error_code(exc_name: str) -> str:
    """Map exception class names to short error codes for the document record."""
    return _ERROR_CODE_MAP.get(exc_name, "INGESTION_ERROR")


def _not_deleted():
    return and_(
        Document.status != "deleting",
        or_(Document.error_code.is_(None), Document.error_code != "DELETE_CLEANUP_FAILED"),
    )
