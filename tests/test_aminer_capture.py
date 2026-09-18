"""Offline contract tests for the opt-in AMiner raw-call capture.

The provider is always mocked here.  These tests exercise the MCP JSON-RPC
surface and verify that the service writes the complete provider payload to an
attempt-local immutable record while returning only a compact receipt.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock
import tomllib

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "mcp_servers_mac" / "aminer_mcp" / "main.py"
SPEC = importlib.util.spec_from_file_location("aminer_mcp_capture", MODULE_PATH)
AMINER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(AMINER)

BUILDER_SPEC = importlib.util.spec_from_file_location(
    "build_paper_call_ledger_capture", ROOT / "scripts" / "build_paper_call_ledger.py"
)
BUILDER = importlib.util.module_from_spec(BUILDER_SPEC)
assert BUILDER_SPEC.loader is not None
BUILDER_SPEC.loader.exec_module(BUILDER)


CAPTURE_SCHEMA = "paper-aminer-capture-api-v1"
RECORD_SCHEMA = "paper-aminer-call-record-v1"
RECEIPT_SCHEMA = "paper-aminer-call-receipt-v1"
RECEIPT_FIELDS = {
    "schema_version",
    "task_key",
    "attempt_id",
    "ordinal",
    "local_call_id",
    "tool",
    "api",
    "status",
    "raw_file",
    "raw_sha256",
    "request_sha256",
    "response_sha256",
}

AMINER_CONFIGS = (
    ROOT / ".codex" / "config.toml",
    ROOT / ".codex" / "agents" / "paper.toml",
)


@dataclass(frozen=True)
class MethodSpec:
    tool: str
    api: str
    http_method: str
    arguments: dict[str, Any]


METHODS = (
    MethodSpec(
        "search_papers",
        "paper_qa_search",
        "post",
        {"query": "sentinel query", "size": 3, "offset": 0},
    ),
    MethodSpec(
        "search_papers_pro",
        "paper_search_pro",
        "get",
        {"keyword": "sentinel keyword", "page": 0, "size": 3},
    ),
    MethodSpec(
        "search_papers_by_title",
        "paper_search_free",
        "get",
        {"title": "Sentinel known title", "page": 1, "size": 3},
    ),
    MethodSpec(
        "get_paper_info",
        "paper_info",
        "post",
        {"ids": ["SENTINEL-PAPER-001"]},
    ),
)


def _stable_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_stable_json(value)).hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create the same caller/workspace/case shape enforced by mcp_workspace."""
    caller = tmp_path / "caller"
    case = caller / "workspace" / "CN1A1"
    attempt = case / "attempts" / "paper_round_001" / "attempt_001"
    (attempt / "logs").mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}\n", encoding="utf-8")
    return caller, case, attempt


def _capture(case: Path, attempt: Path, *, ordinal: int = 1, local_call_id: str = "local-call-001") -> dict[str, Any]:
    return {
        "workspace_root": str(case),
        "attempt_dir": str(attempt),
        "raw_file": str(attempt / "logs" / f"call-{ordinal:03d}.json"),
        "task_key": "paper:round_001",
        "attempt_id": "attempt_001",
        "ordinal": ordinal,
        "local_call_id": local_call_id,
    }


def _rpc_request(spec: MethodSpec, capture: dict[str, Any] | None) -> dict[str, Any]:
    arguments = dict(spec.arguments)
    if capture is not None:
        arguments["capture"] = capture
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": spec.tool, "arguments": arguments},
    }


def _content_payload(response: dict[str, Any]) -> dict[str, Any]:
    content = response.get("result", {}).get("content", [])
    assert content and isinstance(content[0], dict)
    text = content[0].get("text")
    assert isinstance(text, str)
    value = json.loads(text)
    assert isinstance(value, dict)
    return value


def _provider_response(payload: dict[str, Any], *, status: int = 200, method: str = "POST") -> httpx.Response:
    request = httpx.Request(method, "https://aminer.example.test/provider")
    return httpx.Response(status, json=payload, request=request)


def _configured_aminer_command(config_path: Path, probe_path: Path) -> list[str]:
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    server = config["mcp_servers"]["aminer_mcp"]
    args = list(server["args"])
    assert args[0] == "scripts/mcp_launcher.py"
    assert args[1:3] == ["aminer", "--"]
    assert args[-2:] == ["python", "aminer_mcp/main.py"]
    # Keep the real configured launcher and uv --directory, replacing only the
    # server entry point with an offline probe that patches the provider.
    args[-1] = str(probe_path)
    return [str(server["command"]), *args]


def _copy_aminer_checkout(caller: Path) -> Path:
    """Copy the runnable AMiner project into an isolated caller checkout."""

    checkout = caller.resolve()
    scripts = checkout / "scripts"
    project = checkout / "mcp_servers_mac"
    scripts.mkdir(parents=True)
    project.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "mcp_launcher.py", scripts / "mcp_launcher.py")
    for name in ("mcp_workspace.py", "pyproject.toml", "uv.lock"):
        shutil.copy2(ROOT / "mcp_servers_mac" / name, project / name)
    ignore = shutil.ignore_patterns("__pycache__", ".venv", ".env", "*.pyc")
    for package in ("aminer_mcp", "mcp_epo_patent"):
        shutil.copytree(ROOT / "mcp_servers_mac" / package, project / package, ignore=ignore)
    assert not (scripts / "mcp_launcher.py").is_symlink()
    assert not (project / "aminer_mcp" / "main.py").is_symlink()
    return checkout


def _write_launcher_capture_probe(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys
            from pathlib import Path
            from unittest.mock import patch

            import httpx
            import importlib

            aminer = importlib.import_module("aminer_mcp.main")
            project_root = Path.cwd().resolve()
            aminer_source = Path(aminer.__file__).resolve()
            if aminer_source.parent.parent != project_root:
                raise AssertionError(
                    f"AMiner source escaped project: {aminer_source} != {project_root}"
                )

            caller = Path(os.environ["MCP_CALLER_WORKSPACE_ROOT"]).resolve()
            expected_caller = Path(sys.argv[1]).resolve()
            if caller != expected_caller:
                raise AssertionError(f"caller root mismatch: {caller} != {expected_caller}")

            case = caller / "workspace" / "CN-LAUNCHER-INTEGRATION"
            attempt = case / "attempts" / "paper_round_001" / "attempt_001"
            (attempt / "logs").mkdir(parents=True)
            (case / "workflow_state.json").write_text("{}\\n", encoding="utf-8")
            raw_file = attempt / "logs" / "call-001.json"
            capture = {
                "workspace_root": str(case),
                "attempt_dir": str(attempt),
                "raw_file": str(raw_file),
                "task_key": "paper:round_001",
                "attempt_id": "attempt_001",
                "ordinal": 1,
                "local_call_id": "launcher-child-call-001",
            }
            payload = {
                "papers": [{"id": "CHILD-SENTINEL", "unknown": {"kept": True}}],
                "unknown_top_level": {"child": "preserved"},
            }
            response = httpx.Response(
                200,
                json=payload,
                request=httpx.Request("POST", aminer.API_URL),
            )
            os.environ["AMINER_API_KEY"] = "child-only-token"
            request = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search_papers",
                    "arguments": {"query": "child sentinel", "capture": capture},
                },
            }
            with patch.object(aminer.httpx, "post", return_value=response) as provider:
                mcp_response = aminer.handle_request(request)
            if provider.call_count != 1:
                raise AssertionError(f"provider call count: {provider.call_count}")
            text = mcp_response["result"]["content"][0]["text"]
            receipt = json.loads(text)
            record = json.loads(raw_file.read_text(encoding="utf-8"))
            print(json.dumps({
                "cwd": os.getcwd(),
                "aminer_source": str(aminer_source),
                "caller_root": str(caller),
                "patent_workspace_root": os.environ.get("PATENT_WORKSPACE_ROOT"),
                "receipt": receipt,
                "record": record,
                "raw_exists": raw_file.is_file(),
            }, ensure_ascii=False, sort_keys=True))
            """
        ),
        encoding="utf-8",
    )


def _success_payload() -> dict[str, Any]:
    candidate = {
        "id": "SENTINEL-PAPER-001",
        "paper_id": "SENTINEL-PAPER-001",
        "venue_name": "Sentinel Venue",
        "n_citation_bucket": "sentinel-bucket",
        "unknown_candidate_field": {"deep": {"sentinel": "kept"}},
    }
    return {
        "papers": [candidate],
        "data": [candidate],
        "results": [candidate],
        "total": 1,
        "unknown_top_level": {
            "sentinel": "kept",
            "large_array": [f"opaque-{index:04d}" for index in range(2048)],
        },
    }


def _no_data_payload() -> dict[str, Any]:
    return {
        "code": 200,
        "success": True,
        "data": None,
        "log_id": "sentinel-no-data-log",
        "msg": "",
    }


def _http_error_payload() -> dict[str, Any]:
    return {
        "error_code": "SENTINEL_PROVIDER_ERROR",
        "message": "provider rejected the request",
        "unknown_error_field": {"large_array": list(range(512))},
    }


def _provider_code_error_payload() -> dict[str, Any]:
    return {
        "code": 4603,
        "success": False,
        "data": None,
        "log_id": "sentinel-provider-error-log",
        "msg": "provider rejected the query",
        "unknown_error_field": {"sentinel": "preserve-me"},
    }


def _provider_request(provider_mock: mock.Mock, spec: MethodSpec) -> dict[str, Any]:
    assert provider_mock.call_count == 1
    call = provider_mock.call_args
    if spec.http_method == "get":
        request = call.kwargs.get("params")
    else:
        request = call.kwargs.get("json")
    assert isinstance(request, dict)
    return request


def _assert_receipt(receipt: dict[str, Any], spec: MethodSpec, capture: dict[str, Any], status: str) -> None:
    assert RECEIPT_FIELDS <= set(receipt)
    assert set(receipt) - RECEIPT_FIELDS <= {"error"}
    if "error" in receipt:
        assert isinstance(receipt["error"], str)
    assert receipt["schema_version"] == RECEIPT_SCHEMA
    assert receipt["task_key"] == capture["task_key"]
    assert receipt["attempt_id"] == capture["attempt_id"]
    assert receipt["ordinal"] == capture["ordinal"]
    assert receipt["local_call_id"] == capture["local_call_id"]
    assert receipt["tool"] == f"mcp__aminer_mcp__{spec.tool}"
    assert receipt["api"] == spec.api
    assert receipt["status"] == status
    assert isinstance(receipt["raw_file"], str)
    for field in ("raw_sha256", "request_sha256", "response_sha256"):
        assert len(receipt[field]) == 64


def _assert_record(
    raw_path: Path,
    receipt: dict[str, Any],
    spec: MethodSpec,
    capture: dict[str, Any],
    request: dict[str, Any],
    response: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    raw_bytes = raw_path.read_bytes()
    record = json.loads(raw_bytes)
    assert record["schema_version"] == RECORD_SCHEMA
    assert record["local_call_id"] == capture["local_call_id"]
    assert record["ordinal"] == capture["ordinal"]
    assert record["tool"] == f"mcp__aminer_mcp__{spec.tool}"
    assert record["api"] == spec.api
    assert record["request"] == request
    assert record["response"] == response
    assert record["status"] == status
    assert record["request_sha256"] == _sha256_json(request)
    assert record["response_sha256"] == _sha256_json(response)
    assert receipt["raw_sha256"] == _sha256_bytes(raw_bytes)
    assert receipt["request_sha256"] == record["request_sha256"]
    assert receipt["response_sha256"] == record["response_sha256"]
    return record


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_success_preserves_unknown_fields_and_large_payload(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    payload = _success_payload()
    raw_path = Path(capture["raw_file"])

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "secret-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        return_value=_provider_response(payload, method=spec.http_method.upper()),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, capture))

    receipt = _content_payload(response)
    _assert_receipt(receipt, spec, capture, "success")
    assert Path(receipt["raw_file"]) == raw_path.relative_to(case)
    request = _provider_request(provider, spec)
    record = _assert_record(raw_path, receipt, spec, capture, request, payload, "success")
    assert record["response"]["unknown_top_level"]["large_array"][-1] == "opaque-2047"
    assert record["response"]["papers"][0]["id"] == "SENTINEL-PAPER-001"
    assert record["response"]["papers"][0]["venue_name"] == "Sentinel Venue"
    assert record["response"]["papers"][0]["n_citation_bucket"] == "sentinel-bucket"
    assert "secret-token" not in raw_path.read_text(encoding="utf-8")
    assert "unknown_top_level" not in json.dumps(receipt, ensure_ascii=False)


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_no_data_writes_a_no_data_record(tmp_path: Path, spec: MethodSpec) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    payload = _no_data_payload()
    raw_path = Path(capture["raw_file"])

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        return_value=_provider_response(payload, method=spec.http_method.upper()),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, capture))

    receipt = _content_payload(response)
    _assert_receipt(receipt, spec, capture, "no_data")
    _assert_record(
        raw_path,
        receipt,
        spec,
        capture,
        _provider_request(provider, spec),
        payload,
        "no_data",
    )


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_http_json_error_keeps_provider_error_payload(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    payload = _http_error_payload()
    raw_path = Path(capture["raw_file"])

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        return_value=_provider_response(payload, status=422, method=spec.http_method.upper()),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, capture))

    receipt = _content_payload(response)
    _assert_receipt(receipt, spec, capture, "error")
    _assert_record(
        raw_path,
        receipt,
        spec,
        capture,
        _provider_request(provider, spec),
        payload,
        "error",
    )


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_http_200_provider_code_error_is_an_error_record(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    payload = _provider_code_error_payload()
    raw_path = Path(capture["raw_file"])

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        return_value=_provider_response(payload, method=spec.http_method.upper()),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, capture))

    receipt = _content_payload(response)
    _assert_receipt(receipt, spec, capture, "error")
    _assert_record(
        raw_path,
        receipt,
        spec,
        capture,
        _provider_request(provider, spec),
        payload,
        "error",
    )


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_transport_error_writes_error_record_without_provider_payload(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    raw_path = Path(capture["raw_file"])
    request = httpx.Request(spec.http_method.upper(), "https://aminer.example.test/provider")
    secret_exception_text = "transport-secret-must-not-be-captured"

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        side_effect=httpx.ConnectError(secret_exception_text, request=request),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, capture))

    receipt = _content_payload(response)
    _assert_receipt(receipt, spec, capture, "error")
    record = json.loads(raw_path.read_text(encoding="utf-8"))
    assert record["status"] == "error"
    assert record["response"] is None or isinstance(record["response"], dict)
    assert _provider_request(provider, spec) is not None
    raw_text = raw_path.read_text(encoding="utf-8")
    receipt_text = json.dumps(receipt, ensure_ascii=False)
    assert secret_exception_text not in raw_text
    assert secret_exception_text not in receipt_text
    assert "error" in receipt
    assert "transport" in receipt["error"].lower()


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_path_is_validated_before_provider_request(tmp_path: Path, spec: MethodSpec) -> None:
    caller, case, attempt = _workspace(tmp_path)
    invalid_paths = [
        case / "outside-attempt.json",
        attempt / "missing-parent" / "call.json",
    ]

    for index, invalid_path in enumerate(invalid_paths, 1):
        capture = _capture(case, attempt, ordinal=index, local_call_id=f"invalid-{index}")
        capture["raw_file"] = str(invalid_path)
        provider_error = mock.Mock(side_effect=AssertionError("provider called before path validation"))
        with mock.patch.dict(
            os.environ,
            {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
            clear=False,
        ), mock.patch.object(AMINER.httpx, spec.http_method, new=provider_error):
            try:
                response = AMINER.handle_request(_rpc_request(spec, capture))
            except (ValueError, OSError) as exc:
                response = None
                assert "capture" in str(exc).lower() or "path" in str(exc).lower()
        provider_error.assert_not_called()
        assert not invalid_path.exists()
        if response is not None:
            assert "error" in json.dumps(response, ensure_ascii=False).lower()


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_requires_exact_seven_fields_before_provider_request(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    variants = []
    with_unknown = _capture(case, attempt)
    with_unknown["unexpected"] = "reject"
    variants.append(with_unknown)
    missing_field = _capture(case, attempt)
    missing_field.pop("local_call_id")
    variants.append(missing_field)

    for capture in variants:
        provider = mock.Mock(side_effect=AssertionError("provider called before capture validation"))
        with mock.patch.dict(
            os.environ,
            {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
            clear=False,
        ), mock.patch.object(AMINER.httpx, spec.http_method, new=provider):
            try:
                response = AMINER.handle_request(_rpc_request(spec, capture))
            except (ValueError, OSError) as exc:
                response = None
                assert "capture" in str(exc).lower()
        provider.assert_not_called()
        if response is not None:
            assert "error" in json.dumps(response, ensure_ascii=False).lower()


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_rejects_existing_raw_file_without_overwrite(tmp_path: Path, spec: MethodSpec) -> None:
    caller, case, attempt = _workspace(tmp_path)
    capture = _capture(case, attempt)
    raw_path = Path(capture["raw_file"])
    original = b'{"immutable":"existing"}\n'
    raw_path.write_bytes(original)
    provider = mock.Mock(side_effect=AssertionError("provider called for an existing capture path"))

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(AMINER.httpx, spec.http_method, new=provider):
        try:
            response = AMINER.handle_request(_rpc_request(spec, capture))
        except (ValueError, OSError) as exc:
            response = None
            assert "exist" in str(exc).lower() or "capture" in str(exc).lower()

    provider.assert_not_called()
    assert raw_path.read_bytes() == original
    if response is not None:
        assert "error" in json.dumps(response, ensure_ascii=False).lower()


@pytest.mark.parametrize("spec", METHODS, ids=lambda item: item.tool)
def test_capture_omitted_preserves_legacy_provider_json_and_writes_no_files(
    tmp_path: Path, spec: MethodSpec
) -> None:
    caller, case, attempt = _workspace(tmp_path)
    payload = _success_payload()

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        spec.http_method,
        return_value=_provider_response(payload, method=spec.http_method.upper()),
    ) as provider:
        response = AMINER.handle_request(_rpc_request(spec, None))

    assert _content_payload(response) == payload
    provider.assert_called_once()
    assert list(attempt.rglob("*.json")) == []


def test_real_capture_receipts_feed_mechanical_ledger_builder_without_rescanning(
    tmp_path: Path,
) -> None:
    """Bind service receipts and raw records through the production builder."""
    caller, case, attempt = _workspace(tmp_path)
    first_spec = METHODS[0]
    second_spec = METHODS[3]
    first_capture = _capture(case, attempt, ordinal=1, local_call_id="local-call-001")
    second_capture = _capture(case, attempt, ordinal=2, local_call_id="local-call-002")
    first_payload = _success_payload()
    second_payload = _no_data_payload()

    with mock.patch.dict(
        os.environ,
        {"AMINER_API_KEY": "unit-test-token", "MCP_CALLER_WORKSPACE_ROOT": str(caller)},
        clear=False,
    ), mock.patch.object(
        AMINER.httpx,
        "post",
        side_effect=[
            _provider_response(first_payload, method="POST"),
            _provider_response(second_payload, method="POST"),
        ],
    ) as provider:
        first_receipt = _content_payload(
            AMINER.handle_request(_rpc_request(first_spec, first_capture))
        )
        second_receipt = _content_payload(
            AMINER.handle_request(_rpc_request(second_spec, second_capture))
        )

    assert provider.call_count == 2
    receipts_file = attempt / "logs" / "capture_receipts.json"
    ledger_file = attempt / "logs" / "call_ledger.json"
    summary_file = attempt / "logs" / "call_ledger_summary.json"
    receipts_manifest = {
        "schema_version": BUILDER.RECEIPT_MANIFEST_SCHEMA,
        "task_key": "paper:round_001",
        "attempt_id": "attempt_001",
        "receipts": [first_receipt, second_receipt],
    }
    receipts_file.write_bytes(
        json.dumps(receipts_manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        + b"\n"
    )

    unrelated = attempt / "logs" / "unlisted-call.json"
    unrelated.write_text('{"should":"not be scanned"}\n', encoding="utf-8")
    built = BUILDER.build(
        workspace_root=str(case),
        attempt_dir=str(attempt),
        task_key="paper:round_001",
        attempt_id="attempt_001",
        receipts_file=str(receipts_file),
        ledger_file=str(ledger_file),
        summary_file=str(summary_file),
    )

    ledger = json.loads(ledger_file.read_text(encoding="utf-8"))
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert [entry["ordinal"] for entry in ledger["entries"]] == [1, 2]
    assert [entry["local_call_id"] for entry in ledger["entries"]] == [
        "local-call-001",
        "local-call-002",
    ]
    assert [entry["status"] for entry in ledger["entries"]] == ["success", "no_data"]
    assert summary["logs"]["raw"] == [first_receipt["raw_file"], second_receipt["raw_file"]]
    assert summary["api_calls"]["paper_qa_search"] == 1
    assert summary["api_calls"]["paper_info"] == 1
    assert summary["api_calls"]["paper_search_pro"] == 0
    assert summary["api_calls"]["paper_search_free"] == 0
    assert summary["api_calls"]["paper_detail"] == 0
    assert built["call_ledger"] == summary["call_ledger"]
    assert built["receipts_file"]["sha256"] == _sha256_bytes(receipts_file.read_bytes())
    assert unrelated.is_file()

    ledger_bytes = ledger_file.read_bytes()
    summary_bytes = summary_file.read_bytes()
    with pytest.raises(BUILDER.BuildError):
        BUILDER.build(
            workspace_root=str(case),
            attempt_dir=str(attempt),
            task_key="paper:round_001",
            attempt_id="attempt_001",
            receipts_file=str(receipts_file),
            ledger_file=str(ledger_file),
            summary_file=str(summary_file),
        )
    assert ledger_file.read_bytes() == ledger_bytes
    assert summary_file.read_bytes() == summary_bytes


@pytest.mark.parametrize("config_path", AMINER_CONFIGS, ids=lambda path: path.stem)
def test_configured_launcher_child_binds_capture_to_caller_with_uv_directory(
    tmp_path: Path, config_path: Path
) -> None:
    """Exercise each real AMiner TOML chain without contacting the provider."""

    caller = tmp_path / "caller-repository"
    caller.mkdir()
    _copy_aminer_checkout(caller)
    probe = caller / "mcp_servers_mac" / "launcher_capture_probe.py"
    _write_launcher_capture_probe(probe)

    before = {
        name: os.environ.get(name)
        for name in ("MCP_CALLER_WORKSPACE_ROOT", "PATENT_WORKSPACE_ROOT", "CLAUDE_PROJECT_DIR")
    }
    child_env = os.environ.copy()
    # The launcher must derive the child binding from its startup cwd.  Keep
    # any ambient project/root variables out of the child without mutating the
    # test process, then verify the parent values are unchanged below.
    child_env.pop("MCP_CALLER_WORKSPACE_ROOT", None)
    child_env.pop("CLAUDE_PROJECT_DIR", None)
    child_env["PATENT_WORKSPACE_ROOT"] = str(tmp_path / "must-not-cross-boundary")
    child_env["UV_OFFLINE"] = "true"

    completed = subprocess.run(
        _configured_aminer_command(config_path, probe) + [str(caller)],
        cwd=caller,
        env=child_env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Traceback" not in completed.stderr
    result = json.loads(completed.stdout)
    project_root = caller / "mcp_servers_mac"
    assert result["cwd"] == str(project_root.resolve())
    assert result["aminer_source"] == str((project_root / "aminer_mcp" / "main.py").resolve())
    assert result["caller_root"] == str(caller.resolve())
    assert result["patent_workspace_root"] is None
    assert result["raw_exists"] is True
    assert result["receipt"]["schema_version"] == RECEIPT_SCHEMA
    assert result["receipt"]["status"] == "success"
    assert result["receipt"]["task_key"] == "paper:round_001"
    assert result["receipt"]["local_call_id"] == "launcher-child-call-001"
    assert result["record"]["schema_version"] == RECORD_SCHEMA
    assert result["record"]["response"]["unknown_top_level"] == {"child": "preserved"}
    assert result["record"]["response"]["papers"][0]["id"] == "CHILD-SENTINEL"
    assert all(os.environ.get(name) == value for name, value in before.items())
