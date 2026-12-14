"""Deterministic resolution of explicitly named knowledge-base documents."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from typing import Literal, TypedDict


class AvailableDocument(TypedDict):
    """The minimal, serializable document record needed for name resolution."""

    document_id: str
    original_name: str


class NamedDocumentResolution(TypedDict):
    """A deterministic named-document lookup result."""

    status: Literal["none", "matched", "ambiguous"]
    document_ids: list[str]
    document_names: list[str]
    protected_aliases: list[str]


def _basename(value: str) -> str:
    return value.replace("\\", "/").rsplit("/", 1)[-1].strip()


def _canonical(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(char for char in normalized if char.isalnum())


def _document_aliases(name: str) -> list[str]:
    """Return display aliases in stable order, from short to fully qualified."""
    filename = _basename(name)
    if not filename:
        return []
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    aliases: list[str] = []

    first_token = re.match(r"([A-Z][A-Z0-9]{1,15})(?:[_\-\s]|$)", stem)
    if first_token:
        aliases.append(first_token.group(1).casefold())
    aliases.extend([stem.casefold(), filename.casefold()])
    return list(dict.fromkeys(alias for alias in aliases if _canonical(alias)))


def resolve_named_documents(
    question: str,
    documents: Sequence[AvailableDocument],
) -> NamedDocumentResolution:
    """Resolve a unique filename or acronym mentioned in ``question``.

    A match is only accepted when every mentioned alias identifies the same
    document.  Shared aliases are intentionally reported as ambiguous, so an
    LLM cannot silently pick a document on the user's behalf.
    """
    aliases_to_documents: dict[str, set[str]] = defaultdict(set)
    document_names: dict[str, str] = {}
    document_aliases: dict[str, list[str]] = {}

    for document in documents:
        document_id = str(document.get("document_id", "")).strip()
        original_name = _basename(str(document.get("original_name", "")))
        if not document_id or not original_name:
            continue
        aliases = _document_aliases(original_name)
        if not aliases:
            continue
        document_names[document_id] = original_name
        document_aliases[document_id] = aliases
        for alias in aliases:
            aliases_to_documents[_canonical(alias)].add(document_id)

    normalized_question = _canonical(question)
    matched_aliases: list[tuple[int, set[str]]] = []
    for alias_key, document_ids in aliases_to_documents.items():
        if alias_key and alias_key in normalized_question:
            matched_aliases.append((len(alias_key), document_ids))

    matched_ids: set[str] = set()
    if matched_aliases:
        # A full filename/stem is more specific than its short acronym.  This
        # lets "DSAP_A.pdf" select A even if both A and B share "DSAP".
        longest = max(length for length, _ in matched_aliases)
        for length, document_ids in matched_aliases:
            if length == longest:
                matched_ids.update(document_ids)

    if not matched_ids:
        return {
            "status": "none",
            "document_ids": [],
            "document_names": [],
            "protected_aliases": [],
        }
    if len(matched_ids) != 1:
        return {
            "status": "ambiguous",
            "document_ids": [],
            "document_names": [
                document_names[document_id]
                for document_id in document_names
                if document_id in matched_ids
            ],
            "protected_aliases": [],
        }

    document_id = next(iter(matched_ids))
    return {
        "status": "matched",
        "document_ids": [document_id],
        "document_names": [document_names[document_id]],
        "protected_aliases": document_aliases[document_id],
    }
