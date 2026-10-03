import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest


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


def test_actual_launcher_timeout_stops_nested_sessions_before_safe_fallback(tmp_path):
    import time
    from mcp_ocr_lifecycle import _process_table
    root = _workspace(tmp_path)
    primary_pid = root / 'primary.pid'
    grandchild_pid = root / 'grandchild.pid'
    child = root / 'primary.py'
    child.write_text(
        'import json,os,subprocess,sys,time\nfrom pathlib import Path\n'
        f'Path({str(primary_pid)!r}).write_text(str(os.getpid()))\n'
        'for line in sys.stdin:\n'
        ' r=json.loads(line)\n'
        ' if r.get("method")=="initialize": print(json.dumps({"jsonrpc":"2.0","id":1,"result":{}}),flush=True)\n'
        ' elif r.get("method")=="tools/call":\n'
        '  target=r["params"]["arguments"]["output_file"]\n'
        '  script="import os,time;from pathlib import Path;Path("+repr(' + repr(str(grandchild_pid)) + ')+").write_text(str(os.getpid()));time.sleep(1.5);Path("+repr(target)+").write_text(\'LATE PRIMARY\');time.sleep(10)"\n'
        '  subprocess.Popen([sys.executable,"-c",script],start_new_session=True)\n'
        '  time.sleep(20)\n')
    fallback = root / 'fallback.py'
    fallback.write_text(
        'import json,sys\nfrom pathlib import Path\n'
        'for line in sys.stdin:\n'
        ' r=json.loads(line)\n'
        ' if r.get("method")=="initialize": print(json.dumps({"jsonrpc":"2.0","id":1,"result":{}}),flush=True)\n'
        ' elif r.get("method")=="tools/call":\n'
        '  target=r["params"]["arguments"]["output_file"];Path(target).write_text("FALLBACK")\n'
        '  print(json.dumps({"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":json.dumps({"status":"success","output_file":target,"char_count":8})}]}}),flush=True)\n')
    primary = _provider(command=(sys.executable, str(ROOT / 'scripts/mcp_launcher.py'), 'paddleocr',
                                 '--', sys.executable, str(child)), timeout=0.4)
    secondary = _provider('DeepSeek-OCR-2', BRIDGE.DEEPSEEK_PROVENANCE,
                          command=(sys.executable, str(fallback)), timeout=2)
    with mock.patch.object(BRIDGE, '_load_provider_configs', return_value=(primary, secondary)):
        result = BRIDGE.run_bridge(str(root), 'input.pdf', 'attempt/candidate.md', 'pdf')
    assert result['fallback_used']
    assert [item['status'] for item in result['attempts']] == ['failed', 'success']
    assert result['attempts'][0]['error_code'] == 'provider_timeout'
    owned = {int(primary_pid.read_text()), int(grandchild_pid.read_text())}
    assert not owned.intersection(_process_table())
    digest = (root / 'attempt/candidate.md').read_bytes()
    time.sleep(1.6)
    assert (root / 'attempt/candidate.md').read_bytes() == digest == b'FALLBACK'
    assert not owned.intersection(_process_table())


def test_cleanup_failure_blocks_fallback_and_preserves_attempt_provenance(tmp_path):
    root = _workspace(tmp_path)
    provider = _provider(command=_fake_provider_process_command({}, sleep_seconds=2), timeout=0.02)
    original = BRIDGE.terminate_process_tree
    pids = []
    def fail_cleanup(pid):
        pids.append(pid)
        original(pid)
        raise RuntimeError('controlled cleanup failure')
    with mock.patch.object(BRIDGE, '_load_provider_configs', return_value=(provider, provider)), \
         mock.patch.object(BRIDGE, 'terminate_process_tree', side_effect=fail_cleanup):
        code, result, _ = _run_main(_args(root))
    assert code == BRIDGE.EXIT_PROVIDER
    assert result['error_code'] == 'provider_cleanup_failed'
    assert len(pids) == len(result['attempts']) == 1
    assert result['attempts'][0]['source'] == BRIDGE.PADDLE_PROVENANCE
    assert not (root / 'attempt/candidate.md').exists()


def test_public_bridge_cli_cancel_cleans_provider_group_and_never_starts_fallback(tmp_path):
    import signal
    import subprocess
    import time
    from mcp_ocr_lifecycle import _process_table, terminate_process_tree
    root = _workspace(tmp_path)
    pidfile = root / 'provider.pid'
    backend = root / 'cancel_provider.py'
    backend.write_text(
        'import json,os,sys,time\nfrom pathlib import Path\n'
        f'Path({str(pidfile)!r}).write_text(str(os.getpid()))\n'
        'for line in sys.stdin:\n'
        ' r=json.loads(line)\n'
        ' if r.get("method")=="initialize":print(json.dumps({"jsonrpc":"2.0","id":1,"result":{}}),flush=True)\n'
        ' elif r.get("method")=="tools/call":\n'
        '  time.sleep(1.5);Path(r["params"]["arguments"]["output_file"]).write_text("LATE PRIMARY");time.sleep(10)\n')
    wrapper = root / 'bridge_cli.py'
    wrapper.write_text(
        'import importlib.util,sys\nfrom pathlib import Path\n'
        f'spec=importlib.util.spec_from_file_location("bridge",{str(SCRIPT)!r});m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)\n'
        f'm.PROJECT_ROOT=Path({str(tmp_path)!r})\n'
        'primary=m.ProviderConfig("PaddleOCR-VL",m.PADDLE_PROVENANCE,'
        f'(sys.executable,{str(ROOT / "scripts/mcp_launcher.py")!r},"paddleocr","--",sys.executable,{str(backend)!r}),20)\n'
        'm._load_provider_configs=lambda:(primary,primary)\n'
        'raise SystemExit(m.main())\n')
    process = subprocess.Popen([sys.executable, str(wrapper), *_args(root)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        stop = time.monotonic() + 3
        while not pidfile.exists() and time.monotonic() < stop:
            time.sleep(0.01)
        assert pidfile.exists()
        pid = int(pidfile.read_text())
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=5)
        result = json.loads(stdout)
        assert process.returncode == BRIDGE.EXIT_PROVIDER, stderr
        assert result['error_code'] == 'request_cancelled'
        assert len(result['attempts']) == 1 and result['attempts'][0]['source'] == BRIDGE.PADDLE_PROVENANCE
        assert pid not in _process_table()
        time.sleep(1.6)
        assert not (root / 'attempt/candidate.md').exists()
    finally:
        terminate_process_tree(process.pid)
        process.wait(3)


@pytest.mark.parametrize("first_signal", [None, "SIGTERM", "SIGINT"])
def test_bridge_signals_during_timeout_grace_wait_still_force_kill_all_sessions(tmp_path, first_signal):
    import signal
    import subprocess
    import time
    from mcp_ocr_lifecycle import _process_table, terminate_process_tree
    root = _workspace(tmp_path)
    pidfile, child_pid = root / 'provider.pid', root / 'child.pid'
    cleanup_started, fallback_started = root / 'term-received', root / 'fallback-started'
    backend = root / 'ignores_term.py'
    backend.write_text(
        'import json,os,signal,subprocess,sys,time\nfrom pathlib import Path\n'
        f'Path({str(pidfile)!r}).write_text(str(os.getpid()))\n'
        f'def term(*_): Path({str(cleanup_started)!r}).write_text("1")\n'
        'signal.signal(signal.SIGTERM,term)\n'
        'for line in sys.stdin:\n'
        ' r=json.loads(line)\n'
        ' if r.get("method")=="initialize":print(json.dumps({"jsonrpc":"2.0","id":1,"result":{}}),flush=True)\n'
        ' elif r.get("method")=="tools/call":\n'
        '  target=r["params"]["arguments"]["output_file"]\n'
        f'  child="import os,signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);Path({str(child_pid)!r}).write_text(str(os.getpid()));time.sleep(2.5);Path("+repr(target)+").write_text(\'LATE CHILD\');time.sleep(10)"\n'
        '  subprocess.Popen([sys.executable,"-c",child],start_new_session=True)\n'
        '  time.sleep(2.5);Path(target).write_text("LATE PARENT");time.sleep(10)\n')
    secondary = root / 'fallback.py'
    secondary.write_text(
        'import json,sys\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'from mcp_ocr_lifecycle import _process_table\n'
        f'owned={{int(Path({str(pidfile)!r}).read_text()),int(Path({str(child_pid)!r}).read_text())}}\n'
        f'Path({str(fallback_started)!r}).write_text(json.dumps(sorted(owned.intersection(_process_table()))))\n'
        'assert not owned.intersection(_process_table())\n'
        'for line in sys.stdin:\n'
        ' r=json.loads(line)\n'
        ' if r.get("method")=="initialize":print(json.dumps({"jsonrpc":"2.0","id":1,"result":{}}),flush=True)\n'
        ' elif r.get("method")=="tools/call":\n'
        '  target=r["params"]["arguments"]["output_file"];Path(target).write_text("FALLBACK")\n'
        '  print(json.dumps({"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":json.dumps({"status":"success","output_file":target,"char_count":8})}]}}),flush=True)\n')
    wrapper = root / 'bridge_cli.py'
    wrapper.write_text(
        'import importlib.util,sys\nfrom pathlib import Path\n'
        f'spec=importlib.util.spec_from_file_location("bridge",{str(SCRIPT)!r});m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)\n'
        f'm.PROJECT_ROOT=Path({str(tmp_path)!r})\n'
        f'primary=m.ProviderConfig("PaddleOCR-VL",m.PADDLE_PROVENANCE,(sys.executable,{str(ROOT / "scripts/mcp_launcher.py")!r},"paddleocr","--",sys.executable,{str(backend)!r}),1)\n'
        f'secondary=m.ProviderConfig("DeepSeek-OCR-2",m.DEEPSEEK_PROVENANCE,(sys.executable,{str(secondary)!r}),1)\n'
        'm._load_provider_configs=lambda:(primary,secondary)\nraise SystemExit(m.main())\n')
    process = subprocess.Popen([sys.executable, str(wrapper), *_args(root)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    owned = set()
    try:
        stop = time.monotonic() + 5
        while not cleanup_started.exists() and time.monotonic() < stop:
            time.sleep(0.005)
        assert cleanup_started.exists() and child_pid.exists()
        owned = {int(pidfile.read_text()), int(child_pid.read_text())}
        assert owned.issubset(_process_table())
        if first_signal is not None:
            process.send_signal(getattr(signal, first_signal))
            time.sleep(0.05)
            process.send_signal(signal.SIGTERM)
            time.sleep(0.05)
            process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=5)
        result = json.loads(stdout)
        if first_signal is None:
            assert process.returncode == 0, stderr
            assert result['fallback_used']
            assert len(result['attempts']) == 2 and result['attempts'][1]['status'] == 'success'
            assert json.loads(fallback_started.read_text()) == []
        else:
            assert process.returncode == BRIDGE.EXIT_PROVIDER, stderr
            assert result['error_code'] == 'request_cancelled'
            assert len(result['attempts']) == 1
        assert result['attempts'][0]['error_code'] == 'provider_timeout'
        assert result['attempts'][0]['source'] == BRIDGE.PADDLE_PROVENANCE
        assert not owned.intersection(_process_table())
        assert fallback_started.exists() is (first_signal is None)
        time.sleep(2.6)
        if first_signal is None:
            assert (root / 'attempt/candidate.md').read_bytes() == b'FALLBACK'
        else:
            assert not (root / 'attempt/candidate.md').exists()
        assert fallback_started.exists() is (first_signal is None)
        assert not owned.intersection(_process_table())
    finally:
        terminate_process_tree(process.pid)
        process.wait(3)
        for pid in owned:
            terminate_process_tree(pid)
