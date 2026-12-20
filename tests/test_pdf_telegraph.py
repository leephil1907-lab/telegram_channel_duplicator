from pathlib import Path
from typing import Any

import fitz
import pytest

from telegram_channel_duplicator.pdf_telegraph import ConversionError, convert_pdf


def _flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_flatten_text(item) for item in value)
    if isinstance(value, dict):
        return _flatten_text(value.get("children", []))
    return ""


def test_extracts_pdf_text_without_rewriting(tmp_path: Path):
    pdf = tmp_path / "source.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Original wording: keep every word.")
    doc.save(pdf)
    doc.close()

    nodes = convert_pdf(pdf)
    text = _flatten_text(nodes)
    assert "Original wording: keep every word." in text


def test_rejects_non_pdf(tmp_path: Path):
    bad = tmp_path / "source.txt"
    bad.write_text("not a pdf")
    with pytest.raises(ConversionError, match="Not a readable PDF"):
        convert_pdf(bad)
