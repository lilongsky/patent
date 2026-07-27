import importlib.util
import json
import os
from pathlib import Path
import unittest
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


def test_structured_topic_search_preserves_or_and_groups_and_filters():
    api_response = mock.Mock()
    api_response.json.return_value = {"data": []}
    with (
        mock.patch.dict(os.environ, {"AMINER_API_KEY": "test-token"}, clear=False),
        mock.patch.object(AMINER.httpx, "post", return_value=api_response) as post,
    ):
        result = AMINER.search_papers(
            topic_high=[["phase change", "PCM"], ["thermal storage"]],
            topic_middle=["latent heat"],
            n_citation_flag=True,
            author_id=["author-1"],
            org_id=["org-1"],
            venue_ids=["venue-1"],
            size=200,
            offset=20000,
        )

    assert result == {"data": []}
    payload = post.call_args.kwargs["json"]
    assert json.loads(payload["topic_high"]) == [
        ["phase change", "PCM"],
        ["thermal storage"],
    ]
    assert json.loads(payload["topic_middle"]) == [["latent heat"]]
    assert payload["n_citation_flag"] is True
    assert payload["author_id"] == ["author-1"]
    assert payload["org_id"] == ["org-1"]
    assert payload["venue_ids"] == ["venue-1"]
    assert payload["size"] == 100
    assert payload["offset"] == 10000


def test_tools_call_passes_all_qa_search_filters():
    request = {
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "search_papers",
            "arguments": {
                "doi": "10.1000/test",
                "n_citation_flag": True,
                "author_id": ["author-1"],
                "org_id": ["org-1"],
                "venue_ids": ["venue-1"],
            },
        },
    }
    with mock.patch.object(AMINER, "search_papers", return_value={"data": []}) as search:
        AMINER.handle_request(request)

    arguments = search.call_args.kwargs
    assert arguments["doi"] == "10.1000/test"
    assert arguments["n_citation_flag"] is True
    assert arguments["author_id"] == ["author-1"]
    assert arguments["org_id"] == ["org-1"]
    assert arguments["venue_ids"] == ["venue-1"]


def test_invalid_topic_groups_are_reported_as_tool_errors():
    request = {
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "search_papers",
            "arguments": {"topic_high": [["valid"], "mixed"]},
        },
    }
    with mock.patch.dict(os.environ, {"AMINER_API_KEY": "test-token"}, clear=False):
        response = AMINER.handle_request(request)
    assert response["result"]["isError"] is True


def test_paper_references_and_venue_search_use_documented_endpoints():
    api_response = mock.Mock()
    api_response.json.return_value = {"data": []}
    with (
        mock.patch.dict(os.environ, {"AMINER_API_KEY": "test-token"}, clear=False),
        mock.patch.object(AMINER.httpx, "get", return_value=api_response) as get,
    ):
        AMINER.get_paper_references("paper-1")
    assert get.call_args.args[0] == AMINER.PAPER_RELATION_API_URL
    assert get.call_args.kwargs["params"] == {"id": "paper-1"}

    with (
        mock.patch.dict(os.environ, {"AMINER_API_KEY": "test-token"}, clear=False),
        mock.patch.object(AMINER.httpx, "post", return_value=api_response) as post,
    ):
        AMINER.search_venues("Nature")
    assert post.call_args.args[0] == AMINER.VENUE_SEARCH_API_URL
    assert post.call_args.kwargs["json"] == {"name": "Nature"}


def test_tools_list_exposes_citation_and_venue_retrieval():
    response = AMINER.handle_request({"id": 4, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    assert {"get_paper_references", "search_venues"} <= tools.keys()
    properties = tools["search_papers"]["inputSchema"]["properties"]
    assert {"doi", "n_citation_flag", "author_id", "org_id", "venue_ids"} <= properties.keys()
    assert "oneOf" in properties["topic_high"]


def load_tests(loader, tests, pattern):
    functions = [
        value
        for name, value in globals().items()
        if name.startswith("test_") and callable(value)
    ]
    return unittest.TestSuite(unittest.FunctionTestCase(function) for function in functions)
