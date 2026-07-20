#!/usr/bin/env python3
"""Fetch and extract one Google Patents HTML page using the standard library."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen


SECTIONS = {"abstract", "description", "claims"}
BLOCK_TAGS = {
    "br", "div", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6",
    "heading", "li", "p", "table", "td", "th", "tr",
}


class PatentHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: dict[str, list[str]] = {name: [] for name in SECTIONS}
        self.section_stack: list[str | None] = []
        self.active_section: str | None = None
        self.skip_depth = 0
        self.title: str | None = None
        self.publication_number: str | None = None
        self.dates: dict[str, str] = {}
        self.pdf_url: str | None = None
        self._field: str | None = None
        self._field_tag: str | None = None
        self._field_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag in {"script", "style"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return

        itemprop = attrs_map.get("itemprop")
        if tag == "meta":
            name = attrs_map.get("name")
            content = attrs_map.get("content")
            if name == "DC.title" and content and not self.title:
                self.title = clean_inline(content)
            elif name == "citation_pdf_url" and content:
                self.pdf_url = content.strip()

        if tag == "section":
            section = itemprop if itemprop in SECTIONS else None
            self.section_stack.append(section)
            if section:
                self.active_section = section

        if itemprop in {"title", "publicationNumber"} and self._field is None:
            self._field = itemprop
            self._field_tag = tag
            self._field_text = []

        if itemprop in {"priorityDate", "filingDate", "publicationDate"}:
            value = attrs_map.get("datetime")
            if value and itemprop not in self.dates:
                self.dates[itemprop] = value

        if self.active_section and tag in BLOCK_TAGS:
            self.sections[self.active_section].append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return

        if self._field == "title" and tag == self._field_tag:
            value = clean_inline("".join(self._field_text))
            if value and not self.title:
                self.title = value
            self._clear_field()
        elif self._field == "publicationNumber" and tag == self._field_tag:
            value = clean_inline("".join(self._field_text))
            if value and not self.publication_number:
                self.publication_number = value
            self._clear_field()

        if self.active_section and tag in BLOCK_TAGS:
            self.sections[self.active_section].append("\n")

        if tag == "section" and self.section_stack:
            closed = self.section_stack.pop()
            if closed == self.active_section:
                self.active_section = next(
                    (value for value in reversed(self.section_stack) if value), None
                )

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self._field is not None:
            self._field_text.append(data)
        if self.active_section:
            self.sections[self.active_section].append(data)

    def _clear_field(self) -> None:
        self._field = None
        self._field_tag = None
        self._field_text = []


def clean_inline(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def clean_section(parts: list[str]) -> str:
    lines = [clean_inline(line) for line in "".join(parts).splitlines()]
    output: list[str] = []
    for line in lines:
        if not line:
            if output and output[-1] != "":
                output.append("")
        elif not output or output[-1] != line:
            output.append(line)
    return "\n".join(output).strip()


def normalize_doc_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper()


def compact_date(value: str | None) -> str | None:
    return value.replace("-", "") if value else None


def parse_patent_html(html_text: str, requested_id: str, source_url: str) -> tuple[str, dict]:
    parser = PatentHTMLParser()
    parser.feed(html_text)
    sections = {name: clean_section(parts) for name, parts in parser.sections.items()}
    found_id = normalize_doc_id(parser.publication_number or "")
    requested = normalize_doc_id(requested_id)
    identity_match = found_id == requested
    complete = identity_match and all(sections.values())

    title = parser.title or requested_id
    markdown = (
        f"# {title}\n\n"
        f"Publication number: {parser.publication_number or requested_id}\n\n"
        f"## Abstract\n\n{sections['abstract']}\n\n"
        f"## Description\n\n{sections['description']}\n\n"
        f"## Claims\n\n{sections['claims']}\n"
    )
    metadata = {
        "doc_id": requested_id,
        "publication_number": parser.publication_number,
        "identity_match": identity_match,
        "complete": complete,
        "method": "google_patents_html",
        "source_url": source_url,
        "pdf_url": parser.pdf_url,
        "patent_title": title,
        "priority_dates": [compact_date(parser.dates["priorityDate"])] if "priorityDate" in parser.dates else [],
        "filing_date": compact_date(parser.dates.get("filingDate")),
        "publication_date": compact_date(parser.dates.get("publicationDate")),
        "section_char_counts": {name: len(text) for name, text in sections.items()},
        "char_count": len(markdown),
        "attempts": [
            {
                "source": "google_patents",
                "method": "google_patents_html",
                "status": "success" if complete else "partial",
                "identity_match": identity_match,
                "complete": complete,
                "source_url": source_url,
            }
        ],
    }
    return markdown, metadata


def read_source(publication_number: str, html_file: Path | None) -> tuple[str, str]:
    url = f"https://patents.google.com/patent/{publication_number}/en"
    if html_file:
        return html_file.read_text(encoding="utf-8"), url
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 patent-fetch/1.0"})
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace"), response.geturl()


def download_pdf(url: str, output_file: Path) -> int:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 patent-fetch/1.0"})
    with urlopen(request, timeout=60) as response:
        payload = response.read()
    if not payload.startswith(b"%PDF-"):
        raise ValueError("downloaded payload is not a PDF")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output_file.with_name(f".{output_file.name}.tmp")
    temporary_output.write_bytes(payload)
    os.replace(temporary_output, output_file)
    return len(payload)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--publication-number", required=True)
    parser.add_argument("--candidate-file", required=True, type=Path)
    parser.add_argument("--fulltext-output-file", required=True, type=Path)
    parser.add_argument("--metadata-file", required=True, type=Path)
    parser.add_argument("--pdf-output-file", type=Path)
    parser.add_argument("--html-file", type=Path, help="Use saved HTML instead of the network")
    args = parser.parse_args()

    try:
        html_text, source_url = read_source(args.publication_number, args.html_file)
        markdown, metadata = parse_patent_html(html_text, args.publication_number, source_url)
        args.candidate_file.parent.mkdir(parents=True, exist_ok=True)
        args.fulltext_output_file.parent.mkdir(parents=True, exist_ok=True)
        args.metadata_file.parent.mkdir(parents=True, exist_ok=True)
        pdf_downloaded = False
        if args.pdf_output_file and metadata["identity_match"]:
            pdf_url = metadata.get("pdf_url") or f"https://patents.google.com/patent/{args.publication_number}/pdf"
            try:
                pdf_size = download_pdf(pdf_url, args.pdf_output_file)
                pdf_downloaded = True
                metadata["attempts"].append({
                    "source": "google_patents_pdf",
                    "method": "google_patents_pdf",
                    "status": "success",
                    "source_url": pdf_url,
                    "pdf_size_bytes": pdf_size,
                })
                metadata.update({
                    "method": "google_patents_pdf",
                    "pdf_downloaded": True,
                    "pdf_output_file": str(args.pdf_output_file),
                    "pdf_size_bytes": pdf_size,
                    "char_count": None,
                })
            except Exception as exc:
                metadata["attempts"].append({
                    "source": "google_patents_pdf",
                    "method": "google_patents_pdf",
                    "status": "failed",
                    "source_url": pdf_url,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                metadata["pdf_downloaded"] = False

        if not pdf_downloaded:
            args.candidate_file.write_text(markdown, encoding="utf-8")
        if metadata["complete"] and not pdf_downloaded:
            temporary_output = args.fulltext_output_file.with_name(
                f".{args.fulltext_output_file.name}.tmp"
            )
            shutil.copyfile(args.candidate_file, temporary_output)
            os.replace(temporary_output, args.fulltext_output_file)
        args.metadata_file.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(metadata, ensure_ascii=False))
        return 0 if pdf_downloaded or metadata["complete"] else 2
    except Exception as exc:
        print(json.dumps({"complete": False, "error": f"{type(exc).__name__}: {exc}"}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
