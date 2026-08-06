import io
import json
import re
from contextlib import nullcontext
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlencode, urljoin, urlsplit

import httpx

from .db import APPLICATION_NUMBER, PUBLICATION_NUMBER, BusinessRuleError


GOOGLE_HOST = "patents.google.com"
PDF_HOSTS = {GOOGLE_HOST, "patentimages.storage.googleapis.com"}
MAX_HTML_BYTES = 12 * 1024 * 1024
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 40 * 1024 * 1024
TIMEOUT = httpx.Timeout(20, connect=5, read=20, write=5, pool=5)
HEADERS = {
    "Accept-Encoding": "identity",
    "User-Agent": "patent-review/0.1 (+https://patents.google.com)",
}
SECTIONS = {"abstract", "description", "claims"}
COMPARISON_PUBLICATION = re.compile(r"^[A-Z]{2}[A-Z0-9.]{3,30}$")
BLOCK_TAGS = {
    "br", "div", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6",
    "heading", "li", "p", "table", "td", "th", "tr",
}


class GooglePatentsError(BusinessRuleError):
    pass


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _section(parts: list[str]) -> str:
    lines = [_clean(line) for line in "".join(parts).splitlines()]
    output: list[str] = []
    for line in lines:
        if line:
            output.append(line)
        elif not line and output and output[-1]:
            output.append("")
    return "\n".join(output).strip()


def _publication(value: object) -> str:
    normalized = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    if not PUBLICATION_NUMBER.fullmatch(normalized):
        raise GooglePatentsError("invalid_publication_number")
    return normalized


def _pdf_page_publications(first_page: str) -> list[str]:
    lines = [re.sub(r"\s+", "", line).upper() for line in first_page.splitlines()]
    return list(dict.fromkeys(
        value
        for line in lines
        for value in re.findall(r"(?<![A-Z0-9])CN\d{6,12}[A-Z]\d?(?![A-Z0-9])", line)
        if not (len(re.match(r"CN(\d+)", value).group(1)) == 12)
    ))


def _strip_cn_pdf_page_footers(pages: list[str]) -> list[str]:
    publications = _pdf_page_publications(pages[0])
    if len(publications) != 1:
        return pages
    space = r"[ \t\u3000]*"
    spaced_publication = space.join(map(re.escape, publications[0]))
    # ponytail: CN footer formats only; extend this anchored format only for a validated new layout.
    footer = re.compile(
        rf"\n(?:权{space}利{space}要{space}求{space}书|说{space}明{space}书"
        rf"(?:{space}附{space}图)?)\n\d{{1,4}}{space}/{space}\d{{1,4}}{space}页\n"
        rf"(?P<page>\d{{1,4}}){space}\n{spaced_publication}{space}\n(?P=page){space}$"
    )
    return [footer.sub("", page) for page in pages]


def _application(value: object) -> str:
    normalized = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    match = re.fullmatch(r"(CN\d{12}\.\d)(?:[A-Z]\d?)?", normalized)
    if match is None or not APPLICATION_NUMBER.fullmatch(match.group(1)):
        raise GooglePatentsError("invalid_application_number")
    return match.group(1)


def _comparison_publication(value: object) -> str:
    normalized = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    if not COMPARISON_PUBLICATION.fullmatch(normalized):
        raise GooglePatentsError("invalid_comparison_publication")
    return normalized


def _comparison_application(value: object) -> str:
    normalized = re.sub(r"\s+", "", value).upper() if isinstance(value, str) else ""
    if not normalized or not re.fullmatch(r"[A-Z0-9./,-]{3,40}", normalized):
        raise GooglePatentsError("invalid_comparison_application")
    return normalized


def _validate_url(url: object, hosts: set[str], *, query: bool = False) -> str:
    if (
        not isinstance(url, str)
        or not url
        or url != url.strip()
        or any(ord(char) < 32 for char in url)
    ):
        raise GooglePatentsError("invalid_url")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise GooglePatentsError("invalid_url") from None
    path = unquote(unquote(parsed.path))
    if (
        parsed.scheme != "https"
        or parsed.hostname not in hosts
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (parsed.query and not query)
        or "\\" in path
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise GooglePatentsError("url_boundary_rejected")
    return url


def _read(
    url: str,
    *,
    hosts: set[str],
    content_types: set[str],
    limit: int,
    query: bool = False,
    client: httpx.Client | None = None,
) -> tuple[bytes, str]:
    current = _validate_url(url, hosts, query=query)
    manager = nullcontext(client) if client is not None else httpx.Client(timeout=TIMEOUT)
    try:
        with manager as active:
            for _ in range(6):
                with active.stream(
                    "GET", current, headers=HEADERS, follow_redirects=False, timeout=TIMEOUT
                ) as response:
                    if 300 <= response.status_code < 400:
                        location = response.headers.get("location")
                        try:
                            current = _validate_url(
                                urljoin(current, location or ""), hosts, query=query
                            )
                        except GooglePatentsError:
                            raise GooglePatentsError("redirect_target_rejected") from None
                        continue
                    if response.status_code != 200:
                        raise GooglePatentsError(f"http_status_{response.status_code}")
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if content_type not in content_types:
                        raise GooglePatentsError("invalid_content_type")
                    length = response.headers.get("content-length")
                    try:
                        if length is not None:
                            size = int(length)
                            if size < 0:
                                raise GooglePatentsError("invalid_content_length")
                            if size > limit:
                                raise GooglePatentsError("response_too_large")
                    except ValueError:
                        raise GooglePatentsError("invalid_content_length") from None
                    payload = bytearray()
                    for chunk in response.iter_bytes():
                        payload.extend(chunk)
                        if len(payload) > limit:
                            raise GooglePatentsError("response_too_large")
                    final_url = _validate_url(str(response.url), hosts, query=query)
                    return bytes(payload), final_url
            raise GooglePatentsError("redirect_limit_exceeded")
    except GooglePatentsError:
        raise
    except httpx.TimeoutException:
        raise GooglePatentsError("network_timeout") from None
    except httpx.HTTPError:
        raise GooglePatentsError("network_failed") from None


class PatentHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections = {name: [] for name in SECTIONS}
        self.section_stack: list[str | None] = []
        self.active_section: str | None = None
        self.skip_depth = 0
        self.fields: dict[str, list[str]] = {
            "title": [], "publicationNumber": [], "applicationNumber": [],
            "assigneeOriginal": [], "Code": [],
        }
        self.dates: dict[str, list[str]] = {
            "priorityDate": [], "filingDate": [], "publicationDate": [],
        }
        self.pdf_url: str | None = None
        self._field: str | None = None
        self._field_tag: str | None = None
        self._field_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in {"script", "style"}:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        itemprop = values.get("itemprop")
        if tag == "meta":
            if values.get("name") == "DC.title" and values.get("content"):
                self.fields["title"].append(values["content"] or "")
            if values.get("name") == "citation_pdf_url" and values.get("content"):
                self.pdf_url = values["content"]
        if itemprop == "pdfLink" and values.get("href"):
            self.pdf_url = values["href"]
        if tag == "section":
            section = itemprop if itemprop in SECTIONS else None
            self.section_stack.append(section)
            if section:
                self.active_section = section
        if itemprop in self.fields and self._field is None:
            self._field, self._field_tag, self._field_text = itemprop, tag, []
        if itemprop in self.dates and values.get("datetime"):
            date = values["datetime"] or ""
            if date not in self.dates[itemprop]:
                self.dates[itemprop].append(date)
        if self.active_section and tag in BLOCK_TAGS:
            self.sections[self.active_section].append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if self._field is not None and tag == self._field_tag:
            value = _clean("".join(self._field_text))
            if value:
                self.fields[self._field].append(value)
            self._field = self._field_tag = None
            self._field_text = []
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


def parse_patent_html(
    html_text: str,
    *,
    publication_parser=_publication,
    application_parser=_application,
    require_application: bool = True,
) -> dict:
    parser = PatentHTMLParser()
    parser.feed(html_text)
    parser.close()
    publication = publication_parser(next(iter(parser.fields["publicationNumber"]), None))
    application_value = next(iter(parser.fields["applicationNumber"]), None)
    if application_value is None:
        if require_application:
            raise GooglePatentsError("invalid_application_number")
        application = None
    else:
        application = application_parser(application_value)
    return {
        "title": _clean(next(iter(parser.fields["title"]), publication)),
        "publication_number": publication,
        "application_number": application,
        "applicants": list(dict.fromkeys(parser.fields["assigneeOriginal"])),
        "ipc_classifications": list(dict.fromkeys(parser.fields["Code"])),
        "priority_dates": [value.replace("-", "") for value in parser.dates["priorityDate"]],
        "filing_date": next(iter(parser.dates["filingDate"]), "").replace("-", ""),
        "publication_date": next(iter(parser.dates["publicationDate"]), "").replace("-", ""),
        "pdf_url": parser.pdf_url,
        "sections": {name: _section(parts) for name, parts in parser.sections.items()},
    }


def _page(publication: str, client: httpx.Client | None = None) -> tuple[dict, str]:
    publication = _publication(publication)
    payload, source_url = _read(
        f"https://{GOOGLE_HOST}/patent/{publication}/en",
        hosts={GOOGLE_HOST},
        content_types={"text/html", "application/xhtml+xml"},
        limit=MAX_HTML_BYTES,
        client=client,
    )
    try:
        parsed = parse_patent_html(payload.decode("utf-8"))
    except (UnicodeDecodeError, GooglePatentsError):
        raise GooglePatentsError("invalid_patent_html") from None
    if parsed["publication_number"] != publication:
        raise GooglePatentsError("publication_identity_mismatch")
    expected_path = f"/patent/{publication}/en"
    if urlsplit(source_url).path != expected_path:
        raise GooglePatentsError("patent_evidence_url_mismatch")
    return parsed, source_url


def _comparison_page(publication: str, client: httpx.Client | None = None) -> tuple[dict, str]:
    publication = _comparison_publication(publication)
    payload, source_url = _read(
        f"https://{GOOGLE_HOST}/patent/{publication}/en",
        hosts={GOOGLE_HOST},
        content_types={"text/html", "application/xhtml+xml"},
        limit=MAX_HTML_BYTES,
        client=client,
    )
    try:
        parsed = parse_patent_html(
            payload.decode("utf-8"),
            publication_parser=_comparison_publication,
            application_parser=_comparison_application,
            require_application=False,
        )
    except (UnicodeDecodeError, GooglePatentsError):
        raise GooglePatentsError("invalid_patent_html") from None
    if parsed["publication_number"] != publication:
        raise GooglePatentsError("publication_identity_mismatch")
    if urlsplit(source_url).path != f"/patent/{publication}/en":
        raise GooglePatentsError("patent_evidence_url_mismatch")
    return parsed, source_url


def _search_publication(application: str, client: httpx.Client | None = None) -> str:
    application = _application(application)
    query = urlencode({"url": f"q={application}", "exp": ""})
    payload, _ = _read(
        f"https://{GOOGLE_HOST}/xhr/query?{query}",
        hosts={GOOGLE_HOST},
        content_types={"application/json"},
        limit=MAX_JSON_BYTES,
        query=True,
        client=client,
    )
    try:
        document = json.loads(payload)
        results = document["results"]
        rows = [
            row
            for cluster in results.get("cluster", [])
            for row in cluster.get("result", [])
        ]
        if results.get("total_num_results") != 1 or len(rows) != 1:
            raise GooglePatentsError("identity_not_unique")
        publication = _publication(rows[0]["patent"]["publication_number"])
        if rows[0].get("id") != f"patent/{publication}/en":
            raise GooglePatentsError("search_result_url_mismatch")
        return publication
    except (KeyError, TypeError, json.JSONDecodeError):
        raise GooglePatentsError("invalid_search_response") from None


def resolve_google_identity(identifier: str, *, client: httpx.Client | None = None) -> dict:
    try:
        if PUBLICATION_NUMBER.fullmatch(identifier):
            publication = identifier
        elif APPLICATION_NUMBER.fullmatch(identifier):
            publication = _search_publication(identifier, client)
        else:
            raise GooglePatentsError("invalid_requested_identifier")
        page, evidence_ref = _page(publication, client)
        result = {
            "publication_number": page["publication_number"],
            "application_number": page["application_number"],
            "evidence_ref": evidence_ref,
        }
        if identifier not in {result["publication_number"], result["application_number"]}:
            return {"status": "failed", "error": "identity_mismatch", **result}
        return {"status": "confirmed", "matches": [publication], **result}
    except GooglePatentsError as error:
        return {"status": "failed", "error": str(error)}


def _publication_from_context(context: object) -> tuple[str, set[str]]:
    if not isinstance(context, dict) or not isinstance(context.get("aliases"), list):
        raise GooglePatentsError("invalid_fetch_context")
    aliases = set(context["aliases"])
    publications = [value for value in aliases if PUBLICATION_NUMBER.fullmatch(value)]
    if context.get("case_id") not in aliases or len(publications) != 1:
        raise GooglePatentsError("publication_alias_unavailable")
    return publications[0], aliases


def _check_page_aliases(page: dict, aliases: set[str]) -> None:
    if {page["publication_number"], page["application_number"]} - aliases:
        raise GooglePatentsError("identity_mismatch")


def _metadata(page: dict) -> str:
    return (
        f"# {page['title']}\n\n"
        f"Publication number: {page['publication_number']}\n\n"
        f"Application number: {page['application_number']}\n\n"
        f"Priority dates: {', '.join(page['priority_dates'])}\n\n"
        f"Filing date: {page['filing_date']}\n\n"
        f"Publication date: {page['publication_date']}\n\n"
        f"Applicants: {', '.join(page['applicants'])}\n\n"
        f"IPC classifications: {', '.join(page['ipc_classifications'])}\n"
    )


def fetch_google_html(context: dict, *, client: httpx.Client | None = None) -> dict:
    try:
        publication, aliases = _publication_from_context(context)
        page, evidence_ref = _page(publication, client)
        _check_page_aliases(page, aliases)
        if not all(page["sections"].values()):
            raise GooglePatentsError("html_sections_incomplete")
        sections = page["sections"]
        fulltext = (
            _metadata(page)
            + f"\n## Abstract\n\n{sections['abstract']}\n\n"
            + f"## Description\n\n{sections['description']}\n\n"
            + f"## Claims\n\n{sections['claims']}\n"
        )
        return {
            "status": "success",
            "publication_number": page["publication_number"],
            "application_number": page["application_number"],
            "source_format": "html",
            "complete": True,
            "sections": sections,
            "fulltext": fulltext,
            "evidence_ref": evidence_ref,
        }
    except GooglePatentsError as error:
        return {"status": "failed", "error": str(error)}


def _extract_pdf(payload: bytes) -> tuple[str, str]:
    try:
        import fitz

        with fitz.open(stream=io.BytesIO(payload), filetype="pdf") as document:
            if document.needs_pass or document.page_count < 1:
                raise GooglePatentsError("pdf_unreadable")
            pages = [page.get_text("text").strip() for page in document]
    except GooglePatentsError:
        raise
    except Exception:
        raise GooglePatentsError("pdf_unreadable") from None
    first_page = pages[0]
    text = "\n\n".join(pages).strip()
    normalized = re.sub(r"\s+", "", text).lower()
    markers = (("abstract", "摘要"), ("description", "说明书"), ("claims", "权利要求"))
    # ponytail: strict marker heuristic; add OCR/structural PDF parsing only when valid PDFs are rejected.
    if any(not page for page in pages) or len(normalized) < 1000 or any(
        not any(marker in normalized for marker in group) for group in markers
    ):
        raise GooglePatentsError("pdf_text_incomplete")
    return "\n\n".join(_strip_cn_pdf_page_footers(pages)).strip(), first_page


def fetch_google_pdf(context: dict, *, client: httpx.Client | None = None) -> dict:
    try:
        publication, aliases = _publication_from_context(context)
        page, _ = _page(publication, client)
        _check_page_aliases(page, aliases)
        pdf_url = _validate_url(page.get("pdf_url"), PDF_HOSTS)
        payload, evidence_ref = _read(
            pdf_url,
            hosts=PDF_HOSTS,
            content_types={"application/pdf"},
            limit=MAX_PDF_BYTES,
            client=client,
        )
        if not payload.startswith(b"%PDF-"):
            raise GooglePatentsError("invalid_pdf_magic")
        extracted, _ = _extract_pdf(payload)
        return {
            "status": "success",
            "publication_number": page["publication_number"],
            "application_number": page["application_number"],
            "source_format": "pdf",
            "complete": True,
            "raw_pdf": payload,
            "extracted_text": extracted,
            "fulltext": _metadata(page) + f"\n## Extracted PDF text\n\n{extracted}\n",
            "evidence_ref": evidence_ref,
        }
    except GooglePatentsError as error:
        return {"status": "failed", "error": str(error)}


def fetch_google_compare_html(doc_id: str, *, client: httpx.Client | None = None) -> dict:
    try:
        publication = _comparison_publication(doc_id)
        page, evidence_ref = _comparison_page(publication, client)
        if not all(page["sections"].values()):
            raise GooglePatentsError("html_sections_incomplete")
        sections = page["sections"]
        fulltext = (
            _metadata(page)
            + f"\n## Abstract\n\n{sections['abstract']}\n\n"
            + f"## Description\n\n{sections['description']}\n\n"
            + f"## Claims\n\n{sections['claims']}\n"
        )
        return {
            "status": "success",
            "doc_id": publication,
            "publication_number": publication,
            "application_number": page["application_number"],
            "source_format": "html",
            "complete": True,
            "sections": sections,
            "raw_fulltext": fulltext,
            "fulltext": fulltext,
            "evidence_ref": evidence_ref,
        }
    except GooglePatentsError as error:
        return {"status": "failed", "error": str(error)}


def fetch_google_compare_pdf(doc_id: str, *, client: httpx.Client | None = None) -> dict:
    try:
        publication = _comparison_publication(doc_id)
        page, _ = _comparison_page(publication, client)
        pdf_url = _validate_url(
            page.get("pdf_url") or f"https://{GOOGLE_HOST}/patent/{publication}/pdf",
            PDF_HOSTS,
        )
        payload, evidence_ref = _read(
            pdf_url,
            hosts=PDF_HOSTS,
            content_types={"application/pdf"},
            limit=MAX_PDF_BYTES,
            client=client,
        )
        if not payload.startswith(b"%PDF-"):
            raise GooglePatentsError("invalid_pdf_magic")
        extracted, _ = _extract_pdf(payload)
        if publication not in re.sub(r"\s+", "", extracted).upper():
            raise GooglePatentsError("pdf_identity_mismatch")
        fulltext = _metadata(page) + f"\n## Extracted PDF text\n\n{extracted}\n"
        return {
            "status": "success",
            "doc_id": publication,
            "publication_number": publication,
            "application_number": page["application_number"],
            "source_format": "pdf",
            "complete": True,
            "extracted_text": extracted,
            "raw_fulltext": extracted,
            "fulltext": fulltext,
            "evidence_ref": evidence_ref,
        }
    except GooglePatentsError as error:
        return {"status": "failed", "error": str(error)}


def process_local_pdf(path: Path, requested_identifier: str) -> dict:
    if path.stat().st_size > MAX_PDF_BYTES:
        raise GooglePatentsError("pdf_too_large")
    payload = path.read_bytes()
    if not payload.startswith(b"%PDF-"):
        raise GooglePatentsError("invalid_pdf_magic")
    extracted, first_page = _extract_pdf(payload)
    lines = [re.sub(r"\s+", "", line).upper() for line in first_page.splitlines()]
    applications = list(dict.fromkeys(
        _application(value if value.startswith("CN") else f"CN{value}")
        for line in lines
        for value in re.findall(
            r"(?<![A-Z0-9])(?:CN)?\d{12}\.\d(?:[A-Z]\d?)?(?![A-Z0-9])", line
        )
    ))
    publications = _pdf_page_publications(first_page)
    if len(applications) != 1 or len(publications) > 1:
        raise GooglePatentsError("pdf_identity_not_unique")
    publication = publications[0] if publications else None
    identifiers = {publication, applications[0]} - {None}
    if requested_identifier not in identifiers:
        raise GooglePatentsError("pdf_identity_mismatch")
    header = ""
    if publication:
        header += f"Publication number: {publication}\n\n"
    header += f"Application number: {applications[0]}\n\n"
    return {
        "status": "confirmed",
        "publication_number": publication,
        "application_number": applications[0],
        "method": "pymupdf_text",
        "extracted_text": extracted,
        "fulltext": f"# User patent PDF\n\n{header}## Extracted PDF text\n\n{extracted}\n",
    }


def _unavailable(_value: object) -> dict:
    return {"status": "failed", "error": "adapter_unavailable"}


def formal_identity_sources(client: httpx.Client | None = None) -> dict:
    return {
        "google_patents": lambda identifier: resolve_google_identity(identifier, client=client),
        "epo_bibliographic": _unavailable,
        "opened_web_source": _unavailable,
    }


def formal_fetch_sources(client: httpx.Client | None = None) -> dict:
    return {
        "google_patents_pdf": lambda context: fetch_google_pdf(context, client=client),
        "google_patents_html": lambda context: fetch_google_html(context, client=client),
        "public_official_pdf": _unavailable,
        "epo_fulltext": _unavailable,
    }


def formal_compare_fetch_sources(client: httpx.Client | None = None) -> dict:
    return {
        "google_patents_pdf": lambda context: fetch_google_compare_pdf(
            context.get("doc_id") if isinstance(context, dict) else None,
            client=client,
        ),
        "google_patents_html": lambda context: fetch_google_compare_html(
            context.get("doc_id") if isinstance(context, dict) else None,
            client=client,
        ),
        "public_official_pdf": _unavailable,
    }
