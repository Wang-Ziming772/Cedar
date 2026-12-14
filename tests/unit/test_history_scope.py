"""The whole previous turn must be in scope, including when no retrieval is run."""

from __future__ import annotations

import pytest

from app.agent.file_scope import blocked_history
from app.agent.service import AgentService, _saved_answer
from app.agent.supplement_state import SupplementStateService
from app.db.models import AgentRun, Conversation, Document, Message
from app.db.models.source import SourceVersion
from tests.unit.test_verification_runtime import AUTHOR, PARTITION
from tests.unit.test_verification_runtime import verification_db as verification_db

pytestmark = pytest.mark.asyncio


async def history(factory):
    async with factory() as db:
        db.add(Conversation(id="c", partition_id=PARTITION, created_by=AUTHOR, title="Test"))
        await db.flush()
        user = Message(
            id="question",
            partition_id=PARTITION,
            conversation_id="c",
            author_user_id=AUTHOR,
            role="user",
            content="Original question",
        )
        pending = {"status": "required", "source_run_id": "r", "original_question": user.content}
        assistant = Message(
            id="answer",
            partition_id=PARTITION,
            conversation_id="c",
            content="Result from a previous paper",
            role="assistant",
            trace_json={"supplement": pending},
            citations_json=[
                {
                    "source_type": "document",
                    "document_id": "old",
                    "source_version_id": "old",
                    "parse_build_id": "old-build",
                    "quote": "A private passage",
                    "source_id": "S1",
                }
            ],
        )
        db.add_all([user, assistant])
        await db.flush()
        db.add(
            AgentRun(
                id="r",
                partition_id=PARTITION,
                conversation_id="c",
                requested_by=AUTHOR,
                knowledge_base_ids_json=["kb"],
                user_message_id=user.id,
                assistant_message_id=assistant.id,
                status="completed",
                retrieval_mode="fallback",
                trace_json={"supplement": pending},
                client_request_id="saved",
            )
        )
        await db.commit()


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "kb",
        "public",
        "selection",
        "document",
        "version",
        "parse",
        "missing",
        "unknown",
        "withdrawn",
        "read_only",
        "snapshot",
    ],
)
async def test_rewrite_history_supplement_and_replay_share_one_source_boundary(
    verification_db, change
):
    await history(verification_db)
    service = AgentService(None, verification_db)
    async with verification_db() as db:
        answer = await db.get(Message, "answer")
        old = await db.get(Document, "old")
        kb, selected = ["kb"], []
        if change == "kb":
            kb = ["another-kb"]
        elif change == "public":
            kb = []
        elif change == "selection":
            selected = ["new"]
        elif change == "document":
            old.status = "deleting"
        elif change == "version":
            old.sha256 = "different-content"
        elif change == "parse":
            (await db.get(SourceVersion, "old")).active_build_id = "changed"
        elif change == "missing":
            answer.citations_json = [{"source_type": "document", "quote": "Legacy text"}]
        elif change == "unknown":
            answer.citations_json = [{"source_type": "document", "document_id": "absent"}]
        elif change == "withdrawn":
            answer.trace_json = {
                "fact_checks": [{"references": [{"document_id": "absent", "quote": "Removed"}]}],
            }
        elif change == "read_only":
            answer.trace_json = {"context_document_ids": ["old", "absent"]}
        elif change == "snapshot":
            answer.trace_json = {
                "document_evidence_snapshot": {"items": [{"document_id": "absent"}]}
            }
        await db.flush()
        params = {"knowledge_base_ids": kb, "selected": selected}
        recent = await service._load_recent_messages(db, PARTITION, "c", **params)
        snapshot = await service._load_context_snapshot(db, PARTITION, "c", **params)
        supplement = await SupplementStateService().load_latest_pending(
            db,
            partition_id=PARTITION,
            conversation_id="c",
            **params,
        )
        saved = await _saved_answer(
            db,
            await db.get(AgentRun, "r"),
            conversation_id="c",
            retrieval_mode="fallback",
            retry_from_run_id=None,
            question="Original question",
            **params,
        )
        if change == "none":
            assert recent[-1].content == answer.content
            assert snapshot["answer"] == answer.content and snapshot["citations"]
            assert supplement and supplement["citations"]
            assert saved is answer
        else:
            assert not recent
            assert not snapshot["answer"] and not snapshot["citations"]
            assert not snapshot["supplement_request"] and not snapshot["supplement_citations"]
            assert not supplement and saved is None
            # Changing the active scope never deletes the user's stored conversation.
            assert answer.content == "Result from a previous paper"


async def test_legacy_documents_and_web_only_turns(verification_db):
    def assistant(key, refs, **trace):
        return Message(id=key, role="assistant", citations_json=refs, trace_json=trace)

    messages = [
        assistant("web", [{"source_type": "web", "source_version_id": "public"}]),
        assistant("legacy", [{"document_id": "old", "quote": "previous"}]),
        assistant("files", [], context_kb_ids=["elsewhere"]),
        assistant("opaque", [], context_document_ids=["old"]),
    ]
    async with verification_db() as db:
        assert await blocked_history(db, PARTITION, messages, ["kb"], []) == {"files"}
        assert await blocked_history(db, PARTITION, messages, [], []) == {
            "files",
            "legacy",
            "opaque",
        }
        assert await blocked_history(db, "other", messages, ["kb"], []) == {
            "files",
            "legacy",
            "opaque",
        }
