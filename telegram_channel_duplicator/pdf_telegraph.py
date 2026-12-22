"""Publish PDF text and embedded images to Telegraph without rewriting the wording.

Text is extracted directly from the PDF with PyMuPDF. No language model or
summarisation step is used. Extraction performs no network I/O: image bytes
are carried on the nodes and uploaded only when the page is published.

Fidelity features:

* bold/italic from span flags **and** font names (e.g. ``Helvetica-Bold``);
* underline and strikethrough detected from drawn rules under/through text;
* hyperlinks from URI link annotations become ``<a href>`` nodes;
* PDF outline (bookmarks) drives heading levels when present;
* two-column pages are read column-by-column when a clear gutter exists;
* bordered tables are extracted in row/cell order into ``<pre>``;
* repeated page headers/footers and page numbers are stripped by default
  (``strip_page_furniture=False`` keeps them);
* oversized images are downscaled before upload so Telegraph accepts them;
* embedded files (attachments, e.g. video clips) are listed for the
  dashboard to offer as downloads — Telegraph cannot host arbitrary files;
* every publish passes ``ensure_telegraph_nodes`` (Telegraph's tag set only).

Telegraph is a reflowable document format with a fixed tag set: wording,
paragraph order, headings (h3/h4), bold/italic/underline/strike, monospace,
list numbering, line breaks, spacing between paragraphs, links and images
are preserved verbatim; font family, font size, colours and margins are
controlled by Telegraph's own theme because its API does not accept them.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io as _io
import json
import math
import os
import re
import sys
from html import escape as _escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pymupdf
import requests

API_URL = "https://api.telegra.ph/createPage"
UPLOAD_URL = "https://telegra.ph/upload"
TIMEOUT = (15, 120)
TELEGRAPH_HOST = "https://telegra.ph"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_UPLOAD_IMAGE_BYTES = 4 * 1024 * 1024
MAX_ATTACHMENT_TRANSFER = 12 * 1024 * 1024

# Ordered markers such as "1. " / "2) ". Alpha/roman markers are kept as
# literal text because Telegraph's <ol> always restarts at 1.
_ORDERED_RE = re.compile(r"^(\d{1,3})[.)]\s+")
_ALPHA_RE = re.compile(r"^[A-Za-z][.)]\s+")
_HYPHEN_RE = re.compile(r"^[-*]\s+")
_BULLET_GLYPHS = "•·▪◦‣⁃"

# Telegraph only accepts this tag set; anything else must be mapped or dropped.
_ALLOWED_TAGS = frozenset({
    "p", "h3", "h4", "ul", "ol", "li", "br",
    "strong", "em", "u", "s", "code", "pre", "a",
    "blockquote", "figure", "figcaption", "img", "video", "iframe",
})
_ROOT_INLINE = frozenset({"strong", "em", "u", "s", "code", "a", "br"})
_BLOCK_LEVEL = frozenset({"p", "h3", "h4", "ul", "ol", "pre", "blockquote", "figure"})

# Page-furniture patterns (only ever matched inside top/bottom page bands).
_NUM_RE = re.compile(r"^(?:page\s*)?\d{1,4}(?:\s*(?:of|/)\s*\d{1,4})?$", re.I)
_NUM_DECOR_RE = re.compile(r"^[\s\-–—•·]*\d{1,4}[\s\-–—•·]*$")
_ROMAN_RE = re.compile(
    r"^m{0,4}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$", re.I
)


class ConversionError(RuntimeError):
    pass


# --------------------------------------------------------------- text utils
def _line_text(line: dict[str, Any]) -> str:
    return "".join(s.get("text", "") for s in line.get("spans", []))


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def _block_text(block: dict[str, Any]) -> str:
    return " ".join(_line_text(line) for line in block.get("lines", []))


def _strip_leading(children: list[Any], count: int) -> list[Any]:
    """Remove the first ``count`` characters from a children stream."""
    out: list[Any] = []
    for child in children:
        if count <= 0:
            out.append(child)
            continue
        if isinstance(child, str):
            if len(child) <= count:
                count -= len(child)
                continue
            rest = child[count:]
            count = 0
            if rest:
                out.append(rest)
            continue
        if not isinstance(child, dict) or "children" not in child:
            out.append(child)  # void nodes such as <br> are never marker text
            continue
        inner, count = _strip_leading(list(child.get("children") or []), count)
        if inner:
            out.append({**child, "children": inner})
    return out


def _inline_spans(block: dict[str, Any]) -> list[Any]:
    """Build Telegraph's structured inline nodes; never pass HTML as text.

    Style comes from span flags, font names and precomputed decorations
    (``_u`` underline, ``_s`` strike, ``_link`` URI) set by
    :func:`_apply_span_styles`.
    """
    children: list[Any] = []
    for line_index, line in enumerate(block.get("lines", [])):
        if line_index:
            children.append({"tag": "br"})
        for span in line.get("spans", []):
            value = span.get("text", "")
            if not value:
                continue
            flags = int(span.get("flags", 0))
            font = str(span.get("font") or "").lower()
            bold = bool(flags & 16) or "bold" in font or "black" in font or "heavy" in font
            italic = bool(flags & 2) or "italic" in font or "oblique" in font
            child: Any = value
            if flags & 8:
                child = {"tag": "code", "children": [child]}
            if italic:
                child = {"tag": "em", "children": [child]}
            if span.get("_u"):
                child = {"tag": "u", "children": [child]}
            if span.get("_s"):
                child = {"tag": "s", "children": [child]}
            if bold:
                child = {"tag": "strong", "children": [child]}
            link = span.get("_link")
            if link:
                child = {"tag": "a", "attrs": {"href": link}, "children": [child]}
            children.append(child)
    return children


# ------------------------------------------------- page style decorations
def _horizontal_segments(page: "pymupdf.Page") -> list[tuple[float, float, float]]:
    """Horizontal rules (underlines, strike lines, thin bars) on the page."""
    segments: list[tuple[float, float, float]] = []
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001 - decorative detection must never fail
        return segments
    for drawing in drawings:
        for item in drawing.get("items", ()):
            try:
                if item[0] == "l":
                    p1, p2 = item[1], item[2]
                    if abs(p1.y - p2.y) <= 0.75 and abs(p1.x - p2.x) > 1.5:
                        segments.append((p1.y, min(p1.x, p2.x), max(p1.x, p2.x)))
                elif item[0] == "re":
                    rect = item[1]
                    if rect.height <= 1.75 and rect.width > 1.5:
                        segments.append(((rect.y0 + rect.y1) / 2, rect.x0, rect.x1))
                elif item[0] == "qu":
                    quad = item[1]
                    if abs(quad.ul.y - quad.ur.y) <= 0.75 and abs(quad.ul.x - quad.ur.x) > 1.5:
                        segments.append((quad.ul.y, min(quad.ul.x, quad.ur.x), max(quad.ul.x, quad.ur.x)))
                    if abs(quad.ll.y - quad.lr.y) <= 0.75 and abs(quad.ll.x - quad.lr.x) > 1.5:
                        segments.append((quad.ll.y, min(quad.ll.x, quad.lr.x), max(quad.ll.x, quad.lr.x)))
            except Exception:  # noqa: BLE001
                continue
    return segments


def _has_rule(
    segments: list[tuple[float, float, float]],
    bbox: tuple[float, float, float, float],
    line_bbox: tuple[float, float, float, float],
    size: float,
    mode: str,
) -> bool:
    """True when a horizontal rule covers this span at decoration height."""
    x0, y0, x1, y1 = bbox
    lx0, _, lx1, _ = line_bbox
    width = x1 - x0
    if width <= 0 or size <= 0:
        return False
    end_keep = max(2.0, 0.12 * width)
    for (y, sx0, sx1) in segments:
        # The rule starts at the line start (within tolerance) and reaches
        # near the span end — so it covers this span, not a neighbouring one.
        if sx0 < lx0 - 2.5 or sx0 > x0 + 2.5:
            continue
        if sx1 < x1 - end_keep or sx1 > lx1 + 2.5:
            continue
        if mode == "under":
            if y1 - 0.3 * size <= y <= y1 + 0.15 * size:
                return True
        else:
            if y0 + 0.15 * size <= y <= y0 + 0.7 * size:
                return True
    return False


def _apply_span_styles(page: "pymupdf.Page", data: dict[str, Any]) -> None:
    """Annotate spans in place with ``_u``/``_s``/``_link`` (no network)."""
    try:
        segments = _horizontal_segments(page)
    except Exception:  # noqa: BLE001
        segments = []
    try:
        links = [l for l in page.get_links() if l.get("uri")]
    except Exception:  # noqa: BLE001
        links = []
    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            line_bbox = tuple(line.get("bbox") or (0.0, 0.0, 0.0, 0.0))
            for span in line.get("spans", []):
                bbox = span.get("bbox")
                if not bbox:
                    continue
                size = float(span.get("size") or 0) or 11.0
                if segments:
                    if _has_rule(segments, tuple(bbox), line_bbox, size, "under"):
                        span["_u"] = True
                    if _has_rule(segments, tuple(bbox), line_bbox, size, "strike"):
                        span["_s"] = True
                if links:
                    cx = (bbox[0] + bbox[2]) / 2
                    cy = (bbox[1] + bbox[3]) / 2
                    for link in links:
                        rect = link.get("from")
                        if rect is None:
                            continue
                        if rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1:
                            uri = str(link.get("uri") or "")
                            if re.match(r"^(https?|mailto):", uri, re.I):
                                span["_link"] = uri
                            break


# ------------------------------------------------------------ page ordering
def _yx(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: (e["bbox"][1], e["bbox"][0]))


def _page_order(entries: list[dict[str, Any]], page_width: float) -> list[dict[str, Any]]:
    """Order page entries top-to-bottom; split into columns when the layout
    has a clear vertical gutter (conservative: any doubt falls back to y,x)."""
    if len(entries) < 6:
        return _yx(entries)
    narrow = [e for e in entries if (e["bbox"][2] - e["bbox"][0]) <= 0.6 * page_width]
    if len(narrow) < 4:
        return _yx(entries)
    starts = sorted({round(e["bbox"][0], 1) for e in narrow})
    best_split, best_gutter = None, 0.0
    for i in range(len(starts) - 1):
        split = (starts[i] + starts[i + 1]) / 2
        left = [e for e in narrow if e["bbox"][0] < split]
        right = [e for e in narrow if e["bbox"][0] >= split]
        if len(left) < 3 or len(right) < 3:
            continue
        gutter = min(e["bbox"][0] for e in right) - max(e["bbox"][2] for e in left)
        if gutter >= 10 and gutter > best_gutter:
            best_split, best_gutter = split, gutter
    if best_split is None:
        return _yx(entries)
    split = best_split
    narrow_ids = {id(e) for e in narrow}
    spanning = [e for e in entries if id(e) not in narrow_ids]
    top = min(e["bbox"][1] for e in narrow)
    bottom = max(e["bbox"][3] for e in narrow)
    above = [e for e in spanning if e["bbox"][3] <= top + 2]
    below = [e for e in spanning if e["bbox"][1] >= bottom - 2]
    if len(above) + len(below) != len(spanning):
        return _yx(entries)  # content interleaves the columns: stay safe
    above_ids = {id(e) for e in above}
    below_ids = {id(e) for e in below}

    def key(entry: dict[str, Any]) -> tuple:
        bbox = entry["bbox"]
        if id(entry) in above_ids:
            return (0, bbox[1], bbox[0])
        if id(entry) in below_ids:
            return (2, bbox[1], bbox[0])
        return (1, 0 if bbox[0] < split else 1, bbox[1], bbox[0])

    return sorted(entries, key=key)


# ----------------------------------------------------- furniture / outline
def _furniture_norms(doc: "pymupdf.Document") -> set[str]:
    """Norms of text that repeats in top/bottom page bands (headers/footers).

    Repeated text (>= half the pages) and page-number-like text are dropped
    from those bands only — body occurrences of the same words are kept.
    """
    page_count = max(1, doc.page_count)
    counts: dict[str, int] = {}
    for page in doc:
        height = page.rect.height
        try:
            data = page.get_text("dict")
        except Exception:  # noqa: BLE001
            continue
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            bbox = block.get("bbox") or (0, 0, 0, 0)
            if not (bbox[3] <= 0.08 * height or bbox[1] >= 0.92 * height):
                continue
            norm = _norm(_block_text(block))
            if norm:
                counts[norm] = counts.get(norm, 0) + 1
    drop: set[str] = set()
    repeated = max(2, math.ceil(0.5 * page_count))
    for norm, count in counts.items():
        if count >= repeated:
            drop.add(norm)
        elif _NUM_RE.match(norm) or _NUM_DECOR_RE.match(norm):
            drop.add(norm)  # bare page numbers, on any page count
        elif _ROMAN_RE.match(norm) and count >= max(2, math.ceil(0.8 * page_count)):
            drop.add(norm)
    return drop


def _toc_map(doc: "pymupdf.Document") -> tuple[dict[tuple[int, str], int], int | None]:
    """Map (page, normalised title) -> outline level for heading detection."""
    try:
        toc = doc.get_toc()
    except Exception:  # noqa: BLE001
        toc = []
    entries: dict[tuple[int, str], int] = {}
    levels: set[int] = set()
    for item in toc or []:
        try:
            level, title, page_number = int(item[0]), str(item[1]), int(item[2])
        except (TypeError, ValueError, IndexError):
            continue
        norm = _norm(title)
        if norm and page_number >= 1:
            entries[(page_number, norm)] = level
            levels.add(level)
    return entries, (min(levels) if levels else None)


def _heading_from_toc(level: int, min_level: int) -> str:
    # Telegraph has only h3 and h4: shallowest outline level maps to h3.
    return "h3" if level <= min_level else "h4"


# ------------------------------------------------------------------ tables
def _page_tables(page: "pymupdf.Page") -> list[dict[str, Any]]:
    """Bordered tables as {"bbox", "rows"}. Never raises; never prints."""
    try:
        with contextlib.redirect_stdout(_io.StringIO()):
            found = page.find_tables()
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for table in getattr(found, "tables", None) or []:
        try:
            rows = table.extract()
            bbox = tuple(table.bbox)
        except Exception:  # noqa: BLE001
            continue
        if rows and len(rows) >= 1:
            out.append({"bbox": bbox, "rows": rows})
    return out


def _table_text(rows: list[list[Any]]) -> str:
    lines = []
    for row in rows:
        cells = ["" if cell is None else str(cell) for cell in row]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines).rstrip()


# --------------------------------------------------------------- extraction
def _body_size(doc: "pymupdf.Document") -> float:
    """Dominant (median) font size of the document, used for heading scaling.

    Heading detection must be relative: absolute thresholds misclassify
    large-print or slide-style PDFs where the body text itself is >= 16pt.
    """
    sizes: list[float] = []
    for page in doc:
        data = page.get_text("dict")
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    try:
                        size = float(span.get("size") or 0)
                    except (TypeError, ValueError):
                        continue
                    if size > 0:
                        sizes.append(size)
    if not sizes:
        return 0.0
    sizes.sort()
    # Lower median so a single large heading cannot inflate the body estimate.
    return sizes[(len(sizes) - 1) // 2]


def _font_tag(block: dict[str, Any], body_size: float) -> str:
    """Map a text block to p/h3/h4 using size relative to the document body."""
    spans = [s for line in block.get("lines", []) for s in line.get("spans", [])]
    if not spans or body_size <= 0:
        return "p"
    sizes = sorted(float(s.get("size") or 0) for s in spans)
    size = sizes[len(sizes) // 2]
    text = "".join(s.get("text", "") for s in spans).strip()
    if len(text) < 140 and size >= max(body_size * 1.7, body_size + 8):
        return "h3"
    if len(text) < 180 and size >= max(body_size * 1.3, body_size + 4):
        return "h4"
    return "p"


def _is_mono_block(block: dict[str, Any]) -> bool:
    spans = [s for line in block.get("lines", []) for s in line.get("spans", [])]
    if not spans:
        return False
    mono = sum(1 for s in spans if int(s.get("flags", 0)) & 8)
    return mono / len(spans) >= 0.8


def _classify_first_line(text: str) -> tuple[str, int]:
    """Return ("ordered"|"bullet"|"alpha", marker_length) or ("plain", 0)."""
    match = _ORDERED_RE.match(text)
    if match:
        return "ordered", match.end()
    if text[:1] in _BULLET_GLYPHS:
        return "bullet", 1
    match = _HYPHEN_RE.match(text)
    if match:
        return "bullet", match.end()
    if _ALPHA_RE.match(text):
        # Telegraph's <ol> cannot start at "a" — keep the literal marker.
        return "alpha", 0
    return "plain", 0


def _list_children(block: dict[str, Any], marker_len: int) -> list[Any]:
    children = _inline_spans(block)
    stripped = _strip_leading(children, marker_len)
    while stripped and isinstance(stripped[0], dict) and stripped[0].get("tag") == "br":
        stripped.pop(0)
    if stripped and isinstance(stripped[0], str):
        stripped[0] = stripped[0].lstrip(" ")
    stripped = [c for c in stripped if not (isinstance(c, str) and not c)]
    return stripped or children


def _extract_from_doc(doc: "pymupdf.Document", *, strip_page_furniture: bool = True) -> list[dict[str, Any]]:
    """Extract verbatim nodes from an open PyMuPDF document (no network)."""
    with doc:
        if doc.needs_pass:
            raise ConversionError("This PDF is password-protected. Decrypt it before conversion.")
        body_size = _body_size(doc)
        toc_levels, toc_min = _toc_map(doc)
        drop_norms = _furniture_norms(doc) if strip_page_furniture else set()
        nodes: list[dict[str, Any]] = []
        current_list: dict[str, Any] | None = None
        next_ordered = 0
        last_mono: dict[str, Any] | None = None

        for page_number, page in enumerate(doc, start=1):
            try:
                data = page.get_text("dict")
            except Exception as exc:  # noqa: BLE001
                raise ConversionError(f"Could not read page {page_number}: {exc}") from exc
            _apply_span_styles(page, data)
            try:
                tables = _page_tables(page)
            except Exception:  # noqa: BLE001
                tables = []
            page_width = float(page.rect.width)
            page_height = float(page.rect.height)

            entries: list[dict[str, Any]] = []
            for block in data.get("blocks", []):
                bbox = list(block.get("bbox") or (0, 0, 0, 0))
                if block.get("type") == 1 and block.get("image"):
                    entries.append({"bbox": bbox, "kind": "image", "block": block})
                    continue
                if block.get("type") != 0:
                    continue
                if not block.get("lines"):
                    continue
                in_band = bbox[3] <= 0.08 * page_height or bbox[1] >= 0.92 * page_height
                norm = _norm(_block_text(block))
                if strip_page_furniture and in_band and norm in drop_norms:
                    continue  # repeated header/footers and page numbers
                cx, cy = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
                if any(t["bbox"][0] - 0.5 <= cx <= t["bbox"][2] + 0.5
                       and t["bbox"][1] - 0.5 <= cy <= t["bbox"][3] + 0.5
                       for t in tables):
                    continue  # table cells are emitted from the table itself
                entries.append({"bbox": bbox, "kind": "text", "block": block, "norm": norm})
            for table in tables:
                entries.append({"bbox": list(table["bbox"]), "kind": "table", "rows": table["rows"]})

            for entry in _page_order(entries, page_width):
                if entry["kind"] == "image":
                    block = entry["block"]
                    image = block["image"]
                    ext = str(block.get("ext") or "png").lstrip(".")
                    name = f"page-{page_number}-image-{len(nodes)}.{ext}"
                    current_list = None
                    next_ordered = 0
                    last_mono = None
                    nodes.append({
                        "tag": "figure",
                        "children": [{"tag": "img", "_image": {"name": name, "bytes": image}}],
                    })
                    continue

                if entry["kind"] == "table":
                    text = _table_text(entry["rows"])
                    current_list = None
                    next_ordered = 0
                    last_mono = None
                    if text.strip():
                        nodes.append({"tag": "pre", "children": [text]})
                    continue

                block = entry["block"]
                norm = entry["norm"]
                lines = block.get("lines", [])

                if _is_mono_block(block):
                    current_list = None
                    next_ordered = 0
                    text = "\n".join(_line_text(line) for line in lines)
                    if text.strip():
                        # PyMuPDF often splits one code block into several
                        # blocks; merge adjacent mono blocks back together.
                        if last_mono is not None and nodes and nodes[-1] is last_mono:
                            last_mono["children"][0] += "\n" + text
                        else:
                            node = {"tag": "pre", "children": [text]}
                            nodes.append(node)
                            last_mono = node
                    continue

                last_mono = None
                heading_level = toc_levels.get((page_number, norm)) if toc_min else None
                if heading_level is not None and len(norm) < 140:
                    # The PDF's own outline is the authoritative heading source.
                    current_list = None
                    next_ordered = 0
                    content = _inline_spans(block)
                    if content:
                        nodes.append({"tag": _heading_from_toc(heading_level, toc_min), "children": content})
                    continue

                kind, marker_len = _classify_first_line(_line_text(lines[0]))

                if kind == "ordered":
                    number = int(_ORDERED_RE.match(_line_text(lines[0])).group(1))
                    if current_list is not None and current_list["tag"] == "ol" and number == next_ordered:
                        current_list["children"].append(
                            {"tag": "li", "children": _list_children(block, marker_len)}
                        )
                        next_ordered = number + 1
                        continue
                    if number == 1:
                        current_list = {"tag": "ol", "children": [
                            {"tag": "li", "children": _list_children(block, marker_len)}
                        ]}
                        nodes.append(current_list)
                        next_ordered = 2
                        continue
                    # Numbering that does not start at 1 stays literal text.
                    current_list = None
                    content = _inline_spans(block)
                    if content:
                        nodes.append({"tag": _font_tag(block, body_size), "children": content})
                    continue

                if kind == "bullet":
                    if current_list is None or current_list["tag"] != "ul":
                        current_list = {"tag": "ul", "children": []}
                        nodes.append(current_list)
                    current_list["children"].append(
                        {"tag": "li", "children": _list_children(block, marker_len)}
                    )
                    next_ordered = 0
                    continue

                # Plain paragraph (includes literal "a)" / "5." markers).
                current_list = None
                next_ordered = 0
                content = _inline_spans(block)
                if content:
                    nodes.append({"tag": _font_tag(block, body_size), "children": content})

    if not nodes:
        raise ConversionError(
            "No extractable text or images were found in this PDF. It may be a scanned document."
        )
    return nodes


def convert_pdf(pdf_path: str | Path, *, strip_page_furniture: bool = True) -> list[dict[str, Any]]:
    """Return Telegraph-compatible nodes. Extracted text is never rewritten.

    Performs no network I/O. Image nodes carry their bytes under the private
    ``_image`` key; :func:`publish_nodes` uploads them before creating the page.
    """
    path = Path(pdf_path)
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise ConversionError(f"Not a readable PDF file: {path}")
    try:
        doc = pymupdf.open(path)
    except Exception as exc:
        raise ConversionError(f"Could not open PDF: {exc}") from exc
    return _extract_from_doc(doc, strip_page_furniture=strip_page_furniture)


def convert_pdf_bytes(data: bytes, *, strip_page_furniture: bool = True) -> list[dict[str, Any]]:
    """Extract nodes from raw PDF bytes (used by the dashboard upload API)."""
    if not data:
        raise ConversionError("The uploaded PDF is empty.")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ConversionError(f"Could not open PDF: {exc}") from exc
    return _extract_from_doc(doc, strip_page_furniture=strip_page_furniture)


def extract_attachments(data: bytes) -> list[dict[str, Any]]:
    """Files embedded in the PDF (``embfile``), as dashboard downloads.

    Telegraph cannot host arbitrary files or video, so attachments are
    offered for download from the workspace instead of being published.
    Entries beyond the transfer cap are listed with ``data: None``.
    """
    if not data:
        return []
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001 - convert_pdf reports open errors first
        return []
    out: list[dict[str, Any]] = []
    with doc:
        try:
            names = list(doc.embfile_names())
        except Exception:  # noqa: BLE001
            names = []
        total = 0
        for name in names:
            try:
                payload = doc.embfile_get(name)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(payload, (bytes, bytearray)):
                continue
            payload = bytes(payload)
            entry: dict[str, Any] = {"name": str(name), "size": len(payload), "data": None}
            if payload and total + len(payload) <= MAX_ATTACHMENT_TRANSFER:
                total += len(payload)
                entry["data"] = base64.b64encode(payload).decode("ascii")
            out.append(entry)
    return out


def _flatten(children: Any) -> str:
    if isinstance(children, str):
        return children
    if isinstance(children, list):
        return "".join(_flatten(child) for child in children)
    if isinstance(children, dict):
        return _flatten(children.get("children", []))
    return ""


def suggest_title(nodes: list[dict[str, Any]], fallback: str = "") -> str:
    """First heading text, else the provided fallback (never the wording itself)."""
    for node in nodes:
        if isinstance(node, dict) and node.get("tag") in ("h3", "h4"):
            text = _flatten(node.get("children")).strip()
            if text:
                return text[:256]
    return (fallback.strip() or "Untitled")[:256]


def count_images(nodes: list[dict[str, Any]]) -> int:
    total = 0
    for node in nodes:
        if isinstance(node, dict):
            if node.get("tag") == "img":
                total += 1
            total += count_images(node.get("children", []))
        elif isinstance(node, list):
            total += count_images(node)
    return total


# ------------------------------------------------------------ HTML bridge
def _image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _safe_href(value: str) -> str:
    value = (value or "").strip()
    if re.match(r"^(https?|mailto):", value, re.I):
        return value
    return ""


def nodes_to_html(nodes: list[dict[str, Any]]) -> str:
    """Render nodes to the editor's HTML (images become inline data URIs)."""
    parts: list[str] = []

    def emit(node: Any) -> None:
        if isinstance(node, str):
            parts.append(_escape(node, quote=False))
            return
        if not isinstance(node, dict):
            return
        tag = node.get("tag")
        children = node.get("children") or []
        if tag in ("img", "video", "iframe"):
            src = str((node.get("attrs") or {}).get("src") or "")
            if src.startswith("/file/"):
                src = TELEGRAPH_HOST + src
            image = node.get("_image")
            if isinstance(image, dict) and image.get("bytes"):
                payload = image["bytes"]
                src = "data:%s;base64,%s" % (
                    _image_mime(payload),
                    base64.b64encode(payload).decode("ascii"),
                )
            if src:
                parts.append('<%s src="%s"%s>%s' % (tag, _escape(src, quote=True), " controls" if tag == "video" else "", "" if tag == "img" else "</%s>" % tag))
            return
        if tag == "br":
            parts.append("<br>")
            return
        if tag in ("strong", "em", "u", "s", "code", "p", "h3", "h4",
                   "ul", "ol", "li", "pre", "blockquote", "figure", "figcaption"):
            parts.append(f"<{tag}>")
            for child in children:
                emit(child)
            parts.append(f"</{tag}>")
            return
        if tag == "a":
            href = _safe_href(str((node.get("attrs") or {}).get("href") or ""))
            if href:
                parts.append('<a href="%s">' % _escape(href, quote=True))
                for child in children:
                    emit(child)
                parts.append("</a>")
                return
            for child in children:
                emit(child)
            return
        # Unknown tags are unwrapped; their text is never lost.
        for child in children:
            emit(child)

    for node in nodes:
        emit(node)
    return "".join(parts)


def render_preview_html(nodes: list[dict[str, Any]], title: str) -> str:
    """Standalone HTML for ``--preview`` (local check, nothing published)."""
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>"
        + _escape(title)
        + "</title><style>body{font-family:Georgia,'Times New Roman',serif;"
        "max-width:660px;margin:40px auto;padding:0 20px;line-height:1.7;color:#1a1a1a}"
        "h1{font-size:1.6em;border-bottom:1px solid #eee;padding-bottom:.3em}"
        "h3{font-size:1.35em;margin:1em 0 .4em}h4{font-size:1.1em;margin:.9em 0 .35em}"
        "img{max-width:100%;height:auto;border-radius:8px;margin:.6em 0}"
        "pre{background:#f6f6f6;border:1px solid #e3e3e3;padding:10px 12px;"
        "border-radius:6px;white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:13px}"
        "code{background:#f0f0f0;padding:1px 5px;border-radius:4px;font-family:ui-monospace,monospace}"
        "blockquote{border-left:3px solid #ccd;margin-left:0;padding-left:14px;color:#555}"
        "ul,ol{padding-left:1.5em}a{color:#3355bb}</style></head><body><h1>"
        + _escape(title)
        + "</h1>"
        + nodes_to_html(nodes)
        + "</body></html>"
    )


class _EditorParser(HTMLParser):
    """Parse edited editor HTML into Telegraph nodes with a strict whitelist."""

    _MAP = {
        "b": "strong", "i": "em", "strike": "s", "del": "s", "ins": "u",
        "h1": "h3", "h2": "h3", "h5": "h4", "h6": "h4", "div": "p",
        "section": "p", "article": "p", "span": None, "font": None,
    }
    _VOID = {"br", "img", "hr"}
    _DROP_CONTENT = {"script", "style", "noscript", "template", "svg"}
    _BLOCKS = {"p", "h3", "h4", "ul", "ol", "li", "pre", "blockquote",
               "figure", "figcaption"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: list[Any] = []
        self._stack: list[tuple[str, list[Any]]] = [("", self.root)]
        self._skip_tag: str | None = None
        self.external_images: list[str] = []
        self._video_node: dict[str, Any] | None = None

    # -- structure helpers
    def _target(self) -> list[Any]:
        return self._stack[-1][1]

    def _auto_close(self, tag: str) -> None:
        """HTML-style implicit closes: a new <p> ends an open <p>/<div>."""
        while len(self._stack) > 1:
            top = self._stack[-1][0]
            if tag in ("p", "h3", "h4") and top in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"):
                self._stack.pop()
            elif tag == "li" and top == "li":
                self._stack.pop()
            else:
                break

    # -- parser callbacks
    def handle_starttag(self, tag: str, attrs: list) -> None:
        if self._skip_tag:
            return
        if tag in self._DROP_CONTENT:
            self._skip_tag = tag
            return
        if tag == "source":
            if self._video_node is not None and not self._video_node.get("attrs"):
                src = dict(attrs).get("src") or ""
                if src.startswith("https://"):
                    self._video_node["attrs"] = {"src": src}
            return
        if tag in ("hr",):
            return
        mapped = self._MAP.get(tag, tag if tag in _ALLOWED_TAGS else "__unwrap__")
        attr = {k: (v or "") for k, v in attrs}

        if mapped in ("img", "video", "iframe"):
            src = attr.get("src", "")
            node: dict[str, Any] = {"tag": mapped}
            if mapped == "img" and src.startswith("data:image/") and ";base64," in src:
                header, _, encoded = src.partition(",")
                ext = header[len("data:image/"):].split(";")[0].lower() or "png"
                try:
                    payload = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    raise ConversionError("An embedded image is corrupt and cannot be published.") from None
                if len(payload) > MAX_IMAGE_BYTES:
                    raise ConversionError("An embedded image exceeds the 10 MB limit.")
                if payload:
                    node["_image"] = {"name": f"paste-{ext[:4] or 'img'}.{ext}", "bytes": payload}
            elif src.startswith("https://"):
                if mapped == "iframe" and not _allowed_embed(src):
                    raise ConversionError("Unsupported video embed URL. Use a supported Telegraph embed.")
                node["attrs"] = {"src": src}
            elif mapped != "video":
                raise ConversionError("Media requires a valid HTTPS URL or an embedded image.")
            self._auto_close(tag)
            self._target().append(node)
            if mapped == "video":
                self._video_node = node
            return

        if mapped == "br":
            self._target().append({"tag": "br"})
            return

        if mapped == "__unwrap__":
            self._stack.append((tag, self._target()))
            return

        if mapped is None:  # transparent wrappers: span, font
            self._stack.append((tag, self._target()))
            return

        self._auto_close(tag)
        node = {"tag": mapped, "children": []}
        if mapped == "a":
            href = _safe_href(attr.get("href", ""))
            if href:
                node["attrs"] = {"href": href}
        self._target().append(node)
        if mapped in self._BLOCKS or mapped in ("strong", "em", "u", "s", "code", "a"):
            self._stack.append((tag, node["children"]))

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "video":
            if self._video_node is not None and not self._video_node.get("attrs"):
                raise ConversionError("Video requires an HTTPS source URL.")
            self._video_node = None
        if self._skip_tag:
            if tag == self._skip_tag:
                self._skip_tag = None
            return
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return
        # Stray end tags (e.g. </br>) are ignored.

    def handle_data(self, data: str) -> None:
        if self._skip_tag or not data:
            return
        target = self._target()
        if target and isinstance(target[-1], str):
            target[-1] += data
        else:
            target.append(data)


def _flatten_img_wrappers(nodes: list[Any]) -> list[Any]:
    """Pull images out of paragraphs and wrap bare images in <figure>."""
    out: list[Any] = []
    for node in nodes:
        if isinstance(node, dict) and node.get("tag") in ("p", "h3", "h4", "figcaption"):
            children = node.get("children") or []
            images = [c for c in children if isinstance(c, dict) and c.get("tag") in ("img", "video", "iframe")]
            if images:
                rest = [c for c in children if c not in images]
                if rest:
                    node = {**node, "children": rest}
                    out.append(node)
                for image in images:
                    out.append({"tag": "figure", "children": [image]})
                continue
        if isinstance(node, dict) and node.get("tag") == "figure":
            children = node.get("children") or []
            if not any(isinstance(c, dict) and c.get("tag") in ("img", "video", "iframe") for c in children):
                # A figure without an image would be rejected — keep its content.
                out.append({"tag": "p", "children": children})
                continue
        out.append(node)
    return out


def _flatten_li_blocks(children: list[Any]) -> list[Any]:
    """Browsers may wrap list-item content in <p>; Telegraph's <li> may not
    contain blocks — unwrap one level so the wording stays in the item."""
    out: list[Any] = []
    for child in children:
        if isinstance(child, dict) and child.get("tag") in ("p", "h3", "h4"):
            out.extend(child.get("children") or [])
        else:
            out.append(child)
    return out


def html_to_nodes(html_text: str) -> list[dict[str, Any]]:
    """Convert edited HTML into Telegraph nodes.

    Whitelists tags and attributes, drops script/style content, maps heading
    levels Telegraph lacks (h1/h2 -> h3) and rejects external image URLs
    (only images extracted from the PDF may be published).
    """
    if not isinstance(html_text, str) or not html_text.strip():
        raise ConversionError("Nothing to publish — the page content is empty.")
    if len(html_text) > 24_000_000:
        raise ConversionError("The page content is too large.")
    parser = _EditorParser()
    try:
        parser.feed(html_text)
        parser.close()
    except ConversionError:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed markup must fail cleanly
        raise ConversionError(f"The page content could not be parsed: {exc}") from exc


    # Stray top-level content (strings and inline runs) becomes its own
    # paragraph; inter-block whitespace (formatting only) is dropped.
    root: list[Any] = []
    pending: list[Any] = []

    def flush() -> None:
        content = [
            c for c in pending
            if not (isinstance(c, str) and not c.strip())
        ]
        if content:
            root.append({"tag": "p", "children": content})
        pending.clear()

    for node in parser.root:
        if isinstance(node, str) or (
            isinstance(node, dict) and node.get("tag") in _ROOT_INLINE
        ):
            pending.append(node)
            continue
        flush()
        root.append(node)
    flush()

    root = _flatten_img_wrappers(root)
    # Lists must contain only <li> children for the Telegraph API.
    cleaned: list[Any] = []
    for node in root:
        if isinstance(node, dict) and node.get("tag") in ("ul", "ol"):
            items = [c for c in (node.get("children") or [])
                     if isinstance(c, dict) and c.get("tag") == "li"]
            others = [c for c in (node.get("children") or []) if c not in items]
            if items:
                fixed_items = []
                for item in items:
                    fixed_items.append({**item, "children": _flatten_li_blocks(item.get("children") or [])})
                cleaned.append({"tag": node["tag"], "children": fixed_items})
                for other in others:
                    if isinstance(other, dict):
                        cleaned.append(other)
                    elif isinstance(other, str) and other.strip():
                        cleaned.append({"tag": "p", "children": [other]})
                continue
            for other in others:
                if isinstance(other, dict):
                    cleaned.append(other)
                elif isinstance(other, str) and other.strip():
                    cleaned.append({"tag": "p", "children": [other]})
            continue
        cleaned.append(node)

    if not any(_flatten(node).strip() or (isinstance(node, dict) and node.get("tag") in ("img", "video", "iframe", "figure"))
               for node in cleaned):
        raise ConversionError("Nothing to publish — the page content is empty.")
    return cleaned


def ensure_telegraph_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Final defensive pass so the payload matches Telegraph's node schema.

    Wraps stray root-level inline runs into paragraphs, keeps lists to
    ``<li>`` children, folds bare images into figures and drops empties.
    """
    if not isinstance(nodes, list):
        raise ConversionError("Internal error: page content is not a node list.")
    out: list[dict[str, Any]] = []
    run: list[Any] = []

    def flush() -> None:
        if run:
            out.append({"tag": "p", "children": run[:]})
            run.clear()

    for node in nodes:
        if isinstance(node, str):
            if node:
                run.append(node)
            continue
        if not isinstance(node, dict):
            continue
        tag = node.get("tag")
        if tag in _ROOT_INLINE:
            run.append(node)
            continue
        if tag in ("img", "video", "iframe"):
            flush()
            out.append({"tag": "figure", "children": [node]})
            continue
        if tag == "figure":
            children = node.get("children") or []
            media = [c for c in children if isinstance(c, dict) and c.get("tag") in ("img", "video", "iframe")]
            if media:
                flush()
                out.append({"tag": "figure", "children": children})
            else:
                for c in children:
                    if isinstance(c, (str, dict)):
                        run.append(c)
            continue
        if tag in ("ul", "ol"):
            items = [c for c in (node.get("children") or [])
                     if isinstance(c, dict) and c.get("tag") == "li"]
            if items:
                flush()
                out.append({"tag": tag, "children": items})
            continue
        if tag in ("p", "h3", "h4", "pre", "blockquote"):
            children = node.get("children") or []
            has_content = any(
                (isinstance(c, str) and (c.strip() or tag == "pre"))
                or isinstance(c, dict)
                for c in children
            )
            if not has_content:
                continue
            flush()
            out.append({"tag": tag, "children": children})
            continue
        if tag == "figcaption":
            flush()
            out.append({"tag": "p", "children": node.get("children") or []})
            continue
        if tag is None:
            continue
        # Unknown tag: keep its content by unwrapping into the inline run.
        for child in node.get("children") or []:
            if isinstance(child, str):
                if child:
                    run.append(child)
            elif isinstance(child, dict):
                run.append(child)
    flush()
    return out


# --------------------------------------------------------------- publishing
def _shrink_image(payload: bytes, filename: str) -> tuple[bytes, str]:
    """Downscale/re-encode oversized images so Telegraph accepts them."""
    try:
        from PIL import Image

        image = Image.open(_io.BytesIO(payload))
        image.load()
        if max(image.size) > 4000:
            image.thumbnail((4000, 4000))
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        buffer = _io.BytesIO()
        image.save(buffer, format="JPEG", quality=85)
        shrunk = buffer.getvalue()
        if shrunk and len(shrunk) < len(payload):
            stem = os.path.splitext(filename)[0]
            return shrunk, (stem or "image") + ".jpg"
    except Exception:  # noqa: BLE001 - fall back to the original bytes
        pass
    return payload, filename


def _allowed_embed(src: str) -> bool:
    from urllib.parse import urlsplit
    u = urlsplit(src)
    return u.scheme == "https" and u.hostname in {
        "www.youtube.com", "www.youtube-nocookie.com", "player.vimeo.com",
        "t.me", "telegram.org", "platform.twitter.com", "giphy.com", "media.giphy.com"
    }


def _upload_image(image_bytes: bytes, filename: str, session: requests.Session) -> str:
    if len(image_bytes) > MAX_UPLOAD_IMAGE_BYTES:
        image_bytes, filename = _shrink_image(image_bytes, filename)
    response = session.post(
        UPLOAD_URL,
        files={"file": (filename, image_bytes, "application/octet-stream")},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise ConversionError("Telegraph image upload returned invalid JSON") from exc
    if not isinstance(payload, list) or not payload or not payload[0].get("src"):
        raise ConversionError(f"Telegraph image upload failed: {payload}")
    return TELEGRAPH_HOST + payload[0]["src"]


def _materialize_images(nodes: list[dict[str, Any]], session: requests.Session) -> None:
    """Replace private ``_image`` payloads with uploaded Telegraph URLs in place.

    Identical image bytes are uploaded once and reused. Runs before
    ``createPage`` so the published page never references a missing image.
    """
    cache: dict[str, str] = {}

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            image = obj.pop("_image", None)
            if isinstance(image, dict):
                payload = image.get("bytes")
                if not payload:
                    raise ConversionError("Embedded image data is missing from the PDF")
                name = str(image.get("name") or "image.png")
                key = hashlib.sha256(payload).hexdigest()
                if key not in cache:
                    cache[key] = _upload_image(payload, name, session)
                obj.setdefault("attrs", {})["src"] = cache[key]
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(nodes)


def _validate_img_srcs(nodes: list[dict[str, Any]]) -> None:
    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if obj.get("tag") == "img":
                src = str((obj.get("attrs") or {}).get("src") or "")
                if not src.startswith("https://"):
                    raise ConversionError("Image source must be a valid HTTPS URL.")
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(nodes)


def publish_nodes(
    nodes: list[dict[str, Any]],
    *,
    token: str,
    title: str = "",
    author_name: str | None = None,
    author_url: str | None = None,
    session: requests.Session | None = None,
    edit_path: str | None = None,
) -> str:
    """Validate, upload embedded images, create the page and return its URL."""
    if not token:
        raise ConversionError("A Telegraph access token is required. Set TELEGRAPH_ACCESS_TOKEN.")
    nodes = ensure_telegraph_nodes(nodes)
    if not nodes:
        raise ConversionError("Nothing to publish — the page content is empty.")
    http = session or requests.Session()
    _materialize_images(nodes, http)
    _validate_img_srcs(nodes)
    content_json = json.dumps(nodes, ensure_ascii=False)
    if len(content_json.encode("utf8")) > 64 * 1024:
        raise ConversionError(
            "Telegraph page content exceeds the API's 64 KB limit. "
            "Split the article into smaller pages or reduce its content."
        )
    payload: dict[str, Any] = {
        "access_token": token,
        "title": (title.strip() or "Untitled")[:256],
        "content": content_json,
        "return_content": "false",
    }
    if author_name:
        payload["author_name"] = author_name[:128]
    if author_url:
        payload["author_url"] = author_url[:256]
    response = http.post(("https://api.telegra.ph/editPage/" + edit_path) if edit_path else API_URL, data=payload, timeout=TIMEOUT)
    # Telegraph returns useful API errors (e.g. invalid token or oversized
    # content) in JSON even on HTTP 400. Preserve these instead of reporting
    # every rejected request as a network failure.
    try:
        result = response.json()
    except ValueError as exc:
        raise ConversionError(f"Telegraph returned an invalid response (HTTP {response.status_code}).") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error", "unknown Telegraph API error") if isinstance(result, dict) else "invalid response"
        raise ConversionError(f"Telegraph publishing failed: {error}")
    response.raise_for_status()
    return result["result"]["url"]


def publish_pdf(
    pdf_path: str | Path,
    *,
    token: str,
    title: str | None = None,
    author_name: str | None = None,
    author_url: str | None = None,
    session: requests.Session | None = None,
    strip_page_furniture: bool = True,
) -> str:
    """Extract the PDF verbatim, upload its images and return the Telegraph URL."""
    path = Path(pdf_path)
    nodes = convert_pdf(path, strip_page_furniture=strip_page_furniture)
    page_title = (title or path.stem).strip()
    return publish_nodes(
        nodes,
        token=token,
        title=page_title,
        author_name=author_name,
        author_url=author_url,
        session=session,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pdf-to-telegraph",
        description="Publish PDF text and images to Telegraph without rewriting the wording.",
    )
    parser.add_argument("pdf", help="path to the source PDF")
    parser.add_argument("--title", help="Telegraph page title (defaults to PDF filename)")
    parser.add_argument("--author-name", help="optional Telegraph author name")
    parser.add_argument("--author-url", help="optional author profile URL")
    parser.add_argument("--token", default=os.getenv("TELEGRAPH_ACCESS_TOKEN"),
                        help="Telegraph access token (or TELEGRAPH_ACCESS_TOKEN env var)")
    parser.add_argument("--preview", nargs="?", const="-", metavar="FILE", default=None,
                        help="write the converted HTML to FILE (or '-' for stdout) "
                             "instead of publishing — nothing is sent to Telegraph")
    parser.add_argument("--keep-page-furniture", action="store_true",
                        help="keep repeated page headers, footers and page numbers "
                             "(stripped by default)")
    args = parser.parse_args(argv)
    strip = not args.keep_page_furniture
    if args.preview is not None:
        try:
            nodes = convert_pdf(args.pdf, strip_page_furniture=strip)
        except (ConversionError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        heading = (args.title or Path(args.pdf).stem).strip() or "Preview"
        document = render_preview_html(nodes, heading[:256])
        if args.preview == "-":
            print(document)
        else:
            try:
                Path(args.preview).write_text(document, encoding="utf8")
            except OSError as exc:
                print(f"Error: could not write preview: {exc}", file=sys.stderr)
                return 1
            print(f"Wrote {args.preview}")
        return 0
    try:
        url = publish_pdf(args.pdf, token=args.token or "", title=args.title,
                          author_name=args.author_name, author_url=args.author_url,
                          strip_page_furniture=strip)
    except (ConversionError, requests.RequestException) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
