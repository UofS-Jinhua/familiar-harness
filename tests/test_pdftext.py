"""Reading order and clean-up of PDF text, on real PDFs written with the layout each case needs."""

import re

from conftest import make_layout_pdf

from familiar.pdftext import extract

LEFT = [f"left line {i:02d} of the first column text" for i in range(1, 31)]
RIGHT = [f"right line {i:02d} of the second column" for i in range(1, 31)]


def two_columns(interleaved: bool) -> list[tuple]:
    left = [(72, 700 - 14 * i, 10, text) for i, text in enumerate(LEFT)]
    right = [(320, 700 - 14 * i, 10, text) for i, text in enumerate(RIGHT)]
    if interleaved:  # row by row, the order a careless writer uses: extractors then mix the columns
        return [piece for pair in zip(left, right) for piece in pair]
    return left + right


def body(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("--- page")]


def test_two_columns_drawn_line_by_line_come_out_column_by_column():
    text, pages = extract(make_layout_pdf([two_columns(interleaved=True)]))
    assert pages == 1
    assert body(text) == LEFT + RIGHT


def test_two_columns_in_column_order_are_kept_as_they_are():
    text, _ = extract(make_layout_pdf([two_columns(interleaved=False)]))
    assert body(text) == LEFT + RIGHT


def test_running_heads_and_page_numbers_are_dropped():
    page = [(72, 700 - 14 * i, 10, f"body text number {i} on this page") for i in range(12)]
    pages = [[(72, 760, 9, "Journal of Placeholder Studies"), (300, 40, 9, str(n))] + page for n in range(1, 4)]
    text, _ = extract(make_layout_pdf(pages))
    assert "Journal of Placeholder Studies" not in text
    assert not re.search(r"^\d$", text, re.M)
    assert text.count("body text number 0 on this page") == 3


def test_a_footnote_moves_out_of_the_paragraph_it_interrupts():
    left = [(72, 700 - 14 * i, 10, f"left column sentence part {i}") for i in range(20)]
    note = [(72, 90, 7, "1 A footnote at the foot of the left column.")]
    right = [(320, 700 - 14 * i, 10, f"right column sentence part {i}") for i in range(20)]
    text, _ = extract(make_layout_pdf([left + note + right]))
    lines = body(text)
    assert lines.index("left column sentence part 19") + 1 == lines.index("right column sentence part 0")
    assert lines[-2:] == ["[footnotes]", "1 A footnote at the foot of the left column."]


def test_table_cells_come_back_as_rows():
    rows = [("Method", "Score", "Cost"), ("Baseline", "49.0%", "1.00"), ("Ours", "78.1%", "0.25")]
    pieces = [(72, 650, 10, "Table 1: Results on the placeholder benchmark.")]
    for r, row in enumerate(rows):
        pieces += [(72 + 150 * c, 620 - 14 * r, 10, cell) for c, cell in enumerate(row)]
    text, _ = extract(make_layout_pdf([pieces]))
    assert text.startswith("--- page 1 --- [Table 1]\n")
    assert "Method | Score | Cost" in text and "Ours | 78.1% | 0.25" in text


def test_text_inside_a_figure_is_collapsed_where_the_figure_is():
    ticks = [(110 + 40 * i, 420, 8, str(i)) for i in range(6)] + [(100, 520, 8, "accuracy"), (300, 520, 8, "ours")]
    pieces = [(72, 700, 10, "The text before the figure."), *ticks,
              (72, 380, 10, "Figure 2: Accuracy against the number of steps."), (72, 360, 10, "The text after it.")]
    text, _ = extract(make_layout_pdf([pieces], images={0: (90, 400, 300, 150)}))
    assert body(text) == ["The text before the figure.", "[figure text: 0 1 2 3 4 5 accuracy ours]",
                          "Figure 2: Accuracy against the number of steps.", "The text after it."]
    assert "--- page 1 --- [Figure 2]" in text


def test_a_page_without_a_text_layer_says_to_look_at_it():
    text, pages = extract(make_layout_pdf([[(72, 700, 12, "A page with text.")], []],
                                          images={1: (0, 0, 612, 792)}))
    assert pages == 2
    assert "Read the PDF with page_number=2 to see it" in text
    assert "page_number=1" not in text


def test_a_word_split_at_the_end_of_a_line_is_joined_unless_the_document_hyphenates_it():
    pieces = [(72, 700, 10, "residual networks are easy to learn-"), (72, 686, 10, "ing and to train."),
              (72, 660, 10, "a natural-language prompt is short;"), (72, 646, 10, "one single natural-"),
              (72, 632, 10, "language instruction drives it.")]
    text, _ = extract(make_layout_pdf([pieces]))
    lines = body(text)
    assert "residual networks are easy to learning" in lines
    assert "one single natural-language" in lines
    assert "and to train." in lines


def test_a_broken_pdf_raises_instead_of_returning_nothing():
    import pytest

    with pytest.raises(Exception):
        extract(b"%PDF-1.4\nnot really a pdf")
