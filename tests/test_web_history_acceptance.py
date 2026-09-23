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
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Callable

import pytest


ROOT = Path(__file__).resolve().parents[1]
WEB_HISTORY_TOOL = "mcp__web_history__check_web_history"
sys.path.insert(0, str(ROOT / "tests"))

import test_web_history_mcp as mcp_fixture

HISTORY = mcp_fixture.SERVICE
assert hasattr(HISTORY, "check_web_history")

CONTRACT = importlib.import_module("scripts.web_history_contract")
VALIDATOR = importlib.import_module("scripts.validate_workflow_contract")
DISPATCH = importlib.import_module("scripts.prepare_agent_dispatch")
STATE = importlib.import_module("scripts.update_workflow_state")
PREPARER = importlib.import_module("scripts.prepare_report_manifest")


def _run_prepare_agent_result(
    case: Path,
    *,
    task_key: str,
    attempt_id: str,
    mode: str,
) -> dict[str, Any]:
    """Run the production init/publish CLI and decode its one JSON receipt."""

    process = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "prepare_agent_result.py"),
            "--task",
            str(case),
            "--task-key",
            task_key,
            "--attempt-id",
            attempt_id,
            mode,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.stdout.strip(), process.stderr
    receipt = json.loads(process.stdout)
    assert process.returncode == 0, {"receipt": receipt, "stderr": process.stderr}
    return receipt


def _run_prepare_report_manifest(case: Path, attempt_id: str = "attempt_001") -> dict[str, Any]:
    """Run the production report manifest writer for a live report attempt."""

    process = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "prepare_report_manifest.py"),
            "--workspace-root",
            str(case),
            "--attempt-id",
            attempt_id,
            "--attempt-dir",
            f"attempts/report/{attempt_id}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.stdout.strip(), process.stderr
    receipt = json.loads(process.stdout)
    assert process.returncode == 0, {"receipt": receipt, "stderr": process.stderr}
    return receipt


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
    fetch_key: str = "fetch_NPL_web_page",
    external_doc_id: str = "web_page",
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
    external_id = external_doc_id
    identity_observed = observed_title or title
    attempt_record_payload: dict[str, Any] = {
        "source": (
            WEB_HISTORY_TOOL
            if method in {"archive_snapshot", "archive_snapshot_pdf_ocr"}
            else attempt_source
        ),
        "status": "success",
        "source_url": url,
        "identity_match": True,
        "complete": True,
    }
    if method in {"archive_snapshot", "archive_snapshot_pdf_ocr"}:
        attempt_record_payload["archive_status"] = receipt.get("archive_status")
    fetch: dict[str, Any] = {
        "task_key": fetch_key,
        "attempt_id": "attempt_001",
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "success",
        "method": method,
        "file_path": body_file,
        "char_count": len(body_text),
        "attempts": [attempt_record_payload],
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
    # Contract-6 history dispatch records the date observed on the current
    # page separately from the body ultimately returned by Fetch.  An exact
    # URL result is that current page; an archive result is historical and
    # therefore leaves the observation explicitly null.
    fetch["current_page_publication_date"] = (
        publication_date if method in {"exact_url", "exact_url_pdf_ocr"} else None
    )
    fetch["current_page_publication_date_evidence"] = (
        fetch.get("publication_date_evidence")
        if method in {"exact_url", "exact_url_pdf_ocr"}
        else None
    )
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


def _report_manifest_fixture_case(tmp_path: Path) -> Path:
    """Copy the focused report-manifest fixture into an isolated case root."""

    fixture_path = ROOT / "tests" / "test_prepare_report_manifest.py"
    spec = importlib.util.spec_from_file_location("report_manifest_fixture", fixture_path)
    assert spec and spec.loader
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    harness = fixture.PrepareReportManifestTest("runTest")
    harness.setUp()
    try:
        source = Path(harness.root)
        caller = tmp_path / "caller"
        case = caller / "workspace" / "CN123A"
        shutil.copytree(source, case)
    finally:
        harness.tearDown()
    os.environ["MCP_CALLER_WORKSPACE_ROOT"] = str(caller)
    return case


def _register_running_web_fetch(
    case: Path,
    *,
    url: str = "https://example.test/dispatch",
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Add a state-registered Web Fetch attempt to a complete case fixture.

    The registration is deliberately independent of a Fetch result.  Dispatch
    must reject a new running Web attempt that has no historical decision
    before any result can make that omission look valid.
    """

    web_result, web_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="Dispatch candidate",
    )
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract_version"] = 6
    fetch_key = "fetch_NPL_web_q1_0"
    attempt_dir = case / "attempts" / fetch_key / "attempt_001"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    output_rel = f"attempts/{fetch_key}/attempt_001/result.json"
    attempt: dict[str, Any] = {
        "attempt_id": "attempt_001",
        "attempt_dir": f"attempts/{fetch_key}/attempt_001",
        "output_file": output_rel,
        "input_files": [str(web_path.relative_to(case))],
        "artifact_files": [],
        "status": "running",
    }
    state["tasks"][fetch_key] = {
        "agent": "fetch",
        "source_web_search_task_key": web_result["task_key"],
        "status": "running",
        "selected_attempt": None,
        "attempts": [attempt],
    }
    state["running_tasks"] = [
        marker
        for marker in state.get("running_tasks", [])
        if not (
            isinstance(marker, dict)
            and marker.get("task_key") == fetch_key
        )
    ]
    state["running_tasks"].append({
        "task_key": fetch_key,
        "agent": "fetch",
        "attempt_id": "attempt_001",
        "attempt_dir": attempt["attempt_dir"],
        "output_file": output_rel,
        "input_files": attempt["input_files"],
        "status": "running",
    })
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return state_path, state, attempt


def _archive_in_case(
    case: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    rows: list[dict[str, Any]],
    body: bytes,
    mime_type: str,
    cutoff: str,
    route: Callable[[Any, mcp_fixture.RequestLog], mcp_fixture.FakeResponse] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Produce an immutable service receipt inside a complete workflow case."""

    attempt_dir = case / "attempts" / "fetch_NPL_web_q1_0" / "attempt_001"
    artifact_dir = attempt_dir / "web_history"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    output = artifact_dir / "result.json"
    mcp_fixture._patch_httpx_client(
        monkeypatch,
        route
        or _wayback_route(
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

    attempt_record_payload: dict[str, Any] = {
        "source": (
            WEB_HISTORY_TOOL
            if method in {"archive_snapshot", "archive_snapshot_pdf_ocr"}
            else method
        ),
        "status": "success",
        "source_url": web_result["queries"][0]["candidates"][0]["url"],
        "identity_match": True,
        "complete": True,
    }
    if method in {"archive_snapshot", "archive_snapshot_pdf_ocr"}:
        attempt_record_payload["archive_status"] = receipt.get("archive_status")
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
        "attempts": [attempt_record_payload],
        "error_code": None,
        "error": None,
        "external_doc_id": external_doc_id,
        "source_type": "web_search",
        "source_path": web_result["queries"][0]["candidates"][0]["url"],
        "doc_id": f"NPL:{external_doc_id}",
        "title": title,
        "publication_date": None,
        "current_page_publication_date": (
            None if method in {"archive_snapshot", "archive_snapshot_pdf_ocr"} else None
        ),
        "current_page_publication_date_evidence": None,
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


def _attach_history_dispatch(
    case: Path,
    *,
    task_key: str,
    url: str,
    web_result: dict[str, Any],
    web_result_path: Path,
    high_relevance: bool,
    page_claim_before_cutoff: bool | None,
    claimed_publication_date: str | None,
    cutoff: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Attach one checked contract-6 decision to a registered Fetch attempt."""

    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract_version"] = 6
    state["prior_art_cutoff_date"] = cutoff
    task = state["tasks"][task_key]
    attempt = task["attempts"][0]
    trigger: dict[str, Any] = {
        "page_claim_before_cutoff": page_claim_before_cutoff,
        "high_relevance": high_relevance,
        "claimed_publication_date": claimed_publication_date,
        "claimed_date_evidence": (
            {
                "source": "WebSearch candidate",
                "location": "candidate metadata",
                "quote": "claimed before cutoff",
            }
            if page_claim_before_cutoff is True
            else None
        ),
        "relevance_basis": {
            "source": "coordinator",
            "reason": "candidate decision recorded before Fetch",
            "result_file": str(web_result_path.relative_to(case)),
            "result_sha256": _sha(web_result_path),
            "candidate_id": "web:q1:0",
            "feature_ids": ["F1"],
        },
        "candidate_id": "web:q1:0",
        "url": url,
        "target_feature_ids": ["F1"],
    }
    attempt.update({
        "history_dispatch_version": CONTRACT.HISTORY_DISPATCH_VERSION,
        "historical_trigger": trigger,
    })
    task.update({
        "historical_trigger": trigger,
    })
    historical_query = None
    if high_relevance or page_claim_before_cutoff is True:
        historical_query = CONTRACT.derive_history_query(
            trigger,
            url=url,
            prior_art_cutoff_date=cutoff,
        )
    attempt["historical_query"] = historical_query
    task["historical_query"] = historical_query
    errors: list[str] = []
    projection = CONTRACT.validate_history_dispatch(
        case,
        state,
        task,
        attempt,
        errors=errors,
    )
    assert errors == [], errors
    assert projection is not None
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return state, trigger, historical_query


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


def test_ordinary_judge_init_publish_keeps_legacy_no_history_contract(tmp_path: Path) -> None:
    """A normal Judge attempt still publishes with an empty history projection."""

    case = _complete_workflow_case(tmp_path)
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    judge_task = state["tasks"]["judge"]
    judge_attempt = judge_task["attempts"][0]
    judge_output = case / judge_attempt["output_file"]
    judge_output.unlink()
    input_files = [
        "task_info.json",
        "attempts/feature/attempt_001/result.json",
        "attempts/compare_D1/attempt_001/result.json",
    ]
    judge_task.update(status="running", selected_attempt=None)
    judge_attempt.update(
        status="running",
        input_files=input_files,
        runtime_task_id="ordinary-judge",
        runtime_generation=1,
    )
    state["running_tasks"] = [{
        "task_key": "judge",
        "agent": "judge",
        "attempt_id": "attempt_001",
        "attempt_dir": judge_attempt["attempt_dir"],
        "output_file": judge_attempt["output_file"],
        "input_files": input_files,
        "runtime_task_id": "ordinary-judge",
        "runtime_generation": 1,
        "status": "running",
    }]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    init_receipt = _run_prepare_agent_result(
        case,
        task_key="judge",
        attempt_id="attempt_001",
        mode="--init",
    )
    assert init_receipt["status"] == "initialized"
    draft_path = case / judge_attempt["attempt_dir"] / "result.preflight.json"
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    assert draft.get("historical_evidence") == []

    task_info = json.loads((case / "task_info.json").read_text(encoding="utf-8"))
    feature_rel = "attempts/feature/attempt_001/result.json"
    compare_rel = "attempts/compare_D1/attempt_001/result.json"
    manifest = [
        {"path": path, "sha256": _sha(case / path)}
        for path in ("task_info.json", feature_rel, compare_rel)
    ]
    draft.update({
        "task_id": task_info["publication_number"],
        "task_key": "judge",
        "attempt_id": "attempt_001",
        "prior_art_cutoff_date": task_info["prior_art_cutoff_date"],
        "task_info_file": "task_info.json",
        "task_info_sha256": _sha(case / "task_info.json"),
        "claims_sha256": VALIDATOR.sha256_json(task_info["claims"]),
        "feature_result_file": feature_rel,
        "feature_result_sha256": _sha(case / feature_rel),
        "compare_result_files": [compare_rel],
        "compare_result_sha256s": [_sha(case / compare_rel)],
        "claims_allowable": False,
        "rejection_type": "novelty",
        "closest_prior_art_id": "D1",
        "secondary_prior_art_ids": [],
        "missing_features": [],
        "novelty_conclusion": "The selected Compare discloses the claim.",
        "inventive_step_conclusion": "No separate inventive-step issue remains.",
        "input_manifest": manifest,
        "evidence_manifest": manifest,
        "claim_results": [{
            "claim_number": 1,
            "claims_allowable": False,
            "rejection_type": "novelty",
            "missing_features": [],
            "compare_doc_ids": ["D1"],
        }],
        "common_knowledge_evidence": [],
    })
    for field in ("legal_conclusion_ready", "conclusion_status", "evidence_search_request", "not_citable_documents"):
        draft.pop(field, None)
    draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    publish_receipt = _run_prepare_agent_result(
        case,
        task_key="judge",
        attempt_id="attempt_001",
        mode="--publish",
    )
    assert publish_receipt["status"] == "published"
    published = json.loads(judge_output.read_text(encoding="utf-8"))
    assert published.get("historical_evidence") == []

    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"]["judge"].update(status="completed", selected_attempt="attempt_001")
    state["tasks"]["judge"]["attempts"][0].update(
        status="completed",
        result_sha256=_sha(judge_output),
    )
    state["running_tasks"] = []
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    errors: list[str] = []
    VALIDATOR.validate_selected_judge_chain(case, state, task_info, errors)
    assert errors == [], errors


def test_formal_history_init_publish_compare_judge_report_chain_and_tamper_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the production JSON helpers for a selected historical legal chain."""

    case = _complete_workflow_case(tmp_path)
    state_path = case / "workflow_state.json"
    url = "https://example.test/formal-history-chain"
    _register_running_web_fetch(case, url=url)
    feature = json.loads(
        (case / "attempts/feature/attempt_001/result.json").read_text(encoding="utf-8")
    )
    claim_quotes = [
        item["claim_quote"]
        for item in feature["atomic_features"]
        if isinstance(item, dict) and isinstance(item.get("claim_quote"), str)
    ]
    historical_body = (
        "<html><title>Historical title</title>"
        "<p>Older body with the selected claim disclosure.</p>"
        + "".join(f"<p>{quote}</p>" for quote in claim_quotes)
        + "</html>"
    ).encode("utf-8")
    receipt_output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=[{"timestamp": "20191215120000", "original": url, "digest": "formal-chain"}],
        body=historical_body,
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
    )
    selected = receipt.get("selected_snapshot")
    assert isinstance(selected, dict)
    assert selected.get("timestamp") == "20191215120000"

    web_result, web_result_path, web_result_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    # The historical body must be the service-created normalized Markdown,
    # while its title is deliberately different from the live Search title and
    # it carries no selected-body publication date.
    historical_markdown = (case / selected["markdown_file"]).read_text(encoding="utf-8")
    for quote in claim_quotes:
        assert quote in historical_markdown
    fetch, _fetch_attempt, body_path = _actual_history_fetch(
        case,
        receipt_output,
        receipt,
        web_result=web_result,
        web_result_path=web_result_path,
        web_result_sha=web_result_sha,
        title="Current title",
        observed_title="Historical title",
        body_file=selected["markdown_file"],
        body_text=historical_markdown,
    )
    assert fetch["publication_date"] is None
    assert fetch["identity_check"]["title_match"] is False
    fetch_path = case / "attempts/fetch_NPL_web_q1_0/attempt_001/result.json"

    # Keep only the service-backed Web Fetch, the selected root Feature, and
    # fresh formal Compare/Judge attempts in this temporary case.
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract_version"] = 6
    state["prior_art_cutoff_date"] = "20200101"
    state["tasks"]["feature"]["attempts"][0]["result_sha256"] = _sha(
        case / "attempts/feature/attempt_001/result.json"
    )
    state["tasks"].pop("compare_D1", None)
    state["tasks"].pop("judge", None)
    state["running_tasks"] = []
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    fetch_attempt = state["tasks"]["fetch_NPL_web_q1_0"]["attempts"][0]
    fetch_attempt["result_sha256"] = _sha(fetch_path)
    state["tasks"]["fetch_NPL_web_q1_0"]["status"] = "completed"
    state["tasks"]["fetch_NPL_web_q1_0"]["selected_attempt"] = "attempt_001"
    state["running_tasks"] = []
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    compare_key = "compare_NPL_web_q1_0"
    compare_dir = case / "attempts" / compare_key / "attempt_001"
    compare_dir.mkdir(parents=True, exist_ok=True)
    compare_rel = f"attempts/{compare_key}/attempt_001/result.json"
    compare_inputs = [
        "task_info.json",
        "attempts/feature/attempt_001/result.json",
        str(web_result_path.relative_to(case)),
        str(fetch_path.relative_to(case)),
        fetch["file_path"],
    ]
    compare_attempt = {
        "attempt_id": "attempt_001",
        "attempt_dir": f"attempts/{compare_key}/attempt_001",
        "output_file": compare_rel,
        "input_files": compare_inputs,
        "artifact_files": [],
        "runtime_task_id": "formal-compare",
        "runtime_generation": 1,
        "status": "running",
    }
    state["tasks"][compare_key] = {
        "agent": "compare",
        "source_fetch_task_key": fetch["task_key"],
        "status": "running",
        "selected_attempt": None,
        "attempts": [compare_attempt],
    }
    state["running_tasks"] = [{
        "task_key": compare_key,
        "agent": "compare",
        "attempt_id": "attempt_001",
        "attempt_dir": compare_attempt["attempt_dir"],
        "output_file": compare_rel,
        "input_files": compare_inputs,
        "runtime_task_id": "formal-compare",
        "runtime_generation": 1,
        "status": "running",
    }]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    init_receipt = _run_prepare_agent_result(
        case,
        task_key=compare_key,
        attempt_id="attempt_001",
        mode="--init",
    )
    assert init_receipt["status"] == "initialized"
    compare_draft = compare_dir / "result.preflight.json"
    compare_payload = json.loads(compare_draft.read_text(encoding="utf-8"))
    history_metadata = compare_payload.get("history_metadata")
    assert isinstance(history_metadata, dict)
    assert history_metadata["historical_snapshot"]["timestamp"] == "20191215120000"
    assert history_metadata.get("selected_body_publication_date") is None

    # Build the matrix from the selected Feature so this test does not rely on
    # a stale Compare file or its hashes.
    matrix = []
    for feature_item in feature["atomic_features"]:
        feature_id = feature_item["id"]
        quote = feature_item["claim_quote"]
        matrix.append({
            "feature_id": feature_id,
            "feature_text": quote,
            "match_status": "full",
            "disclosure_location": f"historical body:{feature_id}",
            "evidence_type": "direct_quote",
            "evidence_quote": quote,
            "evidence_ref_feature_id": None,
            "category_gap": None,
            "reason": "The selected historical body contains the claim feature.",
        })
    compare_payload.update({
        "task_id": "CN123A",
        "task_key": compare_key,
        "attempt_id": "attempt_001",
        "task_info_file": "task_info.json",
        "task_info_sha256": _sha(case / "task_info.json"),
        "claims_sha256": VALIDATOR.sha256_json(
            json.loads((case / "task_info.json").read_text(encoding="utf-8"))["claims"]
        ),
        "feature_result_file": "attempts/feature/attempt_001/result.json",
        "feature_result_sha256": _sha(case / "attempts/feature/attempt_001/result.json"),
        "doc_id": fetch["doc_id"],
        "a_result_file": compare_rel,
        "source_round_id": web_result["round_id"],
        "search_goal": web_result["search_goal"],
        "d_result_file": str(web_result_path.relative_to(case)),
        "h_result_file": None,
        "doc_type": "external_document",
        "external_doc_id": fetch["external_doc_id"],
        "selected_fulltext_file": fetch["file_path"],
        "selected_fulltext_sha256": _sha(body_path),
        "feature_found": True,
        "confidence": 0.95,
        "quote_from_text": claim_quotes[0],
        "reasoning": "The historical selected body contains each required claim feature.",
        "matched_features": [item["id"] for item in feature["atomic_features"]],
        "unmatched_features": [],
        "equivalent_features": [],
        "partially_matched_features": [],
        "feature_matrix": matrix,
        "claim_results": [{
            "claim_number": 1,
            "necessary_feature_ids": [item["id"] for item in feature["atomic_features"]],
            "matched_feature_ids": [item["id"] for item in feature["atomic_features"]],
            "equivalent_feature_ids": [],
            "partially_matched_feature_ids": [],
            "unmatched_feature_ids": [],
        }],
        "d1_candidate_strength": "high",
        "distinguishing_features_if_d1": [],
        "novelty_destroyed": True,
        "inventive_step_concern": False,
        "inventive_step_reason": "The selected historical body supplies the disclosed combination.",
    })
    assert compare_payload.get("history_metadata") == history_metadata
    compare_draft.write_text(json.dumps(compare_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    publish_receipt = _run_prepare_agent_result(
        case,
        task_key=compare_key,
        attempt_id="attempt_001",
        mode="--publish",
    )
    assert publish_receipt["status"] == "published"
    compare_output = case / compare_rel
    published_compare = json.loads(compare_output.read_text(encoding="utf-8"))
    assert published_compare["history_metadata"] == history_metadata

    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["tasks"][compare_key]["status"] = "completed"
    state["tasks"][compare_key]["selected_attempt"] = "attempt_001"
    state["tasks"][compare_key]["attempts"][0].update({
        "status": "completed",
        "result_sha256": _sha(compare_output),
    })
    state["running_tasks"] = []

    judge_dir = case / "attempts/judge/attempt_002"
    judge_dir.mkdir(parents=True, exist_ok=True)
    judge_rel = "attempts/judge/attempt_002/result.json"
    judge_inputs = [
        "task_info.json",
        "attempts/feature/attempt_001/result.json",
        compare_rel,
    ]
    judge_attempt = {
        "attempt_id": "attempt_002",
        "attempt_dir": "attempts/judge/attempt_002",
        "output_file": judge_rel,
        "input_files": judge_inputs,
        "artifact_files": [],
        "runtime_task_id": "formal-judge",
        "runtime_generation": 1,
        "status": "running",
    }
    state["tasks"]["judge"] = {
        "agent": "judge",
        "status": "running",
        "selected_attempt": None,
        "attempts": [judge_attempt],
    }
    state["running_tasks"] = [{
        "task_key": "judge",
        "agent": "judge",
        "attempt_id": "attempt_002",
        "attempt_dir": judge_attempt["attempt_dir"],
        "output_file": judge_rel,
        "input_files": judge_inputs,
        "runtime_task_id": "formal-judge",
        "runtime_generation": 1,
        "status": "running",
    }]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    judge_init = _run_prepare_agent_result(
        case,
        task_key="judge",
        attempt_id="attempt_002",
        mode="--init",
    )
    assert judge_init["status"] == "initialized"
    judge_draft = judge_dir / "result.preflight.json"
    judge_payload = json.loads(judge_draft.read_text(encoding="utf-8"))
    historical_evidence = judge_payload.get("historical_evidence")
    assert isinstance(historical_evidence, list) and len(historical_evidence) == 1
    assert historical_evidence[0]["history_metadata"] == history_metadata
    task_info = json.loads((case / "task_info.json").read_text(encoding="utf-8"))
    feature_rel = "attempts/feature/attempt_001/result.json"
    manifest_entries = [
        {"path": path, "sha256": _sha(case / path)}
        for path in ("task_info.json", feature_rel, compare_rel)
    ]
    judge_payload.update({
        "task_id": "CN123A",
        "task_key": "judge",
        "attempt_id": "attempt_002",
        "prior_art_cutoff_date": "20200101",
        "task_info_file": "task_info.json",
        "task_info_sha256": _sha(case / "task_info.json"),
        "claims_sha256": VALIDATOR.sha256_json(task_info["claims"]),
        "feature_result_file": feature_rel,
        "feature_result_sha256": _sha(case / feature_rel),
        "compare_result_files": [compare_rel],
        "compare_result_sha256s": [_sha(compare_output)],
        "claims_allowable": False,
        "rejection_type": "novelty",
        "closest_prior_art_id": fetch["doc_id"],
        "secondary_prior_art_ids": [],
        "missing_features": [],
        "novelty_conclusion": "The selected historical body anticipates the claim.",
        "inventive_step_conclusion": "No separate inventive-step combination is required.",
        "input_manifest": manifest_entries,
        "evidence_manifest": manifest_entries,
        "claim_results": [{
            "claim_number": 1,
            "claims_allowable": False,
            "rejection_type": "novelty",
            "missing_features": [],
            "compare_doc_ids": [fetch["doc_id"]],
        }],
        "common_knowledge_evidence": [],
    })
    # The template exposes optional placeholder slots.  Remove unused ones
    # instead of publishing placeholder/null values that have no legal meaning.
    for field in ("legal_conclusion_ready", "conclusion_status", "evidence_search_request", "not_citable_documents"):
        judge_payload.pop(field, None)
    judge_draft.write_text(json.dumps(judge_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    judge_publish = _run_prepare_agent_result(
        case,
        task_key="judge",
        attempt_id="attempt_002",
        mode="--publish",
    )
    assert judge_publish["status"] == "published"
    judge_output = case / judge_rel
    published_judge = json.loads(judge_output.read_text(encoding="utf-8"))
    assert published_judge["historical_evidence"] == historical_evidence
    state["tasks"]["judge"]["status"] = "completed"
    state["tasks"]["judge"]["selected_attempt"] = "attempt_002"
    state["tasks"]["judge"]["attempts"][0].update({
        "status": "completed",
        "result_sha256": _sha(judge_output),
    })
    state["running_tasks"] = []
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    chain_errors: list[str] = []
    VALIDATOR.validate_selected_judge_chain(
        case,
        state,
        task_info,
        chain_errors,
    )
    assert chain_errors == [], chain_errors

    # Compare is itself a history consumer.  Keep its registered result hash
    # in sync with each mutation so the assertion exercises the semantic
    # binding to the selected Fetch metadata, rather than stopping at a
    # generic immutable-file hash mismatch.
    original_compare_bytes = compare_output.read_bytes()
    original_compare_hash = state["tasks"][compare_key]["attempts"][0]["result_sha256"]
    compare_tamper_cases = ("missing", "changed")
    for tamper_kind in compare_tamper_cases:
        tampered_compare = json.loads(original_compare_bytes)
        if tamper_kind == "missing":
            tampered_compare.pop("history_metadata", None)
        else:
            tampered_compare["history_metadata"]["selected_body_publication_date"] = "20190101"
        compare_output.write_text(
            json.dumps(tampered_compare, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        state["tasks"][compare_key]["attempts"][0]["result_sha256"] = _sha(compare_output)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        compare_tamper_errors: list[str] = []
        VALIDATOR.validate_selected_compare_chain(case, state, task_info, compare_tamper_errors)
        assert any("history_metadata" in error for error in compare_tamper_errors), compare_tamper_errors
        compare_output.write_bytes(original_compare_bytes)
        state["tasks"][compare_key]["attempts"][0]["result_sha256"] = original_compare_hash
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report_dir = case / "attempts/report/attempt_001"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_rel = "attempts/report/attempt_001/report.md"
    report_inputs = ["task_info.json", feature_rel, compare_rel, judge_rel, fetch["file_path"]]
    report_attempt = {
        "attempt_id": "attempt_001",
        "attempt_dir": "attempts/report/attempt_001",
        "output_file": report_rel,
        "input_files": report_inputs,
        "artifact_files": [],
        "runtime_task_id": "formal-report",
        "runtime_generation": 1,
        "status": "running",
    }
    state["tasks"]["report"] = {
        "agent": "report",
        "status": "running",
        "selected_attempt": None,
        "attempts": [report_attempt],
    }
    state["running_tasks"] = [{
        "task_key": "report",
        "agent": "report",
        "attempt_id": "attempt_001",
        "attempt_dir": report_attempt["attempt_dir"],
        "output_file": report_rel,
        "input_files": report_inputs,
        "runtime_task_id": "formal-report",
        "runtime_generation": 1,
        "status": "running",
    }]
    evidence_manifest = [
        {"path": path, "sha256": _sha(case / path)}
        for path in ("task_info.json", feature_rel, compare_rel, judge_rel)
    ]
    (report_dir / "report.json").write_text(
        json.dumps({
            "schema_version": 1,
            "contract_version": 6,
            "task_id": "CN123A",
            "publication_number": "CN123A",
            "failed_paper_fulltexts": [],
            "selected_evidence_manifest": evidence_manifest,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    manifest_receipt = _run_prepare_report_manifest(case)
    assert manifest_receipt["status"] == "prepared"
    manifest_path = report_dir / "report.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_history_errors: list[str] = []
    expected_history = CONTRACT.collect_history_evidence(
        case,
        state,
        errors=expected_history_errors,
    )
    assert expected_history_errors == [], expected_history_errors
    assert manifest["historical_evidence"] == expected_history
    disclosure = CONTRACT.history_markdown_disclosure(expected_history)
    report_path = report_dir / "report.md"
    report_path.write_text(
        "# 报告\n\n"
        "## 检索\n\n已核验当前 Web 页面与历史归档证据。\n\n"
        + disclosure
        + "\n## 新颖性\n\n历史选定正文覆盖全部必要特征。\n\n"
        "## 创造性\n\n未发现需要额外组合分析的区别特征。\n\n"
        "## 最终结论\n\n当前证据支持新颖性结论。\n\n"
        "<!-- REPORT_END -->\n",
        encoding="utf-8",
    )
    report_errors: list[str] = []
    VALIDATOR.validate_report_markdown(
        report_path,
        report_errors,
        state=state,
        task_dir=case,
        strict=True,
    )
    assert report_errors == [], report_errors

    # Selected Judge and Report consumers must reject metadata omission or a
    # changed receipt hash, even though the remaining JSON is structurally
    # valid.  Restore bytes between checks so the successful chain remains the
    # final state for downstream validation.
    original_judge_bytes = judge_output.read_bytes()
    tampered_judge = json.loads(original_judge_bytes)
    tampered_judge.pop("historical_evidence", None)
    judge_output.write_text(json.dumps(tampered_judge, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tampered_errors: list[str] = []
    VALIDATOR.validate_selected_judge_chain(case, state, task_info, tampered_errors)
    assert any("historical_evidence" in error for error in tampered_errors), tampered_errors
    judge_output.write_bytes(original_judge_bytes)

    original_manifest_bytes = manifest_path.read_bytes()
    tampered_manifest = json.loads(original_manifest_bytes)
    tampered_manifest["historical_evidence"][0]["history_metadata"]["archive_evidence"]["result_sha256"] = "f" * 64
    manifest_path.write_text(json.dumps(tampered_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tampered_report_errors: list[str] = []
    VALIDATOR.validate_report_markdown(
        report_path,
        tampered_report_errors,
        state=state,
        task_dir=case,
        strict=True,
    )
    assert any("historical_evidence" in error for error in tampered_report_errors), tampered_report_errors
    manifest_path.write_bytes(original_manifest_bytes)

    # The Report Markdown must retain the exact machine-derived disclosure;
    # a human-looking replacement or an omitted table cannot satisfy strict
    # validation even when report.json remains intact.
    original_report_text = report_path.read_text(encoding="utf-8")
    assert disclosure in original_report_text
    for altered_report in (
        original_report_text.replace(disclosure, ""),
        original_report_text.replace(disclosure, "历史档案信息已人工汇总。"),
    ):
        report_path.write_text(altered_report, encoding="utf-8")
        altered_report_errors: list[str] = []
        VALIDATOR.validate_report_markdown(
            report_path,
            altered_report_errors,
            state=state,
            task_dir=case,
            strict=True,
        )
        assert any("machine-derived Web history disclosure table" in error for error in altered_report_errors), altered_report_errors
    report_path.write_text(original_report_text, encoding="utf-8")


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


def test_new_running_web_fetch_without_history_decision_is_blocked_at_dispatch(
    tmp_path: Path,
) -> None:
    """A new Web-bound Fetch cannot start without a coordinator decision."""

    case = _complete_workflow_case(tmp_path)
    state_path, state, _attempt = _register_running_web_fetch(case)
    revision = state["revision"]

    with pytest.raises(DISPATCH.DispatchError, match="(?i)history|trigger|query"):
        DISPATCH.prepare_dispatch(
            state_path,
            workspace_root=case,
            task_key="fetch_NPL_web_q1_0",
            attempt_id="attempt_001",
            agent="fetch",
            required_tools=["mcp__web_history__check_web_history"],
            available_tools=["mcp__web_history__check_web_history"],
        )

    # A rejected dispatch is a preflight barrier, not a partial state update.
    after = json.loads(state_path.read_text(encoding="utf-8"))
    assert after["revision"] == revision
    assert after["tasks"]["fetch_NPL_web_q1_0"]["status"] == "running"
    assert after["tasks"]["fetch_NPL_web_q1_0"]["selected_attempt"] is None


def test_ordinary_paper_doi_fetch_is_not_subject_to_web_history_dispatch(
    tmp_path: Path,
) -> None:
    """A paper DOI Fetch keeps the legacy paper route under contract 6."""

    case = _complete_workflow_case(tmp_path)
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract_version"] = 6
    fetch_key = "fetch_NPL_paper_doi_001"
    attempt_dir = case / "attempts" / fetch_key / "attempt_001"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    output_rel = f"attempts/{fetch_key}/attempt_001/result.json"
    input_rel = "task_info.json"
    attempt: dict[str, Any] = {
        "attempt_id": "attempt_001",
        "attempt_dir": f"attempts/{fetch_key}/attempt_001",
        "output_file": output_rel,
        "input_files": [input_rel],
        "artifact_files": [],
        "status": "running",
        "source_type": "paper",
    }
    state.setdefault("tasks", {})[fetch_key] = {
        "agent": "fetch",
        "source_type": "paper",
        "status": "running",
        "selected_attempt": None,
        "attempts": [attempt],
    }
    state.setdefault("running_tasks", []).append({
        "task_key": fetch_key,
        "agent": "fetch",
        "attempt_id": "attempt_001",
        "attempt_dir": attempt["attempt_dir"],
        "output_file": output_rel,
        "input_files": [input_rel],
        "status": "running",
    })
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    dispatch = DISPATCH.prepare_dispatch(
        state_path,
        workspace_root=case,
        task_key=fetch_key,
        attempt_id="attempt_001",
        agent="fetch",
        required_tools=[],
        available_tools=[],
    )
    assert dispatch["status"] == "ready"
    assert "historical_trigger" not in dispatch
    assert "historical_query" not in dispatch


def test_history_dispatch_cannot_publish_exact_url_fetch_without_receipt_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A history-dispatched Fetch must retain the receipt binding to publish."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/missing-history-fields"
    _register_running_web_fetch(case, url=url)
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    state_path = case / "workflow_state.json"
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    dispatch = DISPATCH.prepare_dispatch(
        state_path,
        workspace_root=case,
        task_key="fetch_NPL_web_q1_0",
        attempt_id="attempt_001",
        agent="fetch",
        required_tools=[],
        available_tools=["mcp__web_history__check_web_history"],
    )
    assert dispatch["status"] == "ready"
    assert dispatch["historical_query"]["mode"] == "find_pre_cutoff_version"

    receipt_output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=[{"timestamp": "20191215120000", "original": url, "digest": "missing-fields"}],
        body=b"<html><title>Current title</title><p>Current body.</p></html>",
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
    )
    fetch, _attempt_record, _body_path = _fetch_result(
        case,
        receipt_output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20190101",
        attempt_source="exact_url",
        title="Current title",
        observed_title="Current title",
        fetch_key="fetch_NPL_web_q1_0",
        external_doc_id="web_q1_0",
    )
    fetch["web_search_binding"] = {
        "result_file": str(web_result_path.relative_to(case)),
        "result_sha256": _sha(web_result_path),
        "round_id": web_result["round_id"],
        "candidate_id": "web:q1:0",
        "url": url,
    }
    for field in (
        "web_history_contract_version",
        "archive_evidence",
        "historical_trigger",
        "historical_query",
        "ocr_bridge",
    ):
        fetch.pop(field, None)
    fetch_path = case / "attempts/fetch_NPL_web_q1_0/attempt_001/result.json"
    fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # The Fetch attempt is now terminal, so restore only its immutable dispatch
    # decision in state before asking either validator to publish it.
    state, trigger, query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    attempt = state["tasks"]["fetch_NPL_web_q1_0"]["attempts"][0]
    generic_errors = VALIDATOR.FETCH_VALIDATOR.validate_result(
        fetch,
        "external_document",
        "fetch_NPL_web_q1_0",
        "attempt_001",
        fetch["file_path"],
        case,
        fetch_path,
        registered_attempt=attempt,
        workflow_state=state,
    )
    assert any(
        marker in error.casefold()
        for error in generic_errors
        for marker in ("history", "archive", "receipt", "dispatch")
    ), generic_errors

    workflow_errors: list[str] = []
    VALIDATOR.validate_fetch_attempt(
        case,
        fetch_path.parent,
        fetch_path,
        "fetch_NPL_web_q1_0",
        "attempt_001",
        attempt,
        fetch,
        workflow_errors,
        state,
    )
    assert any(
        marker in error.casefold()
        for error in workflow_errors
        for marker in ("history", "archive", "receipt", "dispatch")
    ), workflow_errors


def test_unknown_page_date_with_explicit_low_relevance_may_fetch_but_early_result_requires_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown date is a valid preflight state; an early result opens history."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/unknown-date"
    _register_running_web_fetch(case, url=url)
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    state_path = case / "workflow_state.json"
    state, _trigger, query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=False,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    dispatch = DISPATCH.prepare_dispatch(
        state_path,
        workspace_root=case,
        task_key="fetch_NPL_web_q1_0",
        attempt_id="attempt_001",
        agent="fetch",
        required_tools=[],
        available_tools=[],
    )
    assert dispatch["status"] == "ready"
    assert dispatch["historical_query"] is None
    assert query is None

    receipt_output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=[],
        body=b"",
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
        route=_empty_archive_route(collections=0),
    )
    fetch, _attempt_record, _body_path = _fetch_result(
        case,
        receipt_output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20190101",
        attempt_source="exact_url",
        title="Current title",
        observed_title="Current title",
        fetch_key="fetch_NPL_web_q1_0",
        external_doc_id="web_q1_0",
    )
    fetch["web_search_binding"] = {
        "result_file": str(web_result_path.relative_to(case)),
        "result_sha256": _sha(web_result_path),
        "round_id": web_result["round_id"],
        "candidate_id": "web:q1:0",
        "url": url,
    }
    for field in (
        "web_history_contract_version",
        "archive_evidence",
        "historical_trigger",
        "historical_query",
        "ocr_bridge",
    ):
        fetch.pop(field, None)
    fetch_path = case / "attempts/fetch_NPL_web_q1_0/attempt_001/result.json"
    fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=False,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    attempt = state["tasks"]["fetch_NPL_web_q1_0"]["attempts"][0]
    errors: list[str] = []
    VALIDATOR.validate_fetch_attempt(
        case,
        fetch_path.parent,
        fetch_path,
        "fetch_NPL_web_q1_0",
        "attempt_001",
        attempt,
        fetch,
        errors,
        state,
    )
    assert any(
        marker in error.casefold()
        for error in errors
        for marker in ("history", "archive", "receipt", "query", "dispatch")
    ), errors


def test_new_history_fetch_requires_current_page_observation_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A v1 Web Fetch must record the current-page date observation explicitly."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/missing-current-observation"
    _register_running_web_fetch(case, url=url)
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    receipt_output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=[],
        body=b"",
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
        route=_empty_archive_route(collections=0),
    )
    fetch, _attempt_record, _body_path = _fetch_result(
        case,
        receipt_output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20190101",
        attempt_source="exact_url",
        fetch_key="fetch_NPL_web_q1_0",
        external_doc_id="web_q1_0",
    )
    fetch["web_search_binding"] = {
        "result_file": str(web_result_path.relative_to(case)),
        "result_sha256": _sha(web_result_path),
        "round_id": web_result["round_id"],
        "candidate_id": "web:q1:0",
        "url": url,
    }
    fetch_path = case / "attempts/fetch_NPL_web_q1_0/attempt_001/result.json"
    fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=False,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    attempt = state["tasks"]["fetch_NPL_web_q1_0"]["attempts"][0]
    attempt.update({
        "status": "completed",
        "result_sha256": _sha(fetch_path),
        "artifact_files": _registered_receipt_files(case, receipt_output, receipt)
        + [fetch["file_path"]],
    })
    state["tasks"]["fetch_NPL_web_q1_0"]["status"] = "completed"
    state["tasks"]["fetch_NPL_web_q1_0"]["selected_attempt"] = "attempt_001"
    state["running_tasks"] = []
    # Remove only the newly required observation fields.  The archive receipt,
    # WebSearch binding, and dispatch decision remain valid, so the diagnostic
    # identifies the missing current-page observation rather than a different
    # missing-history condition.
    fetch.pop("current_page_publication_date", None)
    fetch.pop("current_page_publication_date_evidence", None)
    fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (case / "workflow_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    errors: list[str] = []
    VALIDATOR.validate_fetch_attempt(
        case,
        fetch_path.parent,
        fetch_path,
        "fetch_NPL_web_q1_0",
        "attempt_001",
        attempt,
        fetch,
        errors,
        state,
    )
    assert any(
        "current_page_publication_date" in error
        for error in errors
    ), errors


def test_selected_history_fetch_cannot_drop_receipt_fields_before_compare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare selection must re-check history when a selected Fetch is edited."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/selected-history-required"
    _register_running_web_fetch(case, url=url)
    receipt_output, receipt = _archive_in_case(
        case,
        monkeypatch,
        url=url,
        rows=[{"timestamp": "20191215120000", "original": url, "digest": "selected"}],
        body=b"<html><title>Historical title</title><p>Selected claim body.</p></html>",
        mime_type="text/html; charset=utf-8",
        cutoff="20200101",
    )
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="Current title",
    )
    fetch, _attempt_record, body_path = _actual_history_fetch(
        case,
        receipt_output,
        receipt,
        web_result=web_result,
        web_result_path=web_result_path,
        web_result_sha=_sha(web_result_path),
        title="Current title",
        observed_title="Historical title",
    )
    fetch_path = case / "attempts/fetch_NPL_web_q1_0/attempt_001/result.json"
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key="fetch_NPL_web_q1_0",
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff="20200101",
    )
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    selected_errors: list[str] = []
    binding = VALIDATOR._selected_fetch_fulltext(
        case,
        state,
        "fetch_NPL_web_q1_0",
        selected_errors,
    )
    assert selected_errors == [], selected_errors
    assert binding is not None
    assert body_path == case / binding[2]

    # The selected attempt remains explicitly history-dispatched, but the
    # Fetch payload loses every history field before Compare reads it.
    for field in (
        "web_history_contract_version",
        "archive_evidence",
        "historical_trigger",
        "historical_query",
        "ocr_bridge",
    ):
        fetch.pop(field, None)
    fetch_path.write_text(json.dumps(fetch, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    selected_errors = []
    binding = VALIDATOR._selected_fetch_fulltext(
        case,
        state,
        "fetch_NPL_web_q1_0",
        selected_errors,
    )
    assert binding is None
    assert any(
        marker in error.casefold()
        for error in selected_errors
        for marker in ("history", "archive", "receipt", "dispatch")
    ), selected_errors


def test_completed_contract6_case_without_history_fields_remains_readable(
    tmp_path: Path,
) -> None:
    """The new running-task gate must not rewrite old completed cases."""

    case = _complete_workflow_case(tmp_path)
    state_path = case / "workflow_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract_version"] = 6
    # Contract 6 also introduced the already-existing WebSearch state shape;
    # this case deliberately leaves the Web route unstarted and carries no
    # history trigger or receipt fields.
    state["web_search_loops"] = {"novelty_search": {"status": "not_started"}}
    state["web_search_rounds"] = {}
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    assert VALIDATOR.validate_task_workspace(case) == []


@pytest.mark.parametrize("receipt_case", ["missing", "forged_hash"])
def test_generic_fetch_validator_rejects_history_pointer_without_verified_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_case: str,
) -> None:
    """The mode and Web binding alone cannot stand in for a history receipt."""

    url = "https://example.test/generic-history"
    case, output, _artifact_dir, _result, receipt = _receipt(
        tmp_path,
        monkeypatch,
        url=url,
        mode="find_pre_cutoff_version",
        claimed_date=None,
        route=_empty_archive_route(collections=0),
    )
    fetch, attempt, _body = _fetch_result(
        case,
        output,
        receipt,
        url=url,
        method="exact_url",
        publication_date="20200101",
        attempt_source="exact_url",
    )
    receipt_file = str(output.relative_to(case))
    fetch["archive_evidence"] = {
        "result_file": (
            "attempts/missing-history/result.json"
            if receipt_case == "missing"
            else receipt_file
        ),
        "result_sha256": (
            "f" * 64
            if receipt_case == "forged_hash"
            else "0" * 64
        ),
        "selected_snapshot_id": None,
    }
    result_path = case / attempt["output_file"]
    errors = VALIDATOR.FETCH_VALIDATOR.validate_result(
        fetch,
        "external_document",
        fetch["task_key"],
        fetch["attempt_id"],
        fetch["file_path"],
        case.resolve(),
        result_path,
        allow_legacy_comparative=True,
    )
    assert any(
        marker in error.casefold()
        for error in errors
        for marker in ("history", "archive", "receipt")
    ), errors


def test_report_manifest_discloses_legacy_history_failure_and_keeps_partial_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal pre-receipt failure is disclosed beside a valid partial retry."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/legacy-report"
    state_path, state, _registered = _register_running_web_fetch(case, url=url)
    fetch_key = "fetch_NPL_web_q1_0"
    web_result, web_result_path, web_result_sha = _write_web_search_source(
        case,
        url=url,
        title="Legacy report candidate",
    )
    state, trigger, historical_query = _attach_history_dispatch(
        case,
        task_key=fetch_key,
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff=state["prior_art_cutoff_date"],
    )
    cutoff = state["prior_art_cutoff_date"]
    task = state["tasks"][fetch_key]
    old_attempt = task["attempts"][0]
    old_attempt.update({
        "task_key": fetch_key,
        "method": "archive_snapshot",
        "source_type": "web_search",
        "status": "failed",
    })
    old_result_path = case / old_attempt["output_file"]
    old_result = {
        "task_key": fetch_key,
        "attempt_id": "attempt_001",
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "failed",
        "method": "archive_snapshot",
        "file_path": None,
        "char_count": 0,
        "attempts": [{
            "source": WEB_HISTORY_TOOL,
            "status": "failed",
            "archive_status": "error",
            "error_code": "web_history_service_failure",
        }],
        "error_code": "web_history_service_failure",
        "error": "history service failure",
        "external_doc_id": "legacy-report",
        "source_type": "web_search",
        "source_path": url,
        "doc_id": "NPL:legacy-report",
        "current_page_publication_date": None,
        "current_page_publication_date_evidence": None,
        "web_search_binding": {
            "result_file": str(web_result_path.relative_to(case)),
            "result_sha256": web_result_sha,
            "round_id": web_result["round_id"],
            "candidate_id": "web:q1:0",
            "url": url,
        },
    }
    old_result_path.parent.mkdir(parents=True, exist_ok=True)
    old_result_path.write_text(json.dumps(old_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    old_attempt["result_sha256"] = _sha(old_result_path)

    # Produce a real v1 receipt in the second immutable attempt using only the
    # deterministic HTTP fixture; this is a partial archive result with no
    # selected body.
    second_dir = case / "attempts" / fetch_key / "attempt_002"
    second_artifact_dir = second_dir / "web_history"
    second_artifact_dir.mkdir(parents=True, exist_ok=True)
    second_receipt_path = second_artifact_dir / "result.json"
    mcp_fixture._patch_httpx_client(monkeypatch, _empty_archive_route(collections=0))
    service_result = HISTORY.check_web_history(
        url=url,
        prior_art_cutoff_date=cutoff,
        mode="find_pre_cutoff_version",
        workspace_root=str(case),
        output_file=str(second_receipt_path),
        artifact_dir=str(second_artifact_dir),
    )
    assert isinstance(service_result, dict)
    receipt = json.loads(second_receipt_path.read_text(encoding="utf-8"))
    second_attempt_id = "attempt_002"
    second_result_path = second_dir / "result.json"
    archive_status = receipt["archive_status"]
    partial_result = {
        "task_key": fetch_key,
        "attempt_id": second_attempt_id,
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "partial",
        "method": "archive_snapshot",
        "file_path": None,
        "char_count": 0,
        "attempts": [{
            "source": WEB_HISTORY_TOOL,
            "status": "partial",
            "archive_status": archive_status,
            "error_code": "web_history_archive_incomplete",
        }],
        "error_code": "web_history_archive_incomplete",
        "error": "archive search incomplete",
        "external_doc_id": "legacy-report",
        "source_type": "web_search",
        "source_path": url,
        "doc_id": "NPL:legacy-report",
        "current_page_publication_date": None,
        "current_page_publication_date_evidence": None,
        "web_search_binding": old_result["web_search_binding"],
        "web_history_contract_version": 1,
        "archive_evidence": {
            "result_file": str(second_receipt_path.relative_to(case)),
            "result_sha256": _sha(second_receipt_path),
            "selected_snapshot_id": None,
        },
    }
    second_result_path.write_text(json.dumps(partial_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    second_attempt = json.loads(json.dumps(old_attempt))
    second_attempt.pop("recovery_marker", None)
    second_attempt.update({
        "attempt_id": second_attempt_id,
        "status": "completed",
        "attempt_dir": f"attempts/{fetch_key}/{second_attempt_id}",
        "output_file": str(second_result_path.relative_to(case)),
        "artifact_files": _registered_receipt_files(case, second_receipt_path, receipt),
        "result_sha256": _sha(second_result_path),
    })
    task.update({"status": "completed", "selected_attempt": None, "attempts": [old_attempt, second_attempt]})
    state["running_tasks"] = [
        marker for marker in state.get("running_tasks", [])
        if not (isinstance(marker, dict) and marker.get("task_key") == fetch_key)
    ]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    errors: list[str] = []
    entries = CONTRACT.collect_history_evidence(case, state, errors=errors)
    assert errors == [], errors
    assert [entry["attempt_id"] for entry in entries] == ["attempt_001", "attempt_002"]
    legacy, partial = entries
    assert legacy["history_failure"] == {
        "source": WEB_HISTORY_TOOL,
        "status": "failed",
        "error_code": "web_history_service_failure",
        "receipt_created": False,
    }
    assert legacy["history_metadata"]["selected_body_publication_date"] is None
    assert "history_failure" not in partial
    assert partial["history_metadata"]["archive_status"] == archive_status
    disclosure = CONTRACT.history_markdown_disclosure(entries)
    assert "Failure disclosures:" in disclosure
    assert WEB_HISTORY_TOOL in disclosure
    assert "web_history_service_failure" in disclosure

    # A selected legacy failure or a failure carrying body/selection facts is
    # never accepted by the compatibility branch.
    old_result["file_path"] = f"attempts/{fetch_key}/attempt_001/fulltext.md"
    old_result_path.write_text(json.dumps(old_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    old_attempt["result_sha256"] = _sha(old_result_path)
    state["tasks"][fetch_key]["selected_attempt"] = None
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    errors = []
    CONTRACT.collect_history_evidence(case, state, errors=errors)
    assert errors and any("archive_evidence" in error or "contract_version" in error for error in errors)

    old_result.pop("file_path")
    old_result_path.write_text(json.dumps(old_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    old_attempt["result_sha256"] = _sha(old_result_path)
    state["tasks"][fetch_key]["selected_attempt"] = "attempt_001"
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    errors = []
    CONTRACT.collect_history_evidence(case, state, errors=errors)
    assert errors and any("archive_evidence" in error or "contract_version" in error for error in errors)


def test_state_runtime_failure_retry_manifest_and_strict_report_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checked no-output Fetch failure remains disclosed beside a retry."""

    case = _report_manifest_fixture_case(tmp_path).resolve()
    state_path, state, _attempt = _register_running_web_fetch(
        case,
        url="https://example.test/state-runtime-failure",
    )
    fetch_key = "fetch_NPL_web_q1_0"
    url = "https://example.test/state-runtime-failure"
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="State runtime candidate",
    )
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key=fetch_key,
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff=state["prior_art_cutoff_date"],
    )

    # Bind and close the first attempt through the production state APIs.  The
    # runtime marker is therefore the exact checked recovery record consumed
    # by the state-only disclosure branch.
    if "revision" not in state:
        state["revision"] = 0
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    revision = STATE.bind_runtime_task(
        state_path,
        state["revision"],
        fetch_key,
        "attempt_001",
        "state-only-runtime",
    )
    revision = STATE.terminalize_runtime_task(
        state_path,
        revision,
        fetch_key,
        "attempt_001",
        "state-only-runtime",
        1,
        "failed",
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    old_attempt = state["tasks"][fetch_key]["attempts"][0]
    assert old_attempt.get("status") == "failed"
    assert old_attempt.get("result_sha256") is None
    assert not (case / old_attempt["output_file"]).exists()
    assert old_attempt.get("recovery_marker", {}).get("runtime_task_id") == "state-only-runtime"
    raw_rel = f"attempts/{fetch_key}/attempt_001/raw-provider-capture.bin"
    (case / raw_rel).write_bytes(b"preserved but not promoted")
    old_attempt["artifact_files"] = [raw_rel]

    # The retry is a completed partial archive lookup with a real immutable
    # receipt.  It has no selected body, but it is still a valid completed
    # Fetch result and must remain on the strict receipt branch.
    second_id = "attempt_002"
    second_dir = case / "attempts" / fetch_key / second_id
    artifact_dir = second_dir / "web_history"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = artifact_dir / "result.json"
    mcp_fixture._patch_httpx_client(monkeypatch, _empty_archive_route(collections=0))
    service_result = HISTORY.check_web_history(
        url=url,
        prior_art_cutoff_date=state["prior_art_cutoff_date"],
        mode="find_pre_cutoff_version",
        workspace_root=str(case),
        output_file=str(receipt_path),
        artifact_dir=str(artifact_dir),
    )
    assert isinstance(service_result, dict)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    second_result_path = second_dir / "result.json"
    archive_status = receipt["archive_status"]
    second_result = {
        "task_key": fetch_key,
        "attempt_id": second_id,
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "partial",
        "method": "archive_snapshot",
        "file_path": None,
        "char_count": 0,
        "attempts": [{
            "source": WEB_HISTORY_TOOL,
            "status": "partial",
            "archive_status": archive_status,
            "error_code": "web_history_archive_incomplete",
        }],
        "error_code": "web_history_archive_incomplete",
        "error": "archive search incomplete",
        "external_doc_id": "state-runtime-failure",
        "source_type": "web_search",
        "source_path": url,
        "doc_id": "NPL:state-runtime-failure",
        "current_page_publication_date": None,
        "current_page_publication_date_evidence": None,
        "web_search_binding": {
            "result_file": str(web_result_path.relative_to(case)),
            "result_sha256": _sha(web_result_path),
            "round_id": web_result["round_id"],
            "candidate_id": "web:q1:0",
            "url": url,
        },
        "web_history_contract_version": 1,
        "archive_evidence": {
            "result_file": str(receipt_path.relative_to(case)),
            "result_sha256": _sha(receipt_path),
            "selected_snapshot_id": None,
        },
    }
    second_result_path.write_text(
        json.dumps(second_result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    second_attempt = json.loads(json.dumps(old_attempt))
    second_attempt.pop("recovery_marker", None)
    second_attempt.update({
        "attempt_id": second_id,
        "attempt_dir": f"attempts/{fetch_key}/{second_id}",
        "output_file": str(second_result_path.relative_to(case)),
        "artifact_files": _registered_receipt_files(case, receipt_path, receipt),
        "status": "completed",
        "runtime_task_id": "state-only-retry",
        "runtime_generation": 1,
        "result_sha256": _sha(second_result_path),
    })
    state["tasks"][fetch_key].update({
        "status": "completed",
        "selected_attempt": second_id,
        "attempts": [old_attempt, second_attempt],
    })
    state["running_tasks"] = [
        marker
        for marker in state.get("running_tasks", [])
        if not (
            isinstance(marker, dict)
            and marker.get("task_key") == fetch_key
        )
    ]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state = json.loads(state_path.read_text(encoding="utf-8"))

    errors: list[str] = []
    entries = CONTRACT.collect_history_evidence(case.resolve(), state, errors=errors)
    assert errors == [], errors
    assert [entry["attempt_id"] for entry in entries] == ["attempt_001", second_id]
    failure, retry = entries
    assert "result_file" not in failure and "result_sha256" not in failure
    assert failure["history_failure"] == {
        "source": CONTRACT.STATE_RUNTIME_FAILURE_SOURCE,
        "status": "failed",
        "reason_code": CONTRACT.STATE_RUNTIME_FAILURE_REASON,
        "result_available": False,
        "receipt_verified": False,
        "body_selected": False,
    }
    assert failure["historical_query"]["url"] == url
    assert retry["result_sha256"] == _sha(second_result_path)
    disclosure = CONTRACT.history_markdown_disclosure(entries)
    assert CONTRACT.STATE_RUNTIME_FAILURE_SOURCE in disclosure
    assert CONTRACT.STATE_RUNTIME_FAILURE_REASON in disclosure
    assert "web_history_service_failure" not in disclosure
    assert "receipt_verified=false" in disclosure

    # Build the next report manifest from the selected Judge and then run the
    # strict Markdown validator against the same state-derived evidence.
    report_attempt_id = "attempt_002"
    report_dir = case / "attempts/report" / report_attempt_id
    report_dir.mkdir(parents=True, exist_ok=True)
    base_manifest = json.loads(
        (case / "attempts/report/attempt_001/report.json").read_text(encoding="utf-8")
    )
    manifest_receipt = PREPARER.prepare_report_manifest(
        case.resolve(),
        report_attempt_id,
        attempt_dir=f"attempts/report/{report_attempt_id}",
        base_manifest=base_manifest,
    )
    assert manifest_receipt["status"] == "prepared"
    manifest = json.loads(
        (report_dir / "report.json").read_text(encoding="utf-8")
    )
    assert manifest["historical_evidence"] == entries
    report_path = report_dir / "report.md"
    report_path.write_text(
        "# 报告\n\n"
        "## 检索\n\n已披露历史检索运行状态。\n\n"
        + disclosure
        + "\n## 新颖性\n\n当前证据已按状态披露。\n\n"
        "## 创造性\n\n未形成超出已披露材料的结论。\n\n"
        "## 最终结论\n\n报告保留待审状态。\n\n"
        "<!-- REPORT_END -->\n",
        encoding="utf-8",
    )
    report_errors: list[str] = []
    VALIDATOR.validate_report_markdown(
        report_path,
        report_errors,
        state=state,
        task_dir=case.resolve(),
        strict=True,
    )
    assert report_errors == [], report_errors


def test_machine_rejected_fetch_is_disclosed_without_promoting_invalid_history(
    tmp_path: Path,
) -> None:
    """A checked invalid Web Fetch stays auditable but cannot supply history."""

    case = _complete_workflow_case(tmp_path)
    url = "https://example.test/rejected-history"
    state_path, state, _registered = _register_running_web_fetch(case, url=url)
    fetch_key = "fetch_NPL_web_q1_0"
    web_result, web_result_path, web_result_sha = _write_web_search_source(
        case,
        url=url,
        title="Rejected history candidate",
    )
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key=fetch_key,
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff=state["prior_art_cutoff_date"],
    )

    task = state["tasks"][fetch_key]
    attempt = task["attempts"][0]
    attempt_dir = case / attempt["attempt_dir"]
    receipt_path = attempt_dir / "web_history" / "result.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text('{"archive_status":"incomplete"}\n', encoding="utf-8")
    result_path = case / attempt["output_file"]
    result = {
        "task_key": fetch_key,
        "attempt_id": "attempt_001",
        "task_id": "CN123A",
        "mode": "external_document",
        "status": "unverified",
        "method": "exact_url",
        "file_path": None,
        "fulltext_file": None,
        "selected_fulltext_file": None,
        "content_file": None,
        "char_count": 0,
        "attempts": [],
        "error_code": "fetch_validator_context_mismatch",
        "error": "receipt query did not match dispatch",
        "external_doc_id": "web_q1_0",
        "source_type": "web_search",
        "source_path": url,
        "doc_id": "NPL:web_q1_0",
        # These dates come from the rejected result and must never be rendered
        # as verified history metadata.
        "publication_date": "19990101",
        "current_page_publication_date": "19990101",
        "current_page_publication_date_evidence": {
            "source": "selected_fulltext",
            "location": "article header",
            "quote": "Publication date: 19990101",
        },
        "web_search_binding": {
            "result_file": str(web_result_path.relative_to(case)),
            "result_sha256": web_result_sha,
            "round_id": web_result["round_id"],
            "candidate_id": "web:q1:0",
            "url": url,
        },
        "web_history_contract_version": 1,
        "archive_evidence": {
            "result_file": str(receipt_path.relative_to(case)),
            "result_sha256": _sha(receipt_path),
            "selected_snapshot_id": "invalid-unverified-snapshot",
        },
    }
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    rejection_error = (
        f"{result_path}: archive receipt query: query claimed_publication_date does not match the machine-derived dispatch"
    )
    attempt.update({
        "mode": "external_document",
        "source_type": "web_search",
        "source_path": url,
        "round_id": web_result["round_id"],
        "status": "failed",
        "result_sha256": _sha(result_path),
        "artifact_files": [
            str(result_path.relative_to(case)),
            str(receipt_path.relative_to(case)),
        ],
        "fetch_validation_rejection": {
            "validator": "validate_fetch_attempt",
            "classification": "hard_validation_errors",
            "errors": [rejection_error],
            "hard_errors": [rejection_error],
        },
    })
    task.update({
        "mode": "external_document",
        "source_type": "web_search",
        "source_path": url,
        "round_id": web_result["round_id"],
        "status": "failed",
        "selected_attempt": None,
    })
    state["running_tasks"] = [
        marker
        for marker in state.get("running_tasks", [])
        if not (isinstance(marker, dict) and marker.get("task_key") == fetch_key)
    ]
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    errors: list[str] = []
    entries = CONTRACT.collect_history_evidence(case.resolve(), state, errors=errors)
    assert errors == [], errors
    assert len(entries) == 1
    entry = entries[0]
    assert entry["result_file"] == str(result_path.relative_to(case))
    assert entry["result_sha256"] == _sha(result_path)
    assert entry["history_metadata"]["archive_evidence"] is None
    assert entry["history_metadata"]["historical_snapshot"] is None
    assert entry["history_metadata"]["current_page_publication_date"] is None
    assert entry["history_metadata"]["selected_body_publication_date"] is None
    assert entry["history_failure"] == {
        "source": CONTRACT.FETCH_VALIDATION_REJECTION_SOURCE,
        "status": "failed",
        "reason_code": CONTRACT.FETCH_VALIDATION_REJECTION_REASON,
        "result_preserved": True,
        "receipt_present": True,
        "receipt_verified": False,
        "body_selected": False,
        "validation_errors": [rejection_error],
        "hard_errors": [rejection_error],
    }
    disclosure = CONTRACT.history_markdown_disclosure(entries)
    assert "validation_rejected" in disclosure
    assert "result_preserved=true" in disclosure
    assert "receipt_present=true" in disclosure
    assert "receipt_verified=false" in disclosure
    assert "body_selected=false" in disclosure
    assert "claimed_publication_date does not match" in disclosure
    assert "19990101" not in disclosure


def test_state_runtime_failure_requires_exact_checked_record_and_result_presence(
    tmp_path: Path,
) -> None:
    """Missing checked bindings, hashes, and successful outputs stay rejected."""

    case = _complete_workflow_case(tmp_path).resolve()
    state_path, state, _attempt = _register_running_web_fetch(
        case,
        url="https://example.test/state-runtime-negative",
    )
    fetch_key = "fetch_NPL_web_q1_0"
    url = "https://example.test/state-runtime-negative"
    web_result, web_result_path, _web_sha = _write_web_search_source(
        case,
        url=url,
        title="State runtime negative candidate",
    )
    state, _trigger, _query = _attach_history_dispatch(
        case,
        task_key=fetch_key,
        url=url,
        web_result=web_result,
        web_result_path=web_result_path,
        high_relevance=True,
        page_claim_before_cutoff=None,
        claimed_publication_date=None,
        cutoff=state["prior_art_cutoff_date"],
    )
    revision = STATE.bind_runtime_task(
        state_path,
        state["revision"],
        fetch_key,
        "attempt_001",
        "state-negative-runtime",
    )
    STATE.terminalize_runtime_task(
        state_path,
        revision,
        fetch_key,
        "attempt_001",
        "state-negative-runtime",
        1,
        "failed",
    )
    base = json.loads(state_path.read_text(encoding="utf-8"))
    old_attempt = base["tasks"][fetch_key]["attempts"][0]

    omitted_artifacts = json.loads(json.dumps(base))
    omitted_artifacts["tasks"][fetch_key]["attempts"][0].pop("artifact_files", None)
    omitted_errors: list[str] = []
    omitted_entries = CONTRACT.collect_history_evidence(
        case,
        omitted_artifacts,
        errors=omitted_errors,
    )
    assert omitted_errors == [], omitted_errors
    assert omitted_entries[0]["history_failure"]["source"] == CONTRACT.STATE_RUNTIME_FAILURE_SOURCE

    mutations = {
        "missing recovery marker": lambda attempt: attempt.pop("recovery_marker"),
        "mismatched recovery marker": lambda attempt: attempt["recovery_marker"].update(
            {"output_file": "attempts/fetch_NPL_web_q1_0/attempt_001/other.json"}
        ),
        "registered hash without result": lambda attempt: attempt.update(
            {"result_sha256": "0" * 64}
        ),
    }
    for label, mutate in mutations.items():
        trial = json.loads(json.dumps(base))
        mutate(trial["tasks"][fetch_key]["attempts"][0])
        errors: list[str] = []
        entries = CONTRACT.collect_history_evidence(case, trial, errors=errors)
        assert entries == [], (label, entries)
        assert errors and any("no readable result" in error for error in errors), (label, errors)

    # A completed v1 attempt with no result must not be mistaken for the
    # state-only terminalization branch, even when an old failed attempt is
    # also present and remains validly disclosed.
    trial = json.loads(json.dumps(base))
    second = json.loads(json.dumps(old_attempt))
    second.pop("recovery_marker", None)
    second.update({
        "attempt_id": "attempt_002",
        "attempt_dir": f"attempts/{fetch_key}/attempt_002",
        "output_file": f"attempts/{fetch_key}/attempt_002/result.json",
        "status": "completed",
    })
    trial["tasks"][fetch_key].update({
        "status": "completed",
        "selected_attempt": "attempt_002",
        "attempts": [trial["tasks"][fetch_key]["attempts"][0], second],
    })
    errors = []
    entries = CONTRACT.collect_history_evidence(case, trial, errors=errors)
    assert [entry["attempt_id"] for entry in entries] == ["attempt_001"], entries
    assert errors and any("no readable result" in error for error in errors), errors


def test_project_history_mcp_and_role_responsibilities_are_explicit() -> None:
    """The native server is project-visible; workflow contracts gate its use."""

    root_config = tomllib.loads(
        (ROOT / ".codex" / "config.toml").read_text(encoding="utf-8")
    )
    configured = root_config["mcp_servers"]["web_history"]
    assert configured["enabled"] is True
    assert configured["enabled_tools"] == ["check_web_history"]
    assert configured["command"]
    assert configured["args"]
    assert configured["env_vars"]

    role_dir = ROOT / ".codex" / "agents"
    fetch_text = (role_dir / "fetch.toml").read_text(encoding="utf-8")
    assert "mcp__web_history__check_web_history" in fetch_text
    assert "historical_trigger" in fetch_text
    compare = (role_dir / "compare.toml").read_text(encoding="utf-8")
    judge = (role_dir / "judge.toml").read_text(encoding="utf-8")
    coordinator = (role_dir / "coordinator.toml").read_text(encoding="utf-8")
    report_ref = (ROOT / ".agents/skills/patent-evidence-output/references/report-output.md").read_text(encoding="utf-8")
    assert "archive_evidence" in compare
    assert "archive_evidence" in judge
    assert "coordinator-actions-v7.md" in coordinator
    assert "archive_evidence" in report_ref
    for role in ("coordinator", "compare", "judge", "report", "search"):
        parsed = tomllib.loads((role_dir / f"{role}.toml").read_text(encoding="utf-8"))
        # The project server is the sole registration source. Fetch performs
        # archive calls; downstream roles consume the selected receipt chain.
        assert "web_history" not in parsed.get("mcp_servers", {})
