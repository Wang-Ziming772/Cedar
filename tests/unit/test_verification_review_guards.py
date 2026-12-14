from __future__ import annotations

from copy import deepcopy

import pytest

from app.verification.engine import _apply_cutoff, _merge_parent, _same_review_context


@pytest.mark.parametrize(
    ("excerpt", "as_of", "expected"),
    [
        (
            "Published 2024-01-01. The default will change in a future release.",
            "2025-01-01",
            "unverified",
        ),
        ("Effective from 2024-05-01.", "2024-04-30", "unverified"),
        ("This change is effective on 2024-05-01.", "2024-05-01", "supported"),
        ("功能自 2024-05-01 起生效。", "2024-05-01", "supported"),
        ("Effective from 2024-02-30.", "2024-12-31", "unverified"),
    ],
)
def test_effective_cutoff_requires_explicit_valid_effective_date(excerpt, as_of, expected):
    sources = [{"source_version_id": "web", "published_at": "2024-01-01"}]
    rows = [
        {
            "change": "The new default is in effect",
            "status": "supported",
            "kind": "effective",
            "evidence": [{"role": "official", "source_version_id": "web", "excerpt": excerpt}],
        }
    ]

    _apply_cutoff(rows, sources, as_of)

    assert rows[0]["status"] == expected


@pytest.mark.parametrize("new_context", ["as_of", "scope", "official_snapshot", "same"])
def test_row_review_preserves_unselected_rows_only_with_same_context(new_context):
    sources = [
        {"role": "old", "source_version_id": "v1", "build_id": "b1"},
        {"role": "new", "source_version_id": "v2", "build_id": "b2"},
        {"role": "official", "source_version_id": "web", "build_id": "web-build"},
    ]
    inputs = {
        "goal": "Check port and timeout",
        "scope": {"old": "", "new": ""},
        "as_of": "2026-11-20",
    }
    first = {"id": "port", "change": "Port changed", "status": "supported"}
    second = {"id": "timeout", "change": "Timeout changed", "status": "supported"}
    parent = {**deepcopy(inputs), "sources": deepcopy(sources), "rows": [first, second]}
    if new_context == "as_of":
        inputs["as_of"] = "2026-11-01"
    if new_context == "scope":
        inputs["scope"]["new"] = "Port"
    if new_context == "official_snapshot":
        sources[2]["source_version_id"] = "new-audited-web-snapshot"

    same_context = _same_review_context(parent, sources, inputs)
    merged, _ = _merge_parent([first.copy()], parent, {first["id"]}, same_context)

    assert same_context is (new_context == "same")
    assert any(row["id"] == second["id"] for row in merged) is same_context
