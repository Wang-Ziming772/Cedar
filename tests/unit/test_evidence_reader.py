"""Exercise scoped evidence reads with frozen spans in SQLite."""

from contextlib import asynccontextmanager

import pytest

from app.agent.claim_review import review_answer
from app.agent.document_reading import match_ranges, pin_chunks, read_focus
from app.agent.file_scope import checked_files
from app.agent.nodes import make_validate_scope_node
from app.core.errors import DocumentNotReadyError, InvalidRequestError
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.source import EvidenceSpan, ParseBuild, Source, SourceVersion
from app.db.models.user import User
from app.verification.evidence_reader import expand_evidence, find_in_source, map_frozen_chunk
from app.verification.sources import SourceNotFoundError, digest

_SCOPE = {"user_id": "reader", "knowledge_base_ids": ("kb",), "document_ids": ("guide",)}


@pytest.fixture
async def sources(test_db):
    db = test_db
    for user in ("reader", "another-reader"):
        db.add(User(id=user, username=user, display_name=user, password_hash="fixture"))
    db.add(Partition(id="p", name="Partition", slug="p", created_by="reader"))
    db.add_all(
        [
            PartitionMember(partition_id="p", user_id=user, role="viewer")
            for user in ("reader", "another-reader")
        ]
    )
    db.add(
        KnowledgeBase(
            id="kb",
            partition_id="p",
            name="Read scope",
            created_by="reader",
            embedding_model="fixture",
            embedding_dimension=4,
        )
    )
    db.add(
        Document(
            id="guide",
            partition_id="p",
            knowledge_base_id="kb",
            uploaded_by="reader",
            original_name="guide.pdf",
            stored_path="guide.pdf",
            mime_type="application/pdf",
            size_bytes=42,
            sha256="guide-digest",
            status="ready",
        )
    )
    db.add_all(
        [
            Source(
                id="guide",
                partition_id="p",
                knowledge_base_id="kb",
                kind="document",
                identity="guide",
            ),
            Source(
                id="website",
                partition_id="p",
                owner_user_id="reader",
                kind="web",
                identity="https://example.com",
            ),
        ]
    )
    db.add_all(
        [
            SourceVersion(
                id="guide",
                source_id="guide",
                partition_id="p",
                kind="document",
                knowledge_base_id="kb",
                document_id="guide",
                original_name="guide.pdf",
                mime_type="application/pdf",
                label="1.0",
                sha256="guide-digest",
                original_path="frozen-guide.pdf",
                status="ready",
                active_build_id="guide-current",
            ),
            SourceVersion(
                id="web-version",
                source_id="website",
                partition_id="p",
                kind="web",
                original_name="Release",
                mime_type="text/html",
                label="1.0",
                sha256="web-digest",
                active_build_id="web-build",
                status="ready",
            ),
        ]
    )
    for build_id, version, parser in (
        ("guide-original", "guide", "cedar-1"),
        ("guide-current", "guide", "cedar-2"),
        ("web-build", "web-version", "cedar-1"),
    ):
        db.add(
            ParseBuild(
                id=build_id,
                source_version_id=version,
                parser_version=parser,
                status="ready",
                coverage={},
            )
        )
    for build, version, rows in (
        (
            "guide-original",
            "guide",
            [
                (1, "Compatibility", "Feature name"),
                (1, "Compatibility", "GOEXPERIMENT=rangefunc was required."),
                (1, "Compatibility", "This label is experimental."),
                (2, "Version table", "Different page and section"),
                (2, "Compatibility", "This matching label is a separate section."),
            ],
        ),
        (
            "guide-current",
            "guide",
            [
                (1, "Compatibility", "GOEXPERIMENT=rangefunc, 10%_literal"),
                (2, "Compatibility", "GOEXPERIMENT=rangefunc, 10%_literal"),
                (3, "Other", "goexperiment=rangefunc, 10%xliteral"),
            ],
        ),
        ("web-build", "web-version", [(None, "Status", "GOEXPERIMENT=rangefunc")]),
    ):
        for ordinal, (page, section, quote) in enumerate(rows):
            db.add(
                EvidenceSpan(
                    id=f"{build}-{ordinal}",
                    source_version_id=version,
                    parse_build_id=build,
                    ordinal=ordinal,
                    section=section,
                    locator={"page": page},
                    text=quote,
                    sha256=digest(quote),
                )
            )
    await db.flush()
    return db


async def test_missing_claim_uses_one_frozen_cross_page_read_without_changing_scope(sources):
    @asynccontextmanager
    async def session():
        yield sources

    neighbor = await sources.get(EvidenceSpan, "guide-original-3")
    neighbor.text = "默认超时为 30 秒。"
    neighbor.sha256 = digest(neighbor.text)
    await sources.flush()
    state = {
        "partition_id": "p", "user_id": "reader", "knowledge_base_ids": ["kb"],
        "selected_document_ids": ["guide"], "draft_answer": "默认超时为 30 秒【S1】",
        "relevant_evidence": [{
            "document_id": "guide", "source_type": "document", "span_id": "guide-original-2",
            "parse_build_id": "guide-original", "source_version_id": "guide",
            "content": "This label is experimental.",
        }],
    }
    checked = await review_answer(state, sessions=session)
    assert checked.checks[0]["expanded"] and checked.checks[0]["status"] == "supported"
    assert checked.checks[0]["references"][0]["page"] == 2
    assert checked.extra[0]["span_id"] == neighbor.id and checked.answer.endswith("【S2】")
    for change in ({"selected_document_ids": ["other"]}, {"user_id": "stranger"}):
        blocked = await review_answer({**state, **change}, sessions=session)
        assert not blocked.extra and not blocked.checks[0]["expanded"]
        assert blocked.checks[0]["status"] != "supported"


async def test_file_scope_is_strict_even_when_prompt_and_prior_answer_name_another_file(sources):
    @asynccontextmanager
    async def session():
        yield sources

    sources.add(Document(
        id="other", partition_id="p", knowledge_base_id="kb", uploaded_by="reader",
        original_name="other.pdf", stored_path="other.pdf", mime_type="application/pdf",
        size_bytes=7, sha256="other-digest", status="ready",
    ))
    await sources.flush()
    scope = await make_validate_scope_node(session)({
        "partition_id": "p", "user_id": "reader", "knowledge_base_ids": ["kb"],
        "selected_document_ids": ["guide"], "original_question": "请查 other.pdf",
        "prior_document_evidence": [{"document_id": "other"}],
    })
    assert scope["target_document_ids"] == ["guide"]
    assert scope["available_document_names"] == ["guide.pdf"]
    assert scope["source_lock"] == "named_document"
    for ids in ([], ["guide", "guide"]):
        with pytest.raises(InvalidRequestError):
            await checked_files(sources, "p", ["kb"], ids)
    for partition, kbs, ids in (
        ("q", ["kb"], ["guide"]), ("p", ["outside"], ["guide"]),
        ("p", ["kb"], ["guide", "unknown"]),
    ):
        with pytest.raises(DocumentNotReadyError):
            await checked_files(sources, partition, kbs, ids)
    doc = await sources.get(Document, "guide")
    doc.status = "deleting"
    await sources.flush()
    with pytest.raises(DocumentNotReadyError):
        await checked_files(sources, "p", ["kb"], ["guide"])


async def test_chunk_maps_to_several_original_spans_only_when_unique(sources):
    first = await sources.get(EvidenceSpan, "guide-current-1")
    second = EvidenceSpan(
        id="guide-extra", source_version_id="guide", parse_build_id="guide-current",
        ordinal=3, section="Notes", locator={"page": 2, "bbox": [1, 2, 3, 4]},
        text="Use  30 seconds on Linux", sha256=digest("Use  30 seconds on Linux"),
    )
    sources.add(second)
    await sources.flush()
    text = "10%_literal\nUse 30 seconds"
    assert not match_ranges(text, [first, second, first, second])
    item = {"document_id": "guide", "page": 2, "content": text, "content_sha256": digest(text)}
    state = {"partition_id": "p", "user_id": "reader", "knowledge_base_ids": ["kb"],
             "selected_document_ids": ["guide"]}
    await pin_chunks(sources, state, [item])
    a, b = item["anchors"]
    assert item["parse_build_id"] == "guide-current" and item["span_id"] == first.id
    assert first.text[a["start"]:a["end"]] == "10%_literal"
    assert second.text[b["start"]:b["end"]] == "Use  30 seconds"
    assert b["bbox"] == [1, 2, 3, 4]
    altered = {"document_id": "guide", "page": 2, "content": "60", "content_sha256": digest(text)}
    await pin_chunks(sources, state, [altered])
    assert "anchors" not in altered


async def test_sections_outline_and_cross_page_table_note(sources):
    for n, text in enumerate(["4.2 Results", "Table 3: NQ", "DPR  78.4", "Only dev queries."], 3):
        loc = {"page": 6 if n < 6 else 7}
        if n in (4, 5):
            loc["table_id"] = "3"
        sources.add(EvidenceSpan(
            id=f"t{n}", source_version_id="guide", parse_build_id="guide-current",
            ordinal=n, section="4.2 Results", locator=loc, text=text, sha256=digest(text),
        ))
    await sources.flush()
    outline = await find_in_source(sources, "p", "guide", "*", view="outline", **_SCOPE)
    assert [s.section for s in outline.spans] == ["Compatibility", "Other", "4.2 Results"]
    section = await find_in_source(sources, "p", "guide", "4.2", view="section", **_SCOPE)
    assert [s.id for s in section.spans] == ["t3", "t4", "t5", "t6"]
    table = await read_focus(sources, {
        "partition_id": "p", "user_id": "reader", "knowledge_base_ids": ["kb"],
        "target_document_ids": ["guide"], "original_question": "表3的结果仅针对哪个划分？",
    })
    assert [s["span_id"] for s in table[:2]] == ["t4", "t5"]
    assert any(s["page"] == 7 and s["content"] == "Only dev queries." for s in table)


async def test_exact_lookup_preserves_case_punctuation_and_full_quote(sources):
    query = "GOEXPERIMENT=rangefunc"
    first = await find_in_source(sources, "p", "guide", query, limit=1, **_SCOPE)
    assert [span.text for span in first.spans] == ["GOEXPERIMENT=rangefunc, 10%_literal"]
    assert first.truncated and first.next_offset == 1
    next_page = await find_in_source(
        sources, "p", "guide", query, offset=first.next_offset, **_SCOPE
    )
    assert [span.locator["page"] for span in next_page.spans] == [2]
    assert next_page.next_offset is None
    literal = await find_in_source(sources, "p", "guide", "%_literal", page=2, **_SCOPE)
    assert [span.id for span in literal.spans] == ["guide-current-1"]


async def test_expand_stays_in_anchor_build_and_contiguous_section(sources):
    anchor = "guide-original-1"
    context = await expand_evidence(sources, "p", anchor, scope="section", **_SCOPE)
    assert context.build.id == "guide-original"
    assert [span.id for span in context.spans] == ["guide-original-0", "guide-original-2"]
    page = await expand_evidence(sources, "p", anchor, scope="page", limit=1, **_SCOPE)
    assert page.truncated
    assert [span.id for span in page.spans] == ["guide-original-0"]


async def test_reader_rechecks_membership_kb_and_web_owner(sources):
    query = "GOEXPERIMENT=rangefunc"
    with pytest.raises(SourceNotFoundError):
        await find_in_source(
            sources,
            "p",
            "guide",
            query,
            user_id="reader",
            knowledge_base_ids=(),
        )
    with pytest.raises(SourceNotFoundError):
        await find_in_source(
            sources,
            "p",
            "web-version",
            query,
            user_id="another-reader",
            knowledge_base_ids=("kb",),
        )
    member = await sources.get(PartitionMember, ("p", "reader"))
    await sources.delete(member)
    await sources.flush()
    with pytest.raises(SourceNotFoundError):
        await expand_evidence(sources, "p", "guide-original-1", **_SCOPE)


async def test_legacy_mapping_requires_an_exact_unambiguous_frozen_span(sources):
    quote = "GOEXPERIMENT=rangefunc, 10%_literal"
    assert (
        await map_frozen_chunk(
            sources, "p", "guide", content=quote, fingerprint=digest(quote), page=None, **_SCOPE
        )
        is None
    )
    span = await map_frozen_chunk(
        sources, "p", "guide", content=quote, fingerprint=digest(quote), page=2, **_SCOPE
    )
    assert span.id == "guide-current-1"
