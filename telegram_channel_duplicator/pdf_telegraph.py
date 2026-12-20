"""Publish PDF text and embedded images to Telegraph without rewriting the wording.

Text is extracted directly from the PDF with PyMuPDF. No language model or
summarisation step is used. Telegraph is a reflowable document format, so page
geometry, exact line wrapping and some complex layouts cannot be reproduced.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import fitz
import requests

API_URL = "https://api.telegra.ph/createPage"
UPLOAD_URL = "https://telegra.ph/upload"
TIMEOUT = (15, 120)


class ConversionError(RuntimeError):
    pass


def _inline_spans(block: dict[str, Any]) -> list[Any]:
    """Build Telegraph's structured inline nodes; never pass HTML as text."""
    children: list[Any] = []
    for line_index, line in enumerate(block.get("lines", [])):
        if line_index:
            children.append({"tag": "br"})
        for span in line.get("spans", []):
            value = span.get("text", "")
            if not value:
                continue
            flags = int(span.get("flags", 0))
            child: Any = value
            if flags & 2:
                child = {"tag": "em", "children": [child]}
            if flags & 16:
                child = {"tag": "strong", "children": [child]}
            children.append(child)
    return children


def _upload_image(image_bytes: bytes, filename: str, session: requests.Session) -> str:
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
    return "https://telegra.ph" + payload[0]["src"]


def _font_tag(block: dict[str, Any]) -> str:
    spans = [s for line in block.get("lines", []) for s in line.get("spans", [])]
    if not spans:
        return "p"
    sizes = sorted(float(s.get("size", 0)) for s in spans)
    size = sizes[len(sizes) // 2]
    text = "".join(s.get("text", "") for s in spans).strip()
    if len(text) < 140 and size >= 22:
        return "h3"
    if len(text) < 180 and size >= 16:
        return "h4"
    return "p"


def convert_pdf(pdf_path: str | Path, *, session: requests.Session | None = None) -> list[dict[str, Any]]:
    """Return Telegraph-compatible nodes. Extracted text is never rewritten."""
    path = Path(pdf_path)
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise ConversionError(f"Not a readable PDF file: {path}")
    http = session or requests.Session()
    nodes: list[dict[str, Any]] = []
    try:
        doc = fitz.open(path)
    except Exception as exc:
        raise ConversionError(f"Could not open PDF: {exc}") from exc

    with doc:
        if doc.needs_pass:
            raise ConversionError("This PDF is password-protected. Decrypt it before conversion.")
        for page_number, page in enumerate(doc, start=1):
            data = page.get_text("dict", sort=True)
            blocks = sorted(data.get("blocks", []), key=lambda b: (b.get("bbox", [0, 0])[1], b.get("bbox", [0, 0])[0]))
            for block_index, block in enumerate(blocks):
                if block.get("type") == 0:
                    content = _inline_spans(block)
                    if content:
                        nodes.append({"tag": _font_tag(block), "children": [content]})
                elif block.get("type") == 1 and block.get("image"):
                    image = block["image"]
                    ext = block.get("ext", "png")
                    name = f"page-{page_number}-image-{block_index}.{ext}"
                    src = _upload_image(image, name, http)
                    nodes.append({"tag": "figure", "children": [{"tag": "img", "attrs": {"src": src}}]})
    if not nodes:
        raise ConversionError("No extractable text or images were found in this PDF. It may be a scanned document.")
    return nodes


def publish_pdf(pdf_path: str | Path, *, token: str, title: str | None = None,
                author_name: str | None = None, author_url: str | None = None,
                session: requests.Session | None = None) -> str:
    if not token:
        raise ConversionError("A Telegraph access token is required. Set TELEGRAPH_ACCESS_TOKEN.")
    path = Path(pdf_path)
    http = session or requests.Session()
    nodes = convert_pdf(path, session=http)
    page_title = (title or path.stem).strip()[:256]
    payload: dict[str, Any] = {
        "access_token": token,
        "title": page_title,
        "content": json.dumps(nodes, ensure_ascii=False),
        "return_content": "false",
    }
    if author_name:
        payload["author_name"] = author_name
    if author_url:
        payload["author_url"] = author_url
    response = http.post(API_URL, data=payload, timeout=TIMEOUT)
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError as exc:
        raise ConversionError("Telegraph returned invalid JSON") from exc
    if not result.get("ok"):
        error = result.get("error", "unknown Telegraph API error")
        raise ConversionError(f"Telegraph publishing failed: {error}")
    return result["result"]["url"]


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
    args = parser.parse_args(argv)
    try:
        url = publish_pdf(args.pdf, token=args.token or "", title=args.title,
                          author_name=args.author_name, author_url=args.author_url)
    except (ConversionError, requests.RequestException) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
