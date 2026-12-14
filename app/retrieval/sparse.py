"""Transactional SQLite FTS5 search for document chunks and frozen evidence."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from langchain_core.documents import Document

from app.core.config import settings
from app.core.errors import InvalidRequestError
from app.ingestion.structure import index_text
from app.retrieval.identifiers import exact_matcher, identifiers
from app.retrieval.ranking import cover_missing, merge_queries

_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af"
_WORDS = re.compile(rf"[{_CJK}]+|[^\W_]+", re.UNICODE)
_CJK_SEGMENT = re.compile(rf"^[{_CJK}]+$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    partition_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    section TEXT,
    terms TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entries_scope ON entries(partition_id, scope_id, document_id);
CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    terms, content='entries', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS entries_insert AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, terms) VALUES (new.id, new.terms);
END;
CREATE TRIGGER IF NOT EXISTS entries_delete AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, terms) VALUES ('delete', old.id, old.terms);
END;
"""


def tokenize(text: str) -> list[str]:
    """Preserve CJK keyword matching while splitting technical identifiers."""
    tokens: list[str] = []
    for word in _WORDS.findall(text.casefold()):
        # The Unicode word branch can consume CJK after a Latin prefix.
        for segment in re.split(rf"([{_CJK}]+)", word):
            if not segment:
                continue
            if _CJK_SEGMENT.fullmatch(segment):
                tokens.extend(segment)
                tokens.extend(segment[i : i + 2] for i in range(len(segment) - 1))
            else:
                tokens.append(segment)
    return tokens


class FTSIndex:
    """One sparse index, with atomic per-document and per-generation updates."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else settings.fts_path

    @contextmanager
    def _connect(self, *, create: bool = False) -> Iterator[sqlite3.Connection | None]:
        if not create and not self.path.is_file():
            yield None
            return
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=15)
        try:
            if not connection.execute("PRAGMA user_version").fetchone()[0]:
                # Ensure that readers only see a complete schema if writers race.
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript(
                    "BEGIN IMMEDIATE;\n" + _SCHEMA + "PRAGMA user_version=1; COMMIT;"
                )
            with connection:
                yield connection
        finally:
            connection.close()

    def _replace(
        self,
        partition_id: str,
        scope_id: str,
        rows: Sequence[dict[str, Any]],
        document_id: str | None = None,
    ) -> None:
        with self._connect(create=True) as connection:
            assert connection is not None
            if document_id is None:
                connection.execute(
                    "DELETE FROM entries WHERE partition_id=? AND scope_id=?",
                    (partition_id, scope_id),
                )
            else:
                connection.execute(
                    "DELETE FROM entries WHERE partition_id=? AND scope_id=? AND document_id=?",
                    (partition_id, scope_id, document_id),
                )
            connection.executemany(
                "INSERT INTO entries(partition_id, scope_id, document_id, section, terms, payload)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                (
                    (
                        partition_id,
                        scope_id,
                        document_id or str(row.get("document_id") or ""),
                        row.get("section"),
                        " ".join(tokenize(index_text(row))),
                        json.dumps(row, ensure_ascii=False),
                    )
                    for row in rows
                ),
            )

    def replace_scope(
        self,
        partition_id: str,
        scope_id: str,
        rows: Sequence[dict[str, Any]],
    ) -> None:
        self._replace(partition_id, scope_id, rows)

    def upsert_document(
        self,
        partition_id: str,
        scope_id: str,
        document_id: str,
        rows: Sequence[dict[str, Any]],
    ) -> None:
        self._replace(partition_id, scope_id, rows, document_id)

    def count(self, partition_id: str, scope_id: str, document_id: str | None = None) -> int:
        with self._connect() as connection:
            if connection is None:
                return 0
            if document_id is not None:
                query = (
                    "SELECT count(*) FROM entries "
                    "WHERE partition_id=? AND scope_id=? AND document_id=?"
                )
                return int(
                    connection.execute(query, (partition_id, scope_id, document_id)).fetchone()[0]
                )
            return int(
                connection.execute(
                    "SELECT count(*) FROM entries WHERE partition_id=? AND scope_id=?",
                    (partition_id, scope_id),
                ).fetchone()[0]
            )

    def delete_index(self, partition_id: str, scope_id: str) -> None:
        with self._connect() as connection:
            if connection is not None:
                connection.execute(
                    "DELETE FROM entries WHERE partition_id=? AND scope_id=?",
                    (partition_id, scope_id),
                )

    def delete_document(self, partition_id: str, scope_id: str, document_id: str) -> None:
        with self._connect() as connection:
            if connection is not None:
                connection.execute(
                    "DELETE FROM entries WHERE partition_id=? AND scope_id=? AND document_id=?",
                    (partition_id, scope_id, document_id),
                )

    def delete_partition(self, partition_id: str) -> None:
        with self._connect() as connection:
            if connection is not None:
                connection.execute("DELETE FROM entries WHERE partition_id=?", (partition_id,))

    def read_chunks(
        self,
        partition_id: str,
        kb_ids: list[str],
        document_ids: list[str] | None,
        *,
        chunk_ids: list[str] | None = None,
        indexes: list[int] | None = None,
    ) -> list[Document]:
        """Read scoped source text without needing the vector service or query tokens."""
        if not partition_id or not kb_ids or document_ids == [] or not (chunk_ids or indexes):
            return []
        where = ["partition_id = ?", "scope_id IN (SELECT value FROM json_each(?))"]
        args = [partition_id, json.dumps(kb_ids)]
        if document_ids:
            where.append("document_id IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(document_ids))
        if chunk_ids:
            where.append("json_extract(payload, '$.chunk_id') IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(chunk_ids))
        if indexes:
            where.append(
                "json_extract(payload, '$.chunk_index') IN (SELECT value FROM json_each(?))"
            )
            args.append(json.dumps(indexes))
        with self._connect() as conn:
            if conn is None:
                return []
            sql = "SELECT payload FROM entries WHERE " + " AND ".join(where) + " ORDER BY id"
            chunks = []
            for (raw,) in conn.execute(sql, args):
                row = json.loads(raw)
                if (
                    row.get("partition_id") != partition_id
                    or row.get("knowledge_base_id") not in kb_ids
                    or (document_ids and row.get("document_id") not in document_ids)
                ):
                    continue
                chunks.append(Document(
                    id=row["chunk_id"], page_content=row.pop("content"),
                    metadata={**row, "score": 0.0, "query_matches": []},
                ))
            return chunks

    def search(
        self,
        partition_id: str,
        scope_ids: Sequence[str],
        query: str,
        *,
        top_k: int,
        document_ids: Sequence[str] | None = None,
        sections: Sequence[str] = (),
    ) -> list[tuple[dict[str, Any], float]]:
        keys = identifiers(query)
        terms = list(dict.fromkeys(tokenize(" ".join([*keys, query]))))[:128]
        if not partition_id or not scope_ids or not terms or top_k <= 0 or document_ids == []:
            return []
        # All MATCH operators come from here, and the query is bound as a value.
        match = " OR ".join(f'"{term}"' for term in terms)
        parameters: list[str | int] = [match, partition_id, *scope_ids]
        placeholders = ",".join("?" for _ in scope_ids)
        sql = (
            "SELECT entries.payload, bm25(entries_fts) AS rank"
            " FROM entries_fts JOIN entries ON entries.id=entries_fts.rowid"
            " WHERE entries_fts MATCH ? AND entries.partition_id=?"
            f" AND entries.scope_id IN ({placeholders})"
        )
        if document_ids is not None:
            sql += " AND entries.document_id IN (" + ",".join("?" for _ in document_ids) + ")"
            parameters.extend(document_ids)
        if sections:
            sql += " AND entries.section IN (" + ",".join("?" for _ in sections) + ")"
            parameters.extend(sections)
        # Recheck the original text inside the authorized hits *before* LIMIT.
        # Compatible with existing FTS files. A model identifier near the bottom
        # of a long passage must not lose to many mentions of a different model.
        order = (
            "exact_id(coalesce(entries.section, '') || char(10) ||"
            " json_extract(entries.payload, '$.content')) DESC, " if keys else ""
        )
        sql += f" ORDER BY {order}rank ASC, entries.id ASC LIMIT ?"
        parameters.append(top_k)
        with self._connect() as connection:
            if connection is None:
                return []
            if keys:
                connection.create_function("exact_id", 1, exact_matcher(keys), deterministic=True)
            return [
                (json.loads(payload), -score)
                for payload, score in connection.execute(sql, parameters)
            ]


class SparseRetriever:
    """Run FTS5 BM25 off the async request loop."""

    def __init__(self, store: FTSIndex | None = None) -> None:
        self._store = store or FTSIndex()

    async def retrieve(
        self,
        queries: list[str],
        partition_id: str,
        knowledge_base_ids: list[str],
        *,
        document_ids: list[str] | None = None,
        top_k: int = 16,
        cover_documents: bool = False,
    ) -> list[Document]:
        if not partition_id or not knowledge_base_ids:
            raise InvalidRequestError("Sparse retrieval requires a partition and knowledge bases.")
        if not self._store.path.is_file():
            raise FileNotFoundError("The local full-text index is not available.")
        async def _lookup(
            query: str, ids: list[str] | None, limit: int,
        ) -> list[Document]:
            hits = await asyncio.to_thread(
                self._store.search,
                partition_id,
                knowledge_base_ids,
                query,
                top_k=limit,
                document_ids=ids,
            )
            keys = identifiers(query)
            matches = exact_matcher(keys)
            group: list[Document] = []
            for payload, score in hits:
                chunk_id = str(payload["chunk_id"])
                meta = dict(payload)
                content = meta.pop("content")
                exact_hits = matches(f"{meta.get('section') or ''}\n{content}") if keys else 0
                group.append(Document(
                    id=chunk_id, page_content=content,
                    metadata={**meta, "score": score, "query_matches": [query],
                              "exact_hits": exact_hits},
                ))
            return group

        groups = [await _lookup(query, document_ids, top_k) for query in queries]
        ranked = merge_queries(groups)
        if cover_documents and queries:
            return await cover_missing(
                ranked, document_ids, lambda target: _lookup(queries[0], [target], min(2, top_k))
            )
        return ranked
