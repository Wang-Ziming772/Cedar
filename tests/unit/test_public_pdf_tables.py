"""A captured table and its numeric results share one physical-page locator."""

import pymupdf
import pytest

from app.ingestion.source_parser import parse_document, parse_public_pdf


@pytest.mark.parametrize("caption_above", [True, False])
def test_public_pdf_joins_a_caption_with_nearby_table_rows(caption_above: bool) -> None:
    caption = "Table 2: Retrieval accuracy."
    rows = (
        "Retriever    NQ     WQ     TREC",
        "Dense       78.4   79.1   81.2",
        "Sparse      68.4   69.1   71.2",
    )
    table = (caption, *rows) if caption_above else (*rows, caption)
    unrelated = "The following section describes 5 additional experiments."
    with pymupdf.open() as pdf:
        pdf.new_page()
        page = pdf.new_page()
        for offset, line in enumerate(table):
            page.insert_text((84, 80 + 20 * offset), line, fontsize=10, fontname="cour")
        page.insert_text((84, 160), unrelated, fontsize=10, fontname="cour")
        blocks = page.get_text("blocks", sort=True)
        body = pdf.tobytes()

    local = parse_document(body, ".pdf")
    public = parse_public_pdf(body)

    assert [span.text for span in local.spans] == [*table, unrelated]
    assert all(span.locator.get("table_id") == "2" for span in local.spans[:4])
    assert not local.spans[4].locator.get("table_id")
    dense_row = next(span for span in local.spans if "Dense" in span.text)
    cells = dense_row.locator["cell_ranges"][0]
    assert [dense_row.text[a:b] for a, b in cells] == ["Dense", "78.4", "79.1", "81.2"]
    assert local.coverage["missing_pages"] == [1]
    assert "TEXT_LAYER_ONLY" in local.coverage["reading_limits"]
    assert [span.text for span in public.spans] == ["\n".join(table), unrelated]
    locator = public.spans[0].locator
    assert locator["page"] == 2
    assert locator["bbox"] == [
        min(block[0] for block in blocks[:4]),
        min(block[1] for block in blocks[:4]),
        max(block[2] for block in blocks[:4]),
        max(block[3] for block in blocks[:4]),
    ]
