import importlib.util
import os
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).parents[1] / "mcp_servers_mac" / "aminer_mcp" / "main.py"
SPEC = importlib.util.spec_from_file_location("aminer_mcp", MODULE_PATH)
AMINER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(AMINER)


def test_tool_response_marks_api_error():
    response = AMINER.tool_response(1, {"error": "token missing"})
    assert response["result"]["isError"] is True


def test_tool_response_keeps_success_as_normal_content():
    response = AMINER.tool_response(1, {"data": []})
    assert "isError" not in response["result"]


def test_missing_token_is_an_mcp_tool_error():
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_papers", "arguments": {"query": "test"}},
    }
    with mock.patch.dict(os.environ, {"AMINER_API_KEY": "", "AMINER_TOKEN": ""}, clear=False):
        response = AMINER.handle_request(request)
    assert response["result"]["isError"] is True
