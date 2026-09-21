import importlib.util
import json
import os
from pathlib import Path
from unittest import mock

import httpx
import pytest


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


@pytest.mark.parametrize(
    ("tool_name", "arguments", "http_method"),
    [
        ("search_papers", {}, "post"),
        ("search_papers", {"capture": None}, "post"),
        ("search_papers", {"query": "  ", "size": 20}, "post"),
        ("search_papers", {"topic_high": [[], [" "]]}, "post"),
        ("search_papers", {"offset": 20, "force_year_sort": True}, "post"),
        ("search_papers_pro", {}, "get"),
        ("search_papers_pro", {"keyword": "\t", "page": 1}, "get"),
        ("search_papers_pro", {"order": "year", "size": 10}, "get"),
        ("search_papers_pro", {"unexpected": "value"}, "get"),
    ],
)
def test_empty_or_non_query_search_is_rejected_before_provider(
    tool_name: str, arguments: dict, http_method: str
):
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    provider = mock.Mock(side_effect=AssertionError("provider called for empty search"))
    with mock.patch.dict(os.environ, {"AMINER_API_KEY": "unit-test-token"}, clear=False), mock.patch.object(
        AMINER.httpx, http_method, new=provider
    ):
        response = AMINER.handle_request(request)

    assert response["result"]["isError"] is True
    message = response["result"]["content"][0]["text"]
    assert "search criterion" in message
    error = json.loads(message)
    assert error["error_code"] == "AMINER_EMPTY_SEARCH_CRITERIA"
    assert error["failure_origin"] == "local_validation"
    assert error["provider_calls_used"] == 0
    provider.assert_not_called()


def test_search_tool_schema_requires_a_query_field():
    response = AMINER._handle_request({"id": 1, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}

    qa_schema = tools["search_papers"]["inputSchema"]
    assert {item["required"][0] for item in qa_schema["anyOf"]} == {
        "query",
        "topic_high",
        "topic_middle",
        "topic_low",
        "title",
        "year",
        "author_terms",
        "org_terms",
    }
    pro_schema = tools["search_papers_pro"]["inputSchema"]
    assert {item["required"][0] for item in pro_schema["anyOf"]} == {
        "title",
        "keyword",
        "abstract",
        "author",
        "org",
        "venue",
    }


@pytest.mark.parametrize(
    ("tool_name", "arguments", "http_method", "url"),
    [
        (
            "search_papers",
            {"query": "data lineage"},
            "post",
            AMINER.API_URL,
        ),
        (
            "search_papers_pro",
            {"keyword": "data lineage"},
            "get",
            AMINER.SEARCH_PRO_API_URL,
        ),
        (
            "search_papers",
            {"topic_middle": [["XML rules"], ["PDF tables"]]},
            "post",
            AMINER.API_URL,
        ),
        (
            "search_papers",
            {"year": [2020, 2021]},
            "post",
            AMINER.API_URL,
        ),
    ],
)
def test_nonempty_search_query_keeps_provider_request(
    tool_name: str, arguments: dict, http_method: str, url: str
):
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    provider_response = httpx.Response(
        200,
        json={"data": []},
        request=httpx.Request(http_method.upper(), url),
    )
    with mock.patch.dict(os.environ, {"AMINER_API_KEY": "unit-test-token"}, clear=False), mock.patch.object(
        AMINER.httpx, http_method, return_value=provider_response
    ) as provider:
        response = AMINER.handle_request(request)

    assert "isError" not in response["result"]
    provider.assert_called_once()


def test_topic_payload_keeps_flat_lists_as_one_or_group_and_accepts_nested_and_groups():
    flat = AMINER._build_search_papers_payload(topic_high=["data lineage", "data provenance"])
    assert json.loads(flat["topic_high"]) == [["data lineage", "data provenance"]]

    nested = AMINER._build_search_papers_payload(
        topic_high=[["data lineage", "data provenance"], ["Bayesian network"]]
    )
    assert json.loads(nested["topic_high"]) == [
        ["data lineage", "data provenance"],
        ["Bayesian network"],
    ]


def test_topic_middle_and_low_are_encoded_without_high():
    payload = AMINER._build_search_papers_payload(
        topic_middle=["data lineage"],
        topic_low=[["Bayesian network"], ["uncertainty"]],
    )
    assert payload["use_topic"] is True
    assert json.loads(payload["topic_middle"]) == [["data lineage"]]
    assert json.loads(payload["topic_low"]) == [["Bayesian network"], ["uncertainty"]]


def test_search_papers_schema_exposes_flat_and_nested_topic_forms():
    response = AMINER._handle_request({"id": 1, "method": "tools/list"})
    tool = next(item for item in response["result"]["tools"] if item["name"] == "search_papers")
    properties = tool["inputSchema"]["properties"]
    for field in ("topic_high", "topic_middle", "topic_low"):
        variants = properties[field]["anyOf"]
        assert variants[0]["items"] == {"type": "string"}
        assert variants[1]["items"]["items"] == {"type": "string"}
        assert "legacy OR" in properties[field]["description"]
        assert "inner OR and outer AND" in properties[field]["description"]


def test_query_takes_precedence_over_all_topic_groups():
    payload = AMINER._build_search_papers_payload(
        query="data lineage",
        topic_high=[["should be ignored"]],
        topic_middle=[["should be ignored"]],
        topic_low=[["should be ignored"]],
    )
    assert payload["query"] == "data lineage"
    assert all(field not in payload for field in ("topic_high", "topic_middle", "topic_low"))


def test_dispatch_passes_nested_topic_groups_to_search_papers():
    request = {
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "search_papers",
            "arguments": {
                "topic_high": [["data lineage"], ["Bayesian network"]],
                "topic_middle": ["provenance"],
                "topic_low": [["uncertainty"]],
            },
        },
    }
    with mock.patch.object(AMINER, "search_papers", return_value={"data": []}) as search:
        AMINER._handle_request(request)
    assert search.call_args.kwargs["topic_high"] == [["data lineage"], ["Bayesian network"]]
    assert search.call_args.kwargs["topic_middle"] == ["provenance"]
    assert search.call_args.kwargs["topic_low"] == [["uncertainty"]]
