import importlib.util
import json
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
