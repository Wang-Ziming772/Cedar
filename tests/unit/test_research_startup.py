"""Opening a workspace must not turn legacy metadata into new embedding work."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.db.models import BackgroundJob, Document, SourceIndexGeneration, SourceVersion
from app.health import probes
from app.jobs.runtime import enqueue_recovery_jobs
from app.retrieval.reranker import reranker
from app.verification import reading
from app.verification.engine import execute_verification
from app.verification.runtime import VerificationWorker
from app.verification.sources import digest, list_versions
from app.verification.store import get_private_run
from tests.unit.test_paper_workbench import create, paper, published
from tests.unit.test_verification_runtime import AUTHOR, PARTITION, request_body, submit
from tests.unit.test_verification_runtime import verification_db as verification_db


@pytest.fixture
async def pending(verification_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    async with verification_db() as db:
        for key, value in (("old", "10"), ("new", "20"), ("replacement", "30")):
            content = ("# Settings\n\n" + paper(Model=key, Value=value)).encode()
            relative = f"{PARTITION}/kb/{key}/legacy.md"
            path = settings.files_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            document = await db.get(Document, key)
            document.stored_path = relative
            document.size_bytes = len(content)
            source = await db.get(SourceVersion, key)
            source.sha256 = document.sha256 = digest(content)
            source.active_build_id = None
            source.status = "pending"
            source.original_path = None
        await db.commit()
    return verification_db


async def test_opening_a_legacy_library_never_enqueues_backfill_or_parses_files(
    pending, monkeypatch
):
    fail = Mock(side_effect=AssertionError("Startup opened an original"))
    monkeypatch.setattr(reading, "prepare_document_version", fail)
    assert await enqueue_recovery_jobs(pending) == 0
    async with pending() as db:
        versions = await list_versions(db, PARTITION)
        assert await reading.pending_originals(db, PARTITION, versions) == {
            "old",
            "new",
            "replacement",
        }
        assert not await db.scalar(select(func.count()).select_from(BackgroundJob))
        assert not await db.scalar(select(func.count()).select_from(SourceIndexGeneration))
        assert all(v.status == "pending" and not v.active_build_id for v in versions)
        fail.assert_not_called()


@pytest.mark.parametrize("mode", ["paper", "versions"])
async def test_only_selected_originals_become_pinned_without_embeddings(pending, mode):
    request = (
        create(paper_source_version_ids=["old", "new"])
        if mode == "paper"
        else request_body(goal="compare MRR@10")
    )
    rid = await submit(pending, request)
    worker = VerificationWorker(pending, execute_verification)
    assert await worker.run_once()
    report = await published(pending, rid)
    assert report["rows"]
    assert {d["source_version_id"] for d in report["sources"]} == {"old", "new"}
    async with pending() as db:
        run = await get_private_run(db, PARTITION, AUTHOR, rid)
        for key in ("old", "new"):
            source = await db.get(SourceVersion, key)
            assert source.original_path and source.active_build_id
            assert source.active_build_id == run.inputs["source_builds"][key]
            assert run.inputs["source_generations"][key] is None
        untouched = await db.get(SourceVersion, "replacement")
        assert not untouched.active_build_id and not untouched.original_path
        assert not await db.scalar(select(func.count()).select_from(SourceIndexGeneration))
        assert not await db.scalar(select(func.count()).select_from(BackgroundJob))
    if mode == "paper":
        assert [r["cells"]["value"]["value"] for r in report["rows"]] == ["10", "20"]


async def test_no_new_parse_when_headroom_is_exhausted(pending, monkeypatch):
    check = Mock(side_effect=RuntimeError("memory"))
    monkeypatch.setattr(reading, "check_windows_memory", check)
    rid = await submit(pending, create(paper_source_version_ids=["old", "new"]))
    worker = VerificationWorker(pending, execute_verification)
    assert await worker.run_once()
    report = await published(pending, rid)
    assert report["quality"] == "partial"
    assert any("内存" in x for x in report["unresolved"])
    assert not any(r["evidence"] for r in report["rows"])
    async with pending() as db:
        assert all(not v.active_build_id for v in await list_versions(db, PARTITION))
    assert check.call_count == 2


def test_reranker_readiness_is_observational(monkeypatch):
    load = Mock(side_effect=AssertionError("Probe attempted a service call"))
    monkeypatch.setattr(reranker, "order", load)
    monkeypatch.setattr(settings, "reranker_provider", "none")
    assert probes._reranker_details()["status"] == "disabled"
    monkeypatch.setattr(settings, "reranker_provider", "remote_api")
    assert probes._reranker_details()["status"] == "configured"
    assert not probes._reranker_details()["network_probe"]
    load.assert_not_called()
