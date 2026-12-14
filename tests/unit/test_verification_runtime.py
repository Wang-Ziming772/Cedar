"""Exercise verification recovery, revision conflicts, and current authorization."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, ConnectError, ReadError, Request
from openai import APIConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.error_handlers import register_error_handlers
from app.api.v1.verification import router
from app.core.config import settings
from app.core.errors import ForbiddenError
from app.core.security import compute_token_digest
from app.db.base import Base, utcnow
from app.db.models.auth_session import AuthSession
from app.db.models.document import Document
from app.db.models.knowledge_base import KnowledgeBase
from app.db.models.partition import Partition
from app.db.models.partition_member import PartitionMember
from app.db.models.source import EvidenceSpan, ParseBuild
from app.db.models.user import User
from app.db.models.verification import VerificationEvent, VerificationRun, VerificationStep
from app.db.session import get_db
from app.verification.artifacts import edit_revision, get_private_revision
from app.verification.contracts import (
    BudgetExceeded,
    ExecutionStopped,
    ExternalCallUnknown,
    IdempotencyConflict,
    OutboundForbidden,
    ProviderUnavailable,
    RevisionConflict,
    RevisionEdit,
    RunCreate,
    VerificationNotFound,
    VerificationResult,
)
from app.verification.policy import PartitionEgressPolicy
from app.verification.runtime import VerificationWorker
from app.verification.sources import digest, register_document
from app.verification.store import cancel_run, create_run, get_private_run

PARTITION = "partition"
AUTHOR = "author"
COLLEAGUE = "colleague"
LOGIN_TOKEN = "test-verification-login"


@pytest.fixture
async def verification_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'verification.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db:
        for user in (AUTHOR, COLLEAGUE):
            db.add(User(id=user, username=user, display_name=user, password_hash="unused"))
        await db.flush()
        db.add(Partition(id=PARTITION, name="Scope", slug="scope", created_by=AUTHOR))
        await db.flush()
        db.add_all(
            [
                PartitionMember(partition_id=PARTITION, user_id=user, role="owner")
                for user in (AUTHOR, COLLEAGUE)
            ]
        )
        db.add(
            KnowledgeBase(
                id="kb",
                partition_id=PARTITION,
                name="Manuals",
                embedding_model="test",
                embedding_dimension=2,
                created_by=AUTHOR,
            )
        )
        db.add(
            AuthSession(
                user_id=AUTHOR,
                token_digest=compute_token_digest(LOGIN_TOKEN),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        await db.flush()
        for key, word in (("old", "previous"), ("new", "current"), ("replacement", "another")):
            document = Document(
                id=key,
                partition_id=PARTITION,
                knowledge_base_id="kb",
                uploaded_by=AUTHOR,
                original_name=f"{key}.md",
                stored_path=f"{key}.md",
                mime_type="text/markdown",
                size_bytes=50,
                sha256=key,
                status="ready",
            )
            db.add(document)
            await db.flush()
            version = await register_document(db, document)
            version.status = "ready"
            version.active_build_id = f"{key}-build"
            db.add(
                ParseBuild(
                    id=version.active_build_id,
                    source_version_id=key,
                    parser_version="test",
                    status="ready",
                    coverage={},
                )
            )
            db.add(
                EvidenceSpan(
                    id=f"{key}-span",
                    source_version_id=key,
                    parse_build_id=version.active_build_id,
                    ordinal=0,
                    section="Default",
                    locator={"paragraph": 1},
                    sha256=digest(f"An exact {word} value with context"),
                    text=f"An exact {word} value with context",
                )
            )
        await db.commit()
    yield factory
    await engine.dispose()


def request_body(**kwargs):
    body = {
        "client_request_id": "submit",
        "old_source_version_id": "old",
        "new_source_version_id": "new",
        "goal": "Check default values",
        **kwargs,
    }
    return RunCreate.model_validate(body)


async def submit(factory, request=None):
    async with factory() as db:
        run = await create_run(db, PARTITION, AUTHOR, request or request_body())
        await db.commit()
        return run.id


async def test_production_rollout_applies_to_pending_tasks(verification_db, monkeypatch):
    run_id = await submit(verification_db)
    worker = VerificationWorker(verification_db, executor)
    monkeypatch.setattr(settings, "app_env", "production")
    for selection in ("", "another-partition"):
        monkeypatch.setattr(settings, "verification_partition_ids", selection)
        assert await worker.claim() is None
    monkeypatch.setattr(settings, "verification_partition_ids", PARTITION)
    context = await worker.claim()
    assert context is not None and context.run_id == run_id


async def executor(context):
    await context.progress("checking_claims", completed=1, total=1)
    return VerificationResult(
        {
            "title": "Upgrade report",
            "rows": [
                {
                    "id": "default",
                    "change": "Default values",
                    "old_value": "previous",
                    "new_value": "current",
                    "status": "supported",
                    "recommendation": "Review callers",
                    "evidence": [
                        {
                            "span_id": "old-span",
                            "source_version_id": "old",
                            "role": "old",
                            "excerpt": "exact previous value",
                            "location": "Default",
                        },
                        {
                            "span_id": "new-span",
                            "source_version_id": "new",
                            "role": "new",
                            "excerpt": "exact current value",
                            "location": "Default",
                        },
                    ],
                }
            ],
        },
        "verified",
        "coverage_complete",
    )


async def test_concurrent_idempotency_and_private_terminal_replay(verification_db):
    first, second = await asyncio.gather(submit(verification_db), submit(verification_db))
    assert first == second
    with pytest.raises(IdempotencyConflict):
        await submit(verification_db, request_body(goal="Different goal"))

    worker = VerificationWorker(verification_db, executor)
    assert await worker.run_once()
    async with verification_db() as db:
        with pytest.raises(VerificationNotFound):
            await get_private_run(db, PARTITION, COLLEAGUE, first)
        run = await get_private_run(db, PARTITION, AUTHOR, first)
        assert run.status == "completed"
        artifact_id = run.artifact_id

    app = FastAPI()
    app.include_router(router)
    register_error_handlers(app)

    async def db_override():
        async with verification_db() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={settings.auth_session_cookie_name: LOGIN_TOKEN},
    ) as client:
        prefix = f"/partitions/{PARTITION}"
        response = await client.get(
            f"{prefix}/verification-runs/{first}/events",
            headers={"Last-Event-ID": "2"},
        )
        assert response.status_code == 200
        assert "event: queued" not in response.text
        assert "event: progress" in response.text
        assert "event: completed" in response.text and artifact_id in response.text
        reset = await client.get(f"{prefix}/verification-runs/{first}/events?after=999")
        assert "event: reset" in reset.text
        assert '"status":"completed"' in reset.text
        report = await client.get(f"{prefix}/artifacts/{artifact_id}/revisions/1")
        citation = report.json()["rows"][0]["evidence"][0]
        assert citation["excerpt"] == "exact previous value"
        assert citation["location"] == {"paragraph": 1}
        exported = await client.get(f"{prefix}/artifacts/{artifact_id}/revisions/1/export")
        assert exported.status_code == 200
        assert f"http://test/#/verification/{PARTITION}/{first}" in exported.text
        assert f"artifact={artifact_id}&revision=1&row=default" in exported.text


async def test_expired_lease_reuses_checkpoint_and_preserves_unknown_call(verification_db):
    run_id = await submit(verification_db, request_body(allow_cloud=True))
    dispatched = asyncio.Event()

    async def interrupted():
        dispatched.set()
        await asyncio.sleep(10)

    async def local():
        return {"data": "checkpoint"}

    worker = VerificationWorker(verification_db, executor)
    first = await worker.claim()
    assert first is not None
    assert (await first.step("local", local))["data"] == "checkpoint"
    old_call = asyncio.create_task(
        first.step("outbound", interrupted, outbound="model", input_tokens=100, output_tokens=20)
    )
    await asyncio.wait_for(dispatched.wait(), timeout=2)
    async with verification_db() as db:
        run = await db.get(VerificationRun, run_id)
        run.lease_expires_at = utcnow() - timedelta(seconds=1)
        await db.commit()
    old_call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old_call

    takeover = VerificationWorker(verification_db, executor)
    second = await takeover.claim()
    assert second is not None and second.generation > first.generation
    with pytest.raises(ExecutionStopped):
        await first.progress("stale")

    async def should_not_repeat():
        pytest.fail("Executed an already settled or unknown checkpoint")

    assert await second.step("local", should_not_repeat) == {"data": "checkpoint"}
    with pytest.raises(ExternalCallUnknown):
        await second.step("outbound", should_not_repeat, outbound="model")
    result = await executor(second)
    await takeover.publish(second, result)
    async with verification_db() as db:
        run = await db.get(VerificationRun, run_id)
        assert run.status == "completed" and run.quality == "partial"
        assert run.budget["unknown_external_calls"] == 1
        assert run.budget["used"]["input_tokens"] == 100
        assert run.budget["used"]["model"] == 1
        events = (
            await db.scalars(
                select(VerificationEvent)
                .where(VerificationEvent.run_id == run_id)
                .order_by(VerificationEvent.sequence)
            )
        ).all()
        assert [event.sequence for event in events] == list(range(1, run.event_sequence + 1))
        assert "recovered" in [event.kind for event in events]
        assert events[-1].kind == "completed"


async def test_cancel_revocation_and_outbound_budget(verification_db):
    run_id = await submit(verification_db, request_body(allow_cloud=True))
    worker = VerificationWorker(verification_db, executor)
    context = await worker.claim()
    assert context is not None
    async with verification_db() as db:
        db.add(
            PartitionEgressPolicy(
                partition_id=PARTITION,
                policy={"allowed_knowledge_base_ids": []},
            )
        )
        await db.commit()

    async def should_not_dispatch():
        pytest.fail("Dispatched an operation outside current policy")

    with pytest.raises(OutboundForbidden):
        await context.step("policy_denied", should_not_dispatch, outbound="model")

    with pytest.raises(ForbiddenError):
        async with verification_db() as db:
            member = await db.get(PartitionMember, (PARTITION, AUTHOR))
            member.role = "viewer"
            await db.commit()
        await context.step("denied", should_not_dispatch, outbound="model")
    async with verification_db() as db:
        run = await cancel_run(db, PARTITION, AUTHOR, run_id)
        assert run.status == "cancelled"
        await db.commit()
    async with verification_db() as db:
        run = await cancel_run(db, PARTITION, AUTHOR, run_id)
        assert run.budget["used"]["model"] == 0
        assert await db.scalar(select(VerificationStep.run_id)) is None
        await db.commit()
    with pytest.raises(ExecutionStopped):
        await worker.publish(context, await executor_result())


async def test_provider_transport_outcomes_preserve_budget_and_request_certainty(verification_db):
    run_id = await submit(verification_db, request_body(allow_cloud=True))
    worker = VerificationWorker(verification_db, executor)
    context = await worker.claim()
    assert context is not None
    request = Request("POST", "https://example.org")
    connected_attempts = 0
    unknown_attempts = 0

    async def not_dispatched():
        nonlocal connected_attempts
        connected_attempts += 1
        raise APIConnectionError(request=request) from ConnectError("connect not established")

    async def response_unknown():
        nonlocal unknown_attempts
        unknown_attempts += 1
        raise APIConnectionError(request=request) from ReadError("read interrupted")

    with pytest.raises(ProviderUnavailable):
        await context.step("model-connect", not_dispatched, outbound="model", input_tokens=100)
    with pytest.raises(ProviderUnavailable):
        await context.step("model-connect", not_dispatched, outbound="model", input_tokens=100)
    assert connected_attempts == 2

    for _ in range(2):
        with pytest.raises(ExternalCallUnknown):
            await context.step("model-read", response_unknown, outbound="model", input_tokens=100)
    assert unknown_attempts == 1
    async with verification_db() as db:
        run = await db.get(VerificationRun, run_id)
        assert run.budget["used"]["model"] == 3
        assert run.budget["used"]["input_tokens"] == 100
        assert run.budget["unknown_external_calls"] == 1


async def test_each_authorized_web_redirect_consumes_a_request(verification_db):
    origin = "https://docs.example.org/old"
    run_id = await submit(verification_db, request_body(web_policy={"official_urls": [origin]}))
    worker = VerificationWorker(verification_db, executor)
    context = await worker.claim()
    assert context is not None

    async def follow():
        with pytest.raises(OutboundForbidden):
            await context.charge_web_redirect("https://other.example.org/no", origin)
        for hop in range(5):
            await context.charge_web_redirect(f"https://docs.example.org/{hop}", origin)
        with pytest.raises(BudgetExceeded):
            await context.charge_web_redirect("https://docs.example.org/final", origin)
        return {"read": "finished"}

    assert await context.step("official", follow, outbound="web_open", web_target=origin) == {
        "read": "finished"
    }
    async with verification_db() as db:
        run = await db.get(VerificationRun, run_id)
        assert run.budget["used"]["web_open"] == 6


async def executor_result():
    return VerificationResult({"title": "Unused", "rows": []}, "verified", "done")


async def test_revision_edits_optimistic_branch_export_and_source_revocation(verification_db):
    run_id = await submit(verification_db)
    worker = VerificationWorker(verification_db, executor)
    assert await worker.run_once()
    async with verification_db() as db:
        root = await db.get(VerificationRun, run_id)
        artifact_id = root.artifact_id
    derived_id = await submit(
        verification_db,
        RunCreate.model_validate(
            {
                "client_request_id": "review",
                "parent_revision": {"artifact_id": artifact_id, "revision": 1},
                "row_ids": ["default"],
            }
        ),
    )
    first_edit = RevisionEdit.model_validate(
        {
            "base_revision": 1,
            "rows": [
                {
                    "id": "default",
                    "recommendation": '=HYPERLINK("https://example.org")',
                    "old_value": "amended",
                }
            ],
        }
    )
    async with verification_db() as db:
        _, edited = await edit_revision(db, PARTITION, AUTHOR, artifact_id, first_edit)
        assert edited.revision == 2 and edited.quality == "partial"
        assert edited.report["rows"][0]["status"] == "unverified"
        assert edited.report["rows"][0]["recommendation_edited"] is True
        assert edited.report["rows"][0]["manual_facts"] == {"old_value": "amended"}
        assert edited.report["rows"][0]["evidence"] == []
        assert edited.report["rows"][0]["prior_evidence"][0]["span_id"] == "old-span"
        await db.commit()
    async with verification_db() as db:
        with pytest.raises(RevisionConflict) as conflict:
            await edit_revision(db, PARTITION, AUTHOR, artifact_id, first_edit)
        assert conflict.value.details["current_revision"] == 2
    assert await worker.run_once()
    async with verification_db() as db:
        derived = await db.get(VerificationRun, derived_id)
        assert derived.artifact_id == artifact_id and derived.artifact_revision == 3
        _, branch = await get_private_revision(db, PARTITION, AUTHOR, artifact_id, 3)
        assert branch.report["changes"]["conflicts"]["current_revision"] == 2

        from app.verification.artifacts import export_report, revision_snapshot

        artifact, edited = await get_private_revision(db, PARTITION, AUTHOR, artifact_id, 2)
        report = revision_snapshot(artifact, edited)
        rows = list(csv.DictReader(io.StringIO(export_report(report, "csv").lstrip("\ufeff"))))
        assert rows[0]["recommended_action"].startswith("'=HYPERLINK(")
        assert rows[0]["revision"] == "2"
        assert "exact previous value" in export_report(report, "md")
        document = await db.get(Document, "old")
        document.status = "deleting"
        await db.commit()
    async with verification_db() as db:
        with pytest.raises(VerificationNotFound):
            await get_private_revision(db, PARTITION, AUTHOR, artifact_id, 1)
        with pytest.raises(VerificationNotFound):
            await get_private_run(db, PARTITION, AUTHOR, run_id)
