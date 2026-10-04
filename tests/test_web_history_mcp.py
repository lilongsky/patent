"""Contract tests for the archive history MCP.

The service tests deliberately use a tiny in-process HTTP responder.  The
responder exposes the same CDX/index and replay/range boundaries used by the
real providers, while keeping the tests deterministic and free of external
network calls.
"""

from __future__ import annotations

import email.message
import contextlib
import gzip
import hashlib
import importlib
import json
import os
import sys
import tempfile
import urllib.parse
import fcntl
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import pytest


ROOT = Path(__file__).resolve().parents[1]
SERVICE_PATH = ROOT / "mcp_servers_mac" / "web_history" / "main.py"
if not SERVICE_PATH.is_file():
    raise AssertionError(f"web_history service is missing: {SERVICE_PATH}")

# ``main.py`` intentionally supports direct launcher execution, where the
# sibling ``mcp_workspace.py`` is on ``sys.path``.  Mirror that launcher path
# for package imports in the tests.
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp_servers_mac"))
try:
    SERVICE = importlib.import_module("mcp_servers_mac.web_history.main")
except (ImportError, RuntimeError) as exc:
    raise AssertionError("web_history service import failed") from exc


class FakeResponse:
    def __init__(
        self,
        body: bytes | str,
        *,
        status: int = 200,
        content_type: str = "application/json",
        url: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.code = status
        self.status_code = status
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.content = self._body
        self._url = url
        message = email.message.Message()
        message["Content-Type"] = content_type
        for key, value in (headers or {}).items():
            message[key] = value
        self.headers = message

    def read(self, *_args: Any, **_kwargs: Any) -> bytes:
        return self._body

    def geturl(self) -> str | None:
        return self._url

    @property
    def url(self) -> str | None:
        return self._url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8"))

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


class RequestLog:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, str]]] = []

    @staticmethod
    def url(request: Any) -> str:
        return str(getattr(request, "full_url", getattr(request, "url", request)))

    @staticmethod
    def headers(request: Any) -> dict[str, str]:
        values: dict[str, str] = {}
        for key in ("Range", "Accept", "Content-Type"):
            value = None
            if hasattr(request, "get_header"):
                value = request.get_header(key)
            if value is None and hasattr(request, "headers"):
                value = request.headers.get(key)
            if value is not None:
                values[key] = str(value)
        return values

    def add(self, request: Any) -> str:
        url = self.url(request)
        self.items.append((url, self.headers(request)))
        return url


def _response_json(payload: Any, **kwargs: Any) -> FakeResponse:
    return FakeResponse(json.dumps(payload, ensure_ascii=False), **kwargs)


def _wayback_cdx(rows: list[dict[str, Any]], *, include_header: bool = True) -> bytes:
    fields = [
        "timestamp",
        "original",
        "statuscode",
        "mimetype",
        "digest",
        "length",
        "offset",
    ]
    payload: list[Any] = [fields] if include_header else []
    for row in rows:
        payload.append([
            row["timestamp"],
            row.get("original", "https://example.test/page"),
            str(row.get("statuscode", 200)),
            row.get("mimetype", "text/html"),
            row.get("digest", "digest"),
            str(row.get("length", 100)),
            str(row.get("offset", 0)),
        ])
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _cc_index(rows: list[dict[str, Any]]) -> bytes:
    return ("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + ("\n" if rows else "")).encode("utf-8")


def _warc_record(url: str, body: bytes, *, timestamp: str = "20240115120000", arc: bool = False) -> bytes:
    response_headers = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"\r\n"
    )
    if arc:
        # ARC payloads do not carry WARC headers.  The first line is the ARC
        # index identity, followed by the HTTP response and body.
        return (
            f"{url} 127.0.0.1 {timestamp} text/html {len(response_headers) + len(body)}\n".encode("ascii")
            + response_headers
            + body
        )
    headers = (
        b"WARC/1.0\r\n"
        b"WARC-Type: response\r\n"
        + f"WARC-Date: {timestamp[:4]}-{timestamp[4:6]}-{timestamp[6:8]}T{timestamp[8:10]}:{timestamp[10:12]}:{timestamp[12:14]}Z\r\n".encode("ascii")
        + f"WARC-Target-URI: {url}\r\n".encode("utf-8")
        + f"Content-Length: {len(response_headers) + len(body)}\r\n".encode("ascii")
        + b"Content-Type: application/http; msgtype=response\r\n\r\n"
    )
    return headers + response_headers + body


def _case(tmp_path: Path, *, attempt: str = "attempts/fetch_NPL_web_page/attempt_001") -> tuple[Path, Path, Path, Path]:
    caller = tmp_path / "caller"
    case = caller / "workspace" / "CN1A1"
    attempt_dir = case / attempt
    artifact_dir = attempt_dir / "web_history"
    artifact_dir.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}\n", encoding="utf-8")
    # Keep the immutable receipt in the attempt's web_history artifact area,
    # matching the workflow pointer while retaining all provider files under
    # the same explicit directory.
    output_file = artifact_dir / "result.json"
    os.environ["MCP_CALLER_WORKSPACE_ROOT"] = str(caller)
    return caller, case, output_file, artifact_dir


def _patch_httpx_client(monkeypatch: pytest.MonkeyPatch, callback: Callable[[Any, RequestLog], FakeResponse]) -> RequestLog:
    log = RequestLog()
    # Keep fixture suites fast and independent of a stale cross-process
    # limiter timestamp left by an earlier service invocation.
    monkeypatch.setenv("WEB_HISTORY_CC_MIN_INTERVAL_SECONDS", "0")
    limiter_token = hashlib.sha256(b"index.commoncrawl.org").hexdigest()[:24]
    (Path(tempfile.gettempdir()) / "codex-web-history-rate" / f"cc-{limiter_token}.lock").unlink(missing_ok=True)

    def wrapped(request: Any, *args: Any, **kwargs: Any) -> FakeResponse:
        return callback(request, log)

    # Keep provider fixtures at the client's factory boundary; public stdio
    # transport tests exercise the real deadline-bounded HTTPX adapter.
    class FakeClient:
        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            params = kwargs.get("params")
            if params:
                query = urllib.parse.urlencode(params, doseq=True)
                url = f"{url}{'&' if '?' in url else '?'}{query}"
            request = type("Request", (), {
                "full_url": url,
                "url": url,
                "headers": kwargs.get("headers", {}),
                "params": kwargs.get("params", {}),
                "get_header": lambda self, key: self.headers.get(key),
            })()
            return callback(request, log)

    monkeypatch.setattr(SERVICE, "_new_http_client", lambda client, timeout:
                        (client, False) if client is not None else (FakeClient(), True))
    return log


def _check(
    case: Path,
    output_file: Path,
    artifact_dir: Path,
    *,
    url: str = "https://example.test/page",
    cutoff: str = "20240201",
    mode: str = "find_pre_cutoff_version",
    claimed_date: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "url": url,
        "prior_art_cutoff_date": cutoff,
        "mode": mode,
        "workspace_root": str(case),
        "output_file": str(output_file),
        "artifact_dir": str(artifact_dir),
    }
    if claimed_date is not None:
        kwargs["claimed_publication_date"] = claimed_date
    kwargs.update(extra)
    result = SERVICE.check_web_history(**kwargs)
    assert isinstance(result, dict)
    return result


def _selected(result: dict[str, Any]) -> dict[str, Any] | None:
    selected = result.get("selected_snapshot")
    return selected if isinstance(selected, dict) else None


def _all_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_tools_list_exposes_only_history_check_with_frozen_required_input() -> None:
    response = SERVICE.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response and response["result"]["tools"]
    tools = response["result"]["tools"]
    assert [item["name"] for item in tools] == ["check_web_history"]
    schema = tools[0]["inputSchema"]
    assert set(schema["required"]) == {
        "url",
        "prior_art_cutoff_date",
        "mode",
        "workspace_root",
        "output_file",
        "artifact_dir",
    }
    assert schema["properties"]["mode"]["enum"] == [
        "corroborate_claimed_date",
        "find_pre_cutoff_version",
    ]


def test_claimed_date_range_uses_local_midnights_and_excludes_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    body = b"<html><title>Before</title><p>historical body</p></html>"
    rows = [
        {"timestamp": "20240131155959", "original": url, "digest": "before"},
        {"timestamp": "20240131160000", "original": url, "digest": "at-cutoff"},
        {"timestamp": "20240131160001", "original": url, "digest": "after"},
    ]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(
            body,
            content_type="text/html; charset=utf-8",
            url=f"https://web.archive.org/web/20240131155959id_/{url}",
            headers={
                "X-Archive-Orig-URL": url,
                "X-Archive-Wayback-Timestamp": "20240131155959",
            },
        )

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(
        case,
        output,
        artifacts,
        mode="corroborate_claimed_date",
        claimed_date="20240101",
    )
    selected = _selected(result)
    assert selected and selected["timestamp"] == "20240131155959"
    assert selected["captured_at"] == "2024-01-31T15:59:59Z"
    assert selected.get("retrieved_at") and selected["retrieved_at"] != selected["captured_at"]
    query_text = _all_text(result["query"])
    assert "2023-12-31T16:00:00Z" in query_text
    assert "2024-01-31T16:00:00Z" in query_text
    assert "20240131160000" not in selected["timestamp"]
    cdx_url = next(url for url, _headers in log.items if "web.archive.org/cdx" in url)
    assert "from=20240101" in cdx_url or "from=20231231" in cdx_url
    assert "20240201" in cdx_url or "to=20240131" in cdx_url


def test_find_pre_cutoff_blank_claimed_date_is_equivalent_to_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown page date is represented consistently in the wider lookup."""

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if request_url.endswith("collinfo.json"):
            return _response_json([])
        if "index.commoncrawl.org" in request_url:
            return FakeResponse(b"")
        pytest.fail(f"unexpected archive request: {request_url}")

    _patch_httpx_client(monkeypatch, route)
    _caller, omitted_case, omitted_output, omitted_artifacts = _case(tmp_path / "omitted")
    omitted = _check(
        omitted_case,
        omitted_output,
        omitted_artifacts,
        mode="find_pre_cutoff_version",
    )
    _caller, blank_case, blank_output, blank_artifacts = _case(tmp_path / "blank")
    blank = _check(
        blank_case,
        blank_output,
        blank_artifacts,
        mode="find_pre_cutoff_version",
        claimed_publication_date="",
    )

    for field in ("status", "archive_status", "selected_snapshot", "coverage", "next_cursor"):
        assert blank.get(field) == omitted.get(field), field
    assert blank["query"]["claimed_publication_date"] is None
    assert omitted["query"]["claimed_publication_date"] is None
    assert blank["query"]["derived_utc_bounds"] == omitted["query"]["derived_utc_bounds"]


def test_corroborate_blank_claimed_date_is_rejected_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)

    def no_network(request: Any, log: RequestLog) -> FakeResponse:
        pytest.fail(f"invalid corroboration date reached provider: {log.add(request)}")

    log = _patch_httpx_client(monkeypatch, no_network)
    result = _check(
        case,
        output,
        artifacts,
        mode="corroborate_claimed_date",
        claimed_publication_date="",
    )
    assert result["status"] == "failed"
    assert "claimed_publication_date" in _all_text(result)
    assert log.items == []


@pytest.mark.parametrize("claimed_date", ["20241301", "not-a-date"])
def test_nonempty_invalid_claimed_date_is_rejected_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claimed_date: str,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)

    def no_network(request: Any, log: RequestLog) -> FakeResponse:
        pytest.fail(f"invalid claimed date reached provider: {log.add(request)}")

    log = _patch_httpx_client(monkeypatch, no_network)
    result = _check(
        case,
        output,
        artifacts,
        mode="find_pre_cutoff_version",
        claimed_publication_date=claimed_date,
    )
    assert result["status"] == "failed"
    assert "claimed_publication_date" in _all_text(result)
    assert log.items == []


def test_blank_claimed_date_does_not_relax_local_midnight_cutoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    body = b"<html><title>Before cutoff</title><p>historical body</p></html>"
    rows = [
        {"timestamp": "20240131155959", "original": url, "digest": "before"},
        {"timestamp": "20240131160000", "original": url, "digest": "at-cutoff"},
        {"timestamp": "20240131160001", "original": url, "digest": "after"},
    ]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(
            body,
            content_type="text/html; charset=utf-8",
            url=f"https://web.archive.org/web/20240131155959id_/{url}",
            headers={
                "X-Archive-Orig-URL": url,
                "X-Archive-Wayback-Timestamp": "20240131155959",
            },
        )

    _patch_httpx_client(monkeypatch, route)
    result = _check(
        case,
        output,
        artifacts,
        cutoff="20240201",
        mode="find_pre_cutoff_version",
        claimed_publication_date="",
    )
    selected = _selected(result)
    assert selected and selected["timestamp"] == "20240131155959"
    assert selected["captured_at"] == "2024-01-31T15:59:59Z"
    assert result["query"]["derived_utc_bounds"]["end_utc_exclusive"] == "2024-01-31T16:00:00Z"


@pytest.mark.parametrize(
    ("mode", "claimed_date"),
    [
        ("corroborate_claimed_date", "20240101"),
        ("find_pre_cutoff_version", None),
    ],
)
def test_same_and_after_cutoff_captures_never_become_selected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    claimed_date: str | None,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    rows = [
        {"timestamp": "20240131160000", "original": url, "digest": "same"},
        {"timestamp": "20240131160001", "original": url, "digest": "after"},
    ]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        if request_url.endswith("collinfo.json"):
            return _response_json([])
        pytest.fail(f"a capture at or after the cutoff was replayed: {request_url}")

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, mode=mode, claimed_date=claimed_date)
    assert _selected(result) is None
    assert result["archive_status"] in {"no_match", "index_only", "incomplete"}
    assert any(url.endswith("collinfo.json") for url, _headers in log.items)


def test_wayback_only_out_of_range_capture_falls_back_to_common_crawl_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    body = b"<html><title>Common Crawl history</title><p>Older body</p></html>"
    record = gzip.compress(_warc_record(url, body))
    wayback_rows = [
        {"timestamp": "20240131160000", "original": url, "digest": "same-cutoff"},
        {"timestamp": "20240131160001", "original": url, "digest": "after-cutoff"},
    ]
    cc_row = {
        "urlkey": "test",
        "timestamp": "20240115120000",
        "url": url,
        "mime": "text/html",
        "status": "200",
        "digest": "CC-OLDER",
        "length": str(len(record)),
        "offset": "10",
        "filename": "crawl-data/CC-MAIN-2024-10/segment.warc.gz",
    }

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(wayback_rows))
        if "web.archive.org/web/" in request_url:
            pytest.fail(f"an out-of-range Wayback capture was replayed: {request_url}")
        if "index.commoncrawl.org" in request_url:
            if request_url.endswith("collinfo.json"):
                return _response_json([{
                    "id": "CC-MAIN-2024-10",
                    "from": "2024-01-01",
                    "to": "2024-02-01",
                }])
            return FakeResponse(_cc_index([cc_row]))
        return FakeResponse(
            record,
            status=206,
            content_type="application/warc",
            headers={"Content-Range": f"bytes 10-{10 + len(record) - 1}/*"},
        )

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    selected = _selected(result)
    assert selected and selected["provider"] == "common_crawl"
    assert selected["timestamp"] == "20240115120000"
    assert result["archive_status"] == "found_content"
    wayback = next(item for item in result["provider_results"] if item["provider"] == "wayback")
    assert wayback["captures_out_of_range"] == 2
    assert any(url.endswith("collinfo.json") for url, _headers in log.items)


@pytest.mark.parametrize("cc_outcome", ["empty", "failure"])
def test_wayback_only_out_of_range_discloses_common_crawl_empty_or_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cc_outcome: str,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    wayback_rows = [{"timestamp": "20240131160000", "original": url, "digest": "same-cutoff"}]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(wayback_rows))
        if "web.archive.org/web/" in request_url:
            pytest.fail(f"an out-of-range Wayback capture was replayed: {request_url}")
        if request_url.endswith("collinfo.json"):
            return _response_json([{
                "id": "CC-MAIN-2024-10",
                "from": "2024-01-01",
                "to": "2024-02-01",
            }])
        if "index.commoncrawl.org" in request_url:
            if cc_outcome == "failure":
                return FakeResponse(b"upstream unavailable", status=503, content_type="text/plain")
            return FakeResponse(b"")
        pytest.fail(f"unexpected archive request: {request_url}")

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    assert _selected(result) is None
    assert any(url.endswith("collinfo.json") for url, _headers in log.items)
    wayback = next(item for item in result["provider_results"] if item["provider"] == "wayback")
    common_crawl = next(item for item in result["provider_results"] if item["provider"] == "common_crawl")
    assert wayback["captures_out_of_range"] == 1
    if cc_outcome == "empty":
        assert common_crawl["status"] in {"no_match", "index_only"}
        assert result["coverage"]["complete"] is True
    else:
        assert common_crawl["status"] == "error"
        assert result["archive_status"] == "error"
        assert result["coverage"]["complete"] is False


def test_replay_time_drift_and_original_identity_are_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    rows = [{"timestamp": "20240101000000", "original": url, "digest": "drift"}]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(
            b"<html>wrong replay</html>",
            content_type="text/html",
            url="https://web.archive.org/web/20240102000000id_/https://other.test/page",
            headers={
                "X-Archive-Orig-URL": "https://other.test/page",
                "X-Archive-Wayback-Timestamp": "20240102000000",
            },
        )

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    assert _selected(result) is None
    assert result["archive_status"] in {"index_only", "incomplete", "error", "no_match"}
    metadata_files = [
        case / item["file"]
        for item in result.get("artifacts", [])
        if isinstance(item, dict) and item.get("kind") == "http_metadata" and isinstance(item.get("file"), str)
    ]
    metadata_text = "\n".join(path.read_text(encoding="utf-8") for path in metadata_files if path.is_file())
    assert "verification_error" in metadata_text


@pytest.mark.parametrize("arc", [False, True], ids=["warc", "arc"])
def test_common_crawl_target_identity_and_range_record_are_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arc: bool,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    body = b"<html><title>Historical title</title><p>Older body</p></html>"
    record = gzip.compress(_warc_record(url, body, arc=arc))
    cc_row = {
        "urlkey": "test",
        "timestamp": "20240115120000",
        "url": url,
        "mime": "text/html",
        "status": "200",
        "digest": "CCDIGEST",
        "length": str(len(record)),
        "offset": "10",
        "filename": "crawl-data/CC-MAIN-2024-10/segment.warc.gz",
    }
    def route(request: Any, request_log: RequestLog) -> FakeResponse:
        request_url = request_log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if "index.commoncrawl.org" in request_url:
            if request_url.endswith("collinfo.json"):
                collections = [{"id": "CC-MAIN-2024-10", "from": "2024-01-01", "to": "2024-02-01"}]
                return _response_json(collections)
            return FakeResponse(_cc_index([cc_row]))
        return FakeResponse(
            record,
            status=206,
            content_type="application/warc",
            headers={"Content-Range": f"bytes 10-{10 + len(record) - 1}/*"},
        )

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    selected = _selected(result)
    assert selected and selected["provider"] == "common_crawl"
    assert selected["original_url"] == url
    assert selected["timestamp"] == "20240115120000"
    assert selected["captured_at"] == "2024-01-15T12:00:00Z"
    assert selected.get("retrieved_at") and selected["retrieved_at"] != selected["captured_at"]
    range_headers = [headers for request_url, headers in log.items if "data.commoncrawl.org" in request_url]
    assert range_headers and range_headers[0].get("Range") == f"bytes=10-{10 + len(record) - 1}"
    assert selected["content_file"] and selected["raw_file"]


def test_common_crawl_mismatched_target_is_coverage_without_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    cc_row = {
        "timestamp": "20240115120000",
        "url": "https://other.test/page",
        "mime": "text/html",
        "status": "200",
        "digest": "OTHER",
        "length": "10",
        "offset": "0",
        "filename": "crawl-data/CC-MAIN-2024-10/segment.warc.gz",
    }

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if "index.commoncrawl.org" in request_url:
            if request_url.endswith("collinfo.json"):
                return _response_json([{
                    "id": "CC-MAIN-2024-10",
                    "from": "2024-01-01",
                    "to": "2024-02-01",
                }])
            return FakeResponse(_cc_index([cc_row]))
        pytest.fail("mismatched Common Crawl target must not be fetched")

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    assert _selected(result) is None
    assert result["archive_status"] in {"index_only", "incomplete", "no_match"}


def test_wayback_capture_attempt_budget_is_three_distinct_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    rows = [
        {"timestamp": f"2024010{i}000000", "original": url, "digest": f"digest-{i}"}
        for i in range(1, 5)
    ]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        raise TimeoutError("simulated replay failure")

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    replay_requests = [url for url, _headers in log.items if "web.archive.org/web/" in url]
    assert len(replay_requests) <= 3
    assert _selected(result) is None
    coverage = result["coverage"]
    assert _all_text(coverage).count("3") >= 1 or len(replay_requests) == 3


def test_common_crawl_collection_budget_is_twelve_and_resume_does_not_reset_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    calls: list[str] = []

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if "index.commoncrawl.org" in request_url:
            calls.append(request_url)
            if request_url.endswith("collinfo.json"):
                return _response_json([
                    {"id": f"CC-MAIN-2024-{index:02d}", "from": "2024-01-01", "to": "2024-02-01"}
                    for index in range(1, 14)
                ])
            return FakeResponse(b"")
        pytest.fail(f"an empty index must not fetch replay data: {request_url}")

    _patch_httpx_client(monkeypatch, route)
    first = _check(case, output, artifacts)
    assert len(calls) == 13  # collinfo.json plus the 12 bounded collection indexes
    assert first["coverage"]["cc_batch_limit"] == 12
    assert first["coverage"]["cc_batches_queried"] == 12
    assert first["selected_snapshot"] is None
    # Reaching the collection cap is bounded coverage, not an exhaustive
    # no-match.  The terminal result must not manufacture a resettable cursor.
    assert first["archive_status"] == "incomplete"
    assert first["coverage"]["complete"] is False
    assert first["coverage"]["stop_reason"] == "cc_batch_limit"
    assert first["next_cursor"] is None
    first_hash = _sha(output)

    output2 = artifacts / "result-continued.json"
    second = _check(
        case,
        output2,
        artifacts,
        resume_from={
            "result_file": str(output.relative_to(case)),
            "result_sha256": first_hash,
        },
    )
    assert len(calls) == 13  # the terminal continuation must not issue new requests
    assert second["coverage"]["cc_batches_queried"] == 12
    assert second["coverage"]["cc_batch_limit"] == 12


def test_wayback_time_slice_resume_exhausts_then_falls_back_to_common_crawl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resumed Wayback cursor must preserve its scope and still try CC."""

    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/resume"
    rows = [
        {"timestamp": f"2024010{index}000000", "original": url, "digest": f"slice-{index}"}
        for index in range(1, 5)
    ]

    def first_route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        if "web.archive.org/web/" in request_url:
            # Let the public time budget expire while the first replay is in
            # flight; the service must return a resumable Wayback cursor.
            import time

            time.sleep(0.03)
            raise TimeoutError("slice replay timeout")
        pytest.fail(f"Wayback slice must not query CC before its cursor resumes: {request_url}")

    _patch_httpx_client(monkeypatch, first_route)
    first = _check(case, output, artifacts, url=url, time_budget_seconds=0.01)
    assert first.get("next_cursor", {}).get("wayback_candidates")
    first_hash = _sha(output)

    _caller2, case2, output2, artifacts2 = _case(
        tmp_path,
        attempt="attempts/fetch_NPL_web_page/attempt_002",
    )
    resumed_calls: list[str] = []

    def resumed_route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        resumed_calls.append(request_url)
        if "web.archive.org/web/" in request_url:
            # Every resumed Wayback body is unreadable, so the provider is
            # exhausted and CC must still be attempted.
            return FakeResponse(b"", content_type="text/html")
        if request_url.endswith("collinfo.json"):
            return _response_json([{"id": "CC-MAIN-2024-10", "from": "2024-01-01", "to": "2024-02-01"}])
        if "index.commoncrawl.org" in request_url:
            return FakeResponse(b"")
        pytest.fail(f"unexpected resumed provider request: {request_url}")

    _patch_httpx_client(monkeypatch, resumed_route)
    second = _check(
        case2,
        output2,
        artifacts2,
        url=url,
        resume_from={"result_file": str(output.relative_to(case)), "result_sha256": first_hash},
    )
    assert any(call.endswith("collinfo.json") for call in resumed_calls)
    assert second["selected_snapshot"] is None
    assert second["next_cursor"] is None
    assert second["coverage"]["common_crawl_capture_attempts"] == 0


@pytest.mark.parametrize("time_slice_stage", ["after_index", "before_range"])
@pytest.mark.parametrize("collection_count", [1, 2])
def test_common_crawl_pending_candidate_resume_reuses_index_and_selects_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    time_slice_stage: str,
    collection_count: int,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/pending"
    body = b"<html><title>Pending history</title><p>Older body</p></html>"
    record = gzip.compress(_warc_record(url, body))
    collection_ids = [f"CC-MAIN-2024-{10 + index:02d}" for index in range(collection_count)]
    candidate_collection_id = max(collection_ids)
    cc_row = {
        "urlkey": "test",
        "timestamp": "20240115120000",
        "url": url,
        "mime": "text/html",
        "status": "200",
        "digest": "PENDING-CONTENT",
        "length": str(len(record)),
        "offset": "10",
        "filename": "crawl-data/CC-MAIN-2024-10/segment.warc.gz",
    }

    class ControlledDeadline:
        stopped = False

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def expired(self) -> bool:
            return self.stopped

    if time_slice_stage == "after_index":
        monkeypatch.setattr(SERVICE, "Deadline", ControlledDeadline)

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if request_url.endswith("collinfo.json"):
            return _response_json([
                {"id": collection_id, "from": "2024-01-01", "to": "2024-02-01"}
                for collection_id in collection_ids
            ])
        if "index.commoncrawl.org" in request_url:
            if candidate_collection_id in request_url:
                if time_slice_stage == "after_index" and not ControlledDeadline.stopped:
                    response = FakeResponse(_cc_index([cc_row]))
                    return response
                return FakeResponse(_cc_index([cc_row]))
            return FakeResponse(b"")
        if "data.commoncrawl.org" in request_url:
            return FakeResponse(
                record,
                status=206,
                content_type="application/warc",
                headers={"Content-Range": f"bytes 10-{10 + len(record) - 1}/*"},
            )
        pytest.fail(f"unexpected archive request: {request_url}")

    log = _patch_httpx_client(monkeypatch, route)
    original_http_get = SERVICE._http_get
    range_expired = False
    if time_slice_stage == "after_index":
        def expire_after_index(client: Any, request_url: str, **kwargs: Any) -> Any:
            response = original_http_get(client, request_url, **kwargs)
            if "index.commoncrawl.org" in request_url and candidate_collection_id in request_url:
                # This fixture expires after a complete HTTP response, at
                # the next business checkpoint where its index is persisted.
                ControlledDeadline.stopped = True
            return response
        monkeypatch.setattr(SERVICE, "_http_get", expire_after_index)
    elif time_slice_stage == "before_range":
        def expire_before_range(client: Any, request_url: str, **kwargs: Any) -> Any:
            nonlocal range_expired
            if "data.commoncrawl.org" in request_url and not range_expired:
                range_expired = True
                raise SERVICE.TimeSliceExpired("time_slice")
            return original_http_get(client, request_url, **kwargs)

        monkeypatch.setattr(SERVICE, "_http_get", expire_before_range)

    first = _check(case, output, artifacts, url=url)
    first_request_count = len(log.items)
    assert first["archive_status"] == "incomplete"
    assert first["coverage"]["complete"] is False
    cursor = first["next_cursor"]
    assert cursor["cc_pending_collection_index"] == 0
    assert cursor["cc_pending_candidate_index"] == 0
    assert cursor["cc_pending_candidates"]
    assert len(cursor["cc_collections"]) == collection_count
    first_provider = next(item for item in first["provider_results"] if item["provider"] == "common_crawl")
    assert first_provider["cc_batches_queried"] == 1
    assert first_provider["capture_attempts"] == 0
    first_index_files = [
        item for item in first["artifacts"]
        if item.get("provider") == "common_crawl" and item.get("kind") == "raw_index"
    ]
    assert len(first_index_files) == 2  # collection index plus the one queried collection index

    if time_slice_stage == "before_range":
        monkeypatch.setattr(SERVICE, "_http_get", original_http_get)
    ControlledDeadline.stopped = False
    resumed = _check(
        case,
        artifacts / "continued.json",
        artifacts,
        url=url,
        resume_from={
            "result_file": str(output.relative_to(case)),
            "result_sha256": _sha(output),
        },
    )
    resumed_urls = [url_value for url_value, _headers in log.items[first_request_count:]]
    selected = _selected(resumed)
    assert selected and selected["provider"] == "common_crawl"
    assert resumed["archive_status"] == "found_content"
    assert resumed["coverage"]["complete"] is True
    resumed_provider = next(item for item in resumed["provider_results"] if item["provider"] == "common_crawl")
    assert resumed_provider["cc_batches_queried"] == 1
    assert resumed_provider["capture_attempts"] == 1
    assert resumed_provider["distinct_content_attempts"] == 1
    resumed_collection = next(
        item for item in resumed_provider["collections"]
        if item["id"] == candidate_collection_id
    )
    assert resumed_collection["status"] == "success"
    assert not any("index.commoncrawl.org" in url_value for url_value in resumed_urls)
    assert sum("data.commoncrawl.org" in url_value for url_value in resumed_urls) == 1
    resumed_index_files = [
        item for item in resumed["artifacts"]
        if item.get("provider") == "common_crawl" and item.get("kind") == "raw_index"
    ]
    assert resumed_index_files == first_index_files


def test_resume_rejects_changed_claimed_publication_date_before_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    calls: list[str] = []

    def route(request: Any, log: RequestLog) -> FakeResponse:
        calls.append(log.add(request))
        pytest.fail("changed resume query must fail before any provider request")

    _patch_httpx_client(monkeypatch, route)
    first = _check(
        case,
        output,
        artifacts,
        mode="corroborate_claimed_date",
        claimed_date="20200101",
        time_budget_seconds=0.000001,
    )
    first_hash = _sha(output)
    _caller2, case2, output2, artifacts2 = _case(
        tmp_path,
        attempt="attempts/fetch_NPL_web_page/attempt_002",
    )
    changed = _check(
        case2,
        output2,
        artifacts2,
        mode="corroborate_claimed_date",
        claimed_date="20200102",
        resume_from={"result_file": str(output.relative_to(case)), "result_sha256": first_hash},
    )
    assert changed.get("status") == "failed"
    assert "claimed publication date" in _all_text(changed).lower()
    assert calls == []


def test_successful_empty_and_provider_failure_are_distinct_typed_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)

    def empty(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        return FakeResponse(b"", status=200)

    _patch_httpx_client(monkeypatch, empty)
    no_match = _check(case, output, artifacts)
    assert no_match["archive_status"] in {"no_match", "incomplete"}
    assert no_match["selected_snapshot"] is None
    assert all(item.get("status") not in {"error", "failed"} for item in no_match["provider_results"] if isinstance(item, dict))

    _caller2, case2, output2, artifacts2 = _case(tmp_path / "failure")

    def failure(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"upstream unavailable", status=503, content_type="text/plain")
        return FakeResponse(b"[]")

    _patch_httpx_client(monkeypatch, failure)
    failed = _check(case2, output2, artifacts2)
    assert failed["archive_status"] in {"error", "incomplete"}
    assert failed["selected_snapshot"] is None
    assert "error" in _all_text(failed).lower() or "failure" in _all_text(failed).lower()


def test_selected_snapshot_preserves_raw_and_normalized_hashes_and_receipt_is_immutable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page"
    raw = b"<html><head><title>Old title</title></head><body><p>Older body</p></body></html>"
    rows = [{"timestamp": "20240101000000", "original": url, "digest": "raw"}]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(raw, content_type="text/html; charset=utf-8", url=f"https://web.archive.org/web/20240101000000id_/{url}", headers={"X-Archive-Orig-URL": url, "X-Archive-Wayback-Timestamp": "20240101000000"})

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts)
    selected = _selected(result)
    assert selected
    for key in ("raw_file", "content_file"):
        path = case / selected[key]
        assert path.is_file() and path.resolve().is_relative_to((case / artifacts.relative_to(case)).resolve())
        assert selected[key.replace("file", "sha256")] == _sha(path)
    if selected.get("markdown_file"):
        markdown = case / selected["markdown_file"]
        assert markdown.is_file()
        assert selected["markdown_sha256"] == _sha(markdown)
        assert markdown.read_text(encoding="utf-8") != raw.decode("utf-8")
    receipt_bytes = output.read_bytes()
    returned_hash = result.get("result_sha256") or result.get("receipt_sha256")
    assert returned_hash == hashlib.sha256(receipt_bytes).hexdigest()
    output.write_bytes(receipt_bytes + b"tampered")
    resumed = _check(case, artifacts / "second.json", artifacts, resume_from={"result_file": str(output.relative_to(case)), "result_sha256": returned_hash})
    assert resumed.get("status") == "failed"
    assert "mismatch" in _all_text(resumed).lower()


def test_pdf_capture_keeps_pdf_bytes_and_does_not_equate_raw_and_markdown_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/page.pdf"
    pdf = b"%PDF-1.7\nsynthetic archive PDF bytes\n%%EOF\n"
    rows = [{"timestamp": "20240101000000", "original": url, "mimetype": "application/pdf", "digest": "pdf"}]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(pdf, content_type="application/pdf", url=f"https://web.archive.org/web/20240101000000id_/{url}", headers={"X-Archive-Orig-URL": url, "X-Archive-Wayback-Timestamp": "20240101000000"})

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, url=url)
    selected = _selected(result)
    assert selected and selected["mime_type"].startswith("application/pdf"), result
    raw_path = case / selected["raw_file"]
    content_path = case / selected["content_file"]
    assert raw_path.read_bytes() == pdf
    assert content_path.read_bytes() == pdf or content_path.read_text(encoding="utf-8", errors="replace").startswith("%PDF")
    assert selected["raw_sha256"] == _sha(raw_path)
    assert selected["content_sha256"] == _sha(content_path)
    assert selected.get("markdown_sha256") != selected["raw_sha256"]


def test_case_and_artifact_paths_are_bound_before_any_provider_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    calls: list[str] = []

    def route(request: Any, log: RequestLog) -> FakeResponse:
        calls.append(log.add(request))
        pytest.fail("provider request occurred before path preflight")

    _patch_httpx_client(monkeypatch, route)
    try:
        result = _check(
            case,
            outside / "result.json",
            artifacts,
        )
    except Exception as exc:
        assert "workspace" in str(exc).lower() or "inside" in str(exc).lower()
    else:
        assert result.get("archive_status") == "error" or "path" in _all_text(result).lower()
    assert calls == []


def test_fragment_is_preserved_in_receipt_but_removed_from_archive_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    requested = "https://example.test/page?view=full#claims"
    indexed = "https://example.test/page?view=full"
    rows = [{"timestamp": "20240101000000", "original": indexed, "digest": "fragment"}]

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(
            b"<html><title>Fragment page</title><p>claims text</p></html>",
            content_type="text/html",
            url=f"https://web.archive.org/web/20240101000000id_/{indexed}",
            headers={"X-Archive-Orig-URL": indexed, "X-Archive-Wayback-Timestamp": "20240101000000"},
        )

    log = _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, url=requested)
    selected = _selected(result)
    assert selected and selected["original_url"] == requested
    assert result["query"]["url"] == requested
    cdx_url = next(item for item, _headers in log.items if "web.archive.org/cdx" in item)
    assert "#claims" not in cdx_url
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(cdx_url).query)
    assert query.get("url") == [indexed]


def test_legitimate_html_with_archive_hyperlink_is_not_rejected_as_archive_shell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/link"
    rows = [{"timestamp": "20240101000000", "original": url, "digest": "link"}]
    body = (
        b"<html><title>Technical article</title><body>"
        b"See https://web.archive.org/web/20200101000000id_/https://old.example/"
        b" for an archival citation.</body></html>"
    )
    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(_wayback_cdx(rows))
        return FakeResponse(
            body,
            content_type="text/html; charset=utf-8",
            url=f"https://web.archive.org/web/{rows[0]['timestamp']}id_/{url}",
            headers={"X-Archive-Orig-URL": url, "X-Archive-Wayback-Timestamp": rows[0]["timestamp"]},
        )
    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, url=url)
    assert _selected(result) is not None
    assert result["archive_status"] == "found_content"


@pytest.mark.parametrize("provider", ["wayback", "common_crawl"])
def test_malformed_index_body_is_provider_failure_not_no_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/malformed"

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            if provider == "wayback":
                return FakeResponse(b"<html><title>503 Service Unavailable</title></html>", content_type="text/html")
            return FakeResponse(b"[]")
        if request_url.endswith("collinfo.json"):
            return _response_json([{"id": "CC-MAIN-2024-10", "from": "2024-01-01", "to": "2024-02-01"}])
        if "index.commoncrawl.org" in request_url:
            return FakeResponse(b"<html><title>503 Service Unavailable</title></html>", content_type="text/html")
        pytest.fail(f"malformed index must not fetch capture data: {request_url}")

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, url=url)
    assert result["selected_snapshot"] is None
    assert result["archive_status"] in {"error", "incomplete", "index_only"}
    assert result["archive_status"] != "no_match"
    assert "503" in _all_text(result) or "parse" in _all_text(result).lower() or "malformed" in _all_text(result).lower()


def test_common_crawl_requires_verified_206_content_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _caller, case, output, artifacts = _case(tmp_path)
    url = "https://example.test/range"
    record = gzip.compress(_warc_record(url, b"<html><p>range body</p></html>"))
    row = {
        "timestamp": "20240115120000",
        "url": url,
        "mime": "text/html",
        "status": "200",
        "digest": "range",
        "length": str(len(record)),
        "offset": "0",
        "filename": "crawl-data/CC-MAIN-2024-10/segment.warc.gz",
    }

    def route(request: Any, log: RequestLog) -> FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return FakeResponse(b"[]")
        if request_url.endswith("collinfo.json"):
            return _response_json([{"id": "CC-MAIN-2024-10", "from": "2024-01-01", "to": "2024-02-01"}])
        if "index.commoncrawl.org" in request_url:
            return FakeResponse(_cc_index([row]))
        return FakeResponse(record, status=200, content_type="application/warc")

    _patch_httpx_client(monkeypatch, route)
    result = _check(case, output, artifacts, url=url)
    assert result["selected_snapshot"] is None
    assert result["archive_status"] in {"index_only", "incomplete", "error"}
    metadata_files = [
        case / item["file"]
        for item in result.get("artifacts", [])
        if isinstance(item, dict) and item.get("kind") == "http_metadata" and isinstance(item.get("file"), str)
    ]
    metadata_text = "\n".join(path.read_text(encoding="utf-8") for path in metadata_files if path.is_file())
    assert "unexpected_range_status:200" in metadata_text


def test_cc_retry_after_wait_respects_remaining_slice_and_preserves_future_limit(tmp_path):
    class Clock:
        now = 1000.0
        waits = []
        def time(self): return self.now
        def sleep(self, seconds): self.waits.append(seconds); self.now += seconds
    clock = Clock()
    deadline = SERVICE.Deadline(30, clock=clock.time, started=clock.now)
    limiter = SERVICE.CCRateLimiter(state_dir=tmp_path, interval_seconds=1,
                                   sleeper=clock.sleep, clock=clock.time)
    limiter.path.write_text('8200\n')
    client = type('NeverRequest', (), {'get': lambda *a, **k: pytest.fail('request after time slice')})()
    with pytest.raises(SERVICE.TimeSliceExpired):
        SERVICE._http_get(client, 'https://index.commoncrawl.org/test', params=None, headers={},
                          timeout=60, deadline=deadline, limiter=limiter)
    assert clock.waits == []
    assert float(limiter.path.read_text()) == 8200
    # An expired waiter must release the lock for other callers.
    with limiter.path.open('r+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_cc_http_timeout_shrinks_to_slice_and_real_minimum_interval_is_kept(tmp_path):
    class Clock:
        now = 1000.0
        def time(self): return self.now
        def sleep(self, seconds): self.now += seconds
    clock = Clock()
    timeouts, request_times = [], []
    class Client:
        def get(self, *args, **kw):
            timeouts.append(kw['timeout']); request_times.append(clock.now)
            return FakeResponse('{}', headers={'Retry-After': '7'})
    limiter = SERVICE.CCRateLimiter(state_dir=tmp_path, interval_seconds=2,
                                   sleeper=clock.sleep, clock=clock.time)
    for _ in range(2):
        deadline = SERVICE.Deadline(10, clock=clock.time, started=clock.now)
        SERVICE._http_get(Client(), 'https://index.commoncrawl.org/test', params=None, headers={},
                          timeout=60, deadline=deadline, limiter=limiter)
    assert request_times == [1000, 1007]
    assert timeouts == [10, 3]
    assert float(limiter.path.read_text()) == 1014


def test_cc_public_stdio_lock_wait_returns_resumable_slice_without_provider_request(tmp_path):
    # Redirect only archive transport endpoints. The public dispatcher, limiter,
    # receipt writer and cursor contract remain unchanged.
    import http.server
    import threading
    from test_mcp_ocr_lifecycle_stdio import RPC
    caller, case, output_file, artifact_dir = _case(tmp_path)
    requests = []
    slow = True
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            requests.append(self.path)
            if self.path.startswith('/collections') and slow:
                time.sleep(2)
            raw = b'[]'
            self.send_response(200); self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    endpoint = f'http://127.0.0.1:{server.server_port}'
    temporary = tmp_path / 'temp'; temporary.mkdir()
    marker = tmp_path / 'slot-entered'
    state_bytes = (case / 'workflow_state.json').read_bytes()
    client = None
    lock = None
    try:
        # First obtain a real public receipt stopped at the CC catalog. The
        # lock-negative call resumes there, so its 0.15s budget is independent
        # of Wayback transport startup and scheduling in the parallel suite.
        client = _history_stdio_client(tmp_path, caller, endpoint, temporary, '1', marker)
        response = _history_stdio_call(client, case, output_file, artifact_dir)
        assert not response['result'].get('isError')
        prior_bytes = output_file.read_bytes()
        prior = json.loads(prior_bytes)
        assert prior['next_cursor']['cc_collections_loaded'] is False
        client.close(); client = None
        slow = False
        marker.unlink()
        limiter = SERVICE.CCRateLimiter(state_dir=temporary / 'codex-web-history-rate')
        lock = limiter.path.open('a+'); fcntl.flock(lock, fcntl.LOCK_EX)
        client = _history_stdio_client(tmp_path, caller, endpoint, temporary, '0.15', marker)
        before_requests = list(requests)
        resumed = output_file.with_name('resumed.json')
        pointer = {'result_file': str(output_file.relative_to(case)),
                   'result_sha256': hashlib.sha256(prior_bytes).hexdigest()}
        started = time.monotonic()
        response = _history_stdio_call(client, case, resumed, artifact_dir, pointer)
        assert time.monotonic() - started < 1
        assert not response['result'].get('isError')
        receipt = json.loads(resumed.read_text())
        assert receipt['archive_status'] == 'incomplete'
        assert receipt['coverage']['stop_reason'] == 'time_slice'
        assert receipt['next_cursor'] is not None
        assert marker.is_file(), 'the real lock-held CC slot must be entered'
        assert requests == before_requests, 'lock wait must not issue a provider request'
        assert output_file.read_bytes() == prior_bytes
        assert (case / 'workflow_state.json').read_bytes() == state_bytes
        client.close(); client = None
        lock.close(); lock = None
        client = _history_stdio_client(tmp_path, caller, endpoint, temporary, '2', marker)
        resumed_pointer = {'result_file': str(resumed.relative_to(case)),
                           'result_sha256': hashlib.sha256(resumed.read_bytes()).hexdigest()}
        completed = output_file.with_name('completed.json')
        response = _history_stdio_call(client, case, completed, artifact_dir, resumed_pointer)
        assert not response['result'].get('isError')
        assert json.loads(completed.read_text())['coverage']['complete'] is True
        assert requests[-1].startswith('/collections')
    finally:
        if client is not None: client.close()
        if lock is not None: lock.close()
        server.shutdown(); server.server_close(); thread.join(2)


def _history_stdio_client(tmp_path, caller, endpoint, temporary, seconds, marker=None):
    from test_mcp_ocr_lifecycle_stdio import RPC
    env = {k:v for k,v in os.environ.items() if k in {'PATH', 'LANG'}}
    env.update(MCP_CALLER_WORKSPACE_ROOT=str(caller), TMPDIR=str(temporary),
               WEB_HISTORY_TIME_SLICE_SECONDS=seconds, WEB_HISTORY_TIMEOUT_SECONDS='5',
               WEB_HISTORY_CC_MIN_INTERVAL_SECONDS='0', PYTHONDONTWRITEBYTECODE='1')
    wrapper = tmp_path / ('history_stdio_' + seconds + '.py')
    source = ('import sys\nsys.path.insert(0,' + repr(str(ROOT / 'mcp_servers_mac')) + ')\n'
              'import web_history.main as m\nm.WAYBACK_CDX_URL=' + repr(endpoint + '/wayback') + '\n'
              'm.CC_COLLECTIONS_URL=' + repr(endpoint + '/collections') + '\n')
    if marker is not None:
        # Observe entry only; the real flock acquisition and deadline logic run.
        source += ('import contextlib\nfrom pathlib import Path\noriginal=m.CCRateLimiter.slot\n'
                   '@contextlib.contextmanager\ndef observed(self, **kwargs):\n'
                   ' Path(' + repr(str(marker)) + ').write_text("entered")\n'
                   ' with original(self, **kwargs): yield\nm.CCRateLimiter.slot=observed\n')
    wrapper.write_text(source + 'm.main()\n')
    return RPC([sys.executable, str(wrapper)], env)


def _history_stdio_call(client, case, output, artifacts, pointer=None):
    arguments = {'url': 'https://example.test/page', 'prior_art_cutoff_date': '20240101',
                 'mode': 'find_pre_cutoff_version', 'workspace_root': str(case),
                 'output_file': str(output), 'artifact_dir': str(artifacts)}
    if pointer is not None: arguments['resume_from'] = pointer
    client.send({'id': 2, 'method': 'tools/call', 'params': {
        'name': 'check_web_history', 'arguments': arguments}})
    response = client.receive(5)
    assert response is not None, 'public history call timed out'
    return response


@pytest.mark.parametrize('slow_phase', ['body', 'headers', 'redirect'])
def test_cc_public_stdio_absolute_http_slice_and_normal_resume(tmp_path, slow_phase):
    import http.server
    import threading
    caller, case, output, artifacts = _case(tmp_path)
    requests = []
    slow = True
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            requests.append(self.path)
            collection = self.path.startswith('/collections') or self.path == '/redirect-target'
            if slow and collection and slow_phase == 'redirect' and self.path != '/redirect-target':
                self.send_response(302); self.send_header('Location', '/redirect-target')
                self.send_header('Content-Length', '0'); self.end_headers(); return
            if slow and collection and slow_phase in {'headers', 'redirect'}:
                time.sleep(1.2)
            raw = b'[]' + (b' ' * 14 if slow and collection and slow_phase == 'body' else b'')
            self.send_response(200); self.send_header('Content-Length', str(len(raw))); self.end_headers()
            try:
                if slow and collection and slow_phase == 'body':
                    for byte in raw:
                        self.wfile.write(bytes([byte])); self.wfile.flush(); time.sleep(.06)
                else: self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError): pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    temporary = tmp_path / 'temp'; temporary.mkdir()
    endpoint = f'http://127.0.0.1:{server.server_port}'
    client = _history_stdio_client(tmp_path, caller, endpoint, temporary, '.5')
    state_bytes = (case / 'workflow_state.json').read_bytes()
    try:
        started = time.monotonic()
        response = _history_stdio_call(client, case, output, artifacts)
        assert time.monotonic() - started < .9
        assert not response['result'].get('isError')
        receipt_bytes = output.read_bytes()
        receipt = json.loads(receipt_bytes)
        assert any(path.startswith('/collections') for path in requests)
        assert receipt['archive_status'] == 'incomplete'
        assert receipt['coverage']['complete'] is False
        assert receipt['coverage']['stop_reason'] == 'time_slice'
        assert receipt['next_cursor']['cc_collections_loaded'] is False
        slow = False
        pointer = {'result_file': str(output.relative_to(case)),
                   'result_sha256': hashlib.sha256(receipt_bytes).hexdigest()}
        completed = output.with_name('normal-resume.json')
        response = _history_stdio_call(client, case, completed, artifacts, pointer)
        assert not response['result'].get('isError')
        normal = json.loads(completed.read_text())
        assert normal['archive_status'] == 'no_match'
        assert normal['coverage']['complete'] is True
        assert normal['next_cursor'] is None
        assert output.read_bytes() == receipt_bytes
        assert all(hashlib.sha256((case/a['file']).read_bytes()).hexdigest() == a['sha256']
                   for a in normal['artifacts'])
        assert (case / 'workflow_state.json').read_bytes() == state_bytes
    finally:
        client.close(); server.shutdown(); server.server_close(); thread.join(2)


@contextlib.contextmanager
def _wayback_resume_loopback(tmp_path, monkeypatch, *, empty=False, slow_phase='cdx'):
    import http.server
    import threading
    _caller, case, output, artifacts = _case(tmp_path)
    state = {'slow': True, 'requests': []}
    url, stamp = 'https://example.test/page', '20231215120000'

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            state['requests'].append(self.path)
            if state['slow'] and self.path.startswith('/' + slow_phase):
                time.sleep(1.2)
            if self.path.startswith('/cdx'):
                raw = b'[]' if empty else _wayback_cdx([{'timestamp': stamp, 'original': url, 'digest': 'content-a'}])
            elif self.path == '/collections':
                raw = b'[]'
            else:
                raw = b'<html><title>Historical page</title><p>Actual archive content</p></html>'
            self.send_response(200)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Content-Type', 'text/html' if self.path.startswith('/web/') else 'application/json')
            if self.path.startswith('/web/'):
                self.send_header('x-archive-wayback-timestamp', stamp)
                self.send_header('x-archive-orig-url', url)
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f'http://127.0.0.1:{server.server_port}'
    monkeypatch.setattr(SERVICE, 'WAYBACK_CDX_URL', endpoint + '/cdx')
    monkeypatch.setattr(SERVICE, 'WAYBACK_REPLAY_BASE', endpoint + '/web')
    monkeypatch.setattr(SERVICE, 'CC_COLLECTIONS_URL', endpoint + '/collections')
    limiter = SERVICE.CCRateLimiter
    monkeypatch.setattr(SERVICE, 'CCRateLimiter', lambda: limiter(state_dir=tmp_path / 'rate', interval_seconds=0))
    try:
        yield case, output, artifacts, state
    finally:
        server.shutdown(); server.server_close(); thread.join(2)


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('empty', [False, True])
def test_wayback_unloaded_index_slice_retries_and_clears_transient_error(tmp_path, monkeypatch, legacy, empty):
    with _wayback_resume_loopback(tmp_path, monkeypatch, empty=empty) as (case, output, artifacts, state):
        initial_state = (case / 'workflow_state.json').read_bytes()
        started = time.monotonic()
        first = _check(case, output, artifacts, cutoff='20240101', timeout_seconds=2, time_budget_seconds=.5)
        assert time.monotonic() - started < .9
        assert first['archive_status'] == 'incomplete' and first['coverage']['stop_reason'] == 'time_slice'
        assert first['next_cursor']['wayback_index_loaded'] is False
        assert first['next_cursor']['wayback_candidates'] == [] and not first['artifacts']
        original_bytes = output.read_bytes()
        pointer_file = output
        if legacy:
            old_receipt = json.loads(original_bytes)
            old_receipt['next_cursor'].pop('wayback_index_loaded')
            pointer_file = artifacts / 'legacy-timeout.json'
            pointer_file.write_text(json.dumps(old_receipt))
        before_resume = len(state['requests'])
        state['slow'] = False
        second = _check(case, artifacts / 'resumed.json', artifacts, cutoff='20240101',
                        timeout_seconds=2, time_budget_seconds=2,
                        resume_from={'result_file': str(pointer_file.relative_to(case)), 'result_sha256': _sha(pointer_file)})
        resumed_paths = state['requests'][before_resume:]
        assert any(path.startswith('/cdx') for path in resumed_paths)
        assert second['archive_status'] == ('no_match' if empty else 'found_content')
        assert second['coverage']['complete'] is True and second['next_cursor'] is None
        assert 'time_slice' not in second.get('provider_errors', [])
        assert all('time_slice' not in p.get('errors', []) for p in second['provider_results'])
        assert any(path.startswith('/web/') for path in resumed_paths) is (not empty)
        assert output.read_bytes() == original_bytes and (case / 'workflow_state.json').read_bytes() == initial_state
        assert all(_sha(case / item['file']) == item['sha256'] for item in second['artifacts'])


@pytest.mark.parametrize('cursor_kind', ['native_cc', 'wayback_loaded', 'wayback_legacy'])
def test_successfully_loaded_empty_wayback_index_is_not_queried_again(tmp_path, monkeypatch, cursor_kind):
    with _wayback_resume_loopback(tmp_path, monkeypatch, empty=True, slow_phase='collections') as (case, output, artifacts, state):
        first = _check(case, output, artifacts, cutoff='20240101', timeout_seconds=2, time_budget_seconds=.5)
        original_bytes = output.read_bytes()
        provider = next(p for p in first['provider_results'] if p['provider'] == 'wayback')
        assert provider['status'] == 'no_match' and provider['index_http_status'] == 200 and provider['index_sha256']
        pointer_file = output
        if cursor_kind != 'native_cc':
            prior = json.loads(original_bytes)
            prior['next_cursor'] = {'wayback_candidates': [], 'wayback_next_index': 0}
            if cursor_kind == 'wayback_loaded': prior['next_cursor']['wayback_index_loaded'] = True
            pointer_file = artifacts / 'loaded-empty.json'
            pointer_file.write_text(json.dumps(prior))
        before_resume = len(state['requests'])
        state['slow'] = False
        second = _check(case, artifacts / 'empty-resumed.json', artifacts, cutoff='20240101',
                        timeout_seconds=2, time_budget_seconds=2,
                        resume_from={'result_file': str(pointer_file.relative_to(case)), 'result_sha256': _sha(pointer_file)})
        assert state['requests'][before_resume:] == ['/collections']
        assert second['archive_status'] == 'no_match' and second['coverage']['complete'] is True
        assert second['next_cursor'] is None and not second.get('provider_errors')
        assert output.read_bytes() == original_bytes
        assert all(_sha(case / item['file']) == item['sha256'] for item in second['artifacts'])


@pytest.mark.parametrize('tampered', ['receipt', 'index'])
def test_loaded_wayback_flag_does_not_bypass_resume_hash_binding(tmp_path, monkeypatch, tampered):
    with _wayback_resume_loopback(tmp_path, monkeypatch, empty=True, slow_phase='collections') as (case, output, artifacts, state):
        first = _check(case, output, artifacts, cutoff='20240101', timeout_seconds=2, time_budget_seconds=.5)
        prior = json.loads(output.read_bytes())
        prior['next_cursor'] = {'wayback_candidates': [], 'wayback_index_loaded': True, 'wayback_next_index': 0}
        pointer_file = artifacts / 'loaded-empty.json'
        pointer_file.write_text(json.dumps(prior))
        pointer_sha = _sha(pointer_file)
        if tampered == 'receipt':
            pointer_file.write_text(pointer_file.read_text() + ' ')
        else:
            provider = next(p for p in first['provider_results'] if p['provider'] == 'wayback')
            index = case / provider['index_file']
            index.write_bytes(index.read_bytes() + b' ')
        before_resume = len(state['requests'])
        state['slow'] = False
        result = _check(case, artifacts / 'rejected.json', artifacts, cutoff='20240101',
                        timeout_seconds=2, time_budget_seconds=2,
                        resume_from={'result_file': str(pointer_file.relative_to(case)), 'result_sha256': pointer_sha})
        assert result['status'] == 'failed' and 'mismatch' in _all_text(result)
        assert len(state['requests']) == before_resume
