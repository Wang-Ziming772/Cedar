"""Column alignment and message verification share the same table reader."""

import pytest

from app.agent.claim_review import split_claims
from app.agent.table_proof import assess_cells
from app.ingestion.structure import cell_ranges
from app.verification.comparison import Passage
from app.verification.papers.cells import text_of
from app.verification.papers.tables import table_rows

TABLE = """| Model | MRR@10 Dev | MRR@10 Eval |
| --- | ---: | ---: |
| BERT Base | 34.7 | |
| BERT Large | 36.5 | 35.8 |
| ColBERT | 34.9 | 34.9 |
| T5-large | | 37.1 |"""


def read(text=TABLE):
    passage = Passage("span", "paper", "doc", text, "", 0, {"page": 2})
    rows, _ = table_rows([passage], "", ["MRR@10"])
    return rows


def test_empty_column_does_not_shift_a_score():
    rows = read()
    assert [(text_of(r, "model"), text_of(r, "split"), text_of(r, "value")) for r in rows] == [
        ("BERT Base", "Dev", "34.7"),
        ("BERT Large", "Dev", "36.5"),
        ("BERT Large", "Eval", "35.8"),
        ("ColBERT", "Dev", "34.9"),
        ("ColBERT", "Eval", "34.9"),
        ("T5-large", "Eval", "37.1"),
    ]
    tabs = "model\tDev\tTest\nT5\t\t31"
    assert [[tabs[a:b] for a, b in line] for line in cell_ranges(tabs)][1] == ["T5", "", "31"]
    assert not cell_ranges("| a \\| b | c |\n| A | B |")


@pytest.mark.parametrize(
    "text,status,reason",
    [
        ("BERT Large 的 Eval 得分是 35.8", "supported", "table_cell"),
        ("BERT Large Eval MRR@10 为 35.8", "supported", "table_cell"),
        ("BERT Large（Eval MRR@10）为 35.8", "supported", "table_cell"),
        ("BERT Large (NQ) Eval MRR@10 为 35.8", "insufficient", "different_datasets"),
        ("BERT Large (NQ tuned) Eval MRR@10 为 35.8", "insufficient", "different_conditions"),
        ("BERT Large Eval MRR@10 为 36.5", "conflict", "value"),
        ("BERT Large Eval MRR@20 为 35.8", "insufficient", "different_metrics"),
        ("BERT Large 的 Eval 得分是 35.8%", "insufficient", "unit"),
        ("BERT Large 测试集得分是 35.8", "insufficient", "different_splits"),
        ("BERT Large MRR@10 是 35.8", "insufficient", "ambiguous_row"),
        ("ColBERT Eval MRR@10 is 34.9", "supported", "table_cell"),
    ],
)
def test_claim_must_resolve_the_row_and_column_before_looking_at_value(text, status, reason):
    claim = split_claims(text + "【S1】")[0]
    item = {
        "content": TABLE,
        "source_type": "document",
        "document_id": "doc",
        "source_version_id": "doc",
        "parse_build_id": "build",
        "span_id": "span",
    }
    proof = assess_cells(claim, item, read())
    finding, links = proof.finding, proof.references
    assert finding.status == status and finding.reason == reason
    if reason == "different_datasets":
        assert next(link["quote"] for link in links if link["field"] == "split") == "MRR@10 Eval"
    if status == "supported":
        assert {link["field"] for link in links} >= {"value", "model", "split"}
        assert all(TABLE[link["start"] : link["end"]] == link["quote"] for link in links)
        if "ColBERT" in text:
            assert links[0]["start"] == TABLE.rindex("34.9")


@pytest.mark.parametrize(
    "text",
    [
        "BERT Large Eval 得分是 35.8，证明它更强",
        "BERT Large Eval 得分是 35.8，优于其他所有系统",
        "BERT Large Eval 得分并非 35.8",
        "BERT Large Eval 得分提升到 35.8",
    ],
)
def test_measurement_does_not_certify_a_conclusion(text):
    claim = split_claims(text + "【S1】")[0]
    assert assess_cells(claim, {}, read()) is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("BERT Large 的 MRR@10 为：开发集（Dev）= 36.5，Eval 集（Eval）= 35.8", "supported"),
        ("BERT Large 的 Dev 和 Eval MRR@10 分别为 36.5、35.8", "supported"),
        ("BERT Large，Dev=36.5、Eval=35.8", "supported"),
        ("BERT Large，Dev=35.8、Eval=36.5", "conflict"),
        ("BERT Large 分数在 Dev 和 Eval 两列，MRR@10 开发集 36.5，Eval 集 35.8", "supported"),
        ("BERT Large 分数在 Dev 和 Eval 两列，MRR@10 开发集 35.8，Eval 集 36.5", "conflict"),
        ("BERT Large MRR@10, Eval 35.8, Dev 36.5", "supported"),
        ("BERT Large Dev and Eval MRR@10 are 36.5 and 35.8 respectively", "supported"),
        ("ColBERT Eval / Dev 的 MRR@10 依次为 34.9、34.9", "supported"),
        ("BERT Large MRR@10，Dev=35.8，Eval=36.5", "conflict"),
        ("BERT Large MRR@10，Dev=36.5，Eval=36.5", "conflict"),
        ("BERT Large MRR@10，Dev=36.5，Eval=35.8%", "insufficient"),
    ],
)
def test_never_sort_scores_to_match_the_table(text, expected):
    claim = split_claims(text + "【S1】")[0]
    item = {
        "content": TABLE,
        "source_type": "document",
        "document_id": "doc",
        "source_version_id": "doc",
        "parse_build_id": "build",
        "span_id": "span",
    }
    proof = assess_cells(claim, item, read())
    finding, links = proof.finding, proof.references
    assert finding.status == expected
    assert len([ref for ref in links if ref["field"] == "value"]) == 2
    assert len([ref for ref in links if ref["field"] == "model"]) == 1
    assert all(TABLE[ref["start"] : ref["end"]] == ref["quote"] for ref in links)


@pytest.mark.parametrize(
    "text",
    [
        "BERT Large Dev Eval MRR@10 36.5 35.8",
        "BERT Large MRR@10 Dev 36.5 Eval 35.8 Dev Eval",
        "BERT Large Dev / Eval 分别为 36.5、35.8",
        "BERT Large MRR@10 Dev 和 Eval，Eval 35.8、Dev 36.5",
        "BERT Large MRR@10，Dev=36.5，Eval=35.8，证明它最强",
        "BERT Large MRR@10，Dev=36.5，Dev=35.8",
        "BERT Large MRR@10，Dev=36.5，ColBERT Eval=34.9",
        "BERT Large 的 Dev 和 Eval MRR@10 分别为 36.5、35.8 或者更好",
    ],
)
def test_unknown_multiple_value_bindings_stay_unverified(text):
    claim = split_claims(text + "【S1】")[0]
    assert assess_cells(claim, {}, read()) is None


@pytest.mark.parametrize(
    "claim,status,reason",
    [
        ("BERT Large MRR@10 Eval 35.8（百分比形式）", "insufficient", "unconfirmed_unit"),
        ("BERT Large MRR@10 Eval 35.8，单位为百分数", "insufficient", "unconfirmed_unit"),
        ("Table 4: BERT Large MRR@10 Eval 35.8", "insufficient", "different_table"),
        ("表 4 的 BERT Large MRR@10 Eval 35.8", "insufficient", "different_table"),
        ("表 2 的 BERT Large MRR@10 Eval 35.8", "supported", "table_cell"),
    ],
)
def test_column_score_does_not_excuse_unverified_unit_or_table(claim, status, reason):
    item = {
        "content": TABLE,
        "source_type": "document",
        "document_id": "doc",
        "source_version_id": "doc",
        "parse_build_id": "build",
        "span_id": "span",
    }
    rows = read()
    for row in rows:
        for ref in row["evidence"]:
            ref["location"]["table_id"] = "2"
    finding = assess_cells(split_claims(claim + "【S1】")[0], item, rows).finding
    assert (finding.status, finding.reason) == (status, reason)


def _two_axes(*, malformed=False, off_center=False):
    """Simulated PDF coordinates. Repeated NQ/TREC headings share a top-k label."""
    lines = []
    content = ""

    def add(y, xs, labels):
        nonlocal content
        for x, label in zip(xs, labels, strict=True):
            start = len(content)
            content += label + "\n"
            lines.append([start, start + len(label), x - 8, y - 4, x + 8, y + 4])

    add(10, [45, 85, 145, 225], ["Training", "Retriever", "Top-5", "Top-50"])
    nums = [125, 165, 205, 245]
    add(20, nums, ["NQ", "TREC", "NQ", "SQuAD" if malformed else "TREC"])
    add(30, [45, 85, *nums], ["None", "BM25", "20", "30", "40", "50"])
    add(40, [85, *nums], ["DPR", "78.4", "61.1", "84.3", "72.3"])
    add(45, [20 if off_center else 45], ["Single"])
    add(50, [85, *nums], ["BM25+DPR", "76.5", "66.1", "84.8", "71.9"])
    add(60, [85, *nums], ["DPR", "79.4", "61.6", "84.9", "72.4"])
    add(65, [45], ["Multi"])
    add(70, [85, *nums], ["BM25+DPR", "78.9", "66.3", "87.1", "73.0"])
    add(100, [90], ["Table 2: Top-5 and Top-50 retrieval accuracy on test sets."])
    loc = {"page": 5, "table_id": "2", "table_lines": lines}
    p = Passage("span", "paper", "doc", content, "", 0, loc)
    rows, count = table_rows([p], "", [], limit=40)
    return _item(content), rows, count


def _item(content):
    return {
        "content": content,
        "source_type": "document",
        "document_id": "doc",
        "source_version_id": "doc",
        "parse_build_id": "build",
        "span_id": "span",
    }


VARIANTS = """| Model | MRR@10 Dev | MRR@10 Eval |
| --- | ---: | ---: |
| Atlas (Kim et al., 2022) | 14.8 | — |
| Atlas (our training) | 19.2 | 16.8 |
| Uni-Atlas (Kim et al., 2022) | 11.1 | 13.5 |
| T5-base [14] | 7.9 | 0 |
| T5-base (adapted) | - | 8.2 |"""


@pytest.mark.parametrize(
    "text,reason,model,score",
    [
        (
            "Atlas（Kim et al., 2022）Dev MRR@10 为 14.8",
            "table_cell",
            "Atlas (Kim et al., 2022)",
            "14.8",
        ),
        ("Atlas (our training) Dev MRR@10 为 19.2", "table_cell", "Atlas (our training)", "19.2"),
        ("Atlas (our training) Dev MRR@10 为 14.8", "value", "Atlas (our training)", "19.2"),
        (
            "Uni-Atlas (Kim et al., 2022) Eval MRR@10 为 13.5",
            "table_cell",
            "Uni-Atlas (Kim et al., 2022)",
            "13.5",
        ),
        (
            "Atlas (Kim et al., 2022) Eval MRR@10 为 0",
            "source_blank",
            "Atlas (Kim et al., 2022)",
            "—",
        ),
        ("T5-base[14] Eval MRR@10 是 0", "table_cell", "T5-base [14]", "0"),
        ("T5-base (adapted) Dev MRR@10 是 0", "source_blank", "T5-base (adapted)", "-"),
        ("T5-base (adapted) Eval MRR@20 是 8.2", "different_metrics", None, None),
        ("T5-base (new run) Eval MRR@10 是 8.2", "different_conditions", None, None),
        ("T5-base [27] Eval MRR@10 是 0", "different_conditions", None, None),
        ("T5-base Eval MRR@10 为 8.2", "ambiguous_row", None, None),
        ("Atlas (Dev) MRR@10 为 14.8", "ambiguous_row", None, None),
    ],
)
def test_row_variant_binds_before_score_and_retains_source_offsets(text, reason, model, score):
    passage = Passage("span", "paper", "doc", VARIANTS, "", 0, {"page": 2})
    markers = []
    rows, _ = table_rows([passage], "", ["MRR@10"], blanks=markers)
    (claim,) = split_claims(text + "【S1】")
    proof = assess_cells(claim, _item(VARIANTS), rows + markers)
    finding, links = proof.finding, proof.references
    assert finding.reason == reason and finding.locked
    assert finding.status == {"table_cell": "supported", "value": "conflict"}.get(
        reason, "insufficient"
    )
    if model:
        refs = {link["field"]: link["quote"] for link in links}
        assert refs["model"] == model and refs["value"] == score
        assert all(VARIANTS[link["start"] : link["end"]] == link["quote"] for link in links)


@pytest.mark.parametrize(
    "extra",
    ["，证明它显著优于其他系统", "，故平均吞吐为 10", "，与基线相差 2"],
)
def test_qualified_model_label_does_not_explain_extra_conclusions(extra):
    (claim,) = split_claims(f"Atlas (our training) Dev MRR@10 为 19.2{extra}【S1】")
    assert assess_cells(claim, _item(VARIANTS), read(VARIANTS)) is None


@pytest.mark.parametrize(
    "name,reason",
    [
        ("Fast-BM25", "table_cell"),
        ("Fast BM25", "table_cell"),
        ("FastBM25", "table_cell"),
        ("Slow-BM25", "different_objects"),
        ("Fast-BM25-lite", "different_objects"),
        ("Fast-BM25-v3", None),  # Explicit versions require a separate check.
        ("BM25", "different_objects"),
    ],
)
def test_known_family_is_not_a_license_to_ignore_other_model_tokens(name, reason):
    table = "| Model | MRR@10 Eval |\n| --- | ---: |\n| Fast-BM25 | 12.4 |"
    (claim,) = split_claims(f"{name} Eval MRR@10 为 12.4【S1】")
    proof = assess_cells(claim, _item(table), read(table))
    if reason is None:
        assert proof is None
    else:
        assert proof.finding.reason == reason


def _cell_claim(subject, heading, value):
    markdown = f"| Method | {heading} |\n|---|---|\n| {subject} | {value}【S2】【S5】 |"
    (claim,) = split_claims(markdown)
    assert claim.row and claim.source_ids == ("S2", "S5")
    return claim


@pytest.mark.parametrize(
    "subject,heading,value,status",
    [
        ("Single DPR", "NQ (Top-5)", "78.4", "supported"),
        ("Single DPR", "NQ (Top-5)", "79.4", "conflict"),
        ("Multi DPR", "NQ（Top 5）", "79.4", "supported"),
        ("Multi DPR", "TREC (Top-50)", "72.4", "supported"),
        ("Multi DPR", "NQ (Top-5)", "78.4", "conflict"),
        ("Single DPR", "NQ Accuracy (Top-50)", "84.3", "supported"),
        ("Single DPR", "NQ Accuracy (Top-50)", "78.4", "conflict"),
        ("Single DPR", "NQ (Top-50)", "78.4", "conflict"),
        ("Single DPR", "TREC (Top-5)", "78.4", "conflict"),
        ("Single DPR", "NQ (Top-10)", "78.4", "insufficient"),
        ("DPR", "NQ (Top-5)", "78.4", "insufficient"),
        ("Single Multi DPR", "NQ (Top-5)", "78.4", "insufficient"),
    ],
)
def test_shared_training_label_and_cutoff_both_need_evidence(subject, heading, value, status):
    item, rows, count = _two_axes()
    assert count == len(rows) == 20
    claim = _cell_claim(subject, heading, value)
    proof = assess_cells(claim, item, rows)
    finding, refs = proof.finding, proof.references
    assert finding.status == status
    if status == "supported":
        fields = {ref["field"]: ref["quote"] for ref in refs}
        assert fields["conditions"] == subject.split()[0]
        assert fields["dataset"] == heading.split()[0].split("（")[0]
        assert fields["k"] in {"Top-5", "Top-50"}
        assert fields["model"] == "DPR"
        assert fields["value"] == value
        assert all(item["content"][ref["start"] : ref["end"]] == ref["quote"] for ref in refs)


def test_inconsistent_header_or_off_center_setting_cannot_be_filled_forward():
    assert _two_axes(malformed=True)[2] == 0
    _, rows, _ = _two_axes(off_center=True)
    assert not any(text_of(row, "conditions") == "Single" for row in rows)
    assert not any(text_of(row, "value") == "78.4" for row in rows)


TIMED = """| Method | MRR@10 (Dev) | Latency (ms) |
| --- | ---: | ---: |
| ColBERT | 34.9 | 61 |
| BERT Large | 36.5 | 70 |"""


@pytest.mark.parametrize(
    "text,status",
    [
        ("ColBERT 的 Dev MRR@10 为 34.9，重排序时延为 61 ms", "supported"),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 0.061 秒", "supported"),
        ("ColBERT Dev MRR@10 = 34.9 and latency = 61 ms", "supported"),
        ("ColBERT 的 Dev MRR@10 为 61，时延为 34.9 ms", "conflict"),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 61 s", "conflict"),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 70 ms", "conflict"),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 61", "insufficient"),
        ("ColBERT 的 Dev MRR@10 为 34.9，另一模型的时延为 61 ms", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，未知算法的时延为 61 ms", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 61 ms，适合部署", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延为 61 ms（不含 BM25）", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，端到端时延为 61 ms", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，时延仅为 61 ms", None),
        ("ColBERT 的 Dev MRR@10 为 34.9，P99 时延为 61 ms", None),
    ],
)
def test_two_measures_cannot_be_swapped_or_assigned_to_another_model(text, status):
    p = Passage("span", "paper", "doc", TIMED, "", 0, {"page": 2})
    rows, _ = table_rows([p], "", [])
    claim = split_claims(text + "【S1】")[0]
    result = assess_cells(claim, _item(TIMED), rows)
    if not status:
        assert result is None
        return
    finding, refs = result.finding, result.references
    assert finding.status == status
    assert {ref["quote"] for ref in refs if ref["field"] == "value"} == {"34.9", "61"}
    assert len([ref for ref in refs if ref["field"] == "model"]) == 1
