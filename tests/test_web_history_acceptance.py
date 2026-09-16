"""Acceptance tests for the history-backed Fetch/Compare evidence chain.

These tests call the real history service to create receipts and artifacts,
then hand those immutable files to the workflow-side validator.  Provider
traffic is replaced at the httpx boundary with deterministic CDX, replay, and
collection responses.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import test_web_history_mcp as mcp_fixture

HISTORY = mcp_fixture.SERVICE
assert hasattr(HISTORY, "check_web_history")

CONTRACT = importlib.import_module("scripts.web_history_contract")
VALIDATOR = importlib.import_module("scripts.validate_workflow_contract")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _history_case(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    return mcp_fixture._case(
        tmp_path,
        attempt="attempts/fetch_NPL_web_page/attempt_001",
    )


def _wayback_route(
    *,
    url: str,
    rows: list[dict[str, Any]],
    body: bytes | None = None,
    replay_timestamp: str | None = None,
    replay_url: str | None = None,
    mime_type: str = "text/html; charset=utf-8",
) -> Callable[[Any, mcp_fixture.RequestLog], mcp_fixture.FakeResponse]:
    def route(request: Any, log: mcp_fixture.RequestLog) -> mcp_fixture.FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return mcp_fixture.FakeResponse(mcp_fixture._wayback_cdx(rows))
        stamp = replay_timestamp or rows[0]["timestamp"]
        returned_url = replay_url or f"https://web.archive.org/web/{stamp}id_/{url}"
        return mcp_fixture.FakeResponse(
            body or b"<html><title>Old title</title><p>Older body</p></html>",
            content_type=mime_type,
            url=returned_url,
            headers={
                "X-Archive-Orig-URL": url,
                "X-Archive-Wayback-Timestamp": stamp,
            },
        )

    return route


def _empty_archive_route(
    *,
    collections: int = 12,
) -> Callable[[Any, mcp_fixture.RequestLog], mcp_fixture.FakeResponse]:
    collection_rows = [
        {
            "id": f"CC-MAIN-2024-{index:02d}",
            "from": "2024-01-01",
            "to": "2024-02-01",
        }
        for index in range(1, collections + 1)
    ]

    def route(request: Any, log: mcp_fixture.RequestLog) -> mcp_fixture.FakeResponse:
        request_url = log.add(request)
        if "web.archive.org/cdx" in request_url:
            return mcp_fixture.FakeResponse(b"[]")
        if request_url.endswith("collinfo.json"):
            return mcp_fixture._response_json(collection_rows)
        if "index.commoncrawl.org" in request_url:
            return mcp_fixture.FakeResponse(b"")
        pytest.fail(f"empty archive fixture must not retrieve a capture: {request_url}")

    return route


def _receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    mode: str,
    claimed_date: str | None,
    route: Callable[[Any, mcp_fixture.RequestLog], mcp_fixture.FakeResponse],
) -> tuple[Path, Path, Path, dict[str, Any], dict[str, Any]]:
    _caller, case, output, artifact_dir = _history_case(tmp_path)
    mcp_fixture._patch_httpx_client(monkeypatch, route)
    result = mcp_fixture._check(
        case,
        output,
        artifact_dir,
        url=url,
        cutoff="20240201",
        mode=mode,
        claimed_date=claimed_date,
    )
    receipt = json.loads(output.read_text(encoding="utf-8"))
    return case, output, artifact_dir, result, receipt


def _registered_receipt_files(case: Path, output: Path, receipt: dict[str, Any]) -> list[str]:
    files = {str(output.relative_to(case))}
    for item in receipt.get("artifacts", []):
        if isinstance(item, dict) and isinstance(item.get("file"), str):
            files.add(item["file"])
    for snapshot in receipt.get("snapshots", []):
        if not isinstance(snapshot, dict):
            continue
        for key in ("raw_file", "content_file", "markdown_file"):
            if isinstance(snapshot.get(key), str):
                files.add(snapshot[key])
    return sorted(files)


def _fetch_result(
    case: Path,
    output: Path,
    receipt: dict[str, Any],
    *,
    url: str,
    method: str,
    publication_date: str | None,
    attempt_source: str,
    body_file: str | None = None,
    body_text: str | None = None,
    title: str = "Current title",
    observed_title: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    attempt_dir = output.parent
    if body_file is None:
        body_path = attempt_dir / "fulltext.md"
        body_file = str(body_path.relative_to(case))
    else:
        body_path = case / body_file
        body_path.parent.mkdir(parents=True, exist_ok=True)
    if body_text is None:
        body_text = f"# {title}\n\nCurrent page body for {url}.\n"
    body_path.write_text(body_text, encoding="utf-8")

    receipt_file = str(output.relative_to(case))
    receipt_hash = _sha(output)
    external_id = "web_page"
    fetch_key = f"fetch_NPL_{external_id}"
    identity_observed = observed_title or title
    fetch: dict[str, Any] = {
        "task_key": fetch_key,
        "attempt_id": "attempt_001",
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "success",
        "method": method,
        "file_path": body_file,
        "char_count": len(body_text),
        "attempts": [{
            "source": attempt_source,
            "status": "success",
            "source_url": url,
            "identity_match": True,
            "complete": True,
        }],
        "error_code": None,
        "error": None,
        "external_doc_id": external_id,
        "source_type": "web_search",
        "source_path": url,
        "doc_id": f"NPL:{external_id}",
        "title": title,
        "publication_date": publication_date,
        "identity_check": {
            "status": "passed",
            "expected_title": title,
            "observed_title": identity_observed,
            "title_match": identity_observed == title,
            "evidence_location": "article header",
            "evidence_quote": identity_observed,
        },
        "web_search_binding": {
            "result_file": "attempts/web_search/attempt_001/result.json",
            "result_sha256": "0" * 64,
            "round_id": "web_round_001",
            "candidate_id": "web:q1:0",
            "url": url,
        },
        "web_history_contract_version": 1,
        "archive_evidence": {
            "result_file": receipt_file,
            "result_sha256": receipt_hash,
            "selected_snapshot_id": receipt.get("selected_snapshot", {}).get("snapshot_id") if isinstance(receipt.get("selected_snapshot"), dict) else None,
        },
    }
    if publication_date is not None:
        fetch["publication_date_evidence"] = {
            "source": "selected_fulltext",
            "location": "article header",
            "quote": f"Publication date: {publication_date}",
        }
    attempt_record = {
        "attempt_id": "attempt_001",
        "attempt_dir": str(attempt_dir.relative_to(case)),
        "output_file": str((attempt_dir / "fetch.json").relative_to(case)),
        "artifact_files": _registered_receipt_files(case, output, receipt) + [body_file],
        "status": "completed",
    }
    (attempt_dir / "fetch.json").write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fetch, attempt_record, body_path


def _validate_fetch(
    case: Path,
    output: Path,
    fetch: dict[str, Any],
    attempt: dict[str, Any],
    *,
    expect_selected: bool,
) -> Any:
    state = {"prior_art_cutoff_date": "20240201"}
    errors: list[str] = []
    selected = CONTRACT.validate_history_fetch(
        case,
        output.parent,
        case / attempt["output_file"],
        fetch,
        state,
        attempt=attempt,
        errors=errors,
    )
    assert not errors, errors
    assert (selected is not None) is expect_selected
    return selected


def _complete_workflow_case(tmp_path: Path) -> Path:
    """Copy the repository's complete v3 fixture below a valid caller root."""

    fixture_path = ROOT / "tests" / "test_cf_top_level_contract.py"
    spec = importlib.util.spec_from_file_location("history_cf_fixture", fixture_path)
    assert spec and spec.loader
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    harness = fixture.CFTopLevelContractTest("runTest")
    harness.setUp()
    try:
        source = Path(harness.make_workspace())
        caller = tmp_path / "caller"
        case = caller / "workspace" / "CN123A"
        shutil.copytree(source, case)
    finally:
        harness.tearDown()
    os.environ["MCP_CALLER_WORKSPACE_ROOT"] = str(caller)
    return case


def _archive_in_case(
    case: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    rows: list[dict[str, Any]],
    body: bytes,
    mime_type: str,
    cutoff: str,
) -> tuple[Path, dict[str, Any]]:
    """Produce an immutable service receipt inside a complete workflow case."""

    attempt_dir = case / "attempts" / "fetch_NPL_web_q1_0" / "attempt_001"
    artifact_dir = attempt_dir / "web_history"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    output = artifact_dir / "result.json"
    mcp_fixture._patch_httpx_client(
        monkeypatch,
        _wayback_route(
            url=url,
            rows=rows,
            body=body,
            mime_type=mime_type,
        ),
    )
    result = HISTORY.check_web_history(
        url=url,
        prior_art_cutoff_date=cutoff,
        mode="find_pre_cutoff_version",
        workspace_root=str(case),
        output_file=str(output),
        artifact_dir=str(artifact_dir),
    )
    assert isinstance(result, dict)
    receipt = json.loads(output.read_text(encoding="utf-8"))
    return output, receipt


def _write_web_search_source(case: Path, *, url: str, title: str) -> tuple[dict[str, Any], Path, str]:
    """Register one accepted candidate source for the actual Fetch validator."""

    relative = "attempts/web_search/attempt_001/result.json"
    path = case / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    web_result: dict[str, Any] = {
        "retrieval_contract_version": 1,
        "task_key": "web_search:novelty_search",
        "attempt_id": "attempt_001",
        "round_id": "web_round_001",
        "source": "web",
        "search_goal": "novelty_search",
        "gap_route_id": None,
        "retrieval_target_feature_ids": ["F1", "F2"],
        "prior_art_cutoff_date": "20200101",
        "provider": "minimax",
        "tool": "mcp__minimax__web_search",
        "provider_status": "success",
        "status": "completed",
        "outcome": "accepted",
        "queries": [{
            "query_id": "q1",
            "query": "historical public technical article",
            "status": "completed",
            "outcome": "accepted",
            "candidates": [{
                "candidate_id": "web:q1:0",
                "title": title,
                "url": url,
                "snippet": "A candidate requiring exact historical Fetch.",
                "published_at": None,
                "classification": "candidate_lead",
                "evidence_level": "abstract_only",
            }],
        }],
    }
    path.write_text(json.dumps(web_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.setdefault("tasks", {})["web_search:novelty_search"] = {
        "agent": "search",
        "search_source": "web",
        "selected_attempt": "attempt_001",
        "attempts": [{
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/web_search/attempt_001",
            "output_file": relative,
            "artifact_files": [relative],
            "status": "completed",
        }],
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return web_result, path, _sha(path)


def _actual_history_fetch(
    case: Path,
    output: Path,
    receipt: dict[str, Any],
    *,
    web_result: dict[str, Any],
    web_result_path: Path,
    web_result_sha: str,
    title: str,
    observed_title: str,
    method: str = "archive_snapshot",
    body_file: str | None = None,
    body_text: str | None = None,
    ocr_bridge: dict[str, Any] | None = None,
    fetch_key: str = "fetch_NPL_web_q1_0",
    external_doc_id: str = "web_q1_0",
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    """Build a Fetch result from the real receipt and register it in state."""

    selected = receipt.get("selected_snapshot")
    assert isinstance(selected, dict)
    attempt_dir = output.parent.parent
    fetch_dir = output.parent.parent
    result_path = fetch_dir / "result.json"
    if body_file is None:
        body_file = selected.get("markdown_file")
    assert isinstance(body_file, str)
    body_path = case / body_file
    if body_text is None:
        body_text = body_path.read_text(encoding="utf-8")
    if body_path != case / body_file:
        body_path.parent.mkdir(parents=True, exist_ok=True)
        body_path.write_text(body_text, encoding="utf-8")
    else:
        body_path.write_text(body_text, encoding="utf-8")

    fetch = VALIDATOR.FETCH_VALIDATOR.template_for_mode(
        "external_document",
        VALIDATOR.FETCH_VALIDATOR.load_contract(),
    )
    fetch.update({
        "task_key": fetch_key,
        "attempt_id": "attempt_001",
        "task_id": "CN123A",
        "status": "success",
        "method": method,
        "file_path": body_file,
        "char_count": len(body_text),
        "attempts": [{
            "source": method,
            "status": "success",
            "source_url": web_result["queries"][0]["candidates"][0]["url"],
            "identity_match": True,
            "complete": True,
        }],
        "error_code": None,
        "error": None,
        "external_doc_id": external_doc_id,
        "source_type": "web_search",
        "source_path": web_result["queries"][0]["candidates"][0]["url"],
        "doc_id": f"NPL:{external_doc_id}",
        "title": title,
        "publication_date": None,
        "identity_check": {
            "status": "passed",
            "expected_title": title,
            "observed_title": observed_title,
            "title_match": observed_title == title,
            "evidence_location": "historical article header",
            "evidence_quote": observed_title,
        },
        "web_search_binding": {
            "result_file": str(web_result_path.relative_to(case)),
            "result_sha256": web_result_sha,
            "round_id": web_result["round_id"],
            "candidate_id": "web:q1:0",
            "url": web_result["queries"][0]["candidates"][0]["url"],
        },
        "web_history_contract_version": 1,
        "archive_evidence": {
            "result_file": str(output.relative_to(case)),
            "result_sha256": _sha(output),
            "selected_snapshot_id": selected.get("snapshot_id"),
        },
    })
    if ocr_bridge is not None:
        fetch["ocr_bridge"] = ocr_bridge
    result_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    registered = set(_registered_receipt_files(case, output, receipt))
    registered.add(body_file)
    if ocr_bridge is not None:
        for key in ("input_file", "output_file"):
            value = ocr_bridge.get(key)
            if isinstance(value, str):
                registered.add(value)
    attempt = {
        "attempt_id": "attempt_001",
        "attempt_dir": str(attempt_dir.relative_to(case)),
        "output_file": str(result_path.relative_to(case)),
        "artifact_files": sorted(registered),
        "status": "completed",
    }
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.setdefault("tasks", {})[fetch_key] = {
        "agent": "fetch",
        "source_web_search_task_key": web_result["task_key"],
        "selected_attempt": "attempt_001",
        "attempts": [attempt],
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return fetch, attempt, body_path


def test_early_claim_without_archive_still_supports_exact_fetch_and_judge_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/early"
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="corroborate_claimed_date",
        claimed_date="20200101",
        route=_empty_archive_route(collections=0),
    )
    assert receipt["archive_status"] in {"no_match", "incomplete"}
    assert receipt["selected_snapshot"] is None
    fetch, attempt, body_path = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20200101",
        attempt_source="exact_url",
    )
    _validate_fetch(case, output, fetch, attempt, expect_selected=False)
    compare = {
        "doc_id": fetch["doc_id"],
        "selected_fulltext_file": fetch["file_path"],
        "selected_fulltext_sha256": _sha(body_path),
        **CONTRACT.history_compare_metadata(fetch),
    }
    assert compare["selected_fulltext_file"] == fetch["file_path"]
    assert compare["archive_evidence"]["selected_snapshot_id"] is None
    judge = {
        "archive_evidence": fetch["archive_evidence"],
        "temporal_basis": "page_claimed_date_unconfirmed",
        "decision": "review_with_claimed_date",
    }
    assert judge["temporal_basis"] == "page_claimed_date_unconfirmed"


def test_both_triggers_choose_wider_lookup_but_no_archive_keeps_early_page_eligible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/both"
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date="20200101",
        route=_empty_archive_route(collections=0),
    )
    assert receipt["query"]["mode"] == "find_pre_cutoff_version"
    assert receipt["query"]["claimed_publication_date"] == "20200101"
    bounds = receipt["query"]["derived_utc_bounds"]
    assert bounds["start_utc"] is None
    assert bounds["end_utc_exclusive"] == "2024-01-31T16:00:00Z"
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20200101",
        attempt_source="exact_url",
    )
    _validate_fetch(case, output, fetch, attempt, expect_selected=False)


def test_late_high_relevance_page_requires_actual_pre_cutoff_body_for_prior_art_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/late"
    rows = [{"timestamp": "20240115120000", "original": url, "digest": "older"}]
    route = _wayback_route(
        url=url,
        rows=rows,
        body=b"<html><title>Historical title</title><p>Older feature body.</p></html>",
    )
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=route,
    )
    selected = receipt["selected_snapshot"]
    assert selected and selected["timestamp"] == "20240115120000"
    assert selected["original_url"] == url
    markdown_file = selected["markdown_file"]
    markdown = (case / markdown_file).read_text(encoding="utf-8")
    assert "Older feature body" in markdown
    fetch, attempt, body_path = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="archive_snapshot",
        publication_date=None,
        attempt_source="archive_snapshot",
        body_file=markdown_file,
        body_text=markdown,
        title="Current title",
        observed_title="Historical title",
    )
    selected_checked = _validate_fetch(case, output, fetch, attempt, expect_selected=True)
    assert selected_checked and selected_checked["snapshot_id"] == fetch["archive_evidence"]["selected_snapshot_id"]
    compare = {
        "doc_id": fetch["doc_id"],
        "selected_fulltext_file": fetch["file_path"],
        "selected_fulltext_sha256": _sha(body_path),
        **CONTRACT.history_compare_metadata(fetch),
    }
    assert compare["selected_fulltext_sha256"] == selected_checked["markdown_sha256"]
    assert compare["archive_evidence"]["selected_snapshot_id"]


def test_late_page_without_older_body_cannot_be_promoted_to_archive_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/late-lead"
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=_empty_archive_route(collections=0),
    )
    assert receipt["selected_snapshot"] is None
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="archive_snapshot",
        publication_date=None,
        attempt_source="archive_snapshot",
    )
    errors: list[str] = []
    CONTRACT.validate_history_fetch(
        case,
        output.parent,
        case / attempt["output_file"],
        fetch,
        {"prior_art_cutoff_date": "20240201"},
        attempt=attempt,
        errors=errors,
    )
    assert any("selected historical content" in error for error in errors), errors


def test_service_produced_receipt_tampering_blocks_historical_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/tamper"
    rows = [{"timestamp": "20240115120000", "original": url, "digest": "older"}]
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=_wayback_route(url=url, rows=rows),
    )
    selected = receipt["selected_snapshot"]
    assert selected
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="archive_snapshot",
        publication_date=None,
        attempt_source="archive_snapshot",
        body_file=selected["markdown_file"],
        body_text=(case / selected["markdown_file"]).read_text(encoding="utf-8"),
    )
    # Change the service-produced receipt bytes after Fetch records its hash.
    output.write_bytes(output.read_bytes().replace(b"found_content", b"index_only"))
    errors: list[str] = []
    CONTRACT.validate_history_fetch(
        case,
        output.parent,
        case / attempt["output_file"],
        fetch,
        {"prior_art_cutoff_date": "20240201"},
        attempt=attempt,
        errors=errors,
    )
    assert any("SHA-256" in error or "does not match" in error for error in errors), errors


def test_service_produced_artifact_tampering_blocks_selected_body_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/body-tamper"
    rows = [{"timestamp": "20240115120000", "original": url, "digest": "older"}]
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=_wayback_route(url=url, rows=rows),
    )
    selected = receipt["selected_snapshot"]
    assert selected
    markdown_path = case / selected["markdown_file"]
    original = markdown_path.read_bytes()
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="archive_snapshot",
        publication_date=None,
        attempt_source="archive_snapshot",
        body_file=selected["markdown_file"],
        body_text=markdown_path.read_text(encoding="utf-8"),
    )
    markdown_path.write_bytes(original + b"tampered")
    errors: list[str] = []
    CONTRACT.validate_history_fetch(
        case,
        output.parent,
        case / attempt["output_file"],
        fetch,
        {"prior_art_cutoff_date": "20240201"},
        attempt=attempt,
        errors=errors,
    )
    assert any("SHA-256" in error or "does not match" in error for error in errors), errors


def test_archive_capture_timestamp_and_page_date_remain_separate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/date-separation"
    rows = [{"timestamp": "20240115120000", "original": url, "digest": "older"}]
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="corroborate_claimed_date",
        claimed_date="20200101",
        route=_wayback_route(url=url, rows=rows),
    )
    selected = receipt["selected_snapshot"]
    assert selected
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="archive_snapshot",
        publication_date=None,
        attempt_source="archive_snapshot",
        body_file=selected["markdown_file"],
        body_text=(case / selected["markdown_file"]).read_text(encoding="utf-8"),
    )
    assert fetch["publication_date"] is None
    assert "capture" in selected["snapshot_id"] or selected["timestamp"] != fetch.get("publication_date")
    _validate_fetch(case, output, fetch, attempt, expect_selected=True)


def test_real_service_receipt_passes_bound_fetch_and_compare_publish_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise service output through Fetch preflight, selection, and Compare publish."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/historical-bound"
    feature = json.loads(
        (case / "attempts/feature/attempt_001/result.json").read_text(encoding="utf-8")
    )
    claim_quotes = [
        item["claim_quote"]
        for item in feature["atomic_features"]
        if isinstance(item, dict) and isinstance(item.get("claim_quote"), str)
    ]
    body = (
        "<html><title>Historical title</title>"
        "<p>Older body with the selected claim disclosure.</p>"
        + "".join(f"<p>{quote}</p>" for quote in claim_quotes)
        + "</html>"
    ).encode("utf-8")
    rows = [{"timestamp": "20191215120000", "original": url, "digest": "bound"}]
    output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=rows,
        body=body,
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
    )
    selected = receipt["selected_snapshot"]
    assert isinstance(selected, dict)
    assert selected["timestamp"] == "20191215120000"
    assert selected["captured_at"] == "2019-12-15T12:00:00Z"

    web_result, web_result_path, web_result_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    fetch, attempt, body_path = _actual_history_fetch(
        case,
        output,
        receipt,
        web_result=web_result,
        web_result_path=web_result_path,
        web_result_sha=web_result_sha,
        title="Current title",
        observed_title="Historical title",
    )
    fetch_path = case / attempt["output_file"]
    errors: list[str] = []
    VALIDATOR.validate_fetch_attempt(
        case,
        case / attempt["attempt_dir"],
        fetch_path,
        fetch["task_key"],
        fetch["attempt_id"],
        attempt,
        fetch,
        errors,
        json.loads((case / "workflow_state.json").read_text(encoding="utf-8")),
    )
    assert errors == [], errors
    assert fetch["publication_date"] is None
    assert fetch["identity_check"]["title_match"] is False

    state = json.loads((case / "workflow_state.json").read_text(encoding="utf-8"))
    selected_errors: list[str] = []
    selected_binding = VALIDATOR._selected_fetch_fulltext(
        case,
        state,
        fetch["task_key"],
        selected_errors,
    )
    assert selected_errors == [], selected_errors
    assert selected_binding is not None
    assert selected_binding[2] == selected["markdown_file"]
    assert selected_binding[3] == selected["markdown_sha256"]
    assert selected_binding[4] == fetch["doc_id"]
    assert body_path.read_text(encoding="utf-8") == (
        case / selected["markdown_file"]
    ).read_text(encoding="utf-8")

    compare_key = "compare_NPL_web_q1_0"
    compare_dir = case / "attempts" / compare_key / "attempt_001"
    compare_dir.mkdir(parents=True, exist_ok=True)
    compare_output = compare_dir / "result.json"
    compare_draft = compare_dir / "result.preflight.json"
    source_compare = json.loads(
        (case / "attempts/compare_D1/attempt_001/result.json").read_text(encoding="utf-8")
    )
    feature_rel = "attempts/feature/attempt_001/result.json"
    fetch_rel = str(fetch_path.relative_to(case))
    fulltext_rel = fetch["file_path"]
    web_rel = str(web_result_path.relative_to(case))
    compare_draft_payload = dict(source_compare)
    compare_draft_payload.update({
        "task_id": "CN123A",
        "task_key": compare_key,
        "attempt_id": "attempt_001",
        "a_result_file": str(compare_output.relative_to(case)),
        "doc_id": fetch["doc_id"],
        "source_round_id": web_result["round_id"],
        "search_goal": web_result["search_goal"],
        "d_result_file": web_rel,
        "h_result_file": None,
        "doc_type": "external_document",
        "external_doc_id": fetch["external_doc_id"],
        "selected_fulltext_file": fulltext_rel,
        "selected_fulltext_sha256": _sha(body_path),
    })
    compare_input_files = [
        "task_info.json",
        feature_rel,
        web_rel,
        fetch_rel,
        fulltext_rel,
    ]
    state["tasks"][compare_key] = {
        "agent": "compare",
        "source_fetch_task_key": fetch["task_key"],
        "status": "running",
        "selected_attempt": None,
        "attempts": [{
            "attempt_id": "attempt_001",
            "attempt_dir": str(compare_dir.relative_to(case)),
            "output_file": str(compare_output.relative_to(case)),
            "artifact_files": [],
            "input_files": compare_input_files,
            "status": "running",
        }],
    }
    state["running_tasks"] = [{
        "task_key": compare_key,
        "agent": "compare",
        "attempt_id": "attempt_001",
        "attempt_dir": str(compare_dir.relative_to(case)),
        "output_file": str(compare_output.relative_to(case)),
        "input_files": compare_input_files,
        "status": "running",
    }]
    (case / "workflow_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    compare_draft.write_text(
        json.dumps(compare_draft_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    assert VALIDATOR.validate_compare_attempt_draft(case, compare_draft) == []
    assert VALIDATOR.publish_compare_attempt_draft(case, compare_draft) == []
    assert compare_output.read_bytes() == compare_draft.read_bytes()

    state["tasks"][compare_key]["status"] = "completed"
    state["tasks"][compare_key]["selected_attempt"] = "attempt_001"
    state["tasks"][compare_key]["attempts"][0]["status"] = "completed"
    state["running_tasks"] = []
    (case / "workflow_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    chain_errors: list[str] = []
    chain = VALIDATOR.validate_selected_compare_chain(
        case,
        state,
        json.loads((case / "task_info.json").read_text(encoding="utf-8")),
        chain_errors,
    )
    assert chain_errors == [], chain_errors
    assert chain is not None
    assert any(record[0]["doc_id"] == fetch["doc_id"] for record in chain[3])


def test_pdf_history_fetch_binds_raw_pdf_to_existing_ocr_bridge_and_rejects_unrelated_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://example.test/historical-pdf"
    pdf = b"%PDF-1.4\n% synthetic historical PDF\n1 0 obj\nendobj\n"
    rows = [{
        "timestamp": "20240115120000",
        "original": url,
        "digest": "pdf-capture",
        "mimetype": "application/pdf",
    }]
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=_wayback_route(
            url=url,
            rows=rows,
            body=pdf,
            mime_type="application/pdf",
        ),
    )
    selected = receipt["selected_snapshot"]
    assert isinstance(selected, dict)
    assert selected["content_file"].endswith(".pdf")
    body_file = "attempts/fetch_NPL_web_page/attempt_001/ocr-final.md"
    body_path = case / body_file
    body_text = "Historical title\nOCR extracted claim text.\n"
    body_path.write_text(body_text, encoding="utf-8")
    web_result, web_result_path, web_result_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    bridge = {
        "status": "success",
        "provider": "mcp__PaddleOCR-VL__paddleocr_vl",
        "fallback_used": False,
        "input_file": selected["content_file"],
        "output_file": body_file,
        "file_type": "pdf",
        "char_count": len(body_text),
        "attempts": [{
            "source": "mcp__PaddleOCR-VL__paddleocr_vl",
            "status": "success",
        }],
    }
    fetch, attempt, _body_path = _actual_history_fetch(
        case,
        output,
        receipt,
        web_result=web_result,
        web_result_path=web_result_path,
        web_result_sha=web_result_sha,
        title="Current title",
        observed_title="Historical title",
        method="archive_snapshot_pdf_ocr",
        body_file=body_file,
        body_text=body_text,
        ocr_bridge=bridge,
        fetch_key="fetch_NPL_web_page",
        external_doc_id="web_page",
    )
    errors: list[str] = []
    selected_checked = CONTRACT.validate_history_fetch(
        case,
        output.parent.parent,
        case / attempt["output_file"],
        fetch,
        {"prior_art_cutoff_date": "20240201"},
        attempt=attempt,
        errors=errors,
    )
    assert errors == [], errors
    assert selected_checked and selected_checked["content_sha256"] == _sha(case / selected["content_file"])

    unrelated = case / "attempts/fetch_NPL_web_page/attempt_001/unrelated.pdf"
    unrelated.write_bytes(b"%PDF-1.4\n% unrelated source\n")
    tampered = json.loads(json.dumps(fetch))
    tampered["ocr_bridge"]["input_file"] = str(unrelated.relative_to(case))
    bad_errors: list[str] = []
    CONTRACT.validate_history_fetch(
        case,
        output.parent.parent,
        case / attempt["output_file"],
        tampered,
        {"prior_art_cutoff_date": "20240201"},
        attempt=attempt,
        errors=bad_errors,
    )
    assert any("archived PDF bytes" in error for error in bad_errors), bad_errors
