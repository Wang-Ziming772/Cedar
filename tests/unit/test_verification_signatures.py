from __future__ import annotations

import pytest

from app.verification.comparison import Passage, checked_rows


def _passage(id: str, role: str, text: str, section: str = "Reader API") -> Passage:
    return Passage(id, role, f"version-{role}", text, section, 0, {"page": 2})


def _draft(subject: str, change: str, references: list[tuple[Passage, str]]) -> dict:
    return {
        "subject": subject,
        "change": change,
        "kind": "comparison",
        "status": "supported",
        "evidence": [{"id": passage.id, "quote": quote} for passage, quote in references],
    }


@pytest.mark.parametrize(
    ("subject", "change", "old_signature", "new_signature", "announcement"),
    [
        (
            "files.open.retries",
            "第二版新增 retries 关键字参数，默认值为 2",
            "files.open(path, mode='r')",
            "files.open(path, mode='r', *, retries=2)",
            "Changed in version 2: Added the retries parameter.",
        ),
        (
            "files.open signature",
            "Version 2 adds keyword-only parameter retries",
            "files.open(*path*,*mode='r'*)",
            "files.open(*path*,*mode='r'*,***,*retries=2*)",
            "Changed in version 2: Added the - *retries*parameter.",
        ),
        (
            "files.open()",
            "Version 2 added the retries parameter",
            "files.open(path, /) -> Reader",
            "files.open(\n    path, /, *, retries=2\n) -> Reader",
            "Added parameter retries to files.open().",
        ),
    ],
)
def test_parameter_addition_opens_both_complete_signatures(
    subject, change, old_signature, new_signature, announcement
):
    old = _passage("old-signature", "old", f"{old_signature}¶")
    new = _passage("new-signature", "new", f"`{new_signature}`\nOpens a file.")
    note = _passage("addition", "new", announcement, "Release changes")
    clipped = new_signature[new_signature.rindex("retries") :]
    draft = _draft(subject, change, [(note, note.text), (new, clipped)])
    pool = {p.id: p for p in (note, new)}

    [row] = checked_rows([draft], pool, old=[old], new=[new, note])

    assert row["evidence"] == [
        note.citation(announcement),
        old.citation(old_signature),
        new.citation(new_signature),
    ]
    assert row["status"] == "supported"
    assert pool[old.id] is old
    assert all(ref["excerpt"] in pool[ref["span_id"]].text for ref in row["evidence"])


@pytest.mark.parametrize(
    ("old_text", "new_text", "announcement"),
    [
        ("files.open(path)", "net.open(path, *, retries=2)", "Added the retries parameter."),
        ("net.open(path)", "files.open(path, *, retries=2)", "Added the retries parameter."),
        (
            "files.open(path)\nfiles.open(fd)",
            "files.open(path, *, retries=2)",
            "Added the retries parameter.",
        ),
        (
            "files.open(path)",
            "files.open(path, *, retries=2)\nfiles.open(fd, ...)",
            "Added the retries parameter.",
        ),
        ("files.open(path, ...)", "files.open(path, *, retries=2)", "Added the retries parameter."),
        ("files.open(path)", "files.open(path, *, retries=2", "Added the retries parameter."),
        (
            "files.open(path)",
            "files.open(path, *, retries=2, async_mode=False)",
            "Added the retries parameter.",
        ),
        ("files.open(path)", "files.open(*, path, retries=2)", "Added the retries parameter."),
        (
            "files.open(path)",
            "files.open(path, *, retries=2)",
            "Added the retries parameter to net.open().",
        ),
        (
            "files.open(path)",
            "files.open(path, *, retries=2)",
            "This version does not add the retries parameter.",
        ),
        (
            "files.open(path)",
            "files.open(path, *, retries=2)",
            "The next version will add the retries parameter.",
        ),
        ("files.open(path)", "files.open(path, *, retries=2)", "Retries defaults to 2."),
    ],
)
def test_parameter_addition_declines_ambiguous_or_unannounced_signatures(
    old_text, new_text, announcement
):
    old = _passage("old", "old", old_text)
    new = _passage("new", "new", new_text)
    note = _passage("addition", "new", announcement)
    draft = _draft("files.open.retries", "Added the retries parameter", [(note, note.text)])
    pool = {note.id: note}

    [row] = checked_rows([draft], pool, old=[old], new=[new, note])

    assert row["evidence"] == [note.citation(announcement)]
    assert row["status"] == "unverified"
    assert set(pool) == {note.id}


@pytest.mark.parametrize(
    "statement",
    [
        "In the next version we will add the retries parameter.",
        "Version 2 does not add the retries parameter.",
        "Does this add the retries parameter?",
        "Version 2 will add the retries parameter to files.open().",
        "Release 2 did add the retries parameter to net.open().",
    ],
)
def test_clipped_announcement_keeps_source_qualification(statement):
    old = _passage("old", "old", "files.open(path)")
    new = _passage("new", "new", "files.open(path, *, retries=2)")
    note = _passage("addition", "new", statement)
    excerpt = "add the retries parameter"
    draft = _draft("files.open.retries", "Added the retries parameter", [(note, excerpt)])

    [row] = checked_rows([draft], {note.id: note}, old=[old], new=[new, note])

    assert row["evidence"] == [note.citation(excerpt)]
    assert row["status"] == "unverified"


def test_added_signatures_are_only_available_after_draft_references_are_checked():
    old = _passage("old", "old", "files.open(path)")
    new = _passage("new", "new", "files.open(path, *, retries=2)")
    note = _passage("addition", "new", "Added the retries parameter to files.open().")
    addition = _draft("files.open.retries", "Added the retries parameter", [(note, note.text)])
    other_claim = _draft("something-else", "Another change", [(old, old.text), (new, new.text)])
    pool = {note.id: note}

    first, second = checked_rows([addition, other_claim], pool, old=[old], new=[new, note])

    assert {ref["span_id"] for ref in first["evidence"]} == set(pool) == {old.id, new.id, note.id}
    assert second["evidence"] == []
