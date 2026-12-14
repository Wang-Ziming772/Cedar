"""PDF column order, heading attribution, and stable source anchors."""

from pathlib import Path

import pytest

from app.ingestion.loaders import PDFLoader
from app.ingestion.pdf_layout import page_outline, page_segment, reading_order
from app.ingestion.source_parser import parse_document, parse_public_pdf
from app.ingestion.splitter import ChunkSplitter

PROSE = (
    "These methods are evaluated using the annotated passages in the collection.\n"
    "The experimental procedure is described in the following paragraphs.\n"
    "Only the matching documents are retained for evaluation."
)


def block(number, x, y, text=PROSE, *, w=224, h=55):
    return (x, y, x + w, y + h, text, number, 0)


def body(offset=0):
    return [
        block(offset, 46, 40, "2 Methods", h=12),
        block(offset + 1, 325, 41, "3 Results", h=12),
        block(offset + 2, 46, 66, "Left one\n" + PROSE),
        block(offset + 3, 325, 67, "Right one\n" + PROSE),
        block(offset + 4, 46, 136, "Left two\n" + PROSE),
        block(offset + 5, 325, 137, "Right two\n" + PROSE),
    ]


def test_two_column_bands_do_not_move_spanning_text_or_modify_coordinates():
    title = block(12, 36, 12, "A study of methods", w=500, h=12)
    table = block(13, 36, 205, "Table 1: Performance\nMethod\tA\tB\nBaseline\t12\t14", w=500)
    lower = [(x, y + 250, r, end + 250, *rest) for x, y, r, end, *rest in body(6)]
    items = [title, *body(), table, *lower]
    ordered = reading_order(items, 600)
    assert [x[5] for x in ordered] == [12, 0, 2, 4, 1, 3, 5, 13, 6, 8, 10, 7, 9, 11]
    assert {id(x) for x in items} == {id(x) for x in ordered}
    assert reading_order(items, 600, 90) == items
    assert reading_order(ordered, 600) == ordered


def test_table_cells_sidebars_and_no_gutter_keep_original_order():
    rows = [
        block(i, (45, 325)[i % 2], 50 + 30 * (i // 2), f"alpha beta gamma {i}", h=13)
        for i in range(20)
    ]
    sidebar = [x if x[0] < 300 else (*x[:2], x[0] + 60, *x[3:]) for x in body()]
    tight = [x if x[0] < 300 else (301, x[1], 550, *x[3:]) for x in body()]
    tight = [(*x[:2], 299, *x[3:]) if x[0] < 300 else x for x in tight]
    for items in rows, sidebar, tight:
        assert reading_order(items, 600) == items


def test_section_ranges_do_not_leak_across_overlapping_chunks():
    assert page_outline([[1, "Method", 1], [1, "Details", 1], [1, "Results", 2]]) == {2: "Results"}
    ordered = reading_order(body(), 600)
    page, final = page_segment(ordered, 5, "Previous", "3 Results")
    assert page["section"] is None and final == "3 Results"
    assert page["text"].index("Left two") < page["text"].index("3 Results")
    chunks = ChunkSplitter(chunk_size=170, chunk_overlap=10).split_pages([page])
    assert all(c["page"] == 5 for c in chunks)
    labels = {
        k: next(c["section"] for c in chunks if k in c["text"]) for k in ("Left one", "Right two")
    }
    assert labels == {"Left one": "2 Methods", "Right two": "3 Results"}
    assert all(c["section"] != "2 Methods" for c in chunks if "Right" in c["text"])
    both = ChunkSplitter(chunk_size=3000, chunk_overlap=10).split_pages([page])
    assert len(both) == 1 and both[0]["section"] is None
    continuation = [block(7, 30, 10), block(8, 30, 100, "4 Conclusion", h=12)]
    second, final = page_segment(continuation, 6, final, "4 Conclusion")
    assert second["section_ranges"][0][2] == "3 Results" and final == "4 Conclusion"


@pytest.mark.asyncio
async def test_real_pdf_has_same_reading_order_for_local_index_and_public_spans(tmp_path: Path):
    import pymupdf

    with pymupdf.open() as doc:
        p = doc.new_page(width=600, height=790)
        for x, title, side in [(45, "2 Methods", "Training"), (325, "3 Results", "Evaluation")]:
            p.insert_text((x, 45), title, fontsize=12)
            for k, y in enumerate((65, 180)):
                rect = pymupdf.Rect(x, y, x + 220, y + 105)
                assert p.insert_textbox(rect, f"{side} item {k}. {PROSE}", fontsize=9) > 0
        data = doc.tobytes()
    path = tmp_path / "columns.pdf"
    path.write_bytes(data)
    (page,) = await PDFLoader().load(path)
    for parsed in (parse_document(data, ".pdf"), parse_public_pdf(data)):
        assert parsed.page_count == 1
        merged = "\n".join(s.text for s in parsed.spans)
        assert merged == page["text"]
        assert merged.index("Training item 1") < merged.index("3 Results")
        for s in parsed.spans:
            assert s.section == ("2 Methods" if s.locator["bbox"][0] < 300 else "3 Results")
            assert s.locator["block"] > 0 and s.locator["page"] == 1
