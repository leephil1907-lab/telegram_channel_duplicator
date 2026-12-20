from pathlib import Path

import fitz

from telegram_channel_duplicator.pdf_telegraph import convert_pdf


def test_extracts_pdf_text_without_rewriting(tmp_path: Path):
    pdf = tmp_path / "source.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Original wording: keep every word.")
    doc.save(pdf)
    doc.close()

    nodes = convert_pdf(pdf)
    text = "".join(
        child for node in nodes for child in node.get("children", [])
        if isinstance(child, str)
    )
    assert "Original wording: keep every word." in text


def test_rejects_non_pdf(tmp_path: Path):
    from telegram_channel_duplicator.pdf_telegraph import ConversionError
    bad = tmp_path / "source.txt"
    bad.write_text("not a pdf")
    try:
        convert_pdf(bad)
    except ConversionError as exc:
        assert "Not a readable PDF" in str(exc)
    else:
        raise AssertionError("Expected ConversionError")
