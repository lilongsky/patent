from __future__ import annotations

import io
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path

import pytest

import mcp_servers_mac.minimax_websearch.main as minimax


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self.status = status
        self.headers = {}
        self._payload = payload

    def read(self):
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")


def opener_for(payload, status: int = 200):
    calls = []

    def opener(request, timeout):
        calls.append((request, timeout))
        return FakeResponse(payload, status=status)

    opener.calls = calls
    return opener


def success_payload(*, organic=None):
    if organic is None:
        organic = [
            {
                "title": "Public result",
                "link": "https://example.test/source",
                "snippet": "A public summary",
                "date": "2026-09-01",
                "provider_rank": 1,
            }
        ]
    return {"base_resp": {"status_code": 0, "status_msg": "success"}, "organic": organic}


def configure(monkeypatch, key="unit-test-key"):
    monkeypatch.setenv("MINIMAX_API_KEY", key)
    monkeypatch.setenv("MINIMAX_API_HOST", "https://api.minimax.cn")
    monkeypatch.setenv("MINIMAX_WEBSEARCH_TIMEOUT", "7")


def valid_case_root(tmp_path: Path):
    caller = tmp_path / "caller"
    case = caller / "workspace" / "case"
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    return caller, case


def test_tools_list_exposes_only_minimax_web_search():
    response = minimax.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = response["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["web_search"]
    assert tools[0]["inputSchema"]["required"] == ["query"]
    assert "understand_image" not in json.dumps(response)


def test_initialize_and_notifications_follow_stdio_mcp_contract():
    initialized = minimax.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }
    )
    assert initialized["result"]["serverInfo"]["name"] == "minimax"
    assert minimax.handle_request(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    ) is None


def test_success_normalizes_public_fields_and_preserves_raw(monkeypatch):
    configure(monkeypatch)
    opener = opener_for(success_payload())
    result = minimax.web_search("  public query  ", opener=opener)
    assert result["provider_status"] == "success"
    assert result["status"] == "completed"
    assert result["outcome"] == "accepted"
    assert result["query"] == "public query"
    assert result["query_id"] == result["query_sha256"]
    assert result["organic"] == [
        {
            "title": "Public result",
            "url": "https://example.test/source",
            "snippet": "A public summary",
            "published_at": "2026-09-01",
        }
    ]
    assert result["provider_raw"]["organic"][0]["link"] == "https://example.test/source"
    request = opener.calls[0][0]
    assert json.loads(request.data) == {"q": "public query"}
    assert request.get_header("Authorization") == "Bearer unit-test-key"
    assert opener.calls[0][1] == 7.0


def test_empty_provider_organic_is_typed_zero_result(monkeypatch):
    configure(monkeypatch)
    result = minimax.web_search("query", opener=opener_for(success_payload(organic=[])))
    assert result["provider_status"] == "success"
    assert result["status"] == "completed"
    assert result["outcome"] == "zero_results"
    assert result["organic"] == []


def test_provider_error_is_not_zero_result_and_preserves_raw(monkeypatch, tmp_path):
    configure(monkeypatch, key="secret-provider-key")
    payload = {
        "base_resp": {"status_code": 1004, "status_msg": "login fail"},
        "organic": [],
    }
    result = minimax.web_search("query", opener=opener_for(payload))
    assert result["provider_status"] == "error"
    assert result["status"] == "failed"
    assert result["outcome"] == "provider_failure"
    assert result["organic"] == []
    assert result["provider_raw"]["base_resp"]["status_code"] == 1004
    assert "secret-provider-key" not in json.dumps(result)


def test_http_error_is_typed_provider_failure_with_body(monkeypatch):
    configure(monkeypatch)

    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            429,
            "rate limited",
            {},
            io.BytesIO(b'{"base_resp":{"status_code":429,"status_msg":"rate limited"}}'),
        )

    result = minimax.web_search("query", opener=opener)
    assert result["outcome"] == "provider_failure"
    assert result["provider_raw"]["http_status"] == 429
    assert result["provider_raw"]["body"]["base_resp"]["status_code"] == 429


@pytest.mark.parametrize(
    "exception, outcome",
    [
        (urllib.error.URLError("DNS unavailable"), "transport_failure"),
        (socket.timeout("timed out"), "transport_failure"),
    ],
)
def test_transport_errors_are_typed_and_not_zero_result(monkeypatch, exception, outcome):
    configure(monkeypatch)

    def opener(request, timeout):
        raise exception

    result = minimax.web_search("query", opener=opener)
    assert result["provider_status"] == "error"
    assert result["status"] == "failed"
    assert result["outcome"] == outcome
    assert result["organic"] == []


def test_malformed_nonempty_organic_is_service_failure(monkeypatch):
    configure(monkeypatch)
    malformed = success_payload(organic=[{"title": "missing URL", "snippet": "x"}])
    result = minimax.web_search("query", opener=opener_for(malformed))
    assert result["provider_status"] == "error"
    assert result["status"] == "failed"
    assert result["outcome"] == "service_failure"
    assert result["organic"] == []


def test_empty_snippet_is_preserved_as_string(monkeypatch):
    configure(monkeypatch)
    payload = success_payload(
        organic=[{"title": "No abstract", "link": "http://example.test/a"}]
    )
    result = minimax.web_search("query", opener=opener_for(payload))
    assert result["outcome"] == "accepted"
    assert result["organic"][0]["snippet"] == ""
    assert result["organic"][0]["url"].startswith("http://")


def test_receipt_is_written_once_and_returns_task_relative_pointer(monkeypatch, tmp_path):
    configure(monkeypatch)
    caller, case = valid_case_root(tmp_path)
    monkeypatch.setenv("MCP_CALLER_WORKSPACE_ROOT", str(caller))
    output = case / "attempts" / "attempt_001" / "evidence" / "q1.json"
    output.parent.mkdir(parents=True)
    opener = opener_for(success_payload())
    result = minimax.web_search(
        "query",
        workspace_root=str(case),
        output_file=str(output),
        opener=opener,
    )
    assert result["receipt_file"] == "attempts/attempt_001/evidence/q1.json"
    assert result["receipt_sha256"]
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert receipt["outcome"] == "accepted"
    assert receipt["tool"] == "mcp__minimax__web_search"
    assert receipt["provider_raw"]["organic"][0]["link"] == "https://example.test/source"
    assert os.stat(output).st_nlink == 1
    second = minimax.web_search(
        "query",
        workspace_root=str(case),
        output_file=str(output),
        opener=opener,
    )
    assert second["outcome"] == "service_failure"
    assert len(opener.calls) == 1


def test_stdio_tools_call_returns_mcp_tool_error_for_provider_failure(monkeypatch):
    configure(monkeypatch)
    minimax._OPEN_URL = opener_for(
        {"base_resp": {"status_code": 1004, "status_msg": "login fail"}, "organic": []}
    )
    response = minimax.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "web_search", "arguments": {"query": "query"}},
        }
    )
    assert response["result"]["isError"] is True
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["outcome"] == "provider_failure"
    minimax._OPEN_URL = minimax.urllib.request.urlopen


def test_stdio_survives_truncated_http_response_and_writes_typed_receipts(tmp_path):
    """Exercise the real urllib + stdio path across a truncated response.

    Before the HTTPException handling fix, the first call escaped with
    ``http.client.IncompleteRead`` and terminated the adapter process.  The
    server deliberately sends a shorter body than Content-Length for call one;
    call two must still reach the same process and return a normal result.
    """

    class TruncatingHandler(http.server.BaseHTTPRequestHandler):
        request_count = 0

        def log_message(self, *_args):
            return

        def do_POST(self):
            type(self).request_count += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if type(self).request_count == 1:
                partial = b'{"base_resp":'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(partial)
                self.wfile.flush()
                self.close_connection = True
                return
            body = json.dumps(
                {
                    "base_resp": {"status_code": 0, "status_msg": "success"},
                    "organic": [{
                        "title": "Local recovery result",
                        "link": "https://example.test/recovered",
                        "snippet": "A result after a truncated response.",
                        "date": "2026-09-01",
                    }],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TruncatingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    caller = tmp_path / "caller"
    case = caller / "workspace" / "case"
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    q1 = case / "attempts" / "web_search" / "attempt_001" / "evidence" / "q1.json"
    q2 = case / "attempts" / "web_search" / "attempt_001" / "evidence" / "q2.json"
    q1.parent.mkdir(parents=True)
    secret = "local-regression-secret"
    environment = os.environ.copy()
    environment.update(
        {
            "MINIMAX_API_KEY": secret,
            "MINIMAX_API_HOST": f"http://127.0.0.1:{server.server_port}",
            "MINIMAX_WEBSEARCH_TIMEOUT": "5",
            "MCP_CALLER_WORKSPACE_ROOT": str(caller),
        }
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "web_search",
                "arguments": {"query": "truncated response", "workspace_root": str(case), "output_file": str(q1)},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "web_search",
                "arguments": {"query": "recovery response", "workspace_root": str(case), "output_file": str(q2)},
            },
        },
    ]
    process = subprocess.Popen(
        [
            os.fspath(sys.executable),
            os.fspath(Path(__file__).parents[1] / "mcp_servers_mac/minimax_websearch/main.py"),
        ],
        cwd=Path(__file__).parents[1],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = process.communicate(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in requests) + "\n",
            timeout=10,
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert process.returncode == 0
    assert TruncatingHandler.request_count == 2
    assert secret not in stdout
    assert secret not in stderr
    responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    assert [response["id"] for response in responses] == [1, 2, 3, 4]
    first_payload = json.loads(responses[2]["result"]["content"][0]["text"])
    second_payload = json.loads(responses[3]["result"]["content"][0]["text"])
    assert responses[2]["result"]["isError"] is True
    assert first_payload["provider_status"] == "error"
    assert first_payload["status"] == "failed"
    assert first_payload["outcome"] == "transport_failure"
    assert second_payload["provider_status"] == "success"
    assert second_payload["status"] == "completed"
    assert second_payload["outcome"] == "accepted"
    first_receipt = json.loads(q1.read_text(encoding="utf-8"))
    second_receipt = json.loads(q2.read_text(encoding="utf-8"))
    assert secret not in q1.read_text(encoding="utf-8")
    assert secret not in q2.read_text(encoding="utf-8")
    assert first_receipt["outcome"] == "transport_failure"
    assert first_receipt["organic"] == []
    assert second_receipt["outcome"] == "accepted"
    assert second_receipt["organic"][0]["url"] == "https://example.test/recovered"


def test_missing_key_public_stdio_is_service_failure_without_any_provider_request(tmp_path):
    from test_mcp_ocr_lifecycle_stdio import RPC
    caller, case = valid_case_root(tmp_path)
    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            requests.append(self.path)
            self.send_error(500)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    env = {k:v for k,v in os.environ.items() if k in {'PATH','LANG'}}
    env.update(MINIMAX_API_HOST=f'http://127.0.0.1:{server.server_port}', MCP_CALLER_WORKSPACE_ROOT=str(caller))
    script = Path(__file__).resolve().parents[1] / 'mcp_servers_mac/minimax_websearch/main.py'
    client = RPC([sys.executable, str(script)], env)
    output = case / 'receipt.json'
    before = (case / 'workflow_state.json').read_bytes()
    try:
        client.send({'id':2, 'method':'tools/call', 'params':{'name':'web_search', 'arguments':{
            'query':'missing key', 'workspace_root':str(case), 'output_file':str(output)}}})
        response = client.receive()
        assert response['result']['isError']
        summary = json.loads(response['result']['content'][0]['text'])
        assert summary['status'] == 'failed' and summary['outcome'] == 'service_failure'
        receipt = json.loads(output.read_text())
        assert receipt['provider_status'] == 'error' and receipt['outcome'] == 'service_failure'
        assert 'MINIMAX_API_KEY is required' in receipt['error']
        assert requests == []
        assert (case / 'workflow_state.json').read_bytes() == before
        client.send({'id':3, 'method':'tools/list'})
        assert client.receive()['id'] == 3
    finally:
        client.close(); server.shutdown(); server.server_close(); thread.join(2)
