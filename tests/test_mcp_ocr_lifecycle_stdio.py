"""Public stdio/HTTP lifecycle checks; no real model or external provider."""

import contextlib
import hashlib
import http.server
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp_servers_mac"))
from mcp_ocr_lifecycle import _process_table, terminate_process_tree


class RPC:
    def __init__(self, command, env):
        self.process = subprocess.Popen(command, env=env, cwd=ROOT, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        start_new_session=True, bufsize=0)
        self.pending = bytearray()
        self.send({"id": 1, "method": "initialize", "params": {}})
        assert self.receive()["id"] == 1

    def send(self, request):
        self.process.stdin.write((json.dumps(dict(jsonrpc="2.0", **request)) + "\n").encode())
        self.process.stdin.flush()

    def receive(self, timeout=5):
        stop = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while b"\n" not in self.pending:
                remaining = stop - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    return None
                chunk = os.read(self.process.stdout.fileno(), 65536)
                assert chunk, self.process.stderr.read().decode()
                self.pending.extend(chunk)
        line, rest = self.pending.split(b"\n", 1)
        self.pending[:] = rest
        return json.loads(line)

    def close(self):
        terminate_process_tree(self.process.pid)
        self.process.wait(timeout=3)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


@contextlib.contextmanager
def provider(*, preloaded=False, overlap=False, delayed=False):
    state = {"loaded": preloaded, "loads": 0, "unloads": 0, "chats": 0, "premature": False,
             "finished": []}
    first, second, release = threading.Event(), threading.Event(), threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                self.reply({"data": []})
            else:
                self.reply({"models": [{"key": "paddleocr-vl-1.6-mlx", "loaded_instances":
                                        [{"id": "shared"}] if state["loaded"] else []}]})

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/v1/models/load":
                state["loads"] += 1
                state["loaded"] = True
                self.reply({"instance_id": "shared"})
            elif self.path == "/api/v1/models/unload":
                state["unloads"] += 1
                state["premature"] |= overlap and second.is_set() and not release.is_set()
                state["loaded"] = False
                self.reply({})
            else:
                state["chats"] += 1
                ordinal = state["chats"]
                if ordinal == 1:
                    first.set()
                    if overlap:
                        assert second.wait(5)
                else:
                    second.set()
                if delayed or (overlap and ordinal == 2):
                    release.wait(5)
                if self.path == "/layout-parsing":
                    self.reply({"errorCode": 0, "result": {"layoutParsingResults": [
                        {"markdown": {"text": "PUBLIC OCR PAGE"}}]}})
                else:
                    self.reply({"choices": [{"message": {"content": "PUBLIC OCR PAGE"},
                                              "finish_reason": "stop"}]})
                state["finished"].append(ordinal)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state, first, second, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(2)


@contextlib.contextmanager
def management_provider(*, hold_load=False, hold_unload=False, ambiguous=False,
                        external_before_response=False):
    state = {"instances": [], "loads": 0, "unloads": 0, "chats": 0,
             "inventory_failure": False, "unload_ids": []}
    events = {name: threading.Event() for name in
              ("loaded", "release_load", "load_finished", "unloading", "release_unload", "unload_finished")}
    if not hold_load:
        events["release_load"].set()
    if not hold_unload:
        events["release_unload"].set()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, status=200):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/v1/models":
                self.reply({"data": []})
            elif state["inventory_failure"]:
                self.reply({"error": "inventory unavailable"}, 503)
            else:
                self.reply({"models": [{"key": "paddleocr-vl-1.6-mlx", "loaded_instances":
                                        [{"id": instance} for instance in state["instances"]]}]})

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/v1/models/load":
                assert payload == {"model": "paddleocr-vl-1.6-mlx", "context_length": 16384, "parallel": 1}
                state["loads"] += 1
                state["instances"] = (["other-instance"] if external_before_response else
                                      ["owned-instance"] + (["other-instance"] if ambiguous else []))
                events["loaded"].set()
                events["release_load"].wait(5)
                if external_before_response:
                    state["instances"].append("owned-instance")
                self.reply({"instance_id": "owned-instance"})
                events["load_finished"].set()
            elif self.path == "/api/v1/models/unload":
                instance = payload["instance_id"]
                assert instance == "owned-instance"  # never unload a model key or another instance
                events["unloading"].set()
                events["release_unload"].wait(5)
                state["unload_ids"].append(instance)
                state["instances"].remove(instance)
                state["unloads"] += 1
                self.reply({"instance_id": instance})
                events["unload_finished"].set()
            else:
                state["chats"] += 1
                self.reply({"choices": [{"message": {"content": "PUBLIC OCR PAGE"}, "finish_reason": "stop"}]})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state, events
    finally:
        events["release_load"].set()
        events["release_unload"].set()
        server.shutdown()
        server.server_close()
        thread.join(2)


def case_environment(tmp_path):
    from PIL import Image
    case = tmp_path / "workspace" / "case"
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text('{"revision":0}\n')
    source = case / "source.pdf"
    Image.new("RGB", (20, 20), "white").save(source, "PDF")
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG"}}
    temporary = tmp_path / "temp"
    temporary.mkdir()
    env.update(MCP_CALLER_WORKSPACE_ROOT=str(tmp_path), TMPDIR=str(temporary), PYTHONDONTWRITEBYTECODE="1")
    return case, source, env


def ocr_client(service, endpoint, env, timeout=None, recovery_timeout=None):
    env = dict(env)
    if service == "lmstudio":
        directory = "deepseek_ocr_lmstudio"
        env["LMSTUDIO_OCR_BASE_URL"] = endpoint + "/v1"
        if timeout is not None:
            env["LMSTUDIO_OCR_DOCUMENT_TIMEOUT"] = str(timeout)
    else:
        directory = "paddleocr_direct"
        env.update(PADDLEOCR_SERVER_URL=endpoint, PADDLEOCR_ACCESS_TOKEN="local-test",
                   PADDLEOCR_USE_LEGACY_LAYOUT_PARSING="true")
        if timeout is not None:
            env["PADDLEOCR_DOCUMENT_TIMEOUT"] = str(timeout)
    script = ROOT / "mcp_servers_mac" / directory / "main.py"
    if recovery_timeout is not None:
        # The first request keeps the actual 0.5s negative budget. A fresh Python
        # worker's cold imports/rendering can itself exceed that under -n4, so
        # recovery uses an explicit normal budget on the SAME stdio server.
        # Only this fixture adapter changes the configured absolute budget; the public
        # dispatcher, workers, provider traffic and publication remain real.
        wrapper = Path(env["TMPDIR"]) / "budget_stdio.py"
        trace = Path(env["TMPDIR"]) / "request-budgets.jsonl"
        wrapper.write_text(
            'import asyncio,importlib.util,json,sys\nfrom pathlib import Path\n'
            f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
            'import mcp_ocr_lifecycle as lifecycle\n'
            'original=lifecycle.RequestDeadline\ncount=0\n'
            'class Deadline(original):\n'
            ' def __init__(self,seconds=None,*,expires=None):\n'
            '  global count\n  count+=1\n'
            f'  budget=seconds if count==1 else {recovery_timeout!r}\n'
            f'  with Path({str(trace)!r}).open("a") as log: log.write(json.dumps(budget)+"\\n")\n'
            '  super().__init__(budget,expires=expires)\n'
            'lifecycle.RequestDeadline=Deadline\n'
            f'spec=importlib.util.spec_from_file_location("ocr",{str(script)!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
            'asyncio.run(m._main())\n')
        script = wrapper
    return RPC([sys.executable, str(script)], env)


def wait_until(predicate, timeout=5):
    stop = time.monotonic() + timeout
    while not predicate() and time.monotonic() < stop:
        time.sleep(0.01)
    assert predicate()


def stale_marker(endpoint, env):
    key = hashlib.sha256((endpoint + "/v1\0paddleocr-vl-1.6-mlx").encode()).hexdigest()
    directory = Path(env["TMPDIR"]) / "patent-lmstudio-leases" / key
    directory.mkdir(parents=True)
    (directory / "managed.json").write_text('{"instance_id":"shared"}')


def call(client, source, output, case, request_id=2):
    client.send({"id": request_id, "method": "tools/call", "params": {
        "name": "paddleocr_vl", "arguments": {"input_data": str(source), "output_file": str(output),
                                                  "workspace_root": str(case), "file_type": "pdf"}}})


@pytest.mark.parametrize("preloaded", [False, True])
def test_two_stdio_processes_finish_without_unloading_active_or_preloaded_model(tmp_path, preloaded):
    case, source, env = case_environment(tmp_path)
    hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (source, case / "workflow_state.json")}
    with provider(preloaded=preloaded, overlap=True) as (endpoint, state, first, second, release):
        if preloaded:
            # A stale cancelled owner's marker must not grant ownership of a
            # user-preloaded instance reusing the same provider instance id.
            stale_marker(endpoint, env)
        a, b = ocr_client("lmstudio", endpoint, env), ocr_client("lmstudio", endpoint, env)
        try:
            call(a, source, case / "a.md", case)
            assert first.wait(5)
            call(b, source, case / "b.md", case)
            assert second.wait(5)
            assert not a.receive()["result"].get("isError")
            assert state["unloads"] == 0 and state["loaded"]
            release.set()
            assert not b.receive()["result"].get("isError")
            assert state["loads"] == (0 if preloaded else 1)
            assert state["unloads"] == (0 if preloaded else 1)
            assert not state["premature"]
            assert (case / "a.md").read_text() == (case / "b.md").read_text() == "PUBLIC OCR PAGE"
            assert hashes == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in hashes}
        finally:
            a.close()
            b.close()


@pytest.mark.parametrize("service", ["lmstudio", "paddleocr"])
@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_stdio_stop_exits_worker_without_late_candidate_and_server_can_continue(tmp_path, service, stop):
    case, source, env = case_environment(tmp_path)
    with provider(delayed=True) as (endpoint, state, first, _, release):
        client = ocr_client(service, endpoint, env, timeout=0.5 if stop == "deadline" else 5,
                            recovery_timeout=5 if stop == "deadline" else None)
        output = case / "cancelled.md"
        try:
            call(client, source, output, case)
            assert first.wait(5)
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == client.process.pid}
            assert workers
            if stop == "cancel":
                client.send({"method": "notifications/cancelled", "params": {"requestId": 2}})
            else:
                response = client.receive(3)
                assert response["id"] == 2 and response["result"]["isError"]
            client.send({"id": 3, "method": "tools/list"})
            assert client.receive()["id"] == 3
            limit = time.monotonic() + 3
            while workers.intersection(_process_table()) and time.monotonic() < limit:
                time.sleep(0.02)
            assert not workers.intersection(_process_table())
            assert not output.exists()
            if service == "lmstudio" and stop == "cancel":
                wait_until(lambda: state["unloads"] == 1)
                assert not state["loaded"]
            elif service == "lmstudio":
                # No management HTTP is permitted after expiry. Keep a live
                # guardian with exact owned identity for bounded restoration
                # on the next normal call, rather than abandoning the marker.
                assert state["loaded"] and state["unloads"] == 0
                assert list(Path(env["TMPDIR"]).rglob("managed.json"))
            release.set()
            wait_until(lambda: 1 in state["finished"])
            assert client.receive(0.2) is None
            assert not output.exists()
            call(client, source, case / "normal.md", case, request_id=4)
            response = client.receive()
            assert response["id"] == 4 and not response["result"].get("isError")
            assert (case / "normal.md").read_text() == "PUBLIC OCR PAGE"
            if stop == "deadline":
                assert [json.loads(line) for line in (Path(env["TMPDIR"]) / "request-budgets.jsonl").read_text().splitlines()] == [0.5, 5]
            if service == "lmstudio":
                assert state["loads"] == state["unloads"] == 2 and not state["loaded"]
            # Immutable output rejection must happen before another provider call.
            before = state["chats"]
            call(client, source, case / "normal.md", case, request_id=5)
            assert client.receive()["result"]["isError"]
            assert state["chats"] == before
        finally:
            client.close()


@pytest.mark.parametrize("preloaded", [False, True])
def test_cancelled_owner_keeps_other_stdio_user_alive_then_last_user_releases_model(tmp_path, preloaded):
    case, source, env = case_environment(tmp_path)
    with provider(preloaded=preloaded, overlap=True, delayed=True) as (endpoint, state, first, second, release):
        if preloaded:
            stale_marker(endpoint, env)
        a, b = ocr_client("lmstudio", endpoint, env), ocr_client("lmstudio", endpoint, env)
        try:
            call(a, source, case / "cancelled.md", case)
            assert first.wait(5)
            call(b, source, case / "b.md", case)
            assert second.wait(5)
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == a.process.pid}
            assert workers
            for _ in range(2):
                a.send({"method": "notifications/cancelled", "params": {"requestId": 2}})
            a.send({"id": 3, "method": "tools/list"})
            assert a.receive()["id"] == 3
            wait_until(lambda: not workers.intersection(_process_table()))
            assert state["unloads"] == 0 and state["loaded"] and not release.is_set()
            assert not (case / "cancelled.md").exists()
            release.set()
            assert not b.receive()["result"].get("isError")
            assert (case / "b.md").read_text() == "PUBLIC OCR PAGE"
            assert a.receive(0.2) is None
            assert not (case / "cancelled.md").exists()
            assert state["loads"] == (0 if preloaded else 1)
            assert state["unloads"] == (0 if preloaded else 1)
            assert state["loaded"] is preloaded
            assert not state["premature"]
            assert not list(Path(env["TMPDIR"]).rglob("managed.json"))
        finally:
            a.close()
            b.close()


def test_stdio_eof_cancels_worker_and_releases_parent_owned_model_lease(tmp_path):
    case, source, env = case_environment(tmp_path)
    with provider(delayed=True) as (endpoint, state, first, _, release):
        client = ocr_client("lmstudio", endpoint, env)
        try:
            call(client, source, case / "cancelled.md", case)
            assert first.wait(5)
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == client.process.pid}
            assert workers
            client.process.stdin.close()
            client.process.wait(timeout=5)
            assert not workers.intersection(_process_table())
            assert state["loads"] == state["unloads"] == 1 and not state["loaded"]
            assert not list(Path(env["TMPDIR"]).rglob("managed.json"))
            release.set()
            wait_until(lambda: 1 in state["finished"])
            assert client.process.stdout.read() == b""
            assert not (case / "cancelled.md").exists()
        finally:
            client.close()


def test_bridge_cli_cancel_releases_model_owned_by_actual_lmstudio_stdio_server(tmp_path):
    import signal
    case, source, env = case_environment(tmp_path)
    bridge = ROOT / '.agents/skills/fetch-document/scripts/ocr_cli_bridge.py'
    wrapper = tmp_path / 'bridge_lmstudio.py'
    wrapper.write_text(
        'import importlib.util,sys\nfrom pathlib import Path\n'
        f'spec=importlib.util.spec_from_file_location("bridge",{str(bridge)!r});m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)\n'
        f'm.PROJECT_ROOT=Path({str(tmp_path)!r})\n'
        f'primary=m.ProviderConfig("PaddleOCR-VL",m.PADDLE_PROVENANCE,(sys.executable,{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r}),10)\n'
        'm._load_provider_configs=lambda:(primary,primary)\nraise SystemExit(m.main())\n')
    with provider(delayed=True) as (endpoint, state, first, _, release):
        env['LMSTUDIO_OCR_BASE_URL'] = endpoint + '/v1'
        process = subprocess.Popen([sys.executable, str(wrapper), '--workspace-root', str(case),
                                    '--input-file', source.name, '--output-file', 'cancelled.md',
                                    '--file-type', 'pdf'], env=env, cwd=ROOT, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            assert first.wait(5)
            table = _process_table()
            owned = {process.pid}
            while children := {pid for pid, (parent, _, _) in table.items() if parent in owned} - owned:
                owned.update(children)
            assert len(owned) >= 3 and state['loads'] == 1
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=5)
            result = json.loads(stdout)
            assert process.returncode == 3, stderr
            assert result['error_code'] == 'request_cancelled' and len(result['attempts']) == 1
            assert not owned.intersection(_process_table())
            assert state['loads'] == state['unloads'] == 1 and not state['loaded']
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            release.set()
            wait_until(lambda: 1 in state['finished'])
            assert not (case / 'cancelled.md').exists()
        finally:
            terminate_process_tree(process.pid)
            process.wait(3)


def test_public_stdio_cancel_pending_load_response_recovers_exact_instance_and_restores(tmp_path):
    case, source, env = case_environment(tmp_path)
    hashes = {path: path.read_bytes() for path in (source, case / 'workflow_state.json')}
    with management_provider(hold_load=True) as (endpoint, state, events):
        client = ocr_client('lmstudio', endpoint, env, timeout=5)
        try:
            call(client, source, case / 'cancelled.md', case)
            assert events['loaded'].wait(5)
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == client.process.pid}
            assert workers
            for _ in range(2):
                client.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
            client.send({'id': 3, 'method': 'tools/list'})
            assert client.receive()['id'] == 3
            wait_until(lambda: not workers.intersection(_process_table()))
            assert state['unloads'] == 0 and not events['release_load'].is_set() and state['chats'] == 0
            events['release_load'].set()
            assert events['load_finished'].wait(2)
            wait_until(lambda: state['unloads'] == 1)
            assert state['instances'] == [] and state['unload_ids'] == ['owned-instance']
            assert client.receive(.15) is None and not (case / 'cancelled.md').exists()
            call(client, source, case / 'normal.md', case, request_id=4)
            assert not client.receive()['result'].get('isError')
            assert state['loads'] == state['unloads'] == 2 and state['instances'] == []
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            assert not list(Path(env['TMPDIR']).rglob('submitted-load.json'))
            assert hashes == {path: path.read_bytes() for path in hashes}
        finally:
            events['release_load'].set()
            client.close()


@pytest.mark.parametrize('failure', ['ambiguous', 'inventory'])
def test_pending_load_response_missing_at_deadline_never_guesses_any_instance(tmp_path, failure):
    case, source, env = case_environment(tmp_path)
    with management_provider(hold_load=True, ambiguous=failure == 'ambiguous') as (endpoint, state, events):
        client = ocr_client('lmstudio', endpoint, env, timeout=.5, recovery_timeout=5)
        try:
            call(client, source, case / 'cancelled.md', case)
            assert events['loaded'].wait(5)
            state['inventory_failure'] = failure == 'inventory'
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == client.process.pid}
            assert workers
            client.send({'id': 3, 'method': 'tools/list'})
            assert client.receive()['id'] == 3
            response = client.receive(2)
            assert response['id'] == 2 and response['result']['isError']
            wait_until(lambda: not workers.intersection(_process_table()))
            pending = list(Path(env['TMPDIR']).rglob('submitted-load.json'))
            assert len(pending) == 1
            journal_bytes = pending[0].read_bytes()
            events['release_load'].set()
            assert events['load_finished'].wait(2)
            assert client.receive(.15) is None and pending[0].read_bytes() == journal_bytes
            call(client, source, case / 'uncertain.md', case, request_id=4)
            response = client.receive()
            assert response['id'] == 4
            assert response['result'].get('isError', False) is (failure == 'inventory')
            assert state['unloads'] == 0 and state['chats'] == (1 if failure == 'ambiguous' else 0)
            assert state['instances'] == (['owned-instance', 'other-instance'] if failure == 'ambiguous' else ['owned-instance'])
            assert (case / 'uncertain.md').exists() is (failure == 'ambiguous')
            assert not (case / 'cancelled.md').exists()
            assert pending[0].read_bytes() == journal_bytes
        finally:
            events['release_load'].set()
            client.close()


def test_public_stdio_total_deadline_bounds_unload_then_explicit_same_server_restores(tmp_path):
    case, source, env = case_environment(tmp_path)
    with management_provider(hold_unload=True) as (endpoint, state, events):
        client = ocr_client('lmstudio', endpoint, env, timeout=.7, recovery_timeout=5)
        try:
            start = time.monotonic()
            call(client, source, case / 'late.md', case)
            assert events['unloading'].wait(5)
            client.send({'id': 3, 'method': 'tools/list'})
            assert client.receive()['id'] == 3
            response = client.receive(2)
            assert response['id'] == 2 and response['result']['isError']
            assert time.monotonic() - start < 1.2
            assert not events['release_unload'].is_set() and not (case / 'late.md').exists()
            markers = list(Path(env['TMPDIR']).rglob('managed.json'))
            assert len(markers) == 1
            marker_bytes = markers[0].read_bytes()
            events['release_unload'].set()
            assert events['unload_finished'].wait(2)
            assert client.receive(.15) is None and not (case / 'late.md').exists()
            assert markers[0].read_bytes() == marker_bytes  # no detached late state mutation
            call(client, source, case / 'normal.md', case, request_id=4)
            assert not client.receive()['result'].get('isError')
            assert state['loads'] == state['unloads'] == 2 and not state['instances']
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            assert [json.loads(line) for line in (Path(env['TMPDIR']) / 'request-budgets.jsonl').read_text().splitlines()] == [.7, 5]
        finally:
            events['release_unload'].set()
            client.close()


def test_public_stdio_fast_unload_completes_inside_same_point_seven_budget(tmp_path):
    case, source, env = case_environment(tmp_path)
    with management_provider() as (endpoint, state, _):
        client = ocr_client('lmstudio', endpoint, env, timeout=.7)
        try:
            call(client, source, case / 'normal.md', case)
            response = client.receive()
            assert not response['result'].get('isError')
            assert (case / 'normal.md').read_text() == 'PUBLIC OCR PAGE'
            assert state['loads'] == state['unloads'] == 1 and not state['instances']
        finally:
            client.close()


def test_exact_load_response_only_unloads_owned_id_and_preserves_other_instance(tmp_path):
    case, source, env = case_environment(tmp_path)
    with management_provider(ambiguous=True) as (endpoint, state, _):
        client = ocr_client('lmstudio', endpoint, env, timeout=5)
        try:
            call(client, source, case / 'normal.md', case)
            assert not client.receive()['result'].get('isError')
            assert state['instances'] == ['other-instance']
            assert state['unload_ids'] == ['owned-instance']
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
        finally:
            client.close()


def test_cancelled_own_pending_load_preserves_external_race_until_own_response(tmp_path):
    case, source, env = case_environment(tmp_path)
    with management_provider(hold_load=True, external_before_response=True) as (endpoint, state, events):
        client = ocr_client('lmstudio', endpoint, env, timeout=5)
        try:
            call(client, source, case / 'cancelled.md', case)
            assert events['loaded'].wait(5) and state['instances'] == ['other-instance']
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == client.process.pid}
            assert workers
            client.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
            client.send({'id': 3, 'method': 'tools/list'})
            assert client.receive()['id'] == 3
            wait_until(lambda: not workers.intersection(_process_table()))
            assert state['unload_ids'] == [] and not events['release_load'].is_set()
            events['release_load'].set()
            assert events['load_finished'].wait(2)
            wait_until(lambda: state['unloads'] == 1)
            assert state['unload_ids'] == ['owned-instance'] and state['instances'] == ['other-instance']
            assert not (case / 'cancelled.md').exists() and client.receive(.15) is None
            call(client, source, case / 'normal.md', case, request_id=4)
            assert not client.receive()['result'].get('isError')
            assert state['loads'] == state['unloads'] == 1 and state['instances'] == ['other-instance']
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            assert not list(Path(env['TMPDIR']).rglob('submitted-load.json'))
        finally:
            events['release_load'].set()
            client.close()


@pytest.mark.parametrize('complete_before_b', [False, True])
def test_distinct_stdio_restores_completed_exact_unload_with_a_idle(tmp_path, complete_before_b):
    case, source, env = case_environment(tmp_path)
    with management_provider(hold_unload=True) as (endpoint, state, events):
        a = ocr_client('lmstudio', endpoint, env, timeout=.7, recovery_timeout=5)
        b = ocr_client('lmstudio', endpoint, env, timeout=1)
        try:
            call(a, source, case / 'expired-a.md', case)
            assert events['unloading'].wait(5)
            response = a.receive(2)
            assert response['id'] == 2 and response['result']['isError']
            a.send({'id': 3, 'method': 'tools/list'})
            assert a.receive()['id'] == 3 and a.process.poll() is None
            if not complete_before_b:
                call(b, source, case / 'unfinished-b.md', case)
                blocked = b.receive(2)
                assert blocked['id'] == 2 and blocked['result']['isError']
                assert state['loads'] == 1 and state['unloads'] == 0 and state['chats'] == 1
                assert state['instances'] == ['owned-instance'] and not (case / 'unfinished-b.md').exists()
            events['release_unload'].set()
            assert events['unload_finished'].wait(2) and not state['instances']
            started = time.monotonic()
            call(b, source, case / 'normal-b.md', case, request_id=4)
            normal_b = b.receive(2)
            assert normal_b['id'] == 4 and not normal_b['result'].get('isError')
            assert time.monotonic() - started < 1.3
            assert state['loads'] == state['unloads'] == 2 and not state['instances']
            assert a.process.poll() is None and not (case / 'expired-a.md').exists()
            call(a, source, case / 'normal-a.md', case, request_id=4)
            assert not a.receive()['result'].get('isError')
            assert state['loads'] == state['unloads'] == 3 and not state['instances']
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
            assert not list(Path(env['TMPDIR']).rglob('retired-*.json'))
        finally:
            events['release_unload'].set()
            b.close()
            a.close()


def test_cancelled_pending_load_keeps_real_response_owned_while_b_guardian_joins(tmp_path):
    case, source, env = case_environment(tmp_path)
    entered, released = case / 'b-entered', case / 'b-released'
    wrapper = tmp_path / 'held_b_guardian.py'
    wrapper.write_text(
        'import asyncio,importlib.util,sys,time\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'import mcp_ocr_lifecycle as lifecycle\noriginal=lifecycle.ModelLease.__enter__\n'
        'def enter(self):\n result=original(self)\n'
        ' if self.ensure is None:\n'
        f'  Path({str(entered)!r}).write_text("1")\n'
        f'  while not Path({str(released)!r}).exists(): time.sleep(.01)\n'
        ' return result\n'
        'lifecycle.ModelLease.__enter__=enter\n'
        f'spec=importlib.util.spec_from_file_location("ocr",{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
        'asyncio.run(m._main())\n')
    with management_provider(hold_load=True) as (endpoint, state, events):
        a = ocr_client('lmstudio', endpoint, env, timeout=5)
        benv = dict(env, LMSTUDIO_OCR_BASE_URL=endpoint + '/v1', LMSTUDIO_OCR_DOCUMENT_TIMEOUT='5')
        b = RPC([sys.executable, str(wrapper)], benv)
        try:
            call(a, source, case / 'cancelled-a.md', case)
            assert events['loaded'].wait(5)
            workers = {pid for pid, (parent, _, _) in _process_table().items() if parent == a.process.pid}
            assert workers
            a.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
            a.send({'id': 3, 'method': 'tools/list'})
            assert a.receive()['id'] == 3
            wait_until(lambda: not workers.intersection(_process_table()))
            call(b, source, case / 'normal-b.md', case)
            wait_until(entered.exists)
            events['release_load'].set()
            assert events['load_finished'].wait(2)
            wait_until(lambda: not list(Path(env['TMPDIR']).rglob('submitted-load.json')))
            assert state['unloads'] == 0  # B's live lease protects the proven owned instance
            released.write_text('1')
            assert not b.receive()['result'].get('isError')
            assert state['loads'] == state['unloads'] == 1 and not state['instances']
            assert a.receive(.15) is None and not (case / 'cancelled-a.md').exists()
            assert not list(Path(env['TMPDIR']).rglob('managed.json'))
        finally:
            released.write_text('1')
            events['release_load'].set()
            b.close()
            a.close()


def test_public_stdio_guardian_registry_wait_uses_point_fifteen_absolute_budget(tmp_path):
    import fcntl
    case, source, env = case_environment(tmp_path)
    with provider() as (endpoint, state, _, _, _):
        key = hashlib.sha256((endpoint + '/v1\0paddleocr-vl-1.6-mlx').encode()).hexdigest()
        directory = Path(env['TMPDIR']) / 'patent-lmstudio-leases' / key
        directory.mkdir(parents=True)
        with (directory / 'registry.lock').open('a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            client = ocr_client('lmstudio', endpoint, env, timeout=.15)
            try:
                start = time.monotonic()
                call(client, source, case / 'locked.md', case)
                client.send({'id': 3, 'method': 'tools/list'})
                assert client.receive()['id'] == 3
                response = client.receive()
                assert response['id'] == 2 and response['result']['isError']
                assert time.monotonic() - start < .65
                assert state['loads'] == state['chats'] == 0 and not (case / 'locked.md').exists()
            finally:
                client.close()


@pytest.mark.parametrize('stop', ['deadline', 'cancel'])
def test_public_stdio_slow_private_writer_is_terminated_and_never_late_publishes(tmp_path, stop):
    case, source, env = case_environment(tmp_path)
    started, released, ended = [case / name for name in ('stage-started', 'stage-released', 'stage-ended')]
    wrapper = tmp_path / 'slow_stage_stdio.py'
    wrapper.write_text(
        'import asyncio,importlib.util,os,sys,time\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'import mcp_ocr_lifecycle as lifecycle\noriginal=lifecycle.stage_text\n'
        'def stage(*args,**kwargs):\n staged=original(*args,**kwargs)\n'
        f' Path({str(started)!r}).write_text(str(os.getpid()))\n'
        f' while not Path({str(released)!r}).exists(): time.sleep(.01)\n'
        f' Path({str(ended)!r}).write_text("1")\n return staged\n'
        'lifecycle.stage_text=stage\n'
        f'spec=importlib.util.spec_from_file_location("ocr",{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
        'asyncio.run(m._main())\n')
    with provider() as (endpoint, _, _, _, _):
        env['LMSTUDIO_OCR_BASE_URL'] = endpoint + '/v1'
        env['LMSTUDIO_OCR_DOCUMENT_TIMEOUT'] = '.7' if stop == 'deadline' else '5'
        client = RPC([sys.executable, str(wrapper)], env)
        try:
            began = time.monotonic()
            call(client, source, case / 'late.md', case)
            wait_until(started.exists)
            assert not (case / 'late.md').exists()
            if stop == 'cancel':
                client.send({'method': 'notifications/cancelled', 'params': {'requestId': 2}})
            client.send({'id': 3, 'method': 'tools/list'})
            assert client.receive()['id'] == 3
            assert not ended.exists() and not (case / 'late.md').exists()
            if stop == 'deadline':
                response = client.receive()
                assert response['id'] == 2 and response['result']['isError']
                assert time.monotonic() - began < 1.3
            else:
                wait_until(lambda: int(started.read_text()) not in _process_table())
                assert client.receive(.15) is None
            assert int(started.read_text()) not in _process_table()
            released.write_text('1')
            time.sleep(.05)
            assert not ended.exists()
            assert not (case / 'late.md').exists()
            assert not list(case.glob('.deepseek-ocr-*.tmp'))
        finally:
            released.write_text('1')
            client.close()


@pytest.mark.parametrize('replace_inode', [False, True])
def test_publication_gate_rollback_removes_only_this_invocations_inode(tmp_path, replace_inode):
    from mcp_workspace import atomic_write_text
    output = tmp_path / 'output.md'
    def expired():
        if replace_inode:
            output.unlink()
            output.write_text('OTHER INODE')
        raise TimeoutError('expired at publication judgement')
    with pytest.raises(TimeoutError):
        atomic_write_text(output, 'OWNED CONTENT', after_publish=expired)
    if replace_inode:
        assert output.read_text() == 'OTHER INODE'
    else:
        assert not output.exists()
    assert not list(tmp_path.glob('.mcp-*.tmp'))


def test_cancel_while_request_cleanup_is_pending_never_publishes_candidate(tmp_path):
    case, source, env = case_environment(tmp_path)
    started, released, ended = [case / name for name in ('cleanup-started', 'cleanup-released', 'cleanup-ended')]
    wrapper = tmp_path / 'ocr_cleanup_stdio.py'
    wrapper.write_text(
        'import asyncio,importlib.util,sys,time\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(ROOT / "mcp_servers_mac")!r})\n'
        'import mcp_ocr_lifecycle as lifecycle\noriginal=lifecycle.terminate_process_tree\n'
        'def cleanup(pid):\n'
        f' Path({str(started)!r}).write_text("1")\n'
        f' while not Path({str(released)!r}).exists(): time.sleep(.01)\n'
        f' original(pid);Path({str(ended)!r}).write_text("1")\n'
        'lifecycle.terminate_process_tree=cleanup\n'
        f'spec=importlib.util.spec_from_file_location("ocr",{str(ROOT / "mcp_servers_mac/deepseek_ocr_lmstudio/main.py")!r});m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n'
        'asyncio.run(m._main())\n')
    with provider() as (endpoint, _, _, _, _):
        env['LMSTUDIO_OCR_BASE_URL'] = endpoint + '/v1'
        client = RPC([sys.executable, str(wrapper)], env)
        output = case / 'cancelled.md'
        try:
            call(client, source, output, case)
            stop = time.monotonic() + 5
            while not started.exists() and time.monotonic() < stop:
                time.sleep(0.01)
            assert started.exists() and not output.exists()
            client.send({'method':'notifications/cancelled','params':{'requestId':2}})
            client.send({'id':3,'method':'tools/list'})
            assert client.receive()['id'] == 3
            assert not ended.exists()
            released.write_text('1')
            stop = time.monotonic() + 3
            while not ended.exists() and time.monotonic() < stop:
                time.sleep(0.01)
            assert ended.exists()
            assert client.receive(0.2) is None
            assert not output.exists()
            call(client, source, case / 'normal.md', case, request_id=4)
            response = client.receive()
            assert response['id'] == 4 and not response['result'].get('isError')
            assert (case / 'normal.md').read_text() == 'PUBLIC OCR PAGE'
        finally:
            released.write_text('1')
            client.close()
