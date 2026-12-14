"""Resumable, sequential paper reading inside the existing verification worker."""

from __future__ import annotations

import asyncio
import copy
from typing import TYPE_CHECKING

from app.core.config import settings
from app.core.errors import VectorStoreUnavailableError, WebSearchUnavailableError
from app.retrieval.diagnostics import RetrievalUnavailableError
from app.verification.access import selected_versions
from app.verification.comparison import rank_passages
from app.verification.contracts import (
    BUDGET_LIMITS,
    BudgetExceeded,
    ExternalCallUnknown,
    OutboundForbidden,
    ProviderUnavailable,
    VerificationResult,
)
from app.verification.engine import _discover, _open_web, _read_version, _search_local
from app.verification.papers.cells import Quote, make_row, source_blank, stable_id
from app.verification.papers.comparability import refresh
from app.verification.papers.extraction import (
    complete_once,
    fill_literal,
    reading_passages,
    reading_query,
)
from app.verification.papers.tables import table_rows
from app.verification.reading import pin_readable_build
from app.verification.sources import (
    SourceOriginalUnavailableError,
    resolve_version,
)

if TYPE_CHECKING:
    from app.verification.runtime import VerificationContext

_MAX_SPANS = 2200
_LIMITED = (
    OutboundForbidden,
    ExternalCallUnknown,
    ProviderUnavailable,
    BudgetExceeded,
    TimeoutError,
)


def _preserve(rows: list[dict], selected: list[dict]) -> tuple[list[dict], bool]:
    """A recheck cannot replace the chosen observation with another experiment."""
    if not selected:
        return rows, False
    by_anchor = {r["anchor"]: r for r in rows}
    result = []
    missed = False
    for previous in selected:
        match = by_anchor.get(previous["anchor"])
        if not match and previous["basis"] == "missing" and len(rows) == 1:
            match = rows[0]
        if match is None:
            match = copy.deepcopy(previous)
            match["recheck"] = "not_found"
            missed = True
        else:
            match = {
                **match,
                "id": previous["id"],
                "notes": previous["notes"],
                "recheck": "checked",
            }
        result.append(match)
    return result, missed


async def _paper(ctx: VerificationContext, vid: str, selected: list[dict]) -> dict:
    warning = await pin_readable_build(ctx, vid, layout=True)
    inputs = ctx.inputs
    items, descriptor, info = await _read_version(
        ctx,
        "paper",
        vid,
        inputs["source_builds"].get(vid),
        span_limit=_MAX_SPANS,
    )
    info["selected"] = len(items)
    info["supplement_passes"] = 0
    info["reviewed_rows"] = [r["id"] for r in selected]
    gaps = [warning] if warning else []
    if "SPAN_CHECKSUM_MISMATCH" in (info.get("issues") or []):
        gaps.append("原文片段校验失败，已跳过这篇论文。请检查原文件并重新解析。")
    elif not items:
        gaps.append("所选版本没有可读原文，需检查解析状态或文字层。")
    if missing := info.get("missing_pages"):
        gaps.append(f"存在未读页 {missing[:20]}。")
    if info.get("selection_truncated") or info.get("issues"):
        gaps.append("原文或读取范围不完整，以下仅覆盖已读内容。")
    anchors = {r["anchor"] for r in selected if r["basis"] != "missing"}
    blanks: list[dict] = []
    rows, count = await asyncio.to_thread(
        table_rows,
        items,
        inputs["goal"],
        inputs["metrics"],
        anchors=anchors or None,
        blanks=blanks,
    )
    info["table_hits"] = count
    info["explicit_blanks"] = len(blanks)
    if count > len(rows):
        gaps.append(f"共有 {count} 个候选结果，按相关性展示 {len(rows)} 个。")
    stop = "fields_complete"
    if items and ((not rows and not blanks) or any(r["gaps"] for r in rows)):
        # A single supplemental read for this paper's unresolved fields.
        query = reading_query(inputs, rows)
        candidates = []
        info["supplement_passes"] = 1
        if inputs["source_generations"].get(vid):
            await ctx.authorize([vid])
            diagnostics = {"paper": info}
            try:
                candidates = await _search_local(ctx, {"paper": items}, query, diagnostics, gaps)
            except (VectorStoreUnavailableError, RetrievalUnavailableError, TimeoutError):
                info["index_fallback"] = True
                gaps.append("本篇补查索引不可用，已改用冻结原文查找。")
        passages = await asyncio.to_thread(reading_passages, items, candidates, query)
        info["additional_span_ids"] = [p.id for p in passages]
        filled = fill_literal(rows, passages)
        stop = "no_new_evidence" if not filled else "supplement_limit"
        if inputs["allow_cloud"] and (not rows or any(r["gaps"] for r in rows)):
            try:
                changes = await complete_once(
                    ctx,
                    "paper-fields-" + stable_id(vid),
                    rows,
                    passages,
                )
                filled += changes
                stop = "supplement_limit" if filled else "no_new_evidence"
            except _LIMITED as exc:
                stop = "review_unavailable"
                info["review_error"] = type(exc).__name__
                gaps.append("本篇的模型补查未完成，保留已定位的原始表格。")
        info["filled"] = filled
        if rows and not any(r["gaps"] for r in rows):
            stop = "fields_complete"
    if blanks and stop == "fields_complete":
        stop = "source_blank"
    rows, missed = _preserve([*rows, *blanks], selected)
    if missed:
        gaps.append("指定实验未能再次定位，保留原修订内容与人工备注。")
    if not rows:
        stop = "not_found" if items else "unreadable"
        rows = [make_row(vid, "missing", "missing", {})]
        gaps.append("已读范围未找到符合目标、可定位到原文的实验数值。")
    info["stop_reason"] = stop
    return {"source": descriptor, "coverage": info, "rows": rows, "gaps": gaps}


async def _read_or_gap(ctx: VerificationContext, vid: str, selected: list[dict]) -> dict:
    """Checkpoint a source-local read error. Access, cancellation and lease errors propagate."""
    try:
        return await _paper(ctx, vid, selected)
    except (SourceOriginalUnavailableError, OSError, ValueError, ArithmeticError) as exc:
        # No provider message, filename from an exception, or content is persisted.
        issue = type(exc).__name__
    async with ctx.session_factory() as db:
        source = await resolve_version(db, ctx.partition_id, vid, user_id=ctx.user_id)
        descriptor = {
            "role": "paper",
            "source_version_id": vid,
            "label": source.label,
            "filename": source.original_name,
            "sha256": source.sha256,
            "build_id": ctx.inputs["source_builds"].get(vid),
        }
    rows, _ = _preserve([], selected)
    return {
        "source": descriptor,
        "coverage": {
            "selected": 0,
            "table_hits": 0,
            "issues": [issue],
            "stop_reason": "read_failed",
            "supplement_passes": 0,
            "reviewed_rows": [r["id"] for r in selected],
        },
        "rows": rows or [make_row(vid, "missing", "missing", {})],
        "gaps": [
            "本篇读取失败，保留上一修订，未重新核实所选行。"
            if selected
            else "本篇读取失败，未纳入计算。请检查原文件或解析结果。"
        ],
    }


def _search_pairs(terms: list[str], domains: list[str]) -> list[tuple[str, str]]:
    """Try each term and domain before repeating one. Never search a private goal."""
    if not domains or not terms:
        return []
    pairs = [
        (terms[i % len(terms)], domains[i % len(domains)])
        for i in range(max(len(terms), len(domains)))
    ]
    pairs.extend((term, domain) for term in terms for domain in domains)
    return list(dict.fromkeys(pairs))[: BUDGET_LIMITS["web_search"]]


async def _supplement_urls(ctx: VerificationContext, gaps: list[str]) -> list[str]:
    policy = ctx.inputs["web_policy"]
    urls = list(policy["official_urls"])
    if not policy["allow_search"]:
        return urls
    if not settings.web_search_enabled:
        gaps.append("公开搜索已关闭，仅尝试指定链接。")
        return urls
    if len(urls) >= BUDGET_LIMITS["web_open"]:
        gaps.append("指定链接已占满原文读取预算，未启动额外搜索。")
        return urls
    domains = await ctx.effective_web_domains()
    if not domains:
        gaps.append("当前工作区没有允许搜索的公开域名。")
        return urls
    terms = policy["public_terms"]
    pairs = _search_pairs(terms, domains)
    if len(terms) > len(pairs) or len(domains) > len(pairs):
        gaps.append("公开搜索受任务预算限制，未覆盖全部搜索词或域名。")
    discovered = []
    completed = 0
    for term, domain in pairs:
        try:
            discovered.extend(await _discover(ctx, term, domain))
            completed += 1
        except BudgetExceeded:
            gaps.append("公开搜索预算已用完。")
            break
        except (*_LIMITED, WebSearchUnavailableError):
            gaps.append("一项公开补充检索没有完成。")
    if completed and not discovered:
        gaps.append("在允许的域名内没有找到额外链接。")
    urls = list(dict.fromkeys([*urls, *discovered]))
    if len(urls) > BUDGET_LIMITS["web_open"]:
        gaps.append("公开原文读取预算有限，优先读取指定链接。")
    return urls[: BUDGET_LIMITS["web_open"]]


async def _external(ctx: VerificationContext, sources: list[dict]) -> tuple[list[dict], list[str]]:
    """Keep public readings separate, including mirrors of an already selected PDF."""
    gaps: list[str] = []
    result = []
    seen = set(selected_versions(ctx.inputs))
    hashes = {s["sha256"] for s in sources}
    for url in await _supplement_urls(ctx, gaps):
        try:
            snapshot = await _open_web(ctx, url)
            if "error" in snapshot:
                gaps.append("一项公开补充原文未能读取。")
                continue
            if snapshot["id"] in seen:
                gaps.append("已跳过与所选论文或其他链接重复的来源。")
                continue
            seen.add(snapshot["id"])
            passages, item, info = await _read_version(
                ctx,
                "external",
                snapshot["id"],
                snapshot["build"],
                span_limit=500,
            )
            if item["sha256"] in hashes:
                gaps.append("已跳过与所选论文或其他链接重复的来源。")
                continue
            if not passages:
                gaps.append("一项公开原文没有可用的文字片段。")
                continue
            hashes.add(item["sha256"])
            if info.get("selection_truncated") or info.get("missing_pages") or info.get("issues"):
                gaps.append(f"{item['label']} · 公开原文只读到部分内容。")
            query = " ".join(ctx.inputs["metrics"]) or ctx.inputs["goal"]
            ranked = await asyncio.to_thread(rank_passages, passages, query)
            hit = (ranked or passages)[0]
            start = len(hit.text) - len(hit.text.lstrip())
            item["preview"] = Quote(hit, start, min(len(hit.text), start + 350)).ref()
            item["matched"] = bool(ranked)
            item["page"] = hit.locator.get("page")
            if not ranked:
                gaps.append(f"{item['label']} · 已读范围未匹配目标词，仅提供原文预览。")
            result.append(item)
        except BudgetExceeded:
            gaps.append("公开原文读取预算已用完。")
            break
        except (
            *_LIMITED,
            WebSearchUnavailableError,
            SourceOriginalUnavailableError,
            OSError,
            ValueError,
        ):
            gaps.append("一项公开补充原文未能读取。")
    return result, list(dict.fromkeys(gaps))


async def compare_papers(ctx: VerificationContext) -> VerificationResult:
    """Each paper is checkpointed independently. Resume only work that did not finish."""
    inputs = ctx.inputs
    selected = set(inputs["row_ids"])
    parent = ctx.parent_report or {}
    old = parent.get("rows", [])
    versions = selected_versions(inputs)
    target = [
        v
        for v in versions
        if not selected
        or any(row["id"] in selected and row["source_version_id"] == v for row in old)
    ]
    prior = {s["source_version_id"]: s for s in parent.get("sources", [])}
    report = {
        "kind": "paper_comparison",
        "title": parent.get("title") or inputs["goal"][:250],
        "goal": inputs["goal"],
        "metrics": inputs["metrics"],
        "rows": [],
        "coverage": {},
        "sources": [],
        "reading_gaps": [],
    }
    done = 0
    for vid in versions:
        if vid not in target:
            paper = {
                "source": prior[vid],
                "coverage": parent["coverage"][vid],
                "rows": [row for row in old if row["source_version_id"] == vid],
                "gaps": parent["coverage"][vid].get("warnings", []),
            }
        else:
            await ctx.progress("reading_papers", done, len(target))
            lookup = [r for r in old if r["source_version_id"] == vid and r["id"] in selected]

            async def read(version=vid, requests=lookup):
                return await _read_or_gap(ctx, version, requests)

            paper = await ctx.step("paper-read-" + stable_id(vid), read, source_version_ids=[vid])
            done += 1
            await ctx.progress("reading_papers", done, len(target))
        report["sources"].append(paper["source"])
        report["coverage"][vid] = {**paper["coverage"], "warnings": paper["gaps"]}
        report["reading_gaps"].extend(
            f"{paper['source']['label']} · {gap}" for gap in paper["gaps"]
        )
        report["rows"].extend(copy.deepcopy(paper["rows"]))

    if selected:
        replacements = {r["id"]: r for r in report["rows"] if r["id"] in selected}
        report["rows"] = [copy.deepcopy(replacements.get(r["id"], r)) for r in old]
    else:
        report["rows"].sort(key=source_blank)
        if old:
            notes = {r["anchor"]: r["notes"] for r in old}
            for row in report["rows"]:
                row["notes"] = notes.get(row["anchor"], "")
    if parent:
        report["external"] = copy.deepcopy(parent.get("external", []))
        report["external_gaps"] = parent.get("external_gaps", [])
    else:
        report["external"], report["external_gaps"] = await _external(ctx, report["sources"])
    report["reading_gaps"].extend(report["external_gaps"])
    await ctx.progress("checking_conditions", done, len(target))
    refresh(report)
    partial = bool(report["unresolved"])
    return VerificationResult(
        report=report,
        quality="partial" if partial else "verified",
        stop_reason="paper_gaps" if partial else "paper_complete",
    )
