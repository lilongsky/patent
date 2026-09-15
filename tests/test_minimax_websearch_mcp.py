from __future__ import annotations

import io
import json
import os
import socket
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
