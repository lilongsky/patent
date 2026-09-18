import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".agents" / "skills" / "fetch-document" / "scripts" / "ocr_cli_bridge.py"
SPEC = importlib.util.spec_from_file_location("ocr_cli_bridge", SCRIPT)
BRIDGE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = BRIDGE
SPEC.loader.exec_module(BRIDGE)


def _workspace(tmp_path):
    # The production bridge accepts only PROJECT_ROOT/workspace/<case>.  Make
    # each fixture a private synthetic project root with the same shape.
    BRIDGE.PROJECT_ROOT = tmp_path.resolve()
    root = tmp_path / "workspace" / "CN1A1"
    root.mkdir(parents=True)
    (root / "workflow_state.json").write_text("{}\n", encoding="utf-8")
    (root / "attempt").mkdir()
    (root / "input.pdf").write_bytes(b"%PDF-test")
    return root


def _args(root, *, input_file="input.pdf", output_file="attempt/candidate.md"):
    return [
        "--workspace-root",
        str(root),
        "--input-file",
        input_file,
        "--output-file",
        output_file,
        "--file-type",
        "pdf",
    ]


def _invoke_result(provider, spec, *, kind="provider_error", error_code="provider_error", text=None, summary=None):
    if kind == "success":
        error_code = None
    if text is not None:
        spec.output_path.write_text(text, encoding="utf-8")
    if summary is None and kind == "success":
        summary = {
            "status": "success",
            "output_file": str(spec.output_path),
            "char_count": len(text or ""),
        }
    return BRIDGE.ProviderOutcome(provider, kind, error_code, summary=summary)


def _run_main(args):
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = BRIDGE.main(args)
    line = stdout.getvalue().strip()
    assert line
    return code, json.loads(line), line


def _fake_provider_process_command(
    response, *, malformed=False, sleep_seconds=None, stderr_text=None
):
    init = {"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}
    init_line = json.dumps(init, separators=(",", ":"))
    if malformed:
        call_line = "not-json"
    else:
        call_line = json.dumps(response, separators=(",", ":"))
    if sleep_seconds is not None:
        script = (
            "import sys,time\n"
            "for index, line in enumerate(sys.stdin):\n"
            "    if index == 0:\n"
            f"        print({init_line!r}, flush=True)\n"
            f"    elif index == 2:\n"
            f"        time.sleep({sleep_seconds!r})\n"
        )
    else:
        stderr_line = ""
        if stderr_text is not None:
            stderr_line = (
                f"        sys.stderr.write({stderr_text!r} + '\\n'); sys.stderr.flush()\n"
            )
        script = (
            "import sys\n"
            "for index, line in enumerate(sys.stdin):\n"
            "    if index == 0:\n"
            f"        print({init_line!r}, flush=True)\n"
            "    elif index == 2:\n"
            f"{stderr_line}"
            f"        print({call_line!r}, flush=True)\n"
        )
    return (sys.executable, "-u", "-c", script)


def _provider(name="PaddleOCR-VL", provenance=BRIDGE.PADDLE_PROVENANCE, *, command=None, timeout=1):
    return BRIDGE.ProviderConfig(
        server_name=name,
        provenance=provenance,
        command=command or (sys.executable, "-c", "pass"),
        timeout_seconds=timeout,
    )


def test_paddle_success_creates_candidate_and_returns_only_summary(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        return _invoke_result(provider, spec, kind="success", text="OCR BODY")

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, line = _run_main(_args(root))

    assert code == 0
    assert result["status"] == "success"
    assert result["provider"] == BRIDGE.PADDLE_PROVENANCE
    assert result["fallback_used"] is False
    assert result["output_file"] == "attempt/candidate.md"
    assert result["char_count"] == len("OCR BODY")
    assert calls == [BRIDGE.PADDLE_PROVENANCE]
    assert result["attempts"] == [
        {"source": BRIDGE.PADDLE_PROVENANCE, "status": "success"}
    ]
    assert (root / "attempt/candidate.md").read_text(encoding="utf-8") == "OCR BODY"
    assert "OCR BODY" not in line


def test_paddle_error_falls_back_once_to_deepseek(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        if provider.server_name == BRIDGE.PADDLE_SERVER:
            return _invoke_result(provider, spec)
        return _invoke_result(provider, spec, kind="success", text="fallback text")

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == 0
    assert result["fallback_used"] is True
    assert result["provider"] == BRIDGE.DEEPSEEK_PROVENANCE
    assert calls == [BRIDGE.PADDLE_PROVENANCE, BRIDGE.DEEPSEEK_PROVENANCE]
    assert [attempt["status"] for attempt in result["attempts"]] == ["failed", "success"]
    assert [attempt["source"] for attempt in result["attempts"]] == [
        BRIDGE.PADDLE_PROVENANCE,
        BRIDGE.DEEPSEEK_PROVENANCE,
    ]


def test_timeout_falls_back_once_when_no_candidate_exists(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        if provider.server_name == BRIDGE.PADDLE_SERVER:
            return _invoke_result(provider, spec, kind="timeout", error_code="provider_timeout")
        return _invoke_result(provider, spec, kind="success", text="timeout fallback")

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == 0
    assert result["fallback_used"] is True
    assert calls == [BRIDGE.PADDLE_PROVENANCE, BRIDGE.DEEPSEEK_PROVENANCE]


def test_protocol_failure_falls_back_once_when_no_candidate_exists(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        if provider.server_name == BRIDGE.PADDLE_SERVER:
            return _invoke_result(
                provider,
                spec,
                kind="protocol",
                error_code="jsonrpc_protocol_error",
            )
        return _invoke_result(provider, spec, kind="success", text="protocol fallback")

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == 0
    assert result["fallback_used"] is True
    assert calls == [BRIDGE.PADDLE_PROVENANCE, BRIDGE.DEEPSEEK_PROVENANCE]


def test_both_providers_fail_closed(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        return _invoke_result(provider, spec)

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == BRIDGE.EXIT_PROVIDER
    assert result["error_code"] == "provider_error"
    assert calls == [BRIDGE.PADDLE_PROVENANCE, BRIDGE.DEEPSEEK_PROVENANCE]
    assert not (root / "attempt/candidate.md").exists()


def test_paddle_error_with_created_output_never_falls_back(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        return _invoke_result(provider, spec, text="partial provider output")

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == BRIDGE.EXIT_OUTPUT
    assert result["error_code"] == "output_created_on_error"
    assert calls == [BRIDGE.PADDLE_PROVENANCE]
    assert (root / "attempt/candidate.md").exists()


def test_preflight_rejects_bad_paths_before_provider_process(tmp_path):
    root = _workspace(tmp_path)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"outside")
    input_link = root / "input-link.pdf"
    input_link.symlink_to(root / "input.pdf")
    output_link = root / "attempt/output-link.md"
    output_link.symlink_to(outside)
    output_existing = root / "attempt/existing.md"
    output_existing.write_text("existing", encoding="utf-8")

    cases = [
        _args(root, input_file=str(root / "input.pdf")),
        _args(root, input_file="../input.pdf"),
        _args(root, input_file="input-link.pdf"),
        _args(root, output_file="attempt/output-link.md"),
        _args(root, output_file="attempt/existing.md"),
        _args(root, output_file="missing/candidate.md"),
    ]
    with mock.patch.object(BRIDGE, "_invoke_provider") as invoke:
        for args in cases:
            code, result, _ = _run_main(args)
            assert code == BRIDGE.EXIT_USAGE
            assert result["status"] == "error"
    invoke.assert_not_called()


def test_missing_workflow_state_is_rejected_before_provider_process(tmp_path):
    BRIDGE.PROJECT_ROOT = tmp_path.resolve()
    root = tmp_path / "workspace" / "CN1A1"
    root.mkdir(parents=True)
    (root / "attempt").mkdir()
    (root / "input.pdf").write_bytes(b"%PDF-test")
    with mock.patch.object(BRIDGE, "_invoke_provider") as invoke:
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_USAGE
    assert result["error_code"] == "workflow_state_missing"
    invoke.assert_not_called()


def test_workspace_outside_repo_is_rejected_before_provider_process(tmp_path):
    BRIDGE.PROJECT_ROOT = tmp_path.resolve()
    root = tmp_path / "elsewhere" / "CN1A1"
    root.mkdir(parents=True)
    (root / "workflow_state.json").write_text("{}\n", encoding="utf-8")
    (root / "attempt").mkdir()
    (root / "input.pdf").write_bytes(b"%PDF-test")
    with mock.patch.object(BRIDGE, "_invoke_provider") as invoke:
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_USAGE
    assert result["error_code"] == "workspace_outside_repo"
    invoke.assert_not_called()


def test_json_rpc_error_is_reported_without_provider_text(tmp_path):
    root = _workspace(tmp_path)
    spec = BRIDGE.validate_preflight(str(root), "input.pdf", "attempt/candidate.md", "pdf")
    response = {
        "jsonrpc": "2.0",
        "id": 2,
        "error": {"code": -32001, "message": "provider failure"},
    }
    provider = _provider(command=_fake_provider_process_command(response))
    outcome = BRIDGE._invoke_provider(provider, spec)
    assert outcome.kind == "provider_error"
    assert outcome.error_code == "jsonrpc_error"
    assert outcome.rpc_code == -32001


def test_provider_failure_records_phase_and_redacts_stderr(tmp_path):
    root = _workspace(tmp_path)
    spec = BRIDGE.validate_preflight(str(root), "input.pdf", "attempt/candidate.md", "pdf")
    response = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "isError": True,
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"status": "error", "error": "queue full"},
                        separators=(",", ":"),
                    ),
                }
            ],
        },
    }
    provider = _provider(
        command=_fake_provider_process_command(
            response, stderr_text='provider {"api_key":"secret"} queue=full'
        )
    )
    outcome = BRIDGE._invoke_provider(provider, spec)
    record = BRIDGE._attempt_record(outcome)

    assert record["phase"] == "tools/call"
    assert "returncode" in record["diagnostic"]
    stderr = record["diagnostic"]["stderr"]
    assert stderr["bytes"] > 0
    assert '"api_key":<redacted>' in stderr["excerpt"]
    assert "secret" not in stderr["excerpt"]


def test_malformed_json_rpc_is_protocol_failure(tmp_path):
    root = _workspace(tmp_path)
    spec = BRIDGE.validate_preflight(str(root), "input.pdf", "attempt/candidate.md", "pdf")
    provider = _provider(command=_fake_provider_process_command({}, malformed=True))
    outcome = BRIDGE._invoke_provider(provider, spec)
    assert outcome.kind == "protocol"
    assert outcome.error_code == "jsonrpc_protocol_error"


def test_timeout_is_bounded_and_does_not_fallback_implicitly(tmp_path):
    root = _workspace(tmp_path)
    spec = BRIDGE.validate_preflight(str(root), "input.pdf", "attempt/candidate.md", "pdf")
    provider = _provider(command=_fake_provider_process_command({}, sleep_seconds=2), timeout=0.05)
    started = os.times().elapsed
    outcome = BRIDGE._invoke_provider(provider, spec)
    elapsed = os.times().elapsed - started
    assert outcome.kind == "timeout"
    assert outcome.error_code == "provider_timeout"
    assert elapsed < 1.5


def test_summary_path_and_char_count_mismatches_fail_closed_without_fallback(tmp_path):
    root = _workspace(tmp_path)
    calls = []

    def fake_invoke(provider, spec):
        calls.append(provider.provenance)
        spec.output_path.write_text("正文", encoding="utf-8")
        return BRIDGE.ProviderOutcome(
            provider,
            "success",
            summary={
                "status": "success",
                "output_file": str(spec.output_path) + ".wrong",
                "char_count": 999,
            },
        )

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))

    assert code == BRIDGE.EXIT_PROTOCOL
    assert result["error_code"] == "summary_path_mismatch"
    assert calls == [BRIDGE.PADDLE_PROVENANCE]


def test_summary_char_count_mismatch_is_rejected(tmp_path):
    root = _workspace(tmp_path)

    def fake_invoke(provider, spec):
        spec.output_path.write_text("正文", encoding="utf-8")
        return BRIDGE.ProviderOutcome(
            provider,
            "success",
            summary={
                "status": "success",
                "output_file": str(spec.output_path),
                "char_count": 999,
            },
        )

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_PROTOCOL
    assert result["error_code"] == "summary_char_count_mismatch"


def test_whitespace_only_candidate_is_rejected(tmp_path):
    root = _workspace(tmp_path)

    def fake_invoke(provider, spec):
        spec.output_path.write_text(" \n\t", encoding="utf-8")
        return BRIDGE.ProviderOutcome(
            provider,
            "success",
            summary={
                "status": "success",
                "output_file": str(spec.output_path),
                "char_count": 3,
            },
        )

    with mock.patch.object(BRIDGE, "_invoke_provider", side_effect=fake_invoke):
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_OUTPUT
    assert result["error_code"] == "output_empty"


def test_provider_environment_uses_explicit_caller_root(tmp_path):
    BRIDGE.PROJECT_ROOT = tmp_path.resolve()
    with mock.patch.dict(
        os.environ,
        {
            "CLAUDE_PROJECT_DIR": "/tmp/incorrect-project",
            "MCP_CALLER_WORKSPACE_ROOT": "/tmp/incorrect-caller",
            "PATENT_WORKSPACE_ROOT": "/tmp/incorrect-case",
        },
    ):
        environment = BRIDGE._provider_environment()
    assert environment["MCP_CALLER_WORKSPACE_ROOT"] == str(tmp_path.resolve())
    assert "CLAUDE_PROJECT_DIR" not in environment
    assert "PATENT_WORKSPACE_ROOT" not in environment


def test_output_parent_symlink_is_rejected_after_provider_success(tmp_path):
    root = _workspace(tmp_path)
    real_parent = root / "real"
    real_parent.mkdir()
    (root / "attempt").rmdir()
    (root / "attempt").symlink_to(real_parent, target_is_directory=True)

    with mock.patch.object(BRIDGE, "_invoke_provider") as invoke:
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_USAGE
    assert result["error_code"] == "symlink_path"
    invoke.assert_not_called()
