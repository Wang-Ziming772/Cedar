"""Public primary PDFs and supplementary readings have separate scopes."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.db.base import utcnow
from app.verification import engine
from app.verification.artifacts import prepare_evidence
from app.verification.papers.execution import _search_pairs, _supplement_urls
from app.verification.runtime import VerificationWorker
from app.verification.store import get_private_run
from app.web_search.base import FetchedPage
from app.web_search.fetcher import SafeWebFetcher
from tests.unit.test_paper_workbench import create, published, seed
from tests.unit.test_verification_runtime import AUTHOR, PARTITION, submit
from tests.unit.test_verification_runtime import verification_db as verification_db


def page(url, content="External MRR@10 reading", pdf=None):
    return FetchedPage(
        url=url,
        final_url=url,
        title="Public paper",
        content=content,
        content_length=len(pdf or content),
        fetched_at=utcnow(),
        mime_type="application/pdf" if pdf else "text/plain",
        pdf_bytes=pdf,
    )


@pytest.mark.parametrize(
    ("terms", "domains", "length"),
    [
        (["one", "two", "three", "four"], ["example.org"], 3),
        (["one", "two"], ["x.org", "y.org", "z.org"], 3),
        (["one"], ["x.org", "y.org"], 2),
        ([], ["example.org"], 0),
        (["one"], [], 0),
    ],
)
def test_public_search_respects_distinct_terms_and_budget(terms, domains, length):
    pairs = _search_pairs(terms, domains)
    assert len(set(pairs)) == len(pairs) == length
    assert {t for t, _ in pairs} == set(terms[:length])
    assert {d for _, d in pairs} == set(domains[:length])


async def test_public_search_disabled_separate_from_denied_and_empty(monkeypatch):
    url = "https://source.example/input"
    ctx = SimpleNamespace(
        inputs={
            "web_policy": {"official_urls": [url], "allow_search": True, "public_terms": ["term"]}
        },
        effective_web_domains=AsyncMock(return_value=[]),
    )
    gaps = []
    monkeypatch.setattr(settings, "web_search_enabled", False)
    assert await _supplement_urls(ctx, gaps) == [url]
    assert "已关闭" in gaps[-1]
    monkeypatch.setattr(settings, "web_search_enabled", True)
    assert await _supplement_urls(ctx, gaps) == [url]
    assert "域名" in gaps[-1]
    ctx.effective_web_domains.return_value = ["source.example"]
    monkeypatch.setattr("app.verification.papers.execution._discover", AsyncMock(return_value=[]))
    assert await _supplement_urls(ctx, gaps) == [url]
    assert "没有找到" in gaps[-1]


async def test_external_snapshots_are_revalidated_and_excluded_from_comparisons(
    verification_db,
    tmp_path,
    monkeypatch,
):
    await seed(verification_db)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "web_search_enabled", True)
    search_terms = []
    opened = []

    async def discover(self, partition_id, term, *, allowed_domains, **options):
        assert allowed_domains == ("source.example",)
        search_terms.append(term)
        return [SimpleNamespace(url="https://source.example/" + term)]

    async def fetch(self, url, *, authorize_url, allow_pdf):
        assert allow_pdf
        await authorize_url(url)
        opened.append(url)
        if url.endswith("/broken"):
            return None
        if url.endswith("/other"):
            return page(url, "Public note only. No score.")
        return page(url)

    monkeypatch.setattr(engine.WebSearchService, "discover", discover)
    monkeypatch.setattr(SafeWebFetcher, "fetch", fetch)
    rid = await submit(
        verification_db,
        create(
            goal="Internal private question",
            web_policy={
                "allow_search": True,
                "public_terms": ["first", "other", "broken"],
                "allowed_domains": ["source.example"],
                "official_urls": ["https://source.example/explicit"],
            },
        ),
    )
    worker = VerificationWorker(verification_db, engine.execute_verification)
    assert await worker.run_once()
    report = await published(verification_db, rid)
    assert search_terms == ["first", "other", "broken"]
    assert opened[0].endswith("/explicit") and len(opened) == 4
    assert len(report["external"]) == 2
    first, second = report["external"]
    assert first["matched"] and not second["matched"]
    assert first["preview"]["parse_build_id"] == first["build_id"]
    assert second["preview"]["excerpt"].startswith("Public note")
    assert report["quality"] == "partial"
    assert len(report["rows"]) == 3 and len(report["comparisons"]) == 3
    assert not {s["source_version_id"] for s in report["external"]} & {
        r["source_version_id"] for r in report["rows"]
    }
    assert all(
        any(s in gap for gap in report["external_gaps"]) for s in ["未能读取", "重复", "仅提供原文"]
    )
    async with verification_db() as db:
        run = await get_private_run(db, PARTITION, AUTHOR, rid)
        corrupt = copy.deepcopy(report)
        corrupt["external"][0]["preview"]["start"] += 1
        corrupt["external"][1]["preview"]["location"] = {"page": 777}
        corrupt["external"][1]["preview"]["parse_build_id"] = "fake"
        value, _, partial = await prepare_evidence(db, run, corrupt)
        assert partial and "preview" not in value["external"][0]
        ref = value["external"][1]["preview"]
        assert ref["parse_build_id"] != "fake" and ref["location"].get("page") != 777


def paper_bytes(*, blank=False):
    import pymupdf

    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": "A public study"})
        sheet = pdf.new_page()
        if not blank:
            sheet.insert_text((30, 50), "Example study of retrieval")
            for i, row in enumerate(
                [
                    ["Method", "MRR@10", "NDCG@10"],
                    ["Alpha", "35.8", "55.6"],
                    ["Beta", "34.5", "51.7"],
                ]
            ):
                for j, word in enumerate(row):
                    sheet.insert_text((30 + j * 100, 90 + i * 16), word, fontsize=10)
            sheet.insert_text((30, 138), "Table 1: MS MARCO Dev results in English.", fontsize=10)
        return pdf.tobytes()


@pytest.mark.parametrize(
    "bad",
    [
        "file:///C:/private.pdf",
        "http://source.example/paper.pdf",
        "https://127.0.0.1/a",
        "https://user:password@source.example/a",
        "https://source.example:80/paper.pdf",
        "https://source.example:1044/paper.pdf",
        "https://source.example/paper\n.pdf",
        "https://source.example\\evil.example/paper",
    ],
)
def test_import_requires_an_explicit_public_https_link(bad):
    from app.core.errors import InvalidRequestError
    from app.verification.web_source import _public_paper_url

    with pytest.raises(InvalidRequestError):
        _public_paper_url(bad)
    assert (
        _public_paper_url("https://arxiv.org/abs/1901.04085v5#page=3")
        == "https://arxiv.org/pdf/1901.04085v5"
    )


async def test_primary_import_rechecks_every_hop_and_live_write_policy(
    verification_db, tmp_path, monkeypatch
):
    from sqlalchemy import select

    from app.core.errors import InvalidRequestError
    from app.db.models.source import SourceVersion
    from app.verification.contracts import OutboundForbidden
    from app.verification.policy import PartitionEgressPolicy
    from app.verification.web_source import import_public_pdf

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    url = "https://source.example/original"
    actions = []

    async def read():
        return await import_public_pdf(verification_db, PARTITION, AUTHOR, url)

    async def fetch(self, value, *, authorize_url, allow_pdf):
        actions.append("open")
        await authorize_url(value)
        if _action == "html":
            return page(value)
        if _action == "blank":
            return page(value, pdf=paper_bytes(blank=True))
        if _action == "redirect":
            try:
                await authorize_url("https://other.example/same.pdf")
            except OutboundForbidden:
                return None  # fetcher suppressed the exception
        if _action == "downgrade":
            return page("http://source.example/file.pdf", pdf=paper_bytes())
        if _action == "change":
            async with verification_db() as db:
                db.add(PartitionEgressPolicy(partition_id=PARTITION, policy={"allow_web": False}))
                await db.commit()
        return page(value, pdf=paper_bytes())

    monkeypatch.setattr(SafeWebFetcher, "fetch", fetch)
    for _action in ("html", "blank"):
        with pytest.raises(InvalidRequestError):
            await read()
    for _action in ("redirect", "downgrade", "change", "denied"):
        with pytest.raises(OutboundForbidden):
            await read()
    assert len(actions) == 5
    async with verification_db() as db:
        assert not await db.scalar(select(SourceVersion).where(SourceVersion.kind == "web"))
    assert not list(tmp_path.rglob("original.pdf"))


async def test_primary_pdf_end_to_end_http_private_history_and_withdrawal(
    verification_db, tmp_path, monkeypatch
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from app.api.deps import CurrentUser, get_current_user
    from app.api.error_handlers import register_error_handlers
    from app.api.v1.sources import router as sources_router
    from app.api.v1.verification import router as verification_router
    from app.db.models.partition_member import PartitionMember
    from app.db.session import get_db
    from app.verification.artifacts import export_report
    from tests.unit.test_verification_runtime import COLLEAGUE

    await seed(verification_db)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    url = "https://arxiv.org/abs/1901.04085v5"
    data = paper_bytes()
    opens = []

    async def fetch(self, url, *, authorize_url, allow_pdf):
        await authorize_url(url)
        opens.append(url)
        assert allow_pdf
        return page(url, pdf=data)

    monkeypatch.setattr(SafeWebFetcher, "fetch", fetch)
    actor = AUTHOR

    async def dependency():
        async with verification_db() as db:
            yield db

    app = FastAPI()
    app.include_router(sources_router)
    app.include_router(verification_router)
    register_error_handlers(app)
    app.dependency_overrides[get_db] = dependency
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(actor, actor, actor, False)
    base = f"/partitions/{PARTITION}"
    versions = base + "/source-versions"
    import_url = versions + "/public-pdf"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(import_url, json={"url": url})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        item = response.json()
        vid = item["id"]
        assert opens == [url.replace("/abs/", "/pdf/")]
        assert item["label"] == "A public study"
        assert item["kind"] == "web" and item["mime_type"] == "application/pdf"
        assert not item["active_generation_id"] and not item["document_id"]
        assert (await client.post(import_url, json={"url": url})).json()["id"] == vid
        other = (await client.post(import_url, json={"url": "https://paper.example/mirror"})).json()
        preview = (await client.get(f"{versions}/{vid}/preview")).json()
        original = await client.get(preview["original_url"])
        assert original.content == data and original.headers["content-type"] == "application/pdf"
        assert len((await client.get(versions)).json()) == 3
        listed = versions + "?public_pdfs_only=true"
        assert {v["id"] for v in (await client.get(listed)).json()} == {vid, other["id"]}
        runs = base + "/verification-runs"
        task = create(paper_source_version_ids=["old", vid]).model_dump(mode="json")
        same = {**task, "paper_source_version_ids": [vid, other["id"]]}
        assert (await client.post(runs, json=same)).status_code == 400
        submission = await client.post(runs, json=task)
        assert submission.status_code == 202, submission.text
        rid = submission.json()["id"]
        worker = VerificationWorker(verification_db, engine.execute_verification)
        assert await worker.run_once()
        report = await published(verification_db, rid)
        assert report["sources"][1]["url"] == opens[0]
        assert opens[0] in export_report(report, "md")
        assert opens[0] in export_report(report, "csv")
        public_rows = [r for r in report["rows"] if r["source_version_id"] == vid]
        assert {r["cells"]["value"]["value"] for r in public_rows} == {"35.8", "34.5"}
        evidence = next(e for e in public_rows[0]["evidence"] if e["excerpt"] in ("35.8", "34.5"))
        endpoint = f"{base}/evidence/{evidence['span_id']}"
        assert (await client.get(endpoint)).json()["locator"]["page"] == 1
        assert len(opens) == 3  # Report execution and history only use the frozen sources.
        actor = COLLEAGUE
        assert not (await client.get(listed)).json()
        assert (await client.get(preview["original_url"])).status_code == 404
        assert (await client.get(endpoint)).status_code == 404
        assert (await client.post(runs, json=task)).status_code == 404
        actor = AUTHOR
        async with verification_db() as db:
            member = await db.scalar(
                select(PartitionMember).where(PartitionMember.user_id == AUTHOR)
            )
            member.role = "viewer"
            await db.commit()
            assert (await client.post(import_url, json={"url": url})).status_code == 403
            await db.delete(member)
            await db.commit()
        assert (await client.get(preview["original_url"])).status_code == 404
        assert (await client.get(f"{runs}/{rid}")).status_code == 404
        assert (await client.get(endpoint)).status_code == 404
