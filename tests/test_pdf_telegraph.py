import base64
import io
import json
import os
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from PIL import Image

from telegram_channel_duplicator import pdf_telegraph
from telegram_channel_duplicator.pdf_telegraph import (
    ConversionError,
    convert_pdf,
    convert_pdf_bytes,
    extract_attachments,
    html_to_nodes,
    main,
    nodes_to_html,
    publish_nodes,
    publish_pdf,
    suggest_title,
)


def _flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_flatten_text(item) for item in value)
    if isinstance(value, dict):
        return _flatten_text(value.get("children", []))
    return ""


def _assert_flat_nodes(nodes: list[dict[str, Any]], *, publishable: bool = True) -> None:
    """Telegraph's schema: children is a flat list of string | node, never a list.

    ``publishable=False`` is used on raw extraction output, where image bytes
    still ride on private ``_image`` keys awaiting upload.
    """

    def check(obj: Any, where: str) -> None:
        if isinstance(obj, list):
            for index, item in enumerate(obj):
                assert not isinstance(item, list), f"nested array inside children at {where}[{index}]"
                check(item, f"{where}[{index}]")
        elif isinstance(obj, dict):
            if "children" in obj:
                assert isinstance(obj["children"], list), f"children not a list at {where}"
                for index, child in enumerate(obj["children"]):
                    assert isinstance(child, (str, dict)), (
                        f"child at {where}.children[{index}] must be string or node, "
                        f"got {type(child).__name__}"
                    )
                    check(child, f"{where}.children[{index}]")
            if publishable and "_image" in obj:
                raise AssertionError(f"private _image leaked into publishable node at {where}")

    check(nodes, "root")


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_extracts_pdf_text_without_rewriting(tmp_path: Path):
    pdf = tmp_path / "source.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Original wording: keep every word.")
    doc.save(pdf)
    doc.close()

    nodes = convert_pdf(pdf)
    _assert_flat_nodes(nodes)
    text = _flatten_text(nodes)
    assert "Original wording: keep every word." in text


def test_rejects_non_pdf(tmp_path: Path):
    bad = tmp_path / "source.txt"
    bad.write_text("not a pdf")
    with pytest.raises(ConversionError, match="Not a readable PDF"):
        convert_pdf(bad)


def test_rejects_password_protected_pdf(tmp_path: Path):
    pdf = tmp_path / "locked.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "secret")
    doc.save(pdf, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="pw")
    doc.close()
    with pytest.raises(ConversionError, match="password-protected"):
        convert_pdf(pdf)


def test_structured_inline_formatting_and_reading_order(tmp_path: Path):
    pdf = tmp_path / "format.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "First paragraph plain.")
    page.insert_text((72, 110), "Bold statement.", fontname="hebo")
    page.insert_text((72, 148), "Italic note.", fontname="heit")
    page.insert_text((72, 300), "Second paragraph lower on the page.")
    doc.save(pdf)
    doc.close()

    nodes = convert_pdf(pdf)
    _assert_flat_nodes(nodes)
    text = _flatten_text(nodes)
    # Paragraph order follows the page, not the source file's object order.
    assert text.index("First paragraph plain.") < text.index("Second paragraph lower on the page.")
    # Bold and italic become structured strong/em nodes carrying verbatim text.
    strong = [n for n in nodes if n["tag"] == "p" and _contains_tag(n, "strong")]
    em = [n for n in nodes if n["tag"] == "p" and _contains_tag(n, "em")]
    assert any("Bold statement." in _flatten_text(n) for n in strong)
    assert any("Italic note." in _flatten_text(n) for n in em)


def test_headings_scale_with_document_body_size(tmp_path: Path):
    pdf = tmp_path / "headings.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Chapter One", fontsize=24)
    page.insert_text((72, 120), "Body sentence that should stay a paragraph.", fontsize=11)
    doc.save(pdf)
    doc.close()

    nodes = convert_pdf(pdf)
    _assert_flat_nodes(nodes)
    tags = [n["tag"] for n in nodes]
    assert "h3" in tags
    assert tags[tags.index("h3") + 1 :] or True  # heading node exists
    body_node = next(n for n in nodes if "Body sentence" in _flatten_text(n))
    assert body_node["tag"] == "p"


def test_extracts_images_offline_without_uploading(tmp_path: Path):
    pdf = tmp_path / "images.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Caption text.")
    page.insert_image(pymupdf.Rect(72, 100, 172, 200), stream=_png_bytes())
    doc.save(pdf)
    doc.close()

    # Extraction must not touch the network: image bytes ride on the node.
    nodes = convert_pdf(pdf)
    _assert_flat_nodes(nodes, publishable=False)
    figures = [n for n in nodes if n["tag"] == "figure"]
    assert len(figures) == 1
    image_node = figures[0]["children"][0]
    assert image_node["tag"] == "img"
    assert image_node["_image"]["bytes"]
    assert image_node["_image"]["name"].endswith(".png")
    assert "src" not in image_node.get("attrs", {})


class _FakeResponse:
    def __init__(self, payload: Any):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        return self._payload


class _FakeSession:
    """Records calls; serves /upload then createPage like the real API."""

    def __init__(self, page_url: str = "https://telegra.ph/test-page"):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._page_url = page_url

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, kwargs))
        if url.endswith("/upload"):
            return _FakeResponse([{"src": "/file/uploaded.png"}])
        if url.endswith("/createPage"):
            return _FakeResponse({"ok": True, "result": {"url": self._page_url}})
        raise AssertionError(f"unexpected URL {url}")


def test_publish_uploads_images_then_returns_url(tmp_path: Path):
    pdf = tmp_path / "doc.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Verbatim body text.")
    page.insert_image(pymupdf.Rect(72, 100, 172, 200), stream=_png_bytes())
    doc.save(pdf)
    doc.close()

    session = _FakeSession()
    url = publish_pdf(pdf, token="token-123", session=session)
    assert url == "https://telegra.ph/test-page"

    uploaded = [c for c in session.calls if c[0].endswith("/upload")]
    created = [c for c in session.calls if c[0].endswith("/createPage")]
    assert len(uploaded) == 1 and len(created) == 1
    # Images must be uploaded before the page is created.
    assert session.calls[0][0].endswith("/upload")
    assert session.calls[1][0].endswith("/createPage")

    content = json.loads(created[0][1]["data"]["content"])
    _assert_flat_nodes(content)
    flat = json.dumps(content)
    assert "Verbatim body text." in flat
    assert "_image" not in flat
    assert "https://telegra.ph/file/uploaded.png" in flat
    assert created[0][1]["data"]["access_token"] == "token-123"
    assert created[0][1]["data"]["title"] == "doc"


def test_publish_deduplicates_identical_images(tmp_path: Path):
    pdf = tmp_path / "dup.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    png = _png_bytes()
    page.insert_image(pymupdf.Rect(72, 72, 122, 122), stream=png)
    page.insert_image(pymupdf.Rect(72, 150, 122, 200), stream=png)
    doc.save(pdf)
    doc.close()

    session = _FakeSession()
    publish_pdf(pdf, token="t", session=session)
    assert len([c for c in session.calls if c[0].endswith("/upload")]) == 1


def test_publish_requires_token(tmp_path: Path):
    pdf = tmp_path / "doc.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "text")
    doc.save(pdf)
    doc.close()
    with pytest.raises(ConversionError, match="access token"):
        publish_pdf(pdf, token="")


def test_publish_rejects_content_over_telegraph_limit_before_api_call():
    session = _FakeSession()
    nodes = [{"tag": "p", "children": ["x" * (64 * 1024)]}]
    with pytest.raises(ConversionError, match="64 KB"):
        pdf_telegraph.publish_nodes(nodes, token="t", session=session)
    assert session.calls == []


def test_publish_maps_api_error(tmp_path: Path):
    pdf = tmp_path / "doc.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "text")
    doc.save(pdf)
    doc.close()

    class ErrorSession(_FakeSession):
        def post(self, url: str, **kwargs: Any) -> _FakeResponse:
            if url.endswith("/createPage"):
                self.calls.append((url, kwargs))
                return _FakeResponse({"ok": False, "error": "CONTENT_TOO_LARGE"})
            return super().post(url, **kwargs)

    with pytest.raises(ConversionError, match="CONTENT_TOO_LARGE"):
        publish_pdf(pdf, token="t", session=ErrorSession())


def test_cli_prints_url(tmp_path: Path, monkeypatch, capsys):
    pdf = tmp_path / "cli.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "text")
    doc.save(pdf)
    doc.close()
    monkeypatch.setattr(pdf_telegraph, "publish_pdf", lambda *a, **k: "https://telegra.ph/cli")
    assert main([str(pdf)]) == 0
    assert capsys.readouterr().out.strip() == "https://telegra.ph/cli"


def test_cli_reports_errors_on_stderr(tmp_path: Path, monkeypatch, capsys):
    pdf = tmp_path / "cli.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "text")
    doc.save(pdf)
    doc.close()

    def boom(*a, **k):
        raise ConversionError("nope")

    monkeypatch.setattr(pdf_telegraph, "publish_pdf", boom)
    assert main([str(pdf)]) == 1
    captured = capsys.readouterr()
    assert "Error: nope" in captured.err
    assert captured.out == ""


def _contains_tag(node: dict[str, Any], tag: str) -> bool:
    for child in node.get("children", []):
        if isinstance(child, dict):
            if child.get("tag") == tag or _contains_tag(child, tag):
                return True
    return False


# ---------------------------------------------------- lists and numbering
def _text_pdf(lines, tmp_path, name="doc.pdf", size=11):
    pdf = tmp_path / name
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=size)
        y += 24
    doc.save(pdf)
    doc.close()
    return pdf


def test_numbered_list_becomes_ordered_list(tmp_path: Path):
    nodes = convert_pdf(_text_pdf(
        ["1. First step", "2. Second step", "3. Third step"], tmp_path, "steps.pdf"
    ))
    _assert_flat_nodes(nodes)
    ordered = [n for n in nodes if n["tag"] == "ol"]
    assert len(ordered) == 1
    items = [_flatten_text(li) for li in ordered[0]["children"]]
    # Markers are replaced by the list itself; wording stays verbatim.
    assert items == ["First step", "Second step", "Third step"]


def test_numbering_not_starting_at_one_stays_literal(tmp_path: Path):
    nodes = convert_pdf(_text_pdf(
        ["5. Five item", "6. Six item"], tmp_path, "five.pdf"
    ))
    _assert_flat_nodes(nodes)
    assert not any(n["tag"] == "ol" for n in nodes)
    text = _flatten_text(nodes)
    assert "5. Five item" in text and "6. Six item" in text


def test_bullet_glyphs_become_unordered_list(tmp_path: Path):
    nodes = convert_pdf(_text_pdf(
        ["• Bullet one", "• Bullet two"], tmp_path, "bullets.pdf"
    ))
    _assert_flat_nodes(nodes)
    unordered = [n for n in nodes if n["tag"] == "ul"]
    assert len(unordered) == 1
    assert [_flatten_text(li) for li in unordered[0]["children"]] == ["Bullet one", "Bullet two"]


def test_mono_block_becomes_pre(tmp_path: Path):
    pdf = tmp_path / "code.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "def hello():", fontname="cour")
    page.insert_text((72, 90), "    return 42", fontname="cour")
    doc.save(pdf)
    doc.close()
    nodes = convert_pdf(pdf)
    _assert_flat_nodes(nodes)
    pre = [n for n in nodes if n["tag"] == "pre"]
    assert len(pre) == 1
    assert "def hello():" in _flatten_text(pre[0])


# ------------------------------------------------------- HTML round-trip
def test_nodes_html_roundtrip_preserves_everything(tmp_path: Path):
    import io as _io
    from PIL import Image as _Image

    buffer = _io.BytesIO()
    _Image.new("RGB", (8, 8), (10, 120, 60)).save(buffer, format="PNG")
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Report Title", fontsize=24)
    page.insert_text((72, 110), "Body sentence verbatim.")
    page.insert_text((72, 138), "Bold line.", fontname="hebo")
    page.insert_text((72, 166), "Italic line.", fontname="heit")
    page.insert_text((72, 194), "1. Step one", fontsize=11)
    page.insert_text((72, 218), "2. Step two", fontsize=11)
    page.insert_image(pymupdf.Rect(72, 250, 172, 350), stream=buffer.getvalue())
    pdf = tmp_path / "roundtrip.pdf"
    doc.save(pdf)
    doc.close()

    original = convert_pdf(pdf)
    html = nodes_to_html(original)
    restored = html_to_nodes(html)

    _assert_flat_nodes(original, publishable=False)
    _assert_flat_nodes(restored, publishable=False)
    assert _flatten_text(original) == _flatten_text(restored)
    assert "<h3>" in html and "<strong>" in html and "<em>" in html
    assert "<ol><li>Step one</li><li>Step two</li></ol>" in html
    assert 'data:image/png;base64,' in html
    original_img = [n for n in original if n["tag"] == "figure"][0]["children"][0]
    restored_img = [n for n in restored if n["tag"] == "figure"][0]["children"][0]
    assert original_img["_image"]["bytes"] == restored_img["_image"]["bytes"]
    assert suggest_title(original) == "Report Title"


def test_html_parser_drops_scripts_and_dangerous_attributes():
    nodes = html_to_nodes(
        '<p onclick="steal()">Keep this text</p>'
        "<script>alert('xss')</script>"
        '<a href="javascript:evil()">link text</a>'
        "<h1>Big heading</h1><h2>Sub</h2><div>Wrapped</div>"
        "<span>inline</span>"
    )
    text = _flatten_text(nodes)
    assert "Keep this text" in text and "link text" in text
    assert "alert" not in text and "evil" not in text and "steal" not in text
    tags = [n["tag"] for n in nodes]
    assert "h3" in tags and "h1" not in tags          # h1/h2 map to Telegraph's h3
    assert all("onclick" not in json.dumps(n) for n in nodes)
    link = next(
        c for n in nodes
        for c in (n.get("children") or [])
        if isinstance(c, dict) and c.get("tag") == "a"
    )  # root-level inline runs are wrapped in a paragraph by html_to_nodes
    assert "href" not in link.get("attrs", {})        # javascript: href dropped
    assert any(n.get("tag") == "p" and _flatten_text(n) == "Wrapped" for n in nodes)


def test_html_external_image_is_rejected_with_clear_error():
    with pytest.raises(ConversionError, match="External images"):
        html_to_nodes('<p>text</p><img src="https://evil.example/x.png">')


def test_html_empty_content_is_rejected():
    with pytest.raises(ConversionError, match="Nothing to publish"):
        html_to_nodes("   ")
    with pytest.raises(ConversionError, match="Nothing to publish"):
        html_to_nodes("<p></p><p></p>")


def test_publish_nodes_direct_with_session():
    class R:
        def __init__(s, p): s.p = p
        def raise_for_status(s): pass
        def json(s): return s.p

    class S:
        def __init__(s): s.calls = []
        def post(s, url, **kw):
            s.calls.append((url, kw))
            return R([{"src": "/file/a.png"}]) if url.endswith("/upload") else \
                   R({"ok": True, "result": {"url": "https://telegra.ph/x"}})

    session = S()
    nodes = [{"tag": "p", "children": ["hello"]}]
    url = publish_nodes(nodes, token="tok", title="T", session=session)
    assert url == "https://telegra.ph/x"
    assert session.calls[-1][0].endswith("/createPage")
    assert session.calls[-1][1]["data"]["title"] == "T"
    with pytest.raises(ConversionError, match="access token"):
        publish_nodes([{"tag": "p", "children": ["x"]}], token="")


# ------------------------------------------------------- fidelity upgrades
def _walk_nodes(nodes: Any):
    for node in nodes:
        if isinstance(node, dict):
            yield node
            yield from _walk_nodes(node.get("children", []))
        elif isinstance(node, list):
            yield from _walk_nodes(node)


def test_bold_italic_from_font_names_and_no_false_mono():
    """Style must come from font names too, not only from span flags."""
    block = {"lines": [{"spans": [
        {"text": "Bold by name", "flags": 0, "font": "SomeFoundry-Bold"},
        {"text": " Italic by name", "flags": 0, "font": "SomeFoundry-Oblique"},
        {"text": " Monotype corsiva", "flags": 0, "font": "Monotype-Corsiva"},
    ]}]}
    children = pdf_telegraph._inline_spans(block)
    tags = [c.get("tag") for c in children if isinstance(c, dict)]
    assert "strong" in tags                    # name-based bold
    assert "em" in tags                        # name-based italic
    # "Monotype" contains "mono" — it is a serif font, not monospace.
    assert "code" not in tags
    text = _flatten_text(children)
    assert "Bold by name" in text and "Italic by name" in text


def test_underline_and_strikethrough_from_drawn_rules():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "underlined words", fontsize=11, fontname="helv")
    data = page.get_text("dict")
    span = data["blocks"][0]["lines"][0]["spans"][0]
    x0, y0, x1, y1 = span["bbox"]
    page.draw_line((x0, y1 - 1.5), (x1, y1 - 1.5), width=0.8, color=(0, 0, 0))

    page.insert_text((72, 150), "struck words", fontsize=11, fontname="helv")
    data = page.get_text("dict")
    struck = next(
        s for b in data["blocks"] if b.get("type") == 0
        for l in b["lines"] for s in l["spans"] if "struck" in s["text"]
    )
    sx0, sy0, sx1, _sy1 = struck["bbox"]
    page.draw_line((sx0, sy0 + 4.4), (sx1, sy0 + 4.4), width=0.8, color=(0, 0, 0))

    page.insert_text((72, 200), "untouched line", fontsize=11, fontname="helv")

    nodes = convert_pdf_bytes(doc.tobytes())
    _assert_flat_nodes(nodes, publishable=False)
    under = [n for n in _walk_nodes(nodes) if n.get("tag") == "u"]
    struck_out = [n for n in _walk_nodes(nodes) if n.get("tag") == "s"]
    assert any("underlined words" in _flatten_text(n) for n in under)
    assert any("struck words" in _flatten_text(n) for n in struck_out)
    assert not any(
        n.get("tag") in ("u", "s") and "untouched" in _flatten_text(n)
        for n in _walk_nodes(nodes)
    )


def test_uri_link_annotations_become_hyperlink_nodes():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Visit the docs page", fontsize=11, fontname="helv")
    page.insert_text((72, 140), "Plain trailing sentence", fontsize=11, fontname="helv")
    data = page.get_text("dict")
    span = data["blocks"][0]["lines"][0]["spans"][0]
    rect = pymupdf.Rect(span["bbox"]) + (-2, -2, 2, 2)
    page.insert_link({"kind": pymupdf.LINK_URI, "from": rect,
                      "uri": "https://example.com/docs"})
    # PyMuPDF only exposes annotations after the document is saved and reopened.
    nodes = convert_pdf_bytes(doc.tobytes())
    links = [n for n in _walk_nodes(nodes) if n.get("tag") == "a"]
    assert any(
        n.get("attrs", {}).get("href") == "https://example.com/docs"
        and "Visit the docs page" in _flatten_text(n)
        for n in links
    )
    assert all(
        "Plain trailing sentence" not in _flatten_text(n)
        for n in links
    )


def test_pdf_outline_drives_heading_levels():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Chapter One", fontsize=11, fontname="helv")
    page.insert_text((72, 140), "Section A", fontsize=11, fontname="helv")
    page.insert_text((72, 180), "Body sentence under the section.", fontsize=11, fontname="helv")
    doc.set_toc([[1, "Chapter One", 1], [2, "Section A", 1]])
    nodes = convert_pdf_bytes(doc.tobytes())
    h3 = [n for n in nodes if n.get("tag") == "h3"]
    h4 = [n for n in nodes if n.get("tag") == "h4"]
    assert any("Chapter One" in _flatten_text(n) for n in h3)
    assert any("Section A" in _flatten_text(n) for n in h4)
    assert any("Body sentence" in _flatten_text(n) for n in nodes
               if n.get("tag") == "p")


def test_two_column_page_reads_left_column_first():
    doc = pymupdf.open()
    page = doc.new_page()
    for i in range(4):
        page.insert_text((72, 100 + 60 * i), f"Left column line {i + 1} short",
                         fontsize=11, fontname="helv")
    for i in range(4):
        page.insert_text((350, 100 + 60 * i), f"Right column line {i + 1} short",
                         fontsize=11, fontname="helv")
    nodes = convert_pdf_bytes(doc.tobytes())
    text = _flatten_text(nodes)
    last_left = max(text.index(f"Left column line {i}") for i in range(1, 5))
    first_right = min(text.index(f"Right column line {i}") for i in range(1, 5))
    assert last_left < first_right, "left column must be read before the right one"
    assert all(f"Left column line {i}" in text for i in range(1, 5))
    assert all(f"Right column line {i}" in text for i in range(1, 5))


def test_single_column_page_keeps_top_to_bottom_order():
    doc = pymupdf.open()
    page = doc.new_page()
    for i in range(6):
        page.insert_text((72, 100 + 70 * i), f"Single column paragraph {i + 1}",
                         fontsize=11, fontname="helv")
    nodes = convert_pdf_bytes(doc.tobytes())
    text = _flatten_text(nodes)
    positions = [text.index(f"Single column paragraph {i}") for i in range(1, 7)]
    assert positions == sorted(positions)


def test_bordered_table_is_extracted_in_row_and_cell_order():
    doc = pymupdf.open()
    page = doc.new_page()
    page.draw_rect(pymupdf.Rect(72, 100, 300, 160), color=(0, 0, 0), width=0.7)
    page.draw_line((186, 100), (186, 160), color=(0, 0, 0), width=0.7)
    page.draw_line((72, 130), (300, 130), color=(0, 0, 0), width=0.7)
    page.insert_text((78, 120), "A1", fontsize=10, fontname="helv")
    page.insert_text((192, 120), "B1", fontsize=10, fontname="helv")
    page.insert_text((78, 150), "A2", fontsize=10, fontname="helv")
    page.insert_text((192, 150), "B2", fontsize=10, fontname="helv")
    nodes = convert_pdf_bytes(doc.tobytes())
    _assert_flat_nodes(nodes, publishable=False)
    pre = [n for n in nodes if n.get("tag") == "pre"]
    assert pre, "the bordered table should become a <pre> block"
    rows = _flatten_text(pre[0]).split("\n")
    assert rows[0].split() == ["A1", "B1"]
    assert rows[1].split() == ["A2", "B2"]
    text = _flatten_text(nodes)
    assert text.count("A1") == 1, "table cells must not be duplicated"


def test_borderless_two_column_text_is_not_turned_into_a_table():
    doc = pymupdf.open()
    page = doc.new_page()
    for i in range(3):
        page.insert_text((72, 100 + 60 * i), f"Left prose block {i + 1}",
                         fontsize=11, fontname="helv")
        page.insert_text((350, 100 + 60 * i), f"Right prose block {i + 1}",
                         fontsize=11, fontname="helv")
    nodes = convert_pdf_bytes(doc.tobytes())
    text = _flatten_text(nodes)
    assert not any(n.get("tag") == "pre" for n in _walk_nodes(nodes))
    for i in range(1, 4):
        assert f"Left prose block {i}" in text and f"Right prose block {i}" in text


def test_page_furniture_stripped_by_default_and_kept_on_request():
    doc = pymupdf.open()
    for page_number in (1, 2, 3):
        page = doc.new_page()
        page.insert_text((72, 30), "COMPANY HEADER", fontsize=9, fontname="helv")
        page.insert_text((72, 400), f"Body paragraph {page_number} unique words",
                         fontsize=11, fontname="helv")
        page.insert_text((72, 820), f"- {page_number} -", fontsize=9, fontname="helv")
    data = doc.tobytes()

    stripped_text = _flatten_text(convert_pdf_bytes(data))
    assert "COMPANY HEADER" not in stripped_text
    assert "- 1 -" not in stripped_text
    assert "Body paragraph 1" in stripped_text
    assert "Body paragraph 3" in stripped_text

    kept_text = _flatten_text(convert_pdf_bytes(data, strip_page_furniture=False))
    assert "COMPANY HEADER" in kept_text
    assert "Body paragraph 2" in kept_text


def test_extract_attachments_lists_files_and_honours_transfer_cap(
    monkeypatch: pytest.MonkeyPatch,
):
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "hello", fontsize=11, fontname="helv")
    payload = b"\x00\x01\x02\x03clip-bytes"
    doc.embfile_add("clip.mp4", payload, filename="clip.mp4")
    attachments = extract_attachments(doc.tobytes())
    assert len(attachments) == 1
    entry = attachments[0]
    assert entry["name"] == "clip.mp4" and entry["size"] == len(payload)
    assert base64.b64decode(entry["data"]) == payload

    # Files beyond the transfer cap are listed without their bytes.
    monkeypatch.setattr(pdf_telegraph, "MAX_ATTACHMENT_TRANSFER", 4)
    capped = extract_attachments(doc.tobytes())
    assert capped[0]["name"] == "clip.mp4"
    assert capped[0]["data"] is None


def test_shrink_image_downscales_oversized_upload():
    noise = Image.frombytes("RGB", (4005, 4005), os.urandom(4005 * 4005 * 3))
    buffer = io.BytesIO()
    noise.save(buffer, format="PNG")
    payload = buffer.getvalue()
    shrunk, name = pdf_telegraph._shrink_image(payload, "page-1-image-0.png")
    assert len(shrunk) < len(payload)
    assert name.endswith(".jpg")
    assert max(Image.open(io.BytesIO(shrunk)).size) <= 4000


def test_cli_preview_writes_html_without_any_token(tmp_path: Path, capsys):
    pdf_path = tmp_path / "doc.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Preview Heading", fontsize=24, fontname="hebo")
    page.insert_text((72, 140), "Preview body sentence.", fontsize=11, fontname="helv")
    doc.save(pdf_path)

    out = tmp_path / "preview.html"
    assert main([str(pdf_path), "--preview", str(out)]) == 0
    html = out.read_text(encoding="utf8")
    assert html.startswith("<!DOCTYPE html>")
    assert "<h3><strong>Preview Heading</strong></h3>" in html  # bold heading kept
    assert "Preview body sentence." in html
    assert "telegra.ph" not in html          # nothing was published

    # stdout mode and the furniture flag both exit cleanly without a token.
    assert main([str(pdf_path), "--preview"]) == 0
    assert "<!DOCTYPE html>" in capsys.readouterr().out
    assert main([str(pdf_path), "--preview", str(tmp_path / "p2.html"),
                 "--keep-page-furniture"]) == 0


def test_ensure_telegraph_nodes_cleans_schema_violations():
    nodes = [
        "stray text",
        {"tag": "strong", "children": ["bold run"]},
        {"tag": "weirdtag", "children": ["kept text"]},
        {"tag": "ul", "children": [{"tag": "p", "children": ["not an li"]}]},
        {"tag": "p", "children": []},
        {"tag": "figure", "children": [
            {"tag": "img", "attrs": {"src": "https://telegra.ph/file/x.png"}},
            "caption words",
        ]},
    ]
    out = pdf_telegraph.ensure_telegraph_nodes(nodes)
    _assert_flat_nodes(out)
    allowed_blocks = {"p", "h3", "h4", "ul", "ol", "pre", "blockquote", "figure"}
    assert all(n.get("tag") in allowed_blocks for n in out), "root must be block-level"
    tags = [n.get("tag") for n in out]
    assert "ul" not in tags, "list without <li> children must be dropped"
    flat = _flatten_text(out)
    assert "stray text" in flat and "bold run" in flat and "kept text" in flat
    fig = next(n for n in out if n.get("tag") == "figure")
    assert any(c.get("tag") == "img" for c in fig["children"])
    caption = next(c for c in fig["children"] if c.get("tag") == "figcaption")
    assert "caption words" in _flatten_text(caption)
