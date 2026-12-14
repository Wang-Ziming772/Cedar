from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.agent.web_evidence import refresh_runtime_facts, runtime_facts_for_retained
from app.api.deps import PartitionScope
from app.db.models.conversation import Conversation
from app.db.models.message import Message
from app.retrieval.sparse import FTSIndex
from app.services.conversation import ConversationService
from app.verification.comparison import (
    Passage,
    checked_rows,
    compare_literals,
    rank_passages,
    select_passages,
)
from app.verification.contracts import ExternalCallUnknown
from app.verification.engine import _audit_claims, _merge_parent, _review
from scripts.workbench_archive import backup, restore, verify


@pytest.mark.parametrize(("age", "valid"), [(None, False), (0, True), (91, False), (-1, False)])
def test_recent_information_requires_a_recent_publication(age, valid):
    now = datetime.now(UTC)
    item = {"source_type": "web", "accessed_at": now.isoformat()}
    if age is not None:
        item["published_at"] = (now - timedelta(days=age)).isoformat()
    facts = runtime_facts_for_retained(
        [],
        [item],
        [item],
        web_search_performed=True,
        needs_fresh_information=True,
        official_required=False,
    )
    assert facts.freshness_covered is valid
    assert (
        refresh_runtime_facts(
            facts, [item], needs_fresh_information=True, official_required=False
        ).freshness_covered
        is valid
    )


async def test_private_history_cursor_is_stable_during_new_writes(test_db):
    db = test_db
    scope = PartitionScope("alice", "p", "viewer")
    db.add(Conversation(id="conv", created_by="alice", partition_id="p", title="private"))
    dt = datetime.now(UTC)
    db.add_all(
        [
            Message(
                id=f"m{i:04d}",
                role="user",
                partition_id="p",
                conversation_id="conv",
                created_at=dt,
                content=f"m{i}",
            )
            for i in range(103)
        ]
    )
    await db.flush()
    service = ConversationService(db)
    new = await service.get_messages(scope, "conv", None, 50, "latest")
    assert [m["id"] for m in new] == [f"m{i:04d}" for i in range(53, 103)]
    db.add(
        Message(
            id="new",
            role="user",
            partition_id="p",
            conversation_id="conv",
            created_at=dt + timedelta(seconds=1),
            content="new",
        )
    )
    await db.flush()
    previous = await service.get_messages(scope, "conv", new[0]["id"], 50, "before")
    first = await service.get_messages(scope, "conv", previous[0]["id"], 50, "before")
    assert [m["id"] for m in first + previous + new] == [f"m{i:04d}" for i in range(103)]
    after = await service.get_messages(scope, "conv", new[-1]["id"])
    assert [m["id"] for m in after] == ["new"]


def test_missing_quotation_and_semantic_disagreement_downgrade_claims():
    left = Passage("A", "old", "v1", "port: 8080", "settings", 0, {"page": 1})
    right = Passage("B", "new", "v2", "port: 8081", "settings", 0, {"page": 4})
    result = compare_literals([left], [right])
    assert len(result) == 1
    assert [ref["span_id"] for ref in result[0]["evidence"]] == ["A", "B"]
    candidate = {
        "change": "port default",
        "status": "supported",
        "evidence": [{"id": "A", "quote": "8080"}, {"id": "B", "quote": "9000"}],
    }
    spans = {"A": left, "B": right}
    rows = checked_rows([candidate], spans)
    assert rows[0]["status"] == "unverified"
    candidate["evidence"][1]["quote"] = "8081"
    rows = checked_rows([candidate], spans)
    assert rows[0]["status"] == "supported"
    gaps = _review(
        rows,
        {
            "checks": [
                {
                    "id": rows[0]["id"],
                    "status": "unverified",
                    "reason": "Missing edition",
                    "query": "edition",
                }
            ]
        },
    )
    assert gaps == ["edition"]
    assert rows[0]["status"] == "unverified"
    original = {
        **rows[0],
        "notes": "已复核硬件版本",
        "recommendation": "通知维护组",
        "recommendation_edited": True,
    }
    rechecked, changes = _merge_parent(rows, {"rows": [original]}, {original["id"]}, True)
    assert (rechecked[0]["notes"], rechecked[0]["recommendation"]) == (
        "已复核硬件版本",
        "通知维护组",
    )


def test_literal_comparison_preserves_case_and_requires_identical_unqualified_scope():
    def field(key, role, text):
        return Passage(key, role, role, text, "Configuration", 0, {})

    rows = compare_literals([field("a", "old", "size: 5 MiB")], [field("b", "new", "size: 5 Mib")])
    assert len(rows) == 1 and rows[0]["status"] == "supported"
    rows = compare_literals(
        [field("a", "old", "timeout: 30 in self-managed cluster")],
        [field("b", "new", "timeout: 50 in hosted cluster")],
    )
    assert rows and all(row["status"] == "unverified" for row in rows)


@pytest.mark.parametrize(
    "old,new,field",
    [
        (
            "Default read timeout is 30 seconds.",
            "Default read timeout is 60 seconds.",
            "Default read timeout",
        ),
        ("The default batch size is 5.", "The default batch size is 6.", "Default batch size"),
        (
            "cache.enabled defaults to true",
            "cache.enabled defaults to false",
            "Default cache.enabled",
        ),
        ("请求超时的默认值为 0.5 秒。", "请求超时的默认值为 1.5 秒。", "请求超时默认值"),
        ("最大重试次数默认为3", "最大重试次数默认为4", "最大重试次数默认值"),
        ("自动同步默认是关闭。", "自动同步默认是开启。", "自动同步默认值"),
    ],
)
def test_default_declaration_pairs_only_the_exact_literals_and_keeps_both_sources(old, new, field):
    def compare(value):
        return compare_literals(
            [Passage("a", "old", "v1", old, "settings", 0, {"page": 1})],
            [Passage("b", "new", "v2", value, "settings", 0, {"page": 3})],
        )

    (row,) = compare(new)
    assert row["status"] == "supported" and row["basis"] == "literal"
    assert (row["change"], row["old_value"], row["new_value"]) == (field, old, new)
    assert [(ev["role"], ev["excerpt"]) for ev in row["evidence"]] == [("old", old), ("new", new)]
    assert row["id"] == compare(new)[0]["id"]
    assert not compare(old)


@pytest.mark.parametrize(
    "old,new",
    [
        ("Default timeout is 30 seconds.", "Default timeout is 60 minutes."),
        ("Default timeout is 30 s.", "Default timeout is 30 ms."),
        ("Default timeout is 30 s.", "Default timeout is now 60 s."),
        ("Default timeout is 30 s.", "Default timeout is 60 s when enabled."),
        ("Default timeout is 30 s.", "Default reconnect timeout is 60 s."),
        ("Default Timeout is 30 s.", "Default timeout is 60 s."),
        ("Default timeout is 30.", "Default timeout is true."),
        ("timeout defaults to 30", "timeout defaults to 60 for hosted accounts"),
        ("In cloud mode timeout defaults to 30", "In cloud mode timeout defaults to 45"),
        ("If enabled X defaults to 4", "If enabled X defaults to 8"),
        ("旧版本缓存默认为关闭", "旧版本缓存默认为开启"),
        ("请求超时默认为30秒", "请求超时将默认为60秒"),
        ("请求超时默认为30秒", "请求超时默认为60秒，仅限个人版"),
        ("请求超时默认为30秒", "请求超时默认为60秒，重试三次"),
    ],
)
def test_default_literal_pair_does_not_hide_changed_conditions_or_units(old, new):
    rows = compare_literals(
        [Passage("a", "old", "v1", old, "settings", 0, {})],
        [Passage("b", "new", "v2", new, "settings", 0, {})],
    )
    assert rows and all(row["status"] == "unverified" for row in rows)


def test_default_comparison_with_duplicate_fields_or_different_sections_remains_open():
    old = Passage("a", "old", "v1", "Default timeout is 30 s.", "web", 0, {})
    sibling = Passage("c", "old", "v1", "Default timeout is 90 s.", "web", 1, {})
    new = Passage("b", "new", "v2", "Default timeout is 45 s.", "web", 0, {})
    other = Passage("d", "new", "v2", "Default timeout is 45 s.", "sync", 1, {})
    for left, right in [([old, sibling], [new]), ([old], [other])]:
        rows = compare_literals(left, right)
        assert len(rows) == len(left) + len(right)
        assert all(row["status"] == "unverified" for row in rows)


@pytest.mark.parametrize(
    ("goal", "role", "counter", "expected"),
    [
        (
            "Check this claim: all builds support TLS by default.",
            "new",
            "TLS is optional",
            "conflict",
        ),
        ("Is TLS enabled?", "new", "TLS is optional", "unverified"),
        (
            "Check this claim: all builds support TLS by default.",
            "old",
            "TLS is optional",
            "unverified",
        ),
        (
            "Check this claim: all builds support TLS by default.",
            "new",
            "not in the manual",
            "unverified",
        ),
    ],
)
def test_user_premise_needs_verbatim_goal_and_independent_counterevidence(
    goal, role, counter, expected
):
    passage = Passage("p", role, "v", "TLS is optional for this build.", "", 0, {})
    candidate = {
        "change": "TLS configuration",
        "status": "conflict",
        "refuted_premise": "all builds support TLS by default",
        "evidence": [{"id": "p", "quote": passage.text}],
    }
    rows = checked_rows([candidate], {"p": passage}, goal=goal)
    assert rows[0]["status"] == "unverified"
    _review(
        rows, {"checks": [{"id": rows[0]["id"], "status": "conflict", "counterquote": counter}]}
    )
    assert rows[0]["status"] == expected
    if expected == "conflict":
        assert rows[0]["assertions"][0]["claim"] == candidate["refuted_premise"]


def test_lookup_finds_space_separated_plural_terms_in_compound_identifiers():
    notes = [
        Passage(str(i), "new", "v2", "Release notes for queries.", "", i, {}) for i in range(8)
    ]
    target = Passage("api", "new", "v2", "New batch-request handler", "", 8, {})
    assert rank_passages([*notes, target], "release notes for batch requests")[0] == target


def test_initial_evidence_also_covers_the_second_requested_identifier():
    frequent = [Passage(str(i), "new", "v", "socket port timeout", "API", i, {}) for i in range(12)]
    free = Passage("idle", "new", "v", "idle_mode", "API", 12, {})
    assert free in select_passages([*frequent, free], "socket port timeout and idle_mode", 4)


async def test_interrupted_audit_keeps_checked_rows_and_downgrades_other_batches(monkeypatch):
    from unittest.mock import AsyncMock

    from app.verification import engine

    async def model(_ctx, key, _prompt, data, _output, **_kwargs):
        if key.endswith("-1"):
            raise ExternalCallUnknown()
        return {
            "checks": [
                {"id": r["id"], "status": "supported", "reason": "direct quote"}
                for r in data["rows"]
            ]
        }

    monkeypatch.setattr(engine, "_model", model)
    rows = [
        {"id": str(i), "status": "supported", "change": "A change", "evidence": []}
        for i in range(9)
    ]
    _, problem = await _audit_claims(AsyncMock(), 0, rows, {}, {})
    assert isinstance(problem, ExternalCallUnknown)
    assert [r["status"] for r in rows] == ["supported"] * 4 + ["unverified"] * 5


@pytest.mark.parametrize("quote_matches", [False, True])
def test_single_release_statement_needs_a_matching_independent_quote(quote_matches):
    passage = Passage("p", "new", "v2", "In v2, Open is now named Connect.", "", 0, {})
    rows = checked_rows(
        [
            {
                "change": "Open renamed to Connect",
                "kind": "comparison",
                "status": "supported",
                "evidence": [{"id": "p", "quote": passage.text}],
            }
        ],
        {"p": passage},
    )
    assert rows[0]["status"] == "unverified"
    _review(
        rows,
        {
            "checks": [
                {
                    "id": rows[0]["id"],
                    "status": "supported",
                    "release_statement": passage.text if quote_matches else "unrelated",
                }
            ]
        },
    )
    assert rows[0]["status"] == ("supported" if quote_matches else "unverified")


def test_backup_can_restore_without_overwriting_an_installation(tmp_path):
    data = tmp_path / "original"
    files = data / "files" / "partition"
    files.mkdir(parents=True)
    (files / "manual.pdf").write_bytes(b"public source")
    fts_name = "search-fts5.sqlite3"
    FTSIndex(data / fts_name).replace_scope(
        "partition", "scope", [{"content": "indexed original"}],
    )
    db = sqlite3.connect(data / "app.db")
    try:
        db.execute("pragma journal_mode=wal")
        db.execute("create table reports(title text)")
        db.execute("insert into reports values('saved')")
        db.commit()
        archive = tmp_path / "checkpoint.zip"
        backup(data, archive)
        assert set(verify(archive)["sha256"]) == {"app.db", fts_name, "files/partition/manual.pdf"}
        with pytest.raises(ValueError):
            restore(archive, data)
        recovered = tmp_path / "recovered"
        restore(archive, recovered)
        copy = sqlite3.connect(recovered / "app.db")
        try:
            assert copy.execute("select title from reports").fetchone() == ("saved",)
        finally:
            copy.close()
        assert (recovered / "files/partition/manual.pdf").read_bytes() == b"public source"
        assert FTSIndex(recovered / fts_name).search(
            "partition", ["scope"], "indexed", top_k=1,
        )[0][0]["content"] == "indexed original"
    finally:
        db.close()
