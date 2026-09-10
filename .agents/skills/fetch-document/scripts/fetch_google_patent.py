#!/usr/bin/env python3
"""Fetch and extract one Google Patents HTML page using the standard library."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen


SECTIONS = {"abstract", "description", "claims"}
CN_A_PUBLICATION_RE = re.compile(r"^CN\d+A$")
CN_APPLICATION_RE = re.compile(r"^\d{13}$")
APPLICATION_DISCOVERY_BLOCK_MARKERS = (
    "automated queries", "we're sorry", "unusual traffic",
)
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
        self.application_number: str | None = None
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

        if itemprop in {"title", "publicationNumber", "applicationNumber"} and self._field is None:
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
        elif self._field in {"publicationNumber", "applicationNumber"} and tag == self._field_tag:
            value = clean_inline("".join(self._field_text))
            if value and self._field == "publicationNumber" and not self.publication_number:
                self.publication_number = value
            elif value and self._field == "applicationNumber" and not self.application_number:
                self.application_number = value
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
    return re.sub(r"[^A-Za-z0-9]", "", unicodedata.normalize("NFKC", value)).upper()


def normalize_application_number(value: str) -> str:
    normalized = normalize_doc_id(value)
    if normalized.startswith("CN"):
        normalized = normalized[2:]
    if normalized.endswith("A") and normalized[:-1].isdigit():
        normalized = normalized[:-1]
    return normalized


def application_numbers_equal(left: object, right: object) -> bool:
    left_normalized = normalize_application_number(left) if isinstance(left, str) else ""
    right_normalized = normalize_application_number(right) if isinstance(right, str) else ""
    return bool(left_normalized and right_normalized and left_normalized == right_normalized)


def cn_a_publication(value: object) -> str | None:
    normalized = normalize_doc_id(value) if isinstance(value, str) else ""
    return normalized if CN_A_PUBLICATION_RE.fullmatch(normalized) else None


def compact_date(value: str | None) -> str | None:
    return value.replace("-", "") if value else None


def format_error(error: Exception) -> str:
    error_type = type(error).__name__
    message = str(error).strip()
    return f"{error_type}: {message}" if message else error_type


def parse_patent_html(
    html_text: str, requested_id: str, source_url: str, requested_application_number: str | None = None,
) -> tuple[str, dict]:
    parser = PatentHTMLParser()
    parser.feed(html_text)
    sections = {name: clean_section(parts) for name, parts in parser.sections.items()}
    found_id = normalize_doc_id(parser.publication_number or "")
    requested = normalize_doc_id(requested_id)
    identity_match = found_id == requested
    if requested_application_number is None:
        application_identity_status = "not_requested"
    elif parser.application_number is None:
        application_identity_status = "missing"
    elif application_numbers_equal(parser.application_number, requested_application_number):
        application_identity_status = "passed"
    else:
        application_identity_status = "mismatch"
    complete = identity_match and application_identity_status in {"not_requested", "passed"} and all(sections.values())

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
        "requested_application_number": requested_application_number,
        "resolved_publication_number": parser.publication_number if identity_match else None,
        "observed_application_number": parser.application_number,
        "application_identity_status": application_identity_status,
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
                "application_identity_status": application_identity_status,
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


def application_discovery_url(application_number: str) -> str:
    return "https://patents.google.com/xhr/query?" + urlencode({"url": f"q={application_number}"})


def read_application_discovery(application_number: str, discovery_file: Path | None) -> tuple[str, str]:
    url = application_discovery_url(application_number)
    if discovery_file:
        return discovery_file.read_text(encoding="utf-8"), url
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 patent-fetch/1.0"})
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace"), response.geturl()


def discovery_publications(value: object) -> set[str]:
    found: set[str] = set()

    def add(candidate: object) -> None:
        publication = cn_a_publication(candidate)
        if publication is not None:
            found.add(publication)

    def walk(item: object) -> None:
        if isinstance(item, dict):
            for key, nested in item.items():
                if key.casefold() in {"publication_number", "publicationnumber"}:
                    add(nested)
                elif key.casefold() in {"id", "url", "patent_id"} and isinstance(nested, str):
                    for candidate in re.findall(r"(?:patent/)?(CN\d+A)(?:/|$)", nested, flags=re.IGNORECASE):
                        add(candidate)
                walk(nested)
        elif isinstance(item, list):
            for nested in item:
                walk(nested)

    walk(value)
    return found


def discover_publication_number(application_number: str, payload: str, source_url: str) -> dict:
    requested = normalize_application_number(application_number)
    base = {
        "requested_application_number": application_number,
        "resolved_publication_number": None,
        "observed_application_number": None,
        "source_url": source_url,
        "discovery_candidates": [],
    }
    if CN_APPLICATION_RE.fullmatch(requested) is None:
        return base | {"application_identity_status": "invalid"}
    if any(marker in payload.casefold() for marker in APPLICATION_DISCOVERY_BLOCK_MARKERS):
        return base | {"application_identity_status": "unavailable"}
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        candidates = sorted({candidate.upper() for candidate in re.findall(r"(?:patent/)?(CN\d+A)(?:/|$)", payload, flags=re.IGNORECASE)})
        if not candidates and "no results found" not in payload.casefold():
            return base | {"application_identity_status": "unavailable"}
    else:
        if not isinstance(decoded, dict) or "results" not in decoded:
            return base | {"application_identity_status": "unavailable"}
        candidates = sorted(discovery_publications(decoded))
    base["discovery_candidates"] = candidates
    if not candidates:
        return base | {"application_identity_status": "no_match"}
    if len(candidates) != 1:
        return base | {"application_identity_status": "ambiguous"}
    return base | {
        "resolved_publication_number": candidates[0],
        "application_identity_status": "resolved",
    }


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


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_discovery_candidate(path: Path, metadata: dict) -> None:
    candidates = metadata.get("discovery_candidates") or []
    lines = [
        "Google Patents application discovery" if metadata.get("method") == "google_patents_application_discovery" else "Google Patents patent fetch",
        "",
        f"Requested application number: {metadata.get('requested_application_number') or ''}",
        "Observed application number: " + (metadata.get("observed_application_number") or ""),
        f"Identity status: {metadata.get('application_identity_status') or ''}",
        "Resolved publication number: " + (metadata.get("resolved_publication_number") or ""),
    ]
    if candidates:
        lines.extend(["", "Candidate publications:", *[f"- {candidate}" for candidate in candidates]])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def failure_metadata(
    publication_number: str | None, application_number: str | None,
    resolved_publication_number: str | None, error: Exception, discovery_requested: bool,
) -> dict:
    application_status = "unavailable" if application_number is not None else "not_requested"
    source = "google_patents_application_discovery" if discovery_requested else "google_patents"
    return {
        "doc_id": resolved_publication_number or publication_number,
        "publication_number": None,
        "requested_application_number": application_number,
        "resolved_publication_number": resolved_publication_number,
        "observed_application_number": None,
        "application_identity_status": application_status,
        "identity_match": False,
        "complete": False,
        "method": "google_patents_application_discovery" if discovery_requested else "google_patents_html",
        "source_url": (
            application_discovery_url(application_number) if discovery_requested else
            f"https://patents.google.com/patent/{publication_number}/en" if publication_number else None
        ),
        "pdf_url": None,
        "patent_title": publication_number or application_number,
        "priority_dates": [],
        "filing_date": None,
        "publication_date": None,
        "section_char_counts": {name: 0 for name in SECTIONS},
        "char_count": None,
        "discovery_candidates": [resolved_publication_number] if resolved_publication_number else [],
        "attempts": [{
            "source": source,
            "method": "google_patents_application_discovery" if discovery_requested else "google_patents_html",
            "status": "failed",
            "error": format_error(error),
        }],
        "error": format_error(error),
    }


def run(args: argparse.Namespace) -> int:
    discovery_requested = args.application_number is not None
    requested_application_number = args.application_number or getattr(args, "expected_application_number", None)
    resolved_publication_number = None
    discovery = None
    try:
        if discovery_requested:
            discovery_payload, discovery_url = read_application_discovery(
                requested_application_number, args.discovery_file,
            )
            discovery = discover_publication_number(requested_application_number, discovery_payload, discovery_url)
            resolved_publication_number = discovery["resolved_publication_number"]
            if discovery["application_identity_status"] != "resolved":
                metadata = {
                    "doc_id": None,
                    "publication_number": None,
                    "identity_match": False,
                    "complete": False,
                    "method": "google_patents_application_discovery",
                    "pdf_url": None,
                    "patent_title": None,
                    "priority_dates": [],
                    "filing_date": None,
                    "publication_date": None,
                    "section_char_counts": {name: 0 for name in SECTIONS},
                    "char_count": None,
                    "attempts": [{
                        "source": "google_patents_application_discovery",
                        "method": "google_patents_application_discovery",
                        "status": "partial" if discovery["application_identity_status"] in {"no_match", "ambiguous", "invalid"} else "failed",
                        "source_url": discovery["source_url"],
                        "application_identity_status": discovery["application_identity_status"],
                        "candidate_publications": discovery["discovery_candidates"],
                    }],
                    **discovery,
                }
                write_discovery_candidate(args.candidate_file, metadata)
                write_json(args.metadata_file, metadata)
                print(json.dumps(metadata, ensure_ascii=False))
                return 2
            publication_number = resolved_publication_number
        else:
            publication_number = args.publication_number

        html_text, source_url = read_source(publication_number, args.html_file)
        markdown, metadata = parse_patent_html(
            html_text, publication_number, source_url, requested_application_number,
        )
        if discovery is not None:
            metadata["resolved_publication_number"] = resolved_publication_number
            metadata["discovery_candidates"] = discovery["discovery_candidates"]
            metadata["attempts"] = [{
                "source": "google_patents_application_discovery",
                "method": "google_patents_application_discovery",
                "status": "success",
                "source_url": discovery["source_url"],
                "application_identity_status": "resolved",
                "candidate_publications": discovery["discovery_candidates"],
            }, *metadata["attempts"]]
        pdf_downloaded = False
        if args.pdf_output_file and metadata["complete"]:
            pdf_url = metadata.get("pdf_url") or f"https://patents.google.com/patent/{publication_number}/pdf"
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
        write_json(args.metadata_file, metadata)
        print(json.dumps(metadata, ensure_ascii=False))
        return 0 if pdf_downloaded or metadata["complete"] else 2
    except Exception as exc:
        metadata = failure_metadata(
            args.publication_number, requested_application_number, resolved_publication_number, exc,
            discovery_requested,
        )
        if discovery is not None and discovery.get("application_identity_status") == "resolved":
            metadata["attempts"] = [{
                "source": "google_patents_application_discovery",
                "method": "google_patents_application_discovery",
                "status": "success",
                "source_url": discovery["source_url"],
                "application_identity_status": "resolved",
                "candidate_publications": discovery["discovery_candidates"],
            }, {
                "source": "google_patents",
                "method": "google_patents_html",
                "status": "failed",
                "source_url": f"https://patents.google.com/patent/{resolved_publication_number}/en",
                "error": format_error(exc),
            }]
        write_discovery_candidate(args.candidate_file, metadata)
        write_json(args.metadata_file, metadata)
        print(json.dumps(metadata, ensure_ascii=False))
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    identifier = parser.add_mutually_exclusive_group(required=True)
    identifier.add_argument("--publication-number")
    identifier.add_argument("--application-number")
    parser.add_argument(
        "--expected-application-number",
        help="Require a known publication's page applicationNumber to match this application number",
    )
    parser.add_argument("--candidate-file", required=True, type=Path)
    parser.add_argument("--fulltext-output-file", required=True, type=Path)
    parser.add_argument("--metadata-file", required=True, type=Path)
    parser.add_argument("--pdf-output-file", type=Path)
    parser.add_argument("--html-file", type=Path, help="Use saved HTML instead of the network")
    parser.add_argument("--discovery-file", type=Path, help="Use saved Google Patents discovery payload instead of the network")
    args = parser.parse_args()
    if args.application_number is not None and args.expected_application_number is not None:
        parser.error("--expected-application-number is only valid with --publication-number")
    for path in (args.candidate_file, args.fulltext_output_file, args.metadata_file):
        path.parent.mkdir(parents=True, exist_ok=True)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
