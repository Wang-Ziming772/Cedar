"""Immutable verification reports, edits, revision differences, and exports."""

from __future__ import annotations

import copy
import csv
import io
import json
from typing import Any, Literal
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidRequestError
from app.db.models.verification import ArtifactRevision, VerificationArtifact, VerificationRun
from app.verification.access import require_member, resolve_sources, selected_versions
from app.verification.contracts import RevisionConflict, RevisionEdit, VerificationNotFound
from app.verification.store import begin_write, timestamp

ArtifactFormat = Literal["md", "csv"]
FACT_FIELDS = {"old_value", "new_value", "conditions"}
EXPORT_FIELDS = (
    "id",
    "change",
    "old_value",
    "new_value",
    "conditions",
    "impact",
    "recommended_action",
    "review_notes",
    "status",
    "evidence",
    "prior_evidence",
    "assertions",
    "gaps",
    "row_url",
)


async def get_private_revision(
    db: AsyncSession, partition_id: str, user_id: str, artifact_id: str, revision: int
) -> tuple[VerificationArtifact, ArtifactRevision]:
    await require_member(db, partition_id, user_id)
    artifact = await db.get(VerificationArtifact, artifact_id)
    if artifact is None or artifact.partition_id != partition_id or artifact.created_by != user_id:
        raise VerificationNotFound()
    item = await db.get(ArtifactRevision, (artifact.id, revision))
    if item is None:
        raise VerificationNotFound()
    await resolve_sources(db, partition_id, item.source_version_ids, user_id=user_id)
    return artifact, item


def revision_snapshot(artifact: VerificationArtifact, revision: ArtifactRevision) -> dict:
    parent = (
        {"artifact_id": artifact.id, "revision": revision.parent_revision}
        if revision.parent_revision
        else None
    )
    return {
        **revision.report,
        "artifact_id": artifact.id,
        "revision": revision.revision,
        "parent_revision": parent,
        "current_revision": artifact.current_revision,
        "run_id": revision.run_id,
        "created_at": timestamp(revision.created_at),
        "quality": revision.quality,
    }


def report_changes(before: dict, after: dict) -> dict:
    previous = {row["id"]: row for row in before.get("rows", [])}
    current = {row["id"]: row for row in after.get("rows", [])}
    return {
        "added": [row_id for row_id in current if row_id not in previous],
        "modified": [
            row_id
            for row_id in current
            if row_id in previous and current[row_id] != previous[row_id]
        ],
        "removed": [row_id for row_id in previous if row_id not in current],
        "unverified": [
            row_id for row_id, row in current.items() if row.get("status") == "unverified"
        ],
        "title_changed": before.get("title") != after.get("title"),
    }


async def edit_revision(
    db: AsyncSession, partition_id: str, user_id: str, artifact_id: str, edit: RevisionEdit
) -> tuple[VerificationArtifact, ArtifactRevision]:
    await begin_write(db)
    await require_member(db, partition_id, user_id, write=True)
    artifact, base = await get_private_revision(
        db,
        partition_id,
        user_id,
        artifact_id,
        edit.base_revision,
    )
    if artifact.current_revision != base.revision:
        _, current = await get_private_revision(
            db,
            partition_id,
            user_id,
            artifact_id,
            artifact.current_revision,
        )
        raise RevisionConflict(
            details={
                "current_revision": current.revision,
                "changes": report_changes(base.report, current.report),
            }
        )

    report = copy.deepcopy(base.report)
    if edit.title is not None:
        report["title"] = edit.title
    rows = {row["id"]: row for row in report["rows"]}
    quality = base.quality
    paper = report.get("kind") == "paper_comparison"
    for row_edit in edit.rows:
        if row_edit.id not in rows:
            raise InvalidRequestError("修改的条目不在基础修订中。")
        row = rows[row_edit.id]
        if paper:
            from app.verification.papers.publication import apply_edit

            apply_edit(row, row_edit)
            continue
        if row_edit.cells is not None:
            raise InvalidRequestError("双版本核验不接受论文单元格。")
        changed_fields = {
            key: value
            for key, value in row_edit.model_dump(exclude={"id"}, exclude_none=True).items()
            if row.get(key) != value
        }
        row.update(changed_fields)
        if "recommendation" in changed_fields:
            row["recommendation_edited"] = True
        manual_facts = {key: value for key, value in changed_fields.items() if key in FACT_FIELDS}
        if manual_facts:
            row["status"] = "unverified"
            row["manual_facts"] = {**row.get("manual_facts", {}), **manual_facts}
            if row.get("evidence"):
                row["prior_evidence"] = row["evidence"]
            row["assertions"] = []
            row["evidence"] = []
            row["needs_verification"] = True
            quality = "partial"
    if paper:
        from app.verification.papers.comparability import refresh

        refresh(report)
        if report.get("unresolved"):
            quality = "partial"
    if report == base.report:
        return artifact, base
    report["changes"] = report_changes(base.report, report)
    item = _add_revision(
        db,
        artifact,
        base.run_id,
        report,
        quality,
        base.source_version_ids,
        base.revision,
    )
    await db.flush()
    return artifact, item


def _add_revision(
    db: AsyncSession,
    artifact: VerificationArtifact,
    run_id: str,
    report: dict,
    quality: str,
    source_version_ids: list[str],
    parent: int | None,
    *,
    make_current: bool = True,
) -> ArtifactRevision:
    artifact.last_revision += 1
    if make_current:
        artifact.current_revision = artifact.last_revision
    item = ArtifactRevision(
        artifact_id=artifact.id,
        revision=artifact.last_revision,
        parent_revision=parent,
        run_id=run_id,
        created_by=artifact.created_by,
        report=report,
        quality=quality,
        source_version_ids=source_version_ids,
    )
    db.add(item)
    return item


async def prepare_evidence(
    db: AsyncSession, run: VerificationRun, report: dict
) -> tuple[dict, list[str], bool]:
    """Materialize authoritative excerpts independently of executor payload wording."""
    from app.core.errors import AppError
    from app.verification.sources import get_span

    if run.inputs.get("task_type") == "paper_comparison":
        from app.verification.papers.publication import prepare_paper_evidence

        return await prepare_paper_evidence(db, run, report)
    value = copy.deepcopy(report)
    value.setdefault("title", run.inputs["goal"])
    value.setdefault("coverage", {})
    value.setdefault("unresolved", [])
    value.setdefault("sources", [])
    value["as_of"] = run.inputs["as_of"]
    value["scope"] = run.inputs["scope"]
    value["version_labels"] = {"old": run.inputs["old_label"], "new": run.inputs["new_label"]}
    source_ids = set(selected_versions(run.inputs))
    source_ids.update(source["source_version_id"] for source in value["sources"])
    role_sources = {role: run.inputs[f"{role}_source_version_id"] for role in ("old", "new")}
    rows_seen = set()
    incomplete = False
    spans: dict[str, Any] = {}
    for row in value.setdefault("rows", []):
        row_id = row["id"]
        if not isinstance(row_id, str) or not row_id or row_id in rows_seen:
            raise InvalidRequestError("核验结果中的条目标识无效。")
        rows_seen.add(row_id)
        checked = []
        for evidence in row.get("evidence", []):
            span_id, role = evidence["span_id"], evidence["role"]
            version_id = evidence["source_version_id"]
            role_matches = role_sources.get(role) == version_id or (
                role == "official" and version_id not in role_sources.values()
            )
            if not role_matches:
                continue
            if span_id not in spans:
                try:
                    spans[span_id] = await get_span(
                        db,
                        run.partition_id,
                        span_id,
                        user_id=run.created_by,
                    )
                except AppError as exc:
                    if exc.status_code not in (403, 404, 410):
                        raise
                    spans[span_id] = None
            span = spans[span_id]
            if span is None or span.source_version_id != version_id:
                continue
            frozen_build = run.inputs["source_builds"].get(version_id)
            if frozen_build and span.parse_build_id != frozen_build:
                continue
            excerpt = evidence.get("excerpt")
            if excerpt and (not isinstance(excerpt, str) or excerpt not in span.text):
                continue
            source_ids.add(version_id)
            checked.append(
                {
                    **evidence,
                    "excerpt": excerpt or span.text,
                    "display_location": evidence.get("display_location")
                    or evidence.get("location"),
                    "location": span.locator,
                }
            )
        if row.get("status") == "supported" and (
            not checked or len(checked) != len(row.get("evidence", []))
        ):
            row["status"] = "unverified"
            row["needs_verification"] = True
            for assertion in row.get("assertions", []):
                assertion["status"] = "unverified"
        if row.get("status") != "supported":
            incomplete = True
        row["evidence"] = checked
    return value, sorted(source_ids), incomplete


async def persist_report(
    db: AsyncSession, run: VerificationRun, report: dict, source_ids: list[str], quality: str
) -> ArtifactRevision:
    parent_ref = run.inputs.get("parent_revision")
    if parent_ref is None:
        artifact = VerificationArtifact(
            partition_id=run.partition_id,
            created_by=run.created_by,
            current_revision=0,
            last_revision=0,
        )
        db.add(artifact)
        await db.flush()
        report["changes"] = {**report_changes({}, report), **report.get("changes", {})}
        item = _add_revision(db, artifact, run.id, report, quality, source_ids, None)
    else:
        artifact, parent = await get_private_revision(
            db,
            run.partition_id,
            run.created_by,
            parent_ref["artifact_id"],
            parent_ref["revision"],
        )
        report["changes"] = {**report_changes(parent.report, report), **report.get("changes", {})}
        make_current = artifact.current_revision == parent.revision
        if not make_current:
            # Preserve both outcomes. The derived result remains accessible from its run.
            report["changes"]["conflicts"] = {"current_revision": artifact.current_revision}
        item = _add_revision(
            db,
            artifact,
            run.id,
            report,
            quality,
            source_ids,
            parent.revision,
            make_current=make_current,
        )
    await db.flush()
    return item


def _render_data(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _markdown(value: Any) -> str:
    return (
        _render_data(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("\r", "")
        .replace("\n", "<br>")
    )


def _safe_cell(value: Any) -> str:
    text = _render_data(value)
    if text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _evidence_text(evidence: list[dict], numbering: dict[str, str]) -> str:
    return "\n".join(
        " · ".join(
            [
                numbering[item["span_id"]],
                *(
                    _render_data(item.get(key))
                    for key in (
                        "role",
                        "source_version_id",
                        "span_id",
                        "display_location",
                        "location",
                        "excerpt",
                    )
                ),
            ]
        )
        for item in evidence
    )


def _export_row(row: dict, numbering: dict[str, str], report_url: str | None) -> dict:
    return {
        **row,
        "recommended_action": row.get("recommendation"),
        "review_notes": row.get("notes"),
        "evidence": _evidence_text(row.get("evidence", []), numbering),
        "prior_evidence": _evidence_text(row.get("prior_evidence", []), numbering),
        "row_url": f"{report_url}&{urlencode({'row': row['id']})}"
        if report_url and "id" in row
        else "",
    }


def export_report(report: dict, format: ArtifactFormat, *, report_url: str | None = None) -> str:
    if report.get("kind") == "paper_comparison":
        from app.verification.papers.export import export_papers

        return export_papers(report, format, report_url)
    span_ids = dict.fromkeys(
        item["span_id"]
        for key in ("evidence", "prior_evidence")
        for row in report["rows"]
        for item in row.get(key, [])
    )
    numbering = {span_id: f"S{index}" for index, span_id in enumerate(span_ids, start=1)}
    metadata = {
        "artifact_id": report["artifact_id"],
        "revision": report["revision"],
        "title": report["title"],
        "quality": report["quality"],
        "version_labels": report.get("version_labels"),
        "as_of": report.get("as_of"),
        "scope": report.get("scope"),
        "coverage": report.get("coverage"),
        "sources": report.get("sources"),
        "unresolved": report.get("unresolved"),
        "report_url": report_url,
    }
    if format == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow([*metadata, *EXPORT_FIELDS])
        for row in report["rows"] or [{}]:
            export = _export_row(row, numbering, report_url)
            writer.writerow(
                [
                    *(_safe_cell(value) for value in metadata.values()),
                    *(_safe_cell(export.get(key)) for key in EXPORT_FIELDS),
                ]
            )
        return "\ufeff" + buffer.getvalue()

    lines = [
        f"# {_markdown(report['title'])}",
        "",
        *(
            f"- **{key}** `{_markdown(value).replace(chr(96), '&#96;')}`"
            for key, value in metadata.items()
            if key not in ("title", "report_url")
        ),
        "",
        "| " + " | ".join(EXPORT_FIELDS) + " |",
        "| " + " | ".join("---" for _ in EXPORT_FIELDS) + " |",
    ]
    if report_url:
        lines[2:2] = [f"[打开这份修订](<{report_url}>)", ""]
    for row in report["rows"]:
        export = _export_row(row, numbering, report_url)
        cells = [
            f"[打开条目](<{export[key]}>)"
            if key == "row_url" and export.get(key)
            else _markdown(export.get(key))
            for key in EXPORT_FIELDS
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"
