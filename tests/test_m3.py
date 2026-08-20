import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli, runner  # noqa: E402
from patent_review.artifacts import sha256_file  # noqa: E402
from patent_review.config import RuntimeCandidate  # noqa: E402
from patent_review.db import current_selection  # noqa: E402
from patent_review.epo_mcp import (  # noqa: E402
    CONTRACT_PATHS,
    EpoMcpClient,
    EpoMcpError,
    PatentSourceError,
    contract_sha256,
    load_patent_contracts,
    load_patent_source,
    project_epo_abstract_candidates,
    project_epo_abstract_enrichment,
)
from patent_review.model_client import ModelTechnicalError  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    SafetyCircuitBreaker,
    _execution_routes,
    _invoke_candidate_model,
    _record_model_end,
    _record_model_start,
    _m3_prompt,
    M4_3_RUNTIME_OVERLAY,
    create_case_from_identifier,
    create_langchain_m3_agent,
    run_case,
)


CASE_ID = "CN115600578A"
APPLICATION_ID = "CN202211394832.7"
DOC_ID = "EP3416029A1"
COMPARE_DOC_ID = "US20220342884A1"
CLAIM = "1. 一种对象处理方法，包括：获取对象数据。"
TARGET_TEXT = f"""# 测试专利

Publication number: {CASE_ID}
Application number: {APPLICATION_ID}

## Abstract

用于测试的摘要。

## Description

这里是完整说明书。

## Claims

{CLAIM}
"""
CANDIDATE = {
    "doc_id": DOC_ID,
    "title": "Prior object processing",
    "abstract": "Obtaining and processing object data.",
    "publication_date": "20200102",
}


class NoopChatModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "noop"

    def bind_tools(self, _tools, **_kwargs):
        return self

    def _generate(self, _messages, stop=None, run_manager=None, **_kwargs):
        raise AssertionError("construction test must not call the model")


class ParallelToolsChatModel(BaseChatModel):
    _calls: int = PrivateAttr(default=0)
    _tool_results: list[str] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self):
        return "parallel-tools"

    def bind_tools(self, _tools, **_kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **_kwargs):
        self._calls += 1
        if self._calls == 1:
            message = AIMessage(content="", tool_calls=[
                {"name": "read_file", "args": {"relative_path": "one"}, "id": "one"},
                {"name": "epo_search", "args": {"query": "two"}, "id": "two"},
            ])
        else:
            self._tool_results = [
                item.content for item in messages if isinstance(item, ToolMessage)
            ]
            message = AIMessage(content="", tool_calls=[{
                "name": "SearchAgentResultSchema",
                "args": {"selected_doc_id": DOC_ID},
                "id": "result",
            }])
        return ChatResult(generations=[ChatGeneration(message=message)])


class ScreenDecisionChatModel(BaseChatModel):
    _calls: int = PrivateAttr(default=0)

    @property
    def _llm_type(self):
        return "screen-decision"

    def bind_tools(self, _tools, **_kwargs):
        return self

    def _generate(self, _messages, stop=None, run_manager=None, **_kwargs):
        self._calls += 1
        message = AIMessage(content="", tool_calls=[
            {
                "name": "read_file",
                "args": {"relative_path": "search.json"},
                "id": "read",
            }
        ] if self._calls == 1 else [{
            "name": "ScreenAgentResultSchema",
            "args": {"decision": "selected"},
            "id": "result",
        }])
        return ChatResult(generations=[ChatGeneration(message=message)])


class SchemaValidationSource(Exception):
    def __init__(self, field_path):
        self.field_path = field_path

    def errors(self, **_kwargs):
        return [{"loc": self.field_path}]


class SensitiveOutput:
    def __init__(self):
        self.stringification_calls = 0

    def __str__(self):
        self.stringification_calls += 1
        return "sensitive output"


class SchemaRepairGraph:
    def __init__(
        self,
        role,
        tools,
        *,
        schema_failures,
        response_overrides,
        missing_failures=0,
        missing_non_dict=False,
        missing_unserializable=False,
        artifact_read_failures=0,
        artifact_read_calls=1,
        artifact_read_path="invented-model-artifact",
        technical_error=None,
        technical_error_after_tools=None,
        fetch_until_success=False,
        barrier=None,
        partial_previous_compare_reads=None,
        repeat_partial_previous_compare_reads=False,
        skip_required_reads=(),
        trust_failure_after_path_error=False,
    ):
        self.role = role
        self.tools = tools
        self.schema_failures = schema_failures
        self.missing_failures = missing_failures
        self.missing_non_dict = missing_non_dict
        self.missing_unserializable = missing_unserializable
        self.artifact_read_failures = artifact_read_failures
        self.artifact_read_calls = artifact_read_calls
        self.artifact_read_path = artifact_read_path
        self.technical_error = technical_error
        self.technical_error_after_tools = technical_error_after_tools
        self.fetch_until_success = fetch_until_success
        self.response_overrides = response_overrides
        self.barrier = barrier
        self.partial_previous_compare_reads = partial_previous_compare_reads
        self.repeat_partial_previous_compare_reads = repeat_partial_previous_compare_reads
        self.skip_required_reads = set(skip_required_reads)
        self.trust_failure_after_path_error = trust_failure_after_path_error
        self.calls = 0
        self.messages = []
        self.missing_output = None
        self.read_paths = []

    def _callbacks(self, config):
        callbacks = [] if config is None else config.get("callbacks", [])
        run_id = uuid.uuid4()
        for callback in callbacks:
            callback.on_chat_model_start({}, [], run_id=run_id)
        return callbacks, run_id

    @staticmethod
    def _complete(callbacks, run_id):
        for callback in callbacks:
            callback.on_llm_end(None, run_id=run_id)

    @staticmethod
    def _fail(callbacks, run_id, error):
        for callback in callbacks:
            callback.on_llm_error(error, run_id=run_id)

    def _invalid_output(self):
        fields = {
            "search": ("selected_doc_id",),
            "screen": ("decision",),
            "fetch": ("doc_id",),
            "compare": ("feature_comparisons", 0, "conclusion"),
        }
        raw = f"raw-schema-output-{self.role}"
        return StructuredOutputValidationError(
            f"{self.role}-schema",
            SchemaValidationSource(fields[self.role]),
            AIMessage(content=raw, tool_calls=[{
                "name": f"{self.role}-schema",
                "args": {"raw": raw},
                "id": "invalid",
            }]),
        )

    def _missing_output(self):
        raw = f"raw-missing-output-{self.role}"
        if self.missing_unserializable:
            self.missing_output = SensitiveOutput()
            return self.missing_output
        return [raw] if self.missing_non_dict else {"messages": [raw]}

    def _read_file(self, path):
        self.read_paths.append(path)
        return self.tools[0](path)

    def _invalid_read(self):
        error = None
        for _ in range(self.artifact_read_calls):
            try:
                self._read_file(self.artifact_read_path)
            except Exception as value:
                error = value
        if error is None:
            raise AssertionError("invalid read_file call did not fail")
        raise error

    def _normal_result(self, message):
        if self.role == "search":
            if self.role not in self.skip_required_reads:
                feedback = message.get("validation_feedback")
                if (
                    isinstance(feedback, dict)
                    and feedback.get("error_code") == "required_artifact_read_missing"
                    and not self.repeat_partial_previous_compare_reads
                ):
                    for path in feedback["missing_paths"]:
                        self._read_file(path)
                else:
                    self._read_file(message["task_info_path"])
                    self._read_file(message["feature_path"])
                    evidence = message.get("previous_compare_evidence")
                    if isinstance(evidence, list):
                        if self.partial_previous_compare_reads is not None and (
                            "validation_feedback" not in message
                            or self.repeat_partial_previous_compare_reads
                        ):
                            evidence = evidence[:self.partial_previous_compare_reads]
                        for item in evidence:
                            self._read_file(item["artifact_path"])
                        self._read_file(message["previous_coverage_path"])
            receipt = self.tools[1]("ti=object")
            default = {"selected_doc_id": receipt["candidates"][0]["doc_id"]}
        elif self.role == "screen":
            if self.role not in self.skip_required_reads:
                if self.trust_failure_after_path_error and self.calls == 1:
                    try:
                        self._read_file(self.artifact_read_path)
                    except Exception:
                        pass
                self._read_file(message["search_path"])
            default = {"decision": "selected"}
        elif self.role == "fetch":
            if self.role not in self.skip_required_reads:
                self._read_file(message["screen_path"])
            sources = message.get("source_priority") or ["epo_fulltext"]
            if self.fetch_until_success:
                result = {"status": "failed"}
                for source in sources:
                    result = self.tools[1](source, message["doc_id"])
                    if result.get("status") in {"success", "fatal"}:
                        break
                if result.get("status") == "success":
                    default = self.tools[2](result["receipt_id"])
                elif result.get("status") == "fatal":
                    default = result
                else:
                    default = self.tools[3]("needs_input", "sources_exhausted")
            else:
                result = self.tools[1](
                    sources[min(self.calls - 1, len(sources) - 1)], message["doc_id"]
                )
                if result.get("status") == "success":
                    default = self.tools[2](result["receipt_id"])
                else:
                    default = self.tools[3]("needs_input", "sources_exhausted")
        else:
            if self.role not in self.skip_required_reads:
                for key, value in message["packet"]["inputs"].items():
                    paths = value if key == "previous_compares" else [value]
                    for path, _sha256 in paths:
                        self._read_file(path)
            default = {"feature_comparisons": [{
                "feature_id": "F1",
                "conclusion": "disclosed",
                "evidence": "Object data.",
            }]}
        override = self.response_overrides.get(self.role)
        return default if override is None else override(message)

    def invoke(self, payload, config=None):
        self.calls += 1
        message = json.loads(payload["messages"][0]["content"])
        self.messages.append(message)
        callbacks, run_id = self._callbacks(config)
        if self.technical_error is not None:
            error = ModelTechnicalError(self.technical_error)
            self._fail(callbacks, run_id, error)
            raise error
        if self.calls <= self.schema_failures:
            if self.barrier is not None:
                self.barrier.wait(timeout=10)
            self._complete(callbacks, run_id)
            raise self._invalid_output()
        if self.calls <= self.schema_failures + self.missing_failures:
            self._complete(callbacks, run_id)
            return self._missing_output()
        if self.calls <= (
            self.schema_failures + self.missing_failures + self.artifact_read_failures
        ):
            self._complete(callbacks, run_id)
            self._invalid_read()
        result = self._normal_result(message)
        if self.technical_error_after_tools is not None:
            error = ModelTechnicalError(self.technical_error_after_tools)
            self._fail(callbacks, run_id, error)
            raise error
        self._complete(callbacks, run_id)
        return {"structured_response": result}


FAKE_EPO_SCHEMAS = {
    "search_patents": {
        "type": "object",
        "required": ["keywords"],
        "properties": {"keywords": {"type": "string"}},
    },
    "get_patent_fulltext": {
        "type": "object",
        "required": ["doc_id"],
        "properties": {"doc_id": {"type": "string"}},
    },
    "get_patent_abstracts": {
        "type": "object",
        "additionalProperties": False,
        "required": ["publication_numbers", "output_file", "workspace_root"],
        "properties": {
            "publication_numbers": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string"},
                "description": "规范公开号数组；工具不在 schema 层限制总数，内部每100件分批。",
            },
            "output_file": {
                "type": "string",
                "description": "workspace_root 下、父目录已存在的绝对证据文件路径。",
            },
            "workspace_root": {
                "type": "string",
                "description": "绝对案件根；解析后必须位于 MCP_CALLER_WORKSPACE_ROOT 下，且相对路径的末尾前组件中包含 workspace（支持 workspace/<run>/<case> 和 caller/patent/workspace/<case>），并含普通非符号链接文件 workflow_state.json 或 workflow.sqlite。",
            },
        },
    },
    "get_usage_stats": {
        "type": "object",
        "additionalProperties": False,
        "required": ["time_range"],
        "properties": {
            "time_range": {
                "type": "string",
                "description": "时间范围，格式：单日 dd/mm/yyyy 或区间 dd/mm/yyyy~dd/mm/yyyy",
            },
        },
    },
}


def fake_patent_source(parent: Path, private: str = "private-client-secret"):
    root = parent / "source-patent"
    for index, relative in enumerate(CONTRACT_PATHS):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".toml"):
            path.write_text(
                f'name = "role-{index}"\n'
                f'developer_instructions = "contract-{index} {root}"\n',
                encoding="utf-8",
            )
        else:
            path.write_text(f"contract-{index} {root}\n", encoding="utf-8")
    binary = root / "mcp_servers_mac/epo-ops-mcp/epo-ops-mcp"
    binary.parent.mkdir(parents=True)
    schemas = json.dumps(FAKE_EPO_SCHEMAS, ensure_ascii=False)
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"schemas = json.loads({json.dumps(schemas)})\n"
        "for line in sys.stdin:\n"
        " request = json.loads(line)\n"
        " method = request['method']\n"
        " if method == 'initialize': result = {'protocolVersion': '2024-11-05'}\n"
        " elif method == 'tools/list': result = {'tools': ["
        "{'name': name, 'inputSchema': schema} for name, schema in schemas.items()]}\n"
        " elif request['params']['name'] == 'search_patents': value = {"
        "'total_results': 1, 'results': [{'id': 'EP3416029A1', "
        "'title': 'Prior object processing', 'abstract': 'Object data.', "
        "'publication_date': '20200102'}]}\n"
        " elif request['params']['name'] == 'get_patent_abstracts': value = {"
        "'provider': 'epo', 'tool': 'get_patent_abstracts', "
        "'input_count': len(request['params']['arguments']['publication_numbers']), "
        "'batch_count': (len(request['params']['arguments']['publication_numbers']) + 99) // 100, "
        "'saved_to': request['params']['arguments']['output_file']}\n"
        " elif request['params']['name'] == 'get_usage_stats': value = {"
        "'time_range': request['params']['arguments']['time_range'], 'total_bytes': 123, "
        "'total_mb': '0.00', 'total_messages': 2, 'entries_count': 1, "
        "'entries': [{'Timestamp': 1710000000, 'TotalResponseSize': 123, "
        "'MessageCount': 2, 'Service': 'published-data'}]}\n"
        " else: value = {'doc_id': request['params']['arguments']['doc_id'], "
        "'fulltext': '【说明书】\\nDescription.\\n【权利要求书】\\n1. Object data.'}\n"
        " if method == 'tools/call': result = {'content': [{"
        "'type': 'text', 'text': json.dumps(value)}]}\n"
        " print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    settings = root / ".codex/config.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        "[mcp_servers.epo]\n"
        'type = "stdio"\n'
        f"command = {json.dumps(str(binary))}\n"
        "args = []\n"
        "[mcp_servers.epo.env]\n"
        f"EPO_CLIENT_KEY = {json.dumps('test-client-key')}\n"
        f"EPO_CLIENT_SECRET = {json.dumps(private)}\n"
        f"PATENT_WORKSPACE_ROOT = {json.dumps(str(root))}\n",
        encoding="utf-8",
    )
    return root, settings


def formal_routes():
    providers = (
        ("primary", "openai_chat_completions"),
        ("fallback", "openai_responses"),
    )
    contracts = {
        "coordinator": ("deepseek_pro", "high"),
        "feature": ("deepseek_pro", "max"),
        "search": ("deepseek_pro", "high"),
        "screen": ("deepseek_pro", "max"),
        "fetch": ("deepseek_flash", "high"),
        "compare": ("deepseek_pro", "max"),
    }
    routes, runtime = {}, {}
    for role, (alias, effort) in contracts.items():
        config_sha256 = hashlib.sha256(f"formal-{role}".encode()).hexdigest()
        private = [
            RuntimeCandidate(
                provider=provider,
                protocol=protocol,
                model_alias=alias,
                model=f"{provider}-{alias}",
                kind="chat",
                tier="reasoning" if alias == "deepseek_pro" else "fast",
                reasoning_effort_requested=effort,
                reasoning_effort_applied=None,
                effort_mode="model_tier_only",
                capabilities=("text", "tool_calling", "structured_output"),
                transport=(
                    "langchain_openai_responses"
                    if protocol == "openai_responses"
                    else "langchain_openai_chat_completions"
                ),
                base_url="https://private.invalid/v1",
                api_key="test-private-key",
                store=False if protocol == "openai_responses" else None,
                supports_reasoning_effort=False,
                compatibility_error=None,
                config_sha256=config_sha256,
            )
            for provider, protocol in providers
        ]
        candidates = [{
            "provider": value.provider,
            "protocol": value.protocol,
            "model_alias": value.model_alias,
            "model": value.model,
            "kind": value.kind,
            "tier": value.tier,
            "reasoning_effort_requested": value.reasoning_effort_requested,
            "reasoning_effort_applied": value.reasoning_effort_applied,
            "effort_mode": value.effort_mode,
            "capabilities": list(value.capabilities),
            "transport": value.transport,
            "compatibility_error": value.compatibility_error,
        } for value in private]
        routes[role] = {
            "agent": role,
            "model_alias": alias,
            "reasoning_effort_requested": effort,
            "configured_provider_priority": [item[0] for item in providers],
            "candidates": candidates,
            "primary_provider": candidates[0]["provider"],
            "primary_protocol": candidates[0]["protocol"],
            "primary_model": candidates[0]["model"],
            "fallback_provider": candidates[1]["provider"],
            "fallback_protocol": candidates[1]["protocol"],
            "fallback_model": candidates[1]["model"],
            "config_sha256": config_sha256,
        }
        runtime[role] = private
    return routes, runtime


def identity():
    return {
        "status": "confirmed",
        "publication_number": CASE_ID,
        "application_number": APPLICATION_ID,
        "evidence_ref": "fixture://identity",
    }


def task_info():
    return {
        "schema_version": 1,
        "case_id": CASE_ID,
        "publication_number": CASE_ID,
        "application_number": APPLICATION_ID,
        "patent_title": "测试专利",
        "abstract": "用于测试的摘要。",
        "ipc_classifications": ["G06F1/00"],
        "applicants": ["测试公司"],
        "applicant_type": "enterprise",
        "claims": [{"claim_number": 1, "text": CLAIM}],
        "priority_dates": ["20220102"],
        "filing_date": "20221108",
        "publication_date": "20230113",
        "prior_art_cutoff_date": "20220102",
    }


def feature(context):
    return {
        "schema_version": 1,
        "case_id": context["case_id"],
        "task_key": "feature",
        "selected_target_fulltext": context["target_fulltext_path"],
        "selected_task_info_file": "task_info.json",
        "task_info_sha256": context["task_info_sha256"],
        "features": [{
            "feature_id": "F1",
            "feature_text": "获取对象数据",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
        }],
        "claim_relations": [],
    }


def agents(*, search_calls=1, fetch_calls=1, selected_doc=DOC_ID, comparisons=None,
           screen_decision="selected"):
    comparisons = comparisons or [{
        "feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data is obtained."
    }]

    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        first = None
        for index in range(search_calls):
            receipt = context["epo_search"](f"ti=object-{index}")
            if first is None and receipt.get("candidates"):
                first = receipt["candidates"][0]["doc_id"]
        return {"selected_doc_id": selected_doc if selected_doc is not None else first}

    def screen(context):
        context["read_file"](context["search_path"])
        return {"decision": screen_decision}

    def fetch(context):
        context["read_file"](context["screen_path"])
        sources = context.get("source_priority") or ["epo_fulltext"]
        for index in range(fetch_calls):
            result = context["fetch_source"](
                sources[min(index, len(sources) - 1)], context["doc_id"]
            )
            if result.get("status") == "success":
                return context["submit_fetch"](result["receipt_id"])
            if result.get("status") == "fatal":
                return result
        return context["finish_fetch"]("needs_input", "sources_exhausted")

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": comparisons}

    return {"search": search, "screen": screen, "fetch": fetch, "compare": compare}


class M3Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case_from_identifier(
            self.workspace_root, APPLICATION_ID, {"google_patents": lambda _value: identity()}
        )
        result = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={"google_patents_html": lambda _context: {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": CLAIM,
                },
                "fulltext": TARGET_TEXT,
                "evidence_ref": "fixture://target",
            }},
            task_info_builder=lambda _context: task_info(),
            feature_agent=feature,
        )
        self.assertEqual(result["status"], "feature_selected")
        self.workspace = self.workspace_root / CASE_ID
        self.database = self.workspace / "workflow.sqlite"

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def search_success(_query):
        return {"status": "success", "results": [CANDIDATE], "total_results": 1}

    @staticmethod
    def fetch_success(_context):
        fulltext = (
            f"# {DOC_ID}\n\nDescription\n\nDescription for object data.\n\n"
            "Claims\n\n1. Object data is obtained and processed."
        )
        return {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "epo",
            "complete": True,
            "sections": {
                "description": "Description for object data.",
                "claims": "1. Object data is obtained and processed.",
            },
            "evidence_ref": "fixture://epo-fulltext",
            "raw_fulltext": fulltext,
            "fulltext": fulltext,
        }

    def run_m3(self, **overrides):
        values = {
            "m3_agents": agents(),
            "epo_search": self.search_success,
            "compare_fetch_source": self.fetch_success,
        }
        values.update(overrides)
        return run_case(
            self.workspace_root, CASE_ID, fetch_sources={}, **values
        )

    def test_usage_stats_failure_is_structured_and_does_not_retry_search(self):
        usage_calls = []

        def search(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            usage_calls.append(context["epo_usage_stats"]("19/04/2026"))
            receipt = context["epo_search"]("ti=object")
            return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

        result = self.run_m3(
            m3_agents={**agents(), "search": search},
            epo_usage_stats=lambda _request: {
                "status": "failed", "error_class": "mcp_protocol_error",
            },
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(usage_calls, [{
            "status": "failed", "error_class": "mcp_protocol_error",
        }])
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """SELECT status, error_class, result_summary_json
                   FROM tool_calls
                   WHERE task_key = 'search:round_001' AND tool_name = 'usage_stats'"""
            ).fetchone()
        self.assertEqual(row[:2], ("failed", "mcp_protocol_error"))
        self.assertEqual(json.loads(row[2]), {
            "error_class": "mcp_protocol_error", "status": "failed",
        })

    def test_single_candidate_vertical_chain_binds_artifacts_selections_and_telemetry(self):
        result = self.run_m3()
        self.assertEqual(result, {
            "case_id": CASE_ID,
            "status": "compare_selected",
            "task_key": f"compare:{DOC_ID}",
        })
        for task_key in (
            "search:round_001", "screen:round_001", f"fetch:{DOC_ID}", f"compare:{DOC_ID}"
        ):
            selected = current_selection(self.database, CASE_ID, task_key)
            self.assertIsNotNone(selected)
            self.assertEqual(
                sha256_file(self.workspace / selected["artifact_path"])[0],
                selected["artifact_sha256"],
            )
        compare_selection = current_selection(self.database, CASE_ID, f"compare:{DOC_ID}")
        compare = json.loads(
            (self.workspace / compare_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        packet = json.loads((self.workspace / compare["packet_path"]).read_text(encoding="utf-8"))
        self.assertEqual(compare["source_doc_id"], DOC_ID)
        self.assertEqual(
            compare["input_hashes"],
            {key: value[1] for key, value in packet["inputs"].items()},
        )
        search_selection = current_selection(self.database, CASE_ID, "search:round_001")
        search = json.loads(
            (self.workspace / search_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(search["coverage_barrier"], "open")
        screen_selection = current_selection(self.database, CASE_ID, "screen:round_001")
        screen = json.loads(
            (self.workspace / screen_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual((screen["decision"], screen["doc_id"]), ("selected", DOC_ID))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            calls = connection.execute(
                """
                SELECT t.role, m.model, m.reasoning_effort_requested, m.provider,
                       a.execution_version
                FROM model_calls AS m
                JOIN tasks AS t USING(case_id, task_key)
                JOIN attempts AS a USING(case_id, task_key, attempt_id)
                WHERE t.role IN ('search', 'screen', 'fetch', 'compare')
                ORDER BY CASE t.role WHEN 'search' THEN 1 WHEN 'screen' THEN 2
                                      WHEN 'fetch' THEN 3 ELSE 4 END
                """
            ).fetchall()
            tool_rows = connection.execute(
                """SELECT tool_name, status, result_summary_json FROM tool_calls
                   WHERE task_key LIKE 'search:%' OR task_key LIKE 'screen:%'
                      OR task_key LIKE 'fetch:%' OR task_key LIKE 'compare:%'"""
            ).fetchall()
        tools = [(name, status) for name, status, _summary in tool_rows]
        summaries = {
            name: json.loads(summary) for name, _status, summary in tool_rows
            if name in {"epo_search", "fetch_source"}
        }
        self.assertEqual(calls, [
            ("search", "deepseek_pro", "high", "local-fixture", 1),
            ("screen", "deepseek_pro", "max", "local-fixture", 1),
            ("fetch", "deepseek_flash", "high", "local-fixture", 1),
            ("compare", "deepseek_pro", "max", "local-fixture", 1),
        ])
        self.assertIn(("epo_search", "completed"), tools)
        self.assertIn(("fetch_source", "completed"), tools)
        self.assertIn(("submit_fetch", "completed"), tools)
        self.assertGreaterEqual(tools.count(("read_file", "completed")), 9)
        self.assertEqual(set(summaries["epo_search"]), {
            "status", "candidate_count", "receipt_path", "receipt_sha256",
        })
        self.assertEqual(set(summaries["fetch_source"]), {
            "status", "receipt_id", "source", "doc_id", "format", "acquired", "complete",
            "identity_status", "remaining_budget", "receipt_path", "receipt_sha256",
        })
        self.assertEqual(summaries["epo_search"]["candidate_count"], 1)
        self.assertEqual(summaries["fetch_source"]["source"], "epo_fulltext")
        for summary in summaries.values():
            self.assertEqual(
                sha256_file(self.workspace / summary["receipt_path"])[0],
                summary["receipt_sha256"],
            )
        persisted_summary = json.dumps(summaries, ensure_ascii=False)
        for raw_value in (
            "ti=object-0", CANDIDATE["title"], CANDIDATE["abstract"], "fixture://epo-fulltext",
        ):
            self.assertNotIn(raw_value, persisted_summary)

    def test_cn_candidate_uses_google_sources_from_formal_compare_map(self):
        doc_id = "CN113328990A"
        observed = []

        def fetch_agent(context):
            context["read_file"](context["screen_path"])
            observed.append(tuple(context["allowed_sources"]))
            receipt = context["fetch_source"]("google_patents_html", context["doc_id"])
            context["submit_fetch"](receipt["receipt_id"])
            return {"doc_id": context["doc_id"]}

        def fetch_html(context):
            fulltext = (
                f"# {context['doc_id']}\n\nAbstract\nObject data.\n\n"
                "Description\nObject data.\n\nClaims\n1. Object data is obtained."
            )
            return {
                "status": "success", "doc_id": context["doc_id"],
                "source_format": "html", "complete": True,
                "sections": {
                    "abstract": "Object data.", "description": "Object data.",
                    "claims": "1. Object data is obtained.",
                },
                "evidence_ref": "fixture://google-html-cn",
                "raw_fulltext": fulltext, "fulltext": fulltext,
            }

        result = self.run_m3(
            m3_agents={**agents(selected_doc=doc_id), "fetch": fetch_agent},
            epo_search=lambda _query: {
                "status": "success", "results": [{**CANDIDATE, "doc_id": doc_id}],
                "total_results": 1,
            },
            compare_fetch_source={
                "google_patents_pdf": lambda _context: {"status": "failed", "error": "unused"},
                "google_patents_html": fetch_html,
                "public_official_pdf": lambda _context: {"status": "failed", "error": "unused"},
                "epo_fulltext": lambda _context: {"status": "failed", "error": "must_be_skipped"},
            },
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(observed, [(
            "google_patents_pdf", "google_patents_html", "public_official_pdf",
        )])
        self.assertNotIn("epo_fulltext", observed[0])

    def test_search_24th_call_is_partial_and_keeps_coverage_open(self):
        source_calls = 0

        def source(query):
            nonlocal source_calls
            source_calls += 1
            return self.search_success(query) if source_calls == 1 else {
                "status": "failed", "error": "offline_miss"
            }

        result = self.run_m3(m3_agents=agents(search_calls=24), epo_search=source)
        self.assertEqual(result["status"], "compare_selected")
        selected = current_selection(self.database, CASE_ID, "search:round_001")
        value = json.loads((self.workspace / selected["artifact_path"]).read_text(encoding="utf-8"))
        self.assertEqual((source_calls, value["status"], value["coverage_barrier"]), (24, "partial", "open"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"
            ).fetchone()[0], 24)

    def test_search_refines_receipt_broader_than_80_candidates(self):
        calls = 0
        broad = [
            {**CANDIDATE, "doc_id": f"US2020{index:07d}A1"}
            for index in range(81)
        ]

        def source(_query):
            nonlocal calls
            calls += 1
            return {
                "status": "success",
                "results": broad if calls == 1 else [CANDIDATE],
                "total_results": 81 if calls == 1 else 1,
            }

        result = self.run_m3(
            m3_agents=agents(search_calls=2), epo_search=source
        )
        self.assertEqual(result["status"], "compare_selected")
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            summaries = [
                json.loads(row[0])
                for row in connection.execute(
                    """SELECT result_summary_json FROM tool_calls
                       WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'
                       ORDER BY call_seq"""
                )
            ]
        self.assertEqual(
            [(item["status"], item["candidate_count"]) for item in summaries],
            [("failed", 0), ("success", 1)],
        )
        self.assertEqual(summaries[0]["error_class"], "search_too_broad")

    def test_search_24_failures_create_no_selection(self):
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(
                m3_agents=agents(search_calls=24),
                epo_search=lambda _query: {"status": "failed", "error": "offline_miss"},
            )
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_001"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"
            ).fetchone()[0], 24)

    def test_search_non_string_doc_id_is_ignored_and_tool_ends(self):
        invalid = {**CANDIDATE, "doc_id": 123}
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(epo_search=lambda _query: {"status": "success", "results": [invalid]})
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            status, raw_summary = connection.execute(
                """SELECT status, result_summary_json FROM tool_calls
                   WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"""
            ).fetchone()
        summary = json.loads(raw_summary)
        self.assertEqual(status, "completed")
        self.assertEqual(summary["candidate_count"], 0)
        self.assertEqual(set(summary), {
            "status", "candidate_count", "receipt_path", "receipt_sha256",
        })

    def test_screen_rejection_is_selected_without_starting_fetch(self):
        result = self.run_m3(m3_agents=agents(screen_decision="rejected"))
        self.assertEqual(result["status"], "screen_rejected")
        selection = current_selection(self.database, CASE_ID, "screen:round_001")
        screen = json.loads((self.workspace / selection["artifact_path"]).read_text())
        self.assertEqual((screen["decision"], screen["doc_id"]), ("rejected", None))
        self.assertFalse((
            self.workspace / "attempts/screen_round_001/attempt_001/normalization.json"
        ).exists())
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0], 0)

    def test_screen_extra_doc_id_fails_closed_with_redacted_failure(self):
        for decision in ("selected", "rejected"):
            with self.subTest(decision=decision):
                fixture_agents = agents()

                def screen(context, decision=decision):
                    context["read_file"](context["search_path"])
                    return {"decision": decision, "doc_id": context["candidate"]["doc_id"]}

                fixture_agents["screen"] = screen
                with self.assertRaisesRegex(M2Error, "Screen Agent result is invalid"):
                    self.run_m3(m3_agents=fixture_agents)
                attempt = "attempt_001" if decision == "selected" else "attempt_002"
                failure = json.loads((
                    self.workspace / f"attempts/screen_round_001/{attempt}/validation_failure.json"
                ).read_text())
                self.assertEqual(failure, {
                    "schema_version": 1,
                    "status": "failed",
                    "error_class": "screen_validation_failed",
                    "decision": decision,
                    "has_extra_fields": True,
                })
                self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
                self.assertFalse((
                    self.workspace / f"attempts/screen_round_001/{attempt}/normalization.json"
                ).exists())
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0], 0)

    def test_screen_wrong_decision_fails_closed_with_redacted_failure(self):
        fixture_agents = agents()

        def screen(context):
            context["read_file"](context["search_path"])
            return {"decision": "unknown"}

        fixture_agents["screen"] = screen
        with self.assertRaisesRegex(M2Error, "Screen Agent result is invalid"):
            self.run_m3(m3_agents=fixture_agents)
        failure = json.loads((
            self.workspace / "attempts/screen_round_001/attempt_001/validation_failure.json"
        ).read_text())
        self.assertEqual(failure, {
            "schema_version": 1,
            "status": "failed",
            "error_class": "screen_validation_failed",
            "decision": "invalid",
            "has_extra_fields": False,
        })
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0], 0)

    def test_fetch_eight_failures_block_compare_and_redact_error_body(self):
        secret = "sk-private https://private.example.invalid/internal third party body"
        source_calls = 0

        def failed(_context):
            nonlocal source_calls
            source_calls += 1
            return {
                "status": "failed", "error": "network_failed", "detail": secret,
            }

        with self.assertRaisesRegex(M2Error, "fetch_needs_input:sources_exhausted"):
            self.run_m3(
                m3_agents=agents(fetch_calls=8), compare_fetch_source=failed
            )
        self.assertEqual(source_calls, 1)
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = ? AND tool_name = 'fetch_source'",
                (f"fetch:{DOC_ID}",),
            ).fetchone()[0], 8)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                (f"compare:{DOC_ID}",),
            ).fetchone()[0], 0)
            summaries = connection.execute(
                "SELECT result_summary_json FROM tool_calls WHERE task_key = ? AND tool_name = 'fetch_source'",
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertNotIn(secret, "".join(row[0] for row in summaries))
        persisted = b"".join(path.read_bytes() for path in self.workspace.rglob("*") if path.is_file())
        self.assertNotIn(secret.encode(), persisted)

    def test_fetch_agent_chooses_next_source_with_independent_receipts_and_reuses_selection(self):
        calls = []
        doc_id = COMPARE_DOC_ID
        sections = {
            "abstract": "Abstract evidence.",
            "description": "Description evidence.",
            "claims": "Claims evidence.",
        }
        fulltext = (
            f"# {doc_id}\n\n"
            + "\n\n".join(f"{name.title()}\n\n{value}" for name, value in sections.items())
        )

        def unavailable(_context):
            calls.append("pdf")
            return {"status": "failed", "error": "network_timeout"}

        def html(_context):
            calls.append("html")
            return {
                "status": "success", "doc_id": doc_id, "source_format": "html",
                "complete": True, "sections": sections, "raw_fulltext": fulltext,
                "fulltext": fulltext, "evidence_ref": "fixture://compare-html",
            }

        sources = {
            "google_patents_pdf": unavailable,
            "google_patents_html": html,
            "public_official_pdf": lambda _context: {"status": "failed"},
            "epo_fulltext": lambda _context: {"status": "failed"},
        }
        search = lambda _query: {
            "status": "success", "results": [{**CANDIDATE, "doc_id": doc_id}], "total_results": 1,
        }
        result = self.run_m3(
            m3_agents=agents(selected_doc=doc_id, fetch_calls=2), epo_search=search,
            compare_fetch_source=sources,
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(calls, ["pdf", "html"])

        selection = current_selection(self.database, CASE_ID, f"fetch:{doc_id}")
        fetch_result = json.loads((self.workspace / selection["artifact_path"]).read_text())
        receipt = json.loads((self.workspace / fetch_result["receipt_path"]).read_text())
        self.assertEqual(receipt["source"], "google_patents_html")
        for path_key, sha_key in (
            ("receipt_path", "receipt_sha256"),
            ("source_path", "source_sha256"),
            ("fulltext_path", "fulltext_sha256"),
        ):
            self.assertEqual(sha256_file(self.workspace / fetch_result[path_key])[0], fetch_result[sha_key])
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """SELECT tool_name, status, result_summary_json FROM tool_calls
                   WHERE task_key = ? AND tool_name = 'fetch_source' ORDER BY call_seq""",
                (f"fetch:{doc_id}",),
            ).fetchall()
        self.assertEqual([row[:2] for row in rows], [
            ("fetch_source", "failed"), ("fetch_source", "completed"),
        ])
        self.assertEqual(
            [json.loads(row[2])["source"] for row in rows],
            ["google_patents_pdf", "google_patents_html"],
        )
        for _name, _status, summary_json in rows:
            summary = json.loads(summary_json)
            self.assertEqual(
                sha256_file(self.workspace / summary["receipt_path"])[0],
                summary["receipt_sha256"],
            )

        resumed = run_case(
            self.workspace_root, CASE_ID, fetch_sources={}, resume=True,
            m3_agents=agents(selected_doc=doc_id, fetch_calls=2), epo_search=search,
            compare_fetch_source={name: lambda _context: self.fail("source was repeated") for name in sources},
        )
        self.assertEqual(resumed["status"], "compare_selected")
        self.assertEqual(calls, ["pdf", "html"])

    def test_fetch_writes_running_before_adapter_and_finishes_same_call(self):
        seen = []

        def source(_context):
            with sqlite3.connect(self.database) as connection:
                seen.append(connection.execute(
                    """
                    SELECT status FROM tool_calls
                    WHERE task_key = ? AND tool_name = 'fetch_source'
                    ORDER BY call_seq DESC LIMIT 1
                    """,
                    (f"fetch:{DOC_ID}",),
                ).fetchone()[0])
            return self.fetch_success(_context)

        self.run_m3(compare_fetch_source=source)
        self.assertEqual(seen, ["running"])
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT status, result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                ORDER BY call_seq DESC LIMIT 1
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchone()
        self.assertEqual(row[0], "completed")
        self.assertEqual(json.loads(row[1])["doc_id"], DOC_ID)

    def test_interrupted_fetch_is_uncertain_on_resume_without_adapter_retry(self):
        calls = 0

        def interrupted(_context):
            nonlocal calls
            calls += 1
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_m3(compare_fetch_source=interrupted)
        with self.assertRaisesRegex(M2Error, "fetch_source_uncertain"):
            run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                m3_agents=agents(),
                epo_search=self.search_success,
                compare_fetch_source=interrupted,
                resume=True,
            )
        self.assertEqual(calls, 1)
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                """
                SELECT status, error_class FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchone(), ("interrupted", "runner_interrupted"))

    def test_fetch_budget_counts_cached_source_calls_and_rejects_ninth(self):
        adapter_calls = 0
        observed = []

        def unavailable(_context):
            nonlocal adapter_calls
            adapter_calls += 1
            return {"status": "failed", "error": "network_failed"}

        def fetch(context):
            context["read_file"](context["screen_path"])
            for _index in range(9):
                result = context["fetch_source"]("epo_fulltext", context["doc_id"])
                observed.append((
                    result["status"], result.get("error_class"), result["remaining_budget"]
                ))
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaisesRegex(M2Error, "fetch_needs_input:sources_exhausted"):
            self.run_m3(
                m3_agents={**agents(), "fetch": fetch},
                compare_fetch_source=unavailable,
            )
        self.assertEqual(adapter_calls, 1)
        self.assertEqual([item[2] for item in observed], list(range(7, -1, -1)) + [0])
        self.assertEqual(observed[-1][1], "fetch_limit_reached")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                """
                SELECT count(*) FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchone()[0], 9)

    def test_failed_fetch_resume_materializes_receipt_and_rejects_old_direct_submit(self):
        adapter_calls = 0
        old_receipt_ids = []

        def source(_context):
            nonlocal adapter_calls
            adapter_calls += 1
            return self.fetch_success(_context)

        def first_fetch(context):
            context["read_file"](context["screen_path"])
            result = context["fetch_source"]("epo_fulltext", context["doc_id"])
            old_receipt_ids.append(result["receipt_id"])
            return {"doc_id": context["doc_id"]}

        with self.assertRaisesRegex(M2Error, "fetch_terminal_missing"):
            self.run_m3(
                m3_agents={**agents(), "fetch": first_fetch},
                compare_fetch_source=source,
            )
        self.assertEqual(adapter_calls, 1)
        observed = []

        def forged_submit(context):
            context["read_file"](context["screen_path"])
            observed.append(context["submit_fetch"](old_receipt_ids[0]))
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaisesRegex(M2Error, "fetch_needs_input:sources_exhausted"):
            run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                m3_agents={**agents(), "fetch": forged_submit},
                epo_search=self.search_success,
                compare_fetch_source=source,
                resume=True,
            )
        self.assertEqual(observed[0]["error_class"], "invalid_receipt_id")
        self.assertEqual(adapter_calls, 1)

        resumed = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            m3_agents=agents(),
            epo_search=self.search_success,
            compare_fetch_source=lambda _context: self.fail("adapter repeated"),
            resume=True,
        )
        self.assertEqual(resumed["status"], "compare_selected")
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT attempt_id, execution_mode, source_attempt_id, status
                FROM attempts WHERE task_key = ? ORDER BY attempt_id
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertEqual(attempts[0][1:], ("run", None, "failed"))
        self.assertEqual(attempts[1][1:], ("reuse", attempts[0][0], "failed"))
        self.assertEqual(attempts[2][1:], ("reuse", attempts[0][0], "completed"))

    def test_incomplete_pdf_is_recoverable_and_agent_chooses_html(self):
        calls = []
        doc_id = COMPARE_DOC_ID
        bad = {
            "status": "success", "doc_id": doc_id, "source_format": "pdf", "complete": True,
            "sections": {"abstract": "A", "description": "", "claims": "C"},
            "extracted_text": f"{doc_id}\nAbstract A\nClaims C",
            "raw_fulltext": f"{doc_id}\nAbstract A\nClaims C",
            "fulltext": f"{doc_id}\nAbstract A\nClaims C",
            "evidence_ref": "fixture://compare-bad",
        }

        def first(_context):
            calls.append("bad")
            return bad

        def later(_context):
            calls.append("later")
            sections = {
                "abstract": "Abstract evidence.",
                "description": "Description evidence.",
                "claims": "Claims evidence.",
            }
            fulltext = f"# {doc_id}\n\n" + "\n\n".join(
                f"{name.title()}\n\n{value}" for name, value in sections.items()
            )
            return {
                "status": "success", "doc_id": doc_id, "source_format": "html",
                "complete": True, "sections": sections, "raw_fulltext": fulltext,
                "fulltext": fulltext, "evidence_ref": "fixture://compare-good",
            }

        result = self.run_m3(
            m3_agents=agents(selected_doc=doc_id, fetch_calls=2),
            epo_search=lambda _query: {
                "status": "success", "results": [{**CANDIDATE, "doc_id": doc_id}],
                "total_results": 1,
            },
            compare_fetch_source={
                "google_patents_pdf": first,
                "google_patents_html": later,
            },
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(calls, ["bad", "later"])
        selection = current_selection(self.database, CASE_ID, f"fetch:{doc_id}")
        fetch_result = json.loads((self.workspace / selection["artifact_path"]).read_text())
        receipt = json.loads((self.workspace / fetch_result["receipt_path"]).read_text())
        self.assertEqual(receipt["source"], "google_patents_html")
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                """SELECT tool_name, status, result_summary_json FROM tool_calls
                   WHERE task_key = ? AND tool_name = 'fetch_source' ORDER BY call_seq""",
                (f"fetch:{doc_id}",),
            ).fetchall()
        self.assertEqual([row[:2] for row in rows], [
            ("fetch_source", "failed"), ("fetch_source", "completed"),
        ])
        self.assertEqual(json.loads(rows[0][2])["error_class"], "compare_fetch_incomplete")

    def test_identity_mismatch_is_fatal_without_trying_next_source(self):
        calls = []

        def mismatch(_context):
            calls.append("mismatch")
            return {
                "status": "success", "doc_id": "US20220000001A1",
                "source_format": "html", "complete": True,
                "sections": {"abstract": "A", "description": "D", "claims": "C"},
                "raw_fulltext": "US20220000001A1 A D C",
                "fulltext": "# US20220000001A1\n\nAbstract\nA\nDescription\nD\nClaims\nC",
                "evidence_ref": "fixture://mismatch",
            }

        def should_not_run(_context):
            calls.append("unexpected")
            return self.fetch_success(_context)

        with self.assertRaisesRegex(M2Error, "compare_fetch_identity_mismatch"):
            self.run_m3(
                m3_agents=agents(fetch_calls=2),
                compare_fetch_source={
                    "google_patents_pdf": mismatch,
                    "google_patents_html": should_not_run,
                },
            )
        self.assertEqual(calls, ["mismatch"])
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))

    def test_missing_terminal_fails_closed_without_compare(self):
        def no_terminal(context):
            context["read_file"](context["screen_path"])
            context["fetch_source"]("epo_fulltext", context["doc_id"])
            return {"doc_id": context["doc_id"]}

        with self.assertRaisesRegex(M2Error, "fetch_terminal_missing"):
            self.run_m3(m3_agents={**agents(), "fetch": no_terminal})
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_submit_is_idempotent_and_blocks_a_second_source(self):
        calls = []

        def agent(context):
            context["read_file"](context["screen_path"])
            receipt = context["fetch_source"]("epo_fulltext", context["doc_id"])
            submitted = context["submit_fetch"](receipt["receipt_id"])
            after = context["fetch_source"]("epo_fulltext", context["doc_id"])
            calls.append(after["status"])
            return submitted

        result = self.run_m3(m3_agents={**agents(), "fetch": agent})
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(calls, ["attempt_already_submitted"])

    def test_resume_skips_calls_and_tampered_fulltext_fails_closed(self):
        counts = {"search": 0, "fetch": 0}

        def search(query):
            counts["search"] += 1
            return self.search_success(query)

        def fetch(context):
            counts["fetch"] += 1
            return self.fetch_success(context)

        self.run_m3(epo_search=search, compare_fetch_source=fetch)
        resumed = run_case(
            self.workspace_root, CASE_ID, fetch_sources={}, resume=True,
            m3_agents=agents(), epo_search=search, compare_fetch_source=fetch,
        )
        self.assertEqual(resumed["status"], "compare_selected")
        self.assertEqual(counts, {"search": 1, "fetch": 1})
        fetch_selection = current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}")
        fetch_result = json.loads(
            (self.workspace / fetch_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        fulltext = self.workspace / fetch_result["fulltext_path"]
        os.chmod(fulltext, 0o644)
        fulltext.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(M2Error, "hash mismatch"):
            run_case(
                self.workspace_root, CASE_ID, fetch_sources={}, resume=True,
                m3_agents=agents(), epo_search=search, compare_fetch_source=fetch,
            )
        self.assertEqual(counts, {"search": 1, "fetch": 1})

    def test_invalid_search_selection_and_capacity_wait_create_no_attempt(self):
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(m3_agents=agents(selected_doc="EP9999999A1"))
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_001"))

        semaphore = threading.BoundedSemaphore(1)
        semaphore.acquire()
        capacities = {
            "search": semaphore,
            "screen": threading.BoundedSemaphore(3),
            "fetch": threading.BoundedSemaphore(10),
            "compare": threading.BoundedSemaphore(10),
        }
        outcome = {}

        def run():
            try:
                outcome["result"] = self.run_m3()
            except BaseException as error:
                outcome["error"] = error

        with mock.patch("patent_review.runner._m3_capacities", return_value=capacities):
            worker = threading.Thread(target=run)
            worker.start()
            for _ in range(100):
                with contextlib.closing(sqlite3.connect(self.database)) as connection:
                    attempts = connection.execute(
                        "SELECT count(*) FROM attempts WHERE task_key = 'search:round_001'"
                    ).fetchone()[0]
                if worker.is_alive():
                    break
                time.sleep(0.001)
            self.assertTrue(worker.is_alive())
            self.assertEqual(attempts, 1)  # only the earlier failed validation attempt
            semaphore.release()
            worker.join(10)
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["result"]["status"], "compare_selected")

    def test_100_model_call_breaker_terminates_without_fallback(self):
        routes = _execution_routes("fixture", None)
        route = routes["search"]

        def invoke(context):
            for call_seq in range(1, 102):
                started = _record_model_start(
                    self.database, CASE_ID, "search:breaker", context["_attempt_id"],
                    call_seq, route, "a" * 64,
                )
                _record_model_end(
                    self.database, CASE_ID, "search:breaker", context["_attempt_id"],
                    call_seq, started,
                )

        invoke._records_model_calls = True
        with self.assertRaises(SafetyCircuitBreaker):
            _invoke_candidate_model(
                self.database, self.workspace, CASE_ID, "search:breaker", "search",
                route, "a" * 64, {"case_id": CASE_ID}, fixed_invoke=invoke,
                runtime_candidates=None, factory=lambda _model, _workspace: invoke,
            )
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            attempt = connection.execute(
                "SELECT status, error_class FROM attempts WHERE task_key = 'search:breaker'"
            ).fetchone()
            calls = connection.execute(
                "SELECT count(*), count(DISTINCT provider) FROM model_calls WHERE task_key = 'search:breaker'"
            ).fetchone()
        self.assertEqual(attempt, ("failed", "safety_circuit_breaker"))
        self.assertEqual(calls, (100, 1))

    def test_cli_run_and_resume_continue_the_same_offline_chain(self):
        fixture = Path(self.temporary.name) / "m3.json"
        fixture.write_text(json.dumps({"m3": {
            "query": "ti=object",
            "search_response": self.search_success("ti=object"),
            "fetch_response": self.fetch_success({"doc_id": DOC_ID}),
            "comparisons": [{
                "feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."
            }],
        }}), encoding="utf-8")
        output = io.StringIO()
        common = [
            CASE_ID, "--fixture", str(fixture),
            "--workspace-root", str(self.workspace_root),
        ]
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["case", "run", *common]), 0)
            self.assertEqual(cli.main(["case", "resume", *common]), 0)
        self.assertEqual(
            [json.loads(line)["status"] for line in output.getvalue().splitlines()],
            ["compare_selected", "compare_selected"],
        )


class M32FormalTest(unittest.TestCase):
    def test_screen_accepts_json_text_and_rejects_invalid_json_shapes(self):
        context = {
            "case_id": CASE_ID,
            "task_key": "screen:round_001",
            "search_path": "search.json",
            "search_sha256": "a" * 64,
            "candidate": CANDIDATE,
            "read_file": lambda _path: "search result",
        }

        def invoke(content):
            calls = 0

            def create_graph(**kwargs):
                class Graph:
                    def invoke(self, _payload, _config=None):
                        nonlocal calls
                        calls += 1
                        kwargs["tools"][0]("search.json")
                        return {"messages": [AIMessage(content=content)]}

                return Graph()

            with mock.patch("langchain.agents.create_agent", side_effect=create_graph):
                agent = create_langchain_m3_agent(
                    "screen", NoopChatModel(), ROOT, "screen prompt"
                )
                return agent(context), calls

        for content in (
            '{"decision":"selected"}',
            '```json\n{"decision":"selected"}\n```',
        ):
            with self.subTest(content=content):
                value, calls = invoke(content)
                self.assertEqual(value, {"decision": "selected"})
                self.assertEqual(calls, 1)
        for content in (
            '[{"decision":"selected"}]',
            'prefix {"decision":"selected"}',
            '{"decision":"selected","extra":true}',
        ):
            with self.subTest(content=content):
                with self.assertRaises(runner._M3StructuredOutputValidationError):
                    invoke(content)

        with self.assertRaises(LookupError):
            runner._m3_structured_response({}, runner.ScreenAgentResultSchema)

    def test_source_contract_is_rewritten_into_role_aware_runtime_prompts(self):
        source = "read(file_path={project_path}/workspace/{publication_number}/legacy.json)"
        prompts = {
            role: _m3_prompt(role, source)
            for role in ("search", "screen", "fetch", "compare")
        }
        for role, prompt in prompts.items():
            self.assertNotIn(source, prompt)
            self.assertNotIn("SOURCE PATENT CONTRACT", prompt)
            self.assertIn("Never prepend project_path", prompt)
            self.assertIn("guessed, derived, or read", prompt)
        self.assertIn("explicit fields", prompts["search"])
        self.assertIn("ta=interface", prompts["search"])
        self.assertIn("epo_cql_invalid", prompts["search"])
        self.assertIn("coincidence", prompts["screen"])
        self.assertIn("not full disclosure", prompts["compare"])
        self.assertIn("short citation", prompts["compare"])
        self.assertIn("[relative_path, sha256]", prompts["compare"])
        self.assertIn("task_info_path", prompts["search"])
        self.assertIn("feature_path", prompts["search"])
        self.assertNotIn("search_path", prompts["search"])
        self.assertIn("search_path", prompts["screen"])
        self.assertNotIn("task_info_path", prompts["screen"])
        self.assertIn("Runner exclusively owns candidate identity", prompts["screen"])
        self.assertIn("doc_id, candidate_doc_id", prompts["screen"])
        self.assertIn("screen_path", prompts["fetch"])
        self.assertIn(
            "Read only the exact supplied screen_path with read_file",
            prompts["fetch"],
        )
        self.assertIn("fetch_source(source, doc_id)", prompts["fetch"])
        self.assertIn("submit_fetch(receipt_id)", prompts["fetch"])
        self.assertIn("finish_fetch", prompts["fetch"])
        self.assertNotIn("fetch(doc_id)", prompts["fetch"])
        self.assertIn("Read only the exact supplied screen_path", prompts["fetch"])
        self.assertNotIn("task_info_path", prompts["fetch"])
        self.assertNotIn("feature_path", prompts["fetch"])
        self.assertNotIn("search_path", prompts["fetch"])
        self.assertIn("packet.inputs", prompts["compare"])

    def test_all_formal_agents_construct_with_langchain_tools_and_no_checkpointer(self):
        for role in ("search", "screen", "fetch", "compare"):
            self.assertTrue(callable(
                create_langchain_m3_agent(role, NoopChatModel(), ROOT, "source contract")
            ))

    def test_fetch_request_shape_has_atomic_tools_without_schema_tool(self):
        captured = []

        def create_graph(**kwargs):
            captured.append(kwargs)
            return lambda _payload, _config=None: {"messages": []}

        with mock.patch("langchain.agents.create_agent", side_effect=create_graph):
            create_langchain_m3_agent("fetch", NoopChatModel(), ROOT, "fetch prompt")

        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertIsNone(request.get("response_format"))
        self.assertEqual(
            [getattr(tool, "name", getattr(tool, "__name__", None)) for tool in request["tools"]],
            ["read_file", "fetch_source", "submit_fetch", "finish_fetch"],
        )
        self.assertFalse(any(
            "FetchAgentResultSchema" in getattr(tool, "name", "")
            for tool in request["tools"]
        ))

    def test_formal_search_agent_exposes_usage_stats_tool(self):
        captured = []

        def create_graph(**kwargs):
            captured.append(kwargs)
            return lambda _payload, _config=None: {"messages": []}

        with mock.patch("langchain.agents.create_agent", side_effect=create_graph):
            create_langchain_m3_agent("search", NoopChatModel(), ROOT, "search prompt")

        self.assertEqual(
            [getattr(tool, "name", getattr(tool, "__name__", None))
             for tool in captured[0]["tools"]],
            ["read_file", "epo_search", "gap_search", "usage_stats"],
        )

    def test_formal_screen_agent_returns_only_decision(self):
        agent = create_langchain_m3_agent(
            "screen", ScreenDecisionChatModel(), ROOT, "source contract"
        )
        self.assertEqual(agent({
            "case_id": CASE_ID,
            "task_key": "screen:round_001",
            "search_path": "search.json",
            "search_sha256": "a" * 64,
            "candidate": CANDIDATE,
            "read_file": lambda _path: "search result",
        }), {"decision": "selected"})

    def test_m43_screen_prompt_ends_with_structured_decision_contract(self):
        base = _m3_prompt("screen", "source contract")
        self.assertIn("ScreenAgentResultSchema", base)
        prompt = base + "\n\n" + M4_3_RUNTIME_OVERLAY["screen"]
        self.assertIn("ScreenAgentResultSchema", prompt)

    def test_formal_agent_serializes_parallel_tool_calls(self):
        model = ParallelToolsChatModel()
        agent = create_langchain_m3_agent("search", model, ROOT, "source contract")
        state_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()
        active = maximum = calls = 0

        def read_file(path):
            nonlocal active, maximum, calls
            with state_lock:
                active += 1
                calls += 1
                maximum = max(maximum, active)
                first = calls == 1
            if first:
                entered.set()
                self.assertTrue(release.wait(2))
            with state_lock:
                active -= 1
            return f"value:{path}"

        releaser = threading.Thread(
            target=lambda: (entered.wait(2), time.sleep(0.1), release.set()), daemon=True
        )
        releaser.start()
        result = agent({
            "case_id": CASE_ID,
            "task_key": "search:round_001",
            "task_info_path": "task_info.json",
            "task_info_sha256": "a" * 64,
            "feature_path": "feature.json",
            "feature_sha256": "b" * 64,
            "prior_art_cutoff_date": "20220102",
            "read_file": read_file,
            "epo_search": read_file,
        })
        releaser.join(2)
        self.assertEqual(result, {"selected_doc_id": DOC_ID})
        self.assertEqual((calls, maximum), (2, 1))
        self.assertEqual(set(model._tool_results), {"value:one", "value:two"})

    def test_formal_chain_falls_back_provider_without_changing_alias_or_effort(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace_root = Path(directory) / "workspace"
            routes, runtime = formal_routes()
            formal_identity = {
                **identity(),
                "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
            }
            create_case_from_identifier(
                workspace_root,
                APPLICATION_ID,
                {"google_patents": lambda _value: formal_identity},
                execution_profile="formal",
                routes=routes,
            )
            target = {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": CLAIM,
                },
                "fulltext": TARGET_TEXT,
                "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
            }
            result = run_case(
                workspace_root,
                CASE_ID,
                fetch_sources={
                    "google_patents_pdf": lambda _context: {
                        "status": "failed", "error": "fixture_pdf_unavailable"
                    },
                    "google_patents_html": lambda _context: target,
                },
                task_info_builder=lambda _context: task_info(),
                feature_agent=feature,
                execution_profile="formal",
                routes=routes,
                runtime_candidates=runtime,
            )
            self.assertEqual(result["status"], "feature_selected")
            fixture_agents = agents()

            def make_agent(role, candidate, _workspace, _prompt):
                if role == "search" and candidate.provider == "primary":
                    def fail(_context):
                        raise ModelTechnicalError("model_timeout")

                    return fail
                return fixture_agents[role]

            requests = []

            def search(request):
                requests.append(request)
                return M3Test.search_success(request)

            with mock.patch("patent_review.runner.build_model", side_effect=lambda value: value), mock.patch(
                "patent_review.runner.create_langchain_m3_agent", side_effect=make_agent
            ):
                result = run_case(
                    workspace_root,
                    CASE_ID,
                    fetch_sources={},
                    execution_profile="formal",
                    routes=routes,
                    runtime_candidates=runtime,
                    epo_search=search,
                    compare_fetch_source=lambda _context: {
                        **M3Test.fetch_success(_context),
                        "evidence_ref": "https://ops.epo.org/3.2/rest-services/published-data",
                    },
                    m3_prompts={
                        role: f"source contract {role}"
                        for role in ("search", "screen", "compare")
                    },
                )
            self.assertEqual(result["status"], "compare_selected")
            self.assertEqual(requests[0]["pub_date_before"], "20220102")
            database = workspace_root / CASE_ID / "workflow.sqlite"
            with contextlib.closing(sqlite3.connect(database)) as connection:
                attempts = connection.execute(
                    """SELECT candidate_position, status, error_class FROM attempts
                       WHERE task_key = 'search:round_001' ORDER BY attempt_id"""
                ).fetchall()
                candidates = connection.execute(
                    """SELECT provider, model_alias, reasoning_effort_requested
                       FROM route_candidates WHERE task_key = 'search:round_001'
                       ORDER BY position"""
                ).fetchall()
            self.assertEqual(attempts, [
                (1, "failed", "model_timeout"),
                (1, "failed", "model_timeout"),
                (2, "completed", None),
            ])
            self.assertEqual(candidates, [
                ("primary", "deepseek_pro", "high"),
                ("fallback", "deepseek_pro", "high"),
            ])

    def test_fake_source_loads_contracts_and_calls_existing_epo_mcp(self):
        private = "private-client-secret"
        with tempfile.TemporaryDirectory() as directory:
            root, settings = fake_patent_source(Path(directory), private)
            source = load_patent_source(
                root,
                codex_config=settings,
                expected_contract_sha256=contract_sha256(root),
            )
            self.assertEqual(set(source.prompts), {"search", "screen", "compare"})
            self.assertIn("contract-7", source.prompts["search"])
            self.assertNotIn("developer_instructions", source.prompts["search"])
            self.assertNotIn(private, repr(source))
            contracts = load_patent_contracts(
                root, expected_contract_sha256=contract_sha256(root),
            )
            self.assertEqual(contracts.contract_sha256, contract_sha256(root))
            self.assertEqual(contracts.prompts, source.prompts)
            schema_hash = hashlib.sha256(json.dumps(
                FAKE_EPO_SCHEMAS, sort_keys=True, separators=(",", ":")
            ).encode()).hexdigest()
            client = EpoMcpClient(source, timeout_seconds=10)
            with mock.patch("patent_review.epo_mcp.EPO_TOOL_SCHEMA_SHA256", schema_hash):
                client.validate()
                search = client.search({
                    "keywords": "ti=object",
                    "max_results": 100,
                    "pub_date_before": "20220102",
                })
                fetch = client.fetch({"doc_id": DOC_ID})
            client.close()
            self.assertEqual(search["results"][0]["doc_id"], DOC_ID)
            self.assertEqual(fetch["doc_id"], DOC_ID)
            self.assertTrue(fetch["complete"])
            self.assertEqual(set(fetch["sections"]), {"description", "claims"})
            validated = runner._compare_fetch_validation(
                DOC_ID, "epo_fulltext", fetch, "formal"
            )
            self.assertEqual(validated["source_format"], "epo")
            self.assertNotIn(private, json.dumps([search, fetch, repr(source)]))

    def test_epo_abstracts_adapter_success_and_malformed_summary_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root, settings = fake_patent_source(Path(directory))
            source = load_patent_source(
                root, codex_config=settings,
                expected_contract_sha256=contract_sha256(root)
            )
            report_path = root / ".agents/skills/patent-evidence-output/references/report-output.md"
            original_report = report_path.read_bytes()
            report_path.write_bytes(original_report + b"\n")
            with self.assertRaisesRegex(PatentSourceError, "patent_source_contract_mismatch"):
                load_patent_contracts(
                    root, expected_contract_sha256=source.contract_sha256,
                )
            report_path.write_bytes(original_report)
            client = EpoMcpClient(source, timeout_seconds=10)
            self.addCleanup(client.close)
            schema_hash = hashlib.sha256(json.dumps(
                FAKE_EPO_SCHEMAS, sort_keys=True, separators=(",", ":")
            ).encode()).hexdigest()
            request = {
                "publication_numbers": [f"EP{index:010d}A1" for index in range(201)],
                "output_file": str(Path(directory) / "abstracts.json"),
                "workspace_root": str(root),
            }
            with mock.patch("patent_review.epo_mcp.EPO_TOOL_SCHEMA_SHA256", schema_hash):
                client.validate()
                result = client.abstracts(request)
            self.assertEqual(result, {
                "status": "success",
                "provider": "epo",
                "tool": "get_patent_abstracts",
                "input_count": 201,
                "batch_count": 3,
                "saved_to": request["output_file"],
            })
            with mock.patch.object(client, "_exchange", return_value={
                "content": [{"type": "text", "text": "{}"}],
            }):
                self.assertEqual(
                    client.abstracts(request),
                    {"status": "failed", "error_class": "mcp_protocol_error"},
                )

    def test_epo_usage_stats_adapter_success_and_errors_are_redacted(self):
        private = "private usage response"
        with tempfile.TemporaryDirectory() as directory:
            root, settings = fake_patent_source(Path(directory), private)
            source = load_patent_source(
                root, codex_config=settings,
                expected_contract_sha256=contract_sha256(root)
            )
            client = EpoMcpClient(source, timeout_seconds=10)
            self.addCleanup(client.close)
            schema_hash = hashlib.sha256(json.dumps(
                FAKE_EPO_SCHEMAS, sort_keys=True, separators=(",", ":")
            ).encode()).hexdigest()
            request = {"time_range": "19/04/2026"}
            with mock.patch("patent_review.epo_mcp.EPO_TOOL_SCHEMA_SHA256", schema_hash):
                client.validate()
                self.assertEqual(client.usage_stats(request), {
                    "status": "success",
                    "time_range": request["time_range"],
                    "total_bytes": 123,
                    "total_mb": "0.00",
                    "total_messages": 2,
                    "entries_count": 1,
                    "entries": [{
                        "Timestamp": 1710000000,
                        "TotalResponseSize": 123,
                        "MessageCount": 2,
                        "Service": "published-data",
                    }],
                })
            with mock.patch.object(client, "_exchange", return_value={
                "content": [{"type": "text", "text": "{}"}],
            }):
                self.assertEqual(client.usage_stats(request), {
                    "status": "failed", "error_class": "mcp_protocol_error",
                })
            malformed_entries = {
                "time_range": request["time_range"],
                "total_bytes": 123,
                "total_mb": "0.00",
                "total_messages": 2,
                "entries_count": 1,
                "entries": [{"message_count": 2}],
            }
            with mock.patch.object(client, "_exchange", return_value={
                "content": [{"type": "text", "text": json.dumps(malformed_entries)}],
            }):
                result = client.usage_stats(request)
            self.assertEqual(result, {
                "status": "failed", "error_class": "mcp_protocol_error",
            })
            self.assertNotIn("message_count", json.dumps(result))
            with mock.patch.object(client, "_exchange", return_value={
                "isError": True,
                "content": [{"type": "text", "text": private}],
            }):
                result = client.usage_stats(request)
            self.assertEqual(result, {"status": "failed", "error_class": "epo_tool_failed"})
            self.assertNotIn(private, json.dumps(result))

    def test_epo_abstract_projection_keeps_found_order_and_skips_unavailable(self):
        numbers = ["EP1234567A1", "EP1234568A1"]
        evidence = {
            "provider": "epo",
            "tool": "get_patent_abstracts",
            "schema_version": "epo-patent-abstracts-evidence-v1",
            "evidence_schema_version": 1,
            "request": {"publication_numbers": numbers},
            "results": [
                {
                    "requested_publication_number": numbers[0],
                    "status": "found",
                    "publication_number": numbers[0],
                    "title": "Prior title",
                    "abstract": "Prior abstract",
                    "publication_date": "20200102",
                },
                {
                    "requested_publication_number": numbers[1],
                    "status": "abstract_unavailable",
                },
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "epo-abstracts.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
            self.assertEqual(
                project_epo_abstract_candidates(path, numbers, "20220102"),
                [{
                    "doc_id": numbers[0],
                    "title": "Prior title",
                    "abstract": "Prior abstract",
                    "publication_date": "20200102",
                }],
            )
            candidates, results = project_epo_abstract_enrichment(
                path, numbers, "20220102",
            )
            self.assertEqual(candidates[0]["doc_id"], numbers[0])
            self.assertEqual(
                [item["status"] for item in results],
                ["found", "abstract_unavailable"],
            )

    def test_epo_abstract_projection_rejects_malformed_result_table(self):
        numbers = ["EP1234567A1", "EP1234568A1"]
        evidence = {
            "provider": "epo",
            "tool": "get_patent_abstracts",
            "schema_version": "epo-patent-abstracts-evidence-v1",
            "evidence_schema_version": 1,
            "request": {"publication_numbers": numbers},
            "results": [
                {
                    "requested_publication_number": numbers[0],
                    "status": "found",
                    "publication_number": numbers[0],
                    "title": "Prior title",
                    "abstract": "Prior abstract",
                    "publication_date": "20200102",
                },
                {
                    "requested_publication_number": numbers[1],
                    "status": "abstract_unavailable",
                },
            ],
        }
        mutations = (
            lambda item: item.update(publication_number=numbers[1]),
            lambda item: item.update(publication_date="20220103"),
            lambda item: item.update(status="unknown"),
        )
        with tempfile.TemporaryDirectory() as directory:
            for index, mutate in enumerate(mutations):
                with self.subTest(index=index):
                    bad = {**evidence, "results": [dict(item) for item in evidence["results"]]}
                    mutate(bad["results"][0])
                    path = Path(directory) / f"malformed-{index}.json"
                    path.write_text(json.dumps(bad), encoding="utf-8")
                    with self.assertRaisesRegex(EpoMcpError, "epo_abstract_evidence_invalid"):
                        project_epo_abstract_candidates(path, numbers, "20220102")

    def test_source_accepts_exact_project_launcher(self):
        with tempfile.TemporaryDirectory() as directory:
            root, settings = fake_patent_source(Path(directory))
            binary = root / "mcp_servers_mac/epo-ops-mcp/epo-ops-mcp"
            launcher = root / "scripts/mcp_launcher.py"
            launcher.parent.mkdir()
            launcher.write_text(
                "#!/usr/bin/env python3\nimport os, sys\nos.execv(sys.argv[3], [sys.argv[3]])\n",
                encoding="utf-8",
            )
            launcher.chmod(0o700)
            settings.write_text(
                "[mcp_servers.epo]\n"
                'type = "stdio"\n'
                f"command = {json.dumps(sys.executable)}\n"
                f"args = [{json.dumps(str(launcher))}, "
                f"{json.dumps('epo')}, {json.dumps('--')}, {json.dumps(str(binary))}]\n"
                "[mcp_servers.epo.env]\n"
                f"EPO_CLIENT_KEY = {json.dumps('test-client-key')}\n"
                f"EPO_CLIENT_SECRET = {json.dumps('test-client-secret')}\n",
                encoding="utf-8",
            )
            source = load_patent_source(
                root, codex_config=settings,
                expected_contract_sha256=contract_sha256(root)
            )
            client = EpoMcpClient(source, timeout_seconds=10)
            schema_hash = hashlib.sha256(json.dumps(
                FAKE_EPO_SCHEMAS, sort_keys=True, separators=(",", ":")
            ).encode()).hexdigest()
            with mock.patch("patent_review.epo_mcp.EPO_TOOL_SCHEMA_SHA256", schema_hash):
                client.validate()
            client.close()
            self.assertEqual(source.command[1:], (str(launcher), "epo", "--", str(binary)))

    def test_epo_sections_accept_only_exact_heading_lines(self):
        fulltext = (
            "【说明书】\n"
            "说明书正文。根据权利要求1记载的对象数据。\n"
            "【权利要求书】\n"
            "1. 对象数据处理方法。"
        )
        sections = EpoMcpClient._sections(fulltext)
        self.assertEqual(sections["description"], "说明书正文。根据权利要求1记载的对象数据。")
        self.assertEqual(sections["claims"], "1. 对象数据处理方法。")

    def test_source_missing_contract_drift_and_tool_schema_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root, settings = fake_patent_source(parent)
            expected = contract_sha256(root)
            with self.assertRaisesRegex(PatentSourceError, "patent_source_unavailable"):
                load_patent_source(parent / "missing", codex_config=settings)
            skill_path = root / ".agents/skills/patent-workflow/SKILL.md"
            skill_path.write_text("drifted", encoding="utf-8")
            with self.assertRaisesRegex(PatentSourceError, "patent_source_contract_mismatch"):
                load_patent_source(
                    root, codex_config=settings, expected_contract_sha256=expected
                )
            skill_path.write_text(
                f"contract-0 {root}\n", encoding="utf-8"
            )
            role_path = root / ".codex/agents/reply.toml"
            original_role = role_path.read_bytes()
            role_path.write_bytes(original_role + b"\n")
            with self.assertRaisesRegex(PatentSourceError, "patent_source_contract_mismatch"):
                load_patent_source(
                    root, codex_config=settings, expected_contract_sha256=expected
                )
            role_path.write_bytes(original_role)
            source = load_patent_source(
                root, codex_config=settings,
                expected_contract_sha256=contract_sha256(root)
            )
            client = EpoMcpClient(source, timeout_seconds=10)
            with self.assertRaisesRegex(EpoMcpError, "mcp_tool_contract_mismatch"):
                client.validate()
            client.close()

    def test_source_rejects_malformed_or_missing_agent_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            root, settings = fake_patent_source(Path(directory))
            role_path = root / ".codex/agents/search.toml"
            role_path.write_text('name = [', encoding="utf-8")
            with self.assertRaisesRegex(PatentSourceError, "patent_source_unavailable"):
                load_patent_source(
                    root, codex_config=settings,
                    expected_contract_sha256=contract_sha256(root)
                )
            role_path.write_text('name = "search"\n', encoding="utf-8")
            with self.assertRaisesRegex(PatentSourceError, "patent_source_unavailable"):
                load_patent_source(
                    root, codex_config=settings,
                    expected_contract_sha256=contract_sha256(root)
                )

    def test_protocol_errors_and_formal_artifacts_never_echo_source_private_text(self):
        private = "private-client-secret"
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root, settings = fake_patent_source(parent, private)
            source = load_patent_source(
                root, codex_config=settings,
                expected_contract_sha256=contract_sha256(root)
            )
            client = EpoMcpClient(source)
            request = {"keywords": "ti=object", "max_results": 100,
                       "pub_date_before": "20220102"}
            tool_error = {
                "isError": True,
                "content": [{"type": "text", "text": private + " upstream body"}],
            }
            with mock.patch.object(client, "_start"), mock.patch.object(
                client, "_exchange", return_value=tool_error
            ):
                result = client.search(request)
            self.assertEqual(result, {"status": "failed", "error_class": "epo_tool_failed"})
            self.assertNotIn(private, json.dumps(result))
            with mock.patch.object(client, "_start"), mock.patch.object(
                client,
                "_exchange",
                return_value={
                    "isError": True,
                    "content": [{"type": "text", "text": "CQL 必须包含字段前缀"}],
                },
            ):
                result = client.search(request)
            self.assertEqual(result, {"status": "failed", "error_class": "epo_cql_invalid"})
            with mock.patch.object(client, "_start"), mock.patch.object(
                client,
                "_exchange",
                return_value={"content": [{"type": "text", "text": private}]},
            ):
                result = client.search(request)
            self.assertEqual(result, {"status": "failed", "error_class": "mcp_protocol_error"})
            self.assertNotIn(private, json.dumps(result))

            workspace_root = parent / "workspace"
            routes, runtime = formal_routes()
            create_case_from_identifier(
                workspace_root, APPLICATION_ID,
                {"google_patents": lambda _value: {
                    **identity(),
                    "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
                }},
                execution_profile="formal", routes=routes,
            )
            target = {
                "status": "success", "publication_number": CASE_ID,
                "application_number": APPLICATION_ID, "source_format": "html",
                "complete": True, "sections": {
                    "abstract": "a", "description": "d", "claims": CLAIM,
                },
                "fulltext": TARGET_TEXT,
                "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
            }
            run_case(
                workspace_root, CASE_ID,
                fetch_sources={
                    "google_patents_pdf": lambda _context: {"status": "failed", "error": "x"},
                    "google_patents_html": lambda _context: target,
                },
                task_info_builder=lambda _context: task_info(), feature_agent=feature,
                execution_profile="formal", routes=routes, runtime_candidates=runtime,
            )
            fixture_agents = agents()
            with mock.patch("patent_review.runner.build_model", side_effect=lambda value: value), mock.patch(
                "patent_review.runner.create_langchain_m3_agent",
                side_effect=lambda role, _candidate, _workspace, _prompt: fixture_agents[role],
            ):
                run_case(
                    workspace_root, CASE_ID, fetch_sources={}, execution_profile="formal",
                    routes=routes, runtime_candidates=runtime,
                    epo_search=lambda request: M3Test.search_success(request),
                    compare_fetch_source=lambda request: {
                        **M3Test.fetch_success(request),
                        "evidence_ref": "https://ops.epo.org/3.2/rest-services/published-data",
                    },
                    m3_prompts=source.prompts,
                )
            persisted = b"".join(
                path.read_bytes() for path in (workspace_root / CASE_ID).rglob("*")
                if path.is_file()
            )
            self.assertNotIn(str(root).encode(), persisted)
            self.assertNotIn(private.encode(), persisted)

    def test_formal_cli_injects_epo_search_and_fetch_and_closes_client(self):
        fake_epo = mock.Mock()
        source = mock.Mock(prompts={role: role for role in ("search", "screen", "compare")})
        output = io.StringIO()
        configured = {role: [] for role in ("search", "screen", "fetch", "compare")}
        with mock.patch("patent_review.cli._runtime", return_value=("formal", {}, configured)), mock.patch(
            "patent_review.cli.load_patent_source", return_value=source
        ), mock.patch("patent_review.cli.EpoMcpClient", return_value=fake_epo), mock.patch(
            "patent_review.cli.formal_fetch_sources", return_value={}
        ), mock.patch(
            "patent_review.cli.run_case", return_value={"case_id": CASE_ID, "status": "compare_selected"}
        ) as run, contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["case", "run", CASE_ID, "--m4-3"]), 0)
        self.assertIs(run.call_args.kwargs["epo_search"], fake_epo.search)
        self.assertTrue(run.call_args.kwargs["m4_3"])
        compare_source = run.call_args.kwargs["compare_fetch_source"]
        self.assertIs(compare_source["epo_fulltext"], fake_epo.fetch)
        self.assertEqual(set(compare_source), {
            "google_patents_pdf", "google_patents_html", "public_official_pdf", "epo_fulltext",
        })
        self.assertTrue(all(callable(compare_source[name]) for name in (
            "google_patents_pdf", "google_patents_html",
        )))
        self.assertIs(run.call_args.kwargs["m3_prompts"], source.prompts)
        self.assertTrue(callable(run.call_args.kwargs["patsnap_search"]))
        self.assertIs(run.call_args.kwargs["epo_abstracts"], fake_epo.abstracts)
        self.assertIs(run.call_args.kwargs["epo_usage_stats"], fake_epo.usage_stats)
        fake_epo.validate.assert_called_once_with()
        fake_epo.close.assert_called_once_with()
        self.assertEqual(json.loads(output.getvalue())["status"], "compare_selected")

    def test_formal_cli_m52_initializes_epo_m3_dependencies(self):
        fake_epo = mock.Mock()
        source = mock.Mock(prompts={role: role for role in ("search", "screen", "compare")})
        configured = {role: [] for role in ("search", "screen", "fetch", "compare")}
        with mock.patch("patent_review.cli._runtime", return_value=("formal", {}, configured)), mock.patch(
            "patent_review.cli.load_patent_source", return_value=source
        ), mock.patch("patent_review.cli.EpoMcpClient", return_value=fake_epo), mock.patch(
            "patent_review.cli.formal_fetch_sources", return_value={}
        ), mock.patch(
            "patent_review.cli.run_case", return_value={"case_id": CASE_ID, "status": "m5_2"}
        ) as run:
            self.assertEqual(cli.main(["case", "run", CASE_ID, "--m5-2"]), 0)
        kwargs = run.call_args.kwargs
        self.assertTrue(kwargs["m5_2"])
        self.assertIs(kwargs["epo_search"], fake_epo.search)
        self.assertIs(kwargs["epo_abstracts"], fake_epo.abstracts)
        self.assertIs(kwargs["epo_usage_stats"], fake_epo.usage_stats)
        self.assertIs(kwargs["compare_fetch_source"]["epo_fulltext"], fake_epo.fetch)
        fake_epo.validate.assert_called_once_with()
        fake_epo.close.assert_called_once_with()

    def test_lazy_patsnap_loads_on_first_search_reuses_and_closes_once(self):
        source_root = Path("/source")
        secrets_file = Path("/secrets.toml")
        fake_source = mock.sentinel.source
        fake_client = mock.Mock()
        fake_client.search.side_effect = [{"status": "first"}, {"status": "second"}]
        with mock.patch(
            "patent_review.cli.load_patsnap_source", return_value=fake_source
        ) as load, mock.patch(
            "patent_review.cli.PatsnapMcpClient", return_value=fake_client
        ) as client:
            search, close = cli._lazy_patsnap_tools(source_root, secrets_file)
            load.assert_not_called()
            client.assert_not_called()
            self.assertEqual(search({"query": 1}), {"status": "first"})
            load.assert_called_once_with(source_root, secrets_file=secrets_file)
            client.assert_called_once_with(fake_source)
            fake_client.validate.assert_called_once_with()
            self.assertEqual(search({"query": 2}), {"status": "second"})
            self.assertEqual(load.call_count, 1)
            self.assertEqual(client.call_count, 1)
            close()
            close()
        fake_client.close.assert_called_once_with()


class M3SchemaRepairTest(unittest.TestCase):
    def setUp(self):
        self.formal_fetch_calls = 0
        self._prepare_formal_case()

    def _prepare_formal_case(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace_root = Path(temporary.name) / "workspace"
        self.routes, self.runtime = formal_routes()
        create_case_from_identifier(
            self.workspace_root,
            APPLICATION_ID,
            {"google_patents": lambda _value: {
                **identity(),
                "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
            }},
            execution_profile="formal",
            routes=self.routes,
        )
        target = {
            "status": "success",
            "publication_number": CASE_ID,
            "application_number": APPLICATION_ID,
            "source_format": "html",
            "complete": True,
            "sections": {
                "abstract": "用于测试的摘要。",
                "description": "这里是完整说明书。",
                "claims": CLAIM,
            },
            "fulltext": TARGET_TEXT,
            "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
        }
        self.assertEqual(
            run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={
                    "google_patents_pdf": lambda _context: {
                        "status": "failed", "error": "offline_pdf_unavailable",
                    },
                    "google_patents_html": lambda _context: target,
                },
                task_info_builder=lambda _context: task_info(),
                feature_agent=feature,
                execution_profile="formal",
                routes=self.routes,
                runtime_candidates=self.runtime,
            )["status"],
            "feature_selected",
        )
        self.workspace = self.workspace_root / CASE_ID
        self.database = self.workspace / "workflow.sqlite"

    def _run_formal_m3(
        self,
        *,
        schema_failures=None,
        missing_failures=None,
        missing_non_dict_roles=(),
        missing_unserializable_roles=(),
        artifact_read_failures=None,
        artifact_read_calls=None,
        artifact_read_paths=None,
        technical_failures=None,
        response_overrides=None,
        candidates=None,
        candidate_batches=None,
        m4_3=False,
        resume=False,
        barriers=None,
        partial_previous_compare_reads=None,
        repeat_partial_previous_compare_reads=False,
        skip_required_reads=(),
        trust_failure_after_path_error=False,
        fetch_responses=None,
        fetch_until_success=False,
        post_tool_technical_failures=(),
        fetch_source_map=False,
    ):
        schema_failures = {} if schema_failures is None else schema_failures
        missing_failures = {} if missing_failures is None else missing_failures
        artifact_read_failures = (
            {} if artifact_read_failures is None else artifact_read_failures
        )
        artifact_read_calls = {} if artifact_read_calls is None else artifact_read_calls
        artifact_read_paths = {} if artifact_read_paths is None else artifact_read_paths
        technical_failures = {} if technical_failures is None else technical_failures
        response_overrides = {} if response_overrides is None else response_overrides
        candidates = [CANDIDATE] if candidates is None else candidates
        barriers = {} if barriers is None else barriers
        fetch_responses = [] if fetch_responses is None else list(fetch_responses)
        post_tool_technical_failures = set(post_tool_technical_failures)
        self.graphs = {}
        graphs_lock = threading.Lock()

        def create_graph(**kwargs):
            role = kwargs["name"]
            candidate = kwargs["model"]
            graph = SchemaRepairGraph(
                role,
                kwargs["tools"],
                schema_failures=schema_failures.get(role, 0),
                response_overrides=response_overrides,
                missing_failures=missing_failures.get(role, 0),
                missing_non_dict=role in missing_non_dict_roles,
                missing_unserializable=role in missing_unserializable_roles,
                artifact_read_failures=artifact_read_failures.get(role, 0),
                artifact_read_calls=artifact_read_calls.get(role, 1),
                artifact_read_path=artifact_read_paths.get(role, "invented-model-artifact"),
                technical_error=technical_failures.get((role, candidate.provider)),
                technical_error_after_tools=(
                    "model_timeout"
                    if (role, candidate.provider) in post_tool_technical_failures
                    else None
                ),
                fetch_until_success=fetch_until_success,
                barrier=barriers.get(role),
                partial_previous_compare_reads=partial_previous_compare_reads,
                repeat_partial_previous_compare_reads=repeat_partial_previous_compare_reads,
                skip_required_reads=skip_required_reads,
                trust_failure_after_path_error=trust_failure_after_path_error,
            )
            with graphs_lock:
                self.graphs.setdefault(role, []).append(graph)
            return graph

        def compare_source(context):
            self.formal_fetch_calls += 1
            if fetch_responses:
                return fetch_responses.pop(0)
            doc_id = context["doc_id"]
            fulltext = (
                f"# {doc_id}\n\nDescription\n\nDescription.\n\n"
                "Claims\n\n1. Object data."
            )
            return {
                "status": "success",
                "doc_id": doc_id,
                "source_format": "epo",
                "complete": True,
                "sections": {
                    "description": "Description.",
                    "claims": "1. Object data.",
                },
                "evidence_ref": "https://ops.epo.org/3.2/rest-services/published-data",
                "raw_fulltext": fulltext,
                "fulltext": fulltext,
            }

        search_calls = 0

        def search_response(_request):
            nonlocal search_calls
            search_calls += 1
            values = (
                candidates
                if candidate_batches is None
                else candidate_batches[min(search_calls - 1, len(candidate_batches) - 1)]
            )
            return {
                "status": "success",
                "results": values,
                "total_results": len(values),
            }

        with mock.patch(
            "patent_review.runner.build_model", side_effect=lambda value: value
        ), mock.patch("langchain.agents.create_agent", side_effect=create_graph):
            compare_fetch_source = (
                {
                    source: compare_source
                    for source in (
                        "google_patents_pdf", "google_patents_html",
                        "public_official_pdf", "epo_fulltext",
                    )
                }
                if fetch_source_map else compare_source
            )
            return run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                epo_search=search_response,
                compare_fetch_source=compare_fetch_source,
                m4_3=m4_3,
                resume=resume,
                execution_profile="formal",
                routes=self.routes,
                runtime_candidates=self.runtime,
                m3_prompts={
                    role: f"source contract {role}"
                    for role in ("search", "screen", "compare")
                },
            )

    def _validation_summaries(self, task_key):
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT relative_path FROM artifacts
                WHERE task_key = ? AND kind = 'validation_summary'
                ORDER BY relative_path
                """,
                (task_key,),
            ).fetchall()
        return [json.loads((self.workspace / row[0]).read_text()) for row in rows]

    def test_formal_google_source_errors_are_recoverable_and_agent_selects_html(self):
        sections = {
            "abstract": "Abstract evidence.",
            "description": "Description evidence.",
            "claims": "1. Object data.",
        }
        fulltext = f"# {DOC_ID}\n\n" + "\n\n".join(
            f"{name.title()}\n\n{value}" for name, value in sections.items()
        )
        html = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "html",
            "complete": True,
            "sections": sections,
            "raw_fulltext": fulltext,
            "fulltext": fulltext,
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }
        for reason in ("invalid_pdf_magic", "invalid_content_type", "http_status_503"):
            with self.subTest(reason=reason):
                self._prepare_formal_case()
                before = self.formal_fetch_calls
                result = self._run_formal_m3(
                    fetch_responses=[
                        {"status": "failed", "error": reason}, html,
                    ],
                    fetch_until_success=True,
                    fetch_source_map=True,
                )
                self.assertEqual(result["status"], "compare_selected")
                self.assertEqual(self.formal_fetch_calls - before, 2)
                with sqlite3.connect(self.database) as connection:
                    rows = connection.execute(
                        """
                        SELECT status, error_class, result_summary_json FROM tool_calls
                        WHERE task_key = ? AND tool_name = 'fetch_source'
                        ORDER BY call_seq
                        """,
                        (f"fetch:{DOC_ID}",),
                    ).fetchall()
                self.assertEqual(rows[0][0:2], ("failed", reason))
                self.assertEqual(rows[1][0:2], ("completed", None))
                with sqlite3.connect(self.database) as connection:
                    tool_rows = connection.execute(
                        """
                        SELECT tool_name, status FROM tool_calls
                        WHERE task_key = ? ORDER BY call_seq
                        """,
                        (f"fetch:{DOC_ID}",),
                    ).fetchall()
                self.assertEqual([row[:2] for row in tool_rows], [
                    ("read_file", "completed"),
                    ("fetch_source", "failed"),
                    ("fetch_source", "completed"),
                    ("submit_fetch", "completed"),
                ])

    def test_formal_unknown_adapter_error_is_fatal_without_fallback(self):
        with self.assertRaisesRegex(M2Error, "fetch_source_protocol_error"):
            self._run_formal_m3(
                fetch_responses=[{
                    "status": "failed", "error": "IDENTITY_MISMATCH",
                }],
                fetch_until_success=True,
                fetch_source_map=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT tool_name, status, error_class, result_summary_json
                FROM tool_calls WHERE task_key = ? ORDER BY call_seq
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertEqual([row[:3] for row in rows], [
            ("read_file", "completed", None),
            ("fetch_source", "failed", "fetch_source_protocol_error"),
        ])
        self.assertNotIn("IDENTITY_MISMATCH", rows[-1][3])
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_formal_terminal_history_mutation_is_rejected_before_fetch_agent(self):
        secret = "sensitive-untrusted-reason"
        with self.assertRaisesRegex(M2Error, "fetch_needs_input:sources_exhausted"):
            self._run_formal_m3(
                fetch_responses=[{
                    "status": "failed", "error": "network_failed",
                }],
                fetch_source_map=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT attempt_id, call_seq, result_summary_json
                FROM tool_calls WHERE task_key = ? AND tool_name = 'fetch_source'
                ORDER BY call_seq DESC LIMIT 1
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchone()
            before = connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM attempts WHERE task_key = ?) AS attempts,
                    (SELECT count(*) FROM model_calls WHERE task_key = ?) AS models,
                    (SELECT count(*) FROM tool_calls WHERE task_key = ?) AS tools
                """,
                (f"fetch:{DOC_ID}", f"fetch:{DOC_ID}", f"fetch:{DOC_ID}"),
            ).fetchone()
            artifact_paths = [item[0] for item in connection.execute(
                "SELECT relative_path FROM artifacts WHERE task_key = ?",
                (f"fetch:{DOC_ID}",),
            ).fetchall()]
        attempt_id, call_seq, summary_json = row
        summary = {**json.loads(summary_json), "reason_code": secret}
        with sqlite3.connect(self.database) as connection:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "terminal tool call is immutable"):
                connection.execute(
                    """
                    UPDATE tool_calls SET result_summary_json = ?
                    WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
                    """,
                    (
                        json.dumps(summary, ensure_ascii=False, sort_keys=True),
                        CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq,
                    ),
                )
            self.assertEqual(connection.execute(
                """
                SELECT result_summary_json FROM tool_calls
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
                """,
                (CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq),
            ).fetchone()[0], summary_json)
        html = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "html",
            "complete": True,
            "sections": {
                "abstract": "Abstract evidence.",
                "description": "Description evidence.",
                "claims": "1. Object data.",
            },
            "raw_fulltext": (
                f"# {DOC_ID}\n\nAbstract\n\nAbstract evidence.\n\n"
                "Description\n\nDescription evidence.\n\n"
                "Claims\n\n1. Object data."
            ),
            "fulltext": (
                f"# {DOC_ID}\n\nAbstract\n\nAbstract evidence.\n\n"
                "Description\n\nDescription evidence.\n\n"
                "Claims\n\n1. Object data."
            ),
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }
        result = self._run_formal_m3(
            fetch_responses=[
                {"status": "failed", "error": "network_failed"}, html,
            ],
            fetch_until_success=True, fetch_source_map=True, resume=True,
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(self.formal_fetch_calls, 3)
        with sqlite3.connect(self.database) as connection:
            after = connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM attempts WHERE task_key = ?) AS attempts,
                    (SELECT count(*) FROM model_calls WHERE task_key = ?) AS models,
                    (SELECT count(*) FROM tool_calls WHERE task_key = ?) AS tools
                """,
                (f"fetch:{DOC_ID}", f"fetch:{DOC_ID}", f"fetch:{DOC_ID}"),
            ).fetchone()
        self.assertGreater(after[0], before[0])
        self.assertTrue(all(
            secret.encode() not in (self.workspace / path).read_bytes()
            for path in artifact_paths
        ))

    def test_formal_terminal_receipt_binding_is_immutable(self):
        html = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "html",
            "complete": True,
            "sections": {
                "abstract": "Abstract evidence.",
                "description": "Description evidence.",
                "claims": "1. Object data.",
            },
            "raw_fulltext": (
                f"# {DOC_ID}\n\nAbstract\n\nAbstract evidence.\n\n"
                "Description\n\nDescription evidence.\n\n"
                "Claims\n\n1. Object data."
            ),
            "fulltext": (
                f"# {DOC_ID}\n\nAbstract\n\nAbstract evidence.\n\n"
                "Description\n\nDescription evidence.\n\n"
                "Claims\n\n1. Object data."
            ),
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }

        for case in ("missing_receipt_fields", "source_binding", "valid"):
            with self.subTest(case=case):
                self._prepare_formal_case()
                with self.assertRaisesRegex(M2Error, "fetch_needs_input:sources_exhausted"):
                    self._run_formal_m3(
                        fetch_responses=[{
                            "status": "failed", "error": "network_failed",
                        }],
                        fetch_source_map=True,
                    )
                initial_calls = self.formal_fetch_calls
                with sqlite3.connect(self.database) as connection:
                    row = connection.execute(
                        """
                        SELECT t.attempt_id, t.call_seq, t.args_json,
                               t.result_summary_json, a.attempt_dir
                        FROM tool_calls AS t
                        JOIN attempts AS a
                          ON a.case_id = t.case_id
                         AND a.task_key = t.task_key
                         AND a.attempt_id = t.attempt_id
                        WHERE t.case_id = ? AND t.task_key = ?
                          AND t.tool_name = 'fetch_source'
                        ORDER BY t.call_seq DESC LIMIT 1
                        """,
                        (CASE_ID, f"fetch:{DOC_ID}"),
                    ).fetchone()
                attempt_id, call_seq, args_json, summary_json, attempt_dir = row
                args = json.loads(args_json)
                summary = json.loads(summary_json)
                self.assertEqual(args["source"], "google_patents_pdf")
                tampered = None
                if case == "missing_receipt_fields":
                    tampered = {
                        **summary,
                        "receipt_path": "forged-receipt.json",
                        "receipt_sha256": "0" * 64,
                    }
                elif case == "source_binding":
                    tampered = {
                        **summary,
                        "source": "google_patents_html",
                        "receipt_id": f"{attempt_id}:google_patents_html:{DOC_ID}",
                    }
                if tampered is not None:
                    with sqlite3.connect(self.database) as connection:
                        with self.assertRaisesRegex(
                            sqlite3.IntegrityError, "terminal tool call is immutable"
                        ):
                            connection.execute(
                                """
                                UPDATE tool_calls SET result_summary_json = ?
                                WHERE case_id = ? AND task_key = ?
                                  AND attempt_id = ? AND call_seq = ?
                                """,
                                (
                                    json.dumps(tampered, ensure_ascii=False, sort_keys=True),
                                    CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq,
                                ),
                            )
                        self.assertEqual(connection.execute(
                            """
                            SELECT result_summary_json FROM tool_calls
                            WHERE case_id = ? AND task_key = ?
                              AND attempt_id = ? AND call_seq = ?
                            """,
                            (CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq),
                        ).fetchone()[0], summary_json)
                result = self._run_formal_m3(
                    fetch_responses=[
                        {"status": "failed", "error": "network_failed"}, html,
                    ],
                    fetch_until_success=True,
                    fetch_source_map=True,
                    resume=True,
                )
                self.assertEqual(result["status"], "compare_selected")
                self.assertEqual(self.formal_fetch_calls - initial_calls, 2)
                facts = self.graphs["fetch"][0].messages[0]["existing_receipts"]
                self.assertEqual(len(facts), 1)
                self.assertEqual(
                    (facts[0]["source"], facts[0]["status"], facts[0]["reason_code"]),
                    ("google_patents_pdf", "recoverable", "network_failed"),
                )

    def test_formal_historical_fatal_receipt_blocks_a_different_source_on_resume(self):
        html = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "html",
            "complete": True,
            "sections": {
                "abstract": "Abstract evidence.",
                "description": "Description evidence.",
                "claims": "1. Object data.",
            },
            "raw_fulltext": f"# {DOC_ID}\n\nAbstract\n\nDescription\n\nClaims",
            "fulltext": f"# {DOC_ID}\n\nAbstract\n\nDescription\n\nClaims",
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }
        with self.assertRaisesRegex(M2Error, "identity_mismatch"):
            self._run_formal_m3(
                fetch_responses=[
                    {"status": "failed", "error": "identity_mismatch"},
                ],
                fetch_source_map=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        with self.assertRaisesRegex(M2Error, "identity_mismatch"):
            self._run_formal_m3(
                fetch_responses=[html], fetch_source_map=True, resume=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_formal_unknown_historical_fatal_error_class_is_sanitized(self):
        secret = "private_secret_token"
        with self.assertRaisesRegex(M2Error, "identity_mismatch"):
            self._run_formal_m3(
                fetch_responses=[{
                    "status": "failed", "error": "identity_mismatch",
                }],
                fetch_source_map=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT t.attempt_id, t.call_seq, t.result_summary_json, t.error_class,
                       a.attempt_dir
                FROM tool_calls AS t
                JOIN attempts AS a
                  ON a.case_id = t.case_id
                 AND a.task_key = t.task_key
                 AND a.attempt_id = t.attempt_id
                WHERE t.case_id = ? AND t.task_key = ?
                  AND t.tool_name = 'fetch_source'
                ORDER BY t.call_seq DESC LIMIT 1
                """,
                (CASE_ID, f"fetch:{DOC_ID}"),
            ).fetchone()
        attempt_id, call_seq, summary_json, error_class, _attempt_dir = row
        summary = {
            **json.loads(summary_json),
            "reason_code": secret,
            "error_class": secret,
        }
        with sqlite3.connect(self.database) as connection:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "terminal tool call is immutable"):
                connection.execute(
                    """
                    UPDATE tool_calls
                    SET result_summary_json = ?, error_class = ?
                    WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
                    """,
                    (
                        json.dumps(summary, ensure_ascii=False, sort_keys=True), secret,
                        CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq,
                    ),
                )
            self.assertEqual(connection.execute(
                """
                SELECT result_summary_json, error_class FROM tool_calls
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
                """,
                (CASE_ID, f"fetch:{DOC_ID}", attempt_id, call_seq),
            ).fetchone(), (summary_json, error_class))
            before = connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM attempts WHERE task_key = ?) AS attempts,
                    (SELECT count(*) FROM model_calls WHERE task_key = ?) AS models,
                    (SELECT count(*) FROM tool_calls WHERE task_key = ?) AS tools,
                    (SELECT count(*) FROM artifacts WHERE task_key = ?) AS artifacts
                """,
                (
                    f"fetch:{DOC_ID}", f"fetch:{DOC_ID}",
                    f"fetch:{DOC_ID}", f"fetch:{DOC_ID}",
                ),
            ).fetchone()

        with self.assertRaisesRegex(M2Error, "identity_mismatch"):
            self._run_formal_m3(
                fetch_responses=[], fetch_source_map=True, resume=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        self.assertEqual(self.graphs.get("fetch", []), [])
        with sqlite3.connect(self.database) as connection:
            after = connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM attempts WHERE task_key = ?) AS attempts,
                    (SELECT count(*) FROM model_calls WHERE task_key = ?) AS models,
                    (SELECT count(*) FROM tool_calls WHERE task_key = ?) AS tools,
                    (SELECT count(*) FROM artifacts WHERE task_key = ?) AS artifacts
                """,
                (
                    f"fetch:{DOC_ID}", f"fetch:{DOC_ID}",
                    f"fetch:{DOC_ID}", f"fetch:{DOC_ID}",
                ),
            ).fetchone()
        self.assertEqual(after, before)
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_formal_historical_tampered_success_blocks_a_different_source_on_resume(self):
        pdf_text = (
            f"{DOC_ID}\n\nAbstract evidence.\n\nDescription evidence.\n\n"
            "Claims evidence."
        )
        pdf = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "pdf",
            "complete": True,
            "extracted_text": pdf_text,
            "raw_fulltext": pdf_text,
            "fulltext": pdf_text,
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }
        with self.assertRaisesRegex(M2Error, "all fetch"):
            self._run_formal_m3(
                fetch_responses=[pdf],
                fetch_source_map=True,
                post_tool_technical_failures={
                    ("fetch", "primary"), ("fetch", "fallback"),
                },
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                ORDER BY rowid LIMIT 1
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchone()
        receipt_path = json.loads(row[0])["receipt_path"]
        receipt = json.loads((self.workspace / receipt_path).read_text(encoding="utf-8"))
        source_artifact = self.workspace / receipt["source_path"]
        os.chmod(source_artifact, 0o644)
        source_artifact.write_text(
            "tampered", encoding="utf-8"
        )
        html = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "html",
            "complete": True,
            "sections": {
                "abstract": "Abstract evidence.",
                "description": "Description evidence.",
                "claims": "1. Object data.",
            },
            "raw_fulltext": f"# {DOC_ID}\n\nAbstract\n\nDescription\n\nClaims",
            "fulltext": f"# {DOC_ID}\n\nAbstract\n\nDescription\n\nClaims",
            "evidence_ref": f"https://patents.google.com/patent/{DOC_ID}/en",
        }
        with self.assertRaisesRegex(M2Error, "fetch_receipt_integrity_failed"):
            self._run_formal_m3(
                fetch_responses=[html], fetch_source_map=True, resume=True,
            )
        self.assertEqual(self.formal_fetch_calls, 1)
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_formal_fetch_cannot_skip_screen_read(self):
        with self.assertRaisesRegex(M2Error, "screen_read_required"):
            self._run_formal_m3(
                skip_required_reads={"fetch"}, fetch_source_map=True,
            )
        self.assertEqual(self.formal_fetch_calls, 0)
        self.assertEqual(self.graphs["fetch"][0].read_paths, [])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT tool_name, status, error_class FROM tool_calls
                WHERE task_key = ? ORDER BY call_seq
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertEqual(rows, [
            ("fetch_source", "failed", "screen_read_required"),
            ("finish_fetch", "completed", None),
        ])
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))

    def test_formal_fetch_fatal_state_is_shared_and_does_not_fallback(self):
        bad = {
            "status": "success",
            "doc_id": "EP3416029A2",
            "source_format": "pdf",
            "complete": True,
            "raw_fulltext": "EP3416029A2 text",
            "fulltext": "EP3416029A2 text",
            "evidence_ref": "https://patents.google.com/patent/EP3416029A2/en",
            "extracted_text": "EP3416029A2 text",
        }
        with self.assertRaisesRegex(M2Error, "compare_fetch_identity_mismatch"):
            self._run_formal_m3(
                fetch_responses=[bad],
                fetch_source_map=True,
            )
        self.assertEqual(len(self.graphs["fetch"]), 1)
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status, error_class FROM attempts WHERE task_key = ?",
                (f"fetch:{DOC_ID}",),
            ).fetchone(), ("failed", "compare_fetch_identity_mismatch"))

    def test_formal_fetch_does_not_require_legacy_fetch_prompt(self):
        self.assertEqual(
            self._run_formal_m3()["status"],
            "compare_selected",
        )

    def test_formal_fetch_transport_fallback_reuses_persisted_receipt(self):
        raw_fulltext = (
            "【说明书】\n"
            "Description.\n"
            "【权利要求书】\n"
            "1. Object data."
        )
        epo = {
            "status": "success",
            "doc_id": DOC_ID,
            "source_format": "epo",
            "complete": True,
            "sections": {
                "description": "Description.",
                "claims": "1. Object data.",
            },
            "evidence_ref": "https://ops.epo.org/3.2/rest-services/published-data",
            "raw_fulltext": raw_fulltext,
            "fulltext": f"# {DOC_ID}\n\n{raw_fulltext}",
        }
        result = self._run_formal_m3(
            fetch_responses=[epo],
            post_tool_technical_failures={("fetch", "primary")},
        )
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual(self.formal_fetch_calls, 1)
        self.assertNotIn(DOC_ID, raw_fulltext)
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT attempt_id, candidate_position, status,
                       execution_mode, source_attempt_id
                FROM attempts WHERE task_key = ? ORDER BY attempt_id
                """,
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertEqual(attempts[0][1:], (1, "failed", "run", None))
        self.assertEqual(attempts[1][1:], (1, "failed", "reuse", attempts[0][0]))
        self.assertEqual(attempts[2][1:], (2, "completed", "reuse", attempts[1][0]))

    @staticmethod
    def _m4_3_gap_kwargs():
        first = [
            CANDIDATE,
            {**CANDIDATE, "doc_id": "US20220000002A1"},
        ]
        follow_up = [{**CANDIDATE, "doc_id": "US20220000003A1"}]

        def compare(message):
            return {"feature_comparisons": [{
                "feature_id": "F1",
                "conclusion": (
                    "disclosed"
                    if "previous_compares" in message["packet"]["inputs"]
                    else "not_disclosed"
                ),
                "evidence": "Object data.",
            }]}

        return {
            "m4_3": True,
            "candidate_batches": [first, follow_up],
            "response_overrides": {"compare": compare},
        }, follow_up[0]["doc_id"]

    def test_screen_schema_repair_reuses_one_attempt_and_preserves_identity(self):
        result = self._run_formal_m3(schema_failures={"screen": 1})
        self.assertEqual(result["status"], "compare_selected")
        screen_graphs = self.graphs["screen"]
        self.assertEqual((len(screen_graphs), screen_graphs[0].calls), (1, 2))
        feedback = screen_graphs[0].messages[1]["validation_feedback"]
        self.assertEqual(feedback["role"], "screen")
        self.assertEqual(feedback["error_code"], "structured_output_validation_failed")
        self.assertEqual(feedback["field_paths"], ["decision"])
        self.assertNotIn("candidate", feedback)

        selection = current_selection(self.database, CASE_ID, "screen:round_001")
        value = json.loads((self.workspace / selection["artifact_path"]).read_text())
        self.assertEqual((value["decision"], value["doc_id"]), ("selected", DOC_ID))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'screen:round_001' ORDER BY attempt_id
                """
            ).fetchall()
            calls = connection.execute(
                """
                SELECT candidate_position, provider, model, reasoning_effort_requested
                FROM model_calls WHERE task_key = 'screen:round_001' ORDER BY call_seq
                """
            ).fetchall()
        expected = self.runtime["screen"][0]
        self.assertEqual(attempts, [(1, "completed", None)])
        self.assertEqual(calls, [
            (1, expected.provider, expected.model, expected.reasoning_effort_requested),
            (1, expected.provider, expected.model, expected.reasoning_effort_requested),
        ])
        summaries = self._validation_summaries("screen:round_001")
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["error_class"], "m3_schema_validation_failed")
        self.assertRegex(summaries[0]["output_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn(
            b"raw-schema-output-screen",
            b"".join(path.read_bytes() for path in self.workspace.rglob("*") if path.is_file()),
        )

    def test_screen_missing_structured_response_repairs_in_one_attempt(self):
        for kind in ("dict", "non_dict", "unserializable"):
            with self.subTest(kind=kind):
                self._prepare_formal_case()
                self.assertEqual(
                    self._run_formal_m3(
                        missing_failures={"screen": 1},
                        missing_non_dict_roles={"screen"} if kind == "non_dict" else (),
                        missing_unserializable_roles={"screen"}
                        if kind == "unserializable" else (),
                    )["status"],
                    "compare_selected",
                )
                graph = self.graphs["screen"][0]
                self.assertEqual((len(self.graphs["screen"]), graph.calls), (1, 2))
                feedback = graph.messages[1]["validation_feedback"]
                self.assertEqual(feedback, {
                    "role": "screen",
                    "error_code": "structured_response_missing",
                    "field_paths": ["structured_response"],
                    "instruction": (
                        "Return exactly one valid structured object for the screen role, "
                        "with no prose or extra fields."
                    ),
                })
                selection = current_selection(self.database, CASE_ID, "screen:round_001")
                value = json.loads((self.workspace / selection["artifact_path"]).read_text())
                self.assertEqual((value["decision"], value["doc_id"]), ("selected", DOC_ID))
                with sqlite3.connect(self.database) as connection:
                    attempts = connection.execute(
                        """
                        SELECT candidate_position, status, error_class FROM attempts
                        WHERE task_key = 'screen:round_001' ORDER BY attempt_id
                        """
                    ).fetchall()
                    calls = connection.execute(
                        """
                        SELECT candidate_position, provider, model, reasoning_effort_requested
                        FROM model_calls WHERE task_key = 'screen:round_001' ORDER BY call_seq
                        """
                    ).fetchall()
                expected = self.runtime["screen"][0]
                self.assertEqual(attempts, [(1, "completed", None)])
                self.assertEqual(calls, [
                    (1, expected.provider, expected.model, expected.reasoning_effort_requested),
                    (1, expected.provider, expected.model, expected.reasoning_effort_requested),
                ])
                summaries = self._validation_summaries("screen:round_001")
                self.assertEqual(len(summaries), 1)
                self.assertEqual(
                    (summaries[0]["error_code"], summaries[0]["field_paths"]),
                    ("structured_response_missing", ["structured_response"]),
                )
                if kind == "unserializable":
                    self.assertEqual(graph.missing_output.stringification_calls, 0)
                    self.assertEqual(
                        summaries[0]["output_sha256"],
                        hashlib.sha256(
                            f"type:{SensitiveOutput.__module__}."
                            f"{SensitiveOutput.__qualname__}".encode()
                        ).hexdigest(),
                    )
                self.assertNotIn(
                    b"raw-missing-output-screen",
                    b"".join(
                        path.read_bytes() for path in self.workspace.rglob("*")
                        if path.is_file()
                    ),
                )

    def test_second_missing_structured_response_fails_closed(self):
        with self.assertRaisesRegex(
            M2Error, "screen:round_001 structured output validation failed"
        ):
            self._run_formal_m3(missing_failures={"screen": 2})
        self.assertEqual((len(self.graphs["screen"]), self.graphs["screen"][0].calls), (1, 2))
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'screen:round_001' ORDER BY attempt_id
                """
            ).fetchall()
            fetches = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0]
        self.assertEqual(attempts, [(1, "failed", "m3_schema_validation_failed")])
        self.assertEqual(fetches, 0)
        summaries = self._validation_summaries("screen:round_001")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(
            value["error_code"] == "structured_response_missing"
            and value["field_paths"] == ["structured_response"]
            and re.fullmatch(r"[0-9a-f]{64}", value["output_sha256"])
            for value in summaries
        ))
        self.assertNotIn(
            b"raw-missing-output-screen",
            b"".join(path.read_bytes() for path in self.workspace.rglob("*") if path.is_file()),
        )

    def test_m43_second_missing_structured_response_fails_closed(self):
        result = self._run_formal_m3(m4_3=True, missing_failures={"screen": 2})
        self.assertEqual(
            (result["status"], result["next_state"]),
            ("m4_3_round_barrier_open", "screen_candidate"),
        )
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        with sqlite3.connect(self.database) as connection:
            attempt = connection.execute(
                "SELECT status, error_class FROM attempts WHERE task_key = 'screen:round_001'"
            ).fetchone()
            fetches = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0]
        self.assertEqual(attempt, ("failed", "m3_schema_validation_failed"))
        self.assertEqual(fetches, 0)
        summaries = self._validation_summaries("screen:round_001")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(
            value["error_code"] == "structured_response_missing"
            and value["field_paths"] == ["structured_response"]
            for value in summaries
        ))

    def test_compare_artifact_read_failure_repairs_in_one_attempt(self):
        for wrong_path in ("invented-model-artifact", "attempts"):
            with self.subTest(wrong_path=wrong_path):
                self._prepare_formal_case()
                self.assertEqual(
                    self._run_formal_m3(
                        artifact_read_failures={"compare": 1},
                        artifact_read_paths={"compare": wrong_path},
                    )["status"],
                    "compare_selected",
                )
                graph = self.graphs["compare"][0]
                self.assertEqual((len(self.graphs["compare"]), graph.calls), (1, 2))
                feedback = graph.messages[1]["validation_feedback"]
                self.assertEqual(feedback, {
                    "role": "compare",
                    "error_code": "artifact_read_failed",
                    "field_paths": ["read_file.relative_path"],
                    "instruction": (
                        "Use only the exact relative paths supplied in the Runner input. "
                        "For Compare, each packet.inputs value is [relative_path, sha256]; "
                        "pass only the first value to read_file, never the hash."
                    ),
                })
                expected_paths = [
                    value[0] for value in graph.messages[1]["packet"]["inputs"].values()
                ]
                self.assertEqual(graph.read_paths, [wrong_path, *expected_paths])
                selection = current_selection(self.database, CASE_ID, f"compare:{DOC_ID}")
                self.assertIsNotNone(selection)
                with sqlite3.connect(self.database) as connection:
                    attempts = connection.execute(
                        """
                        SELECT candidate_position, status, error_class FROM attempts
                        WHERE task_key = ? ORDER BY attempt_id
                        """,
                        (f"compare:{DOC_ID}",),
                    ).fetchall()
                    calls = connection.execute(
                        """
                        SELECT candidate_position, provider, model, reasoning_effort_requested
                        FROM model_calls WHERE task_key = ? ORDER BY call_seq
                        """,
                        (f"compare:{DOC_ID}",),
                    ).fetchall()
                    failed_tools = connection.execute(
                        """
                        SELECT count(*) FROM tool_calls
                        WHERE task_key = ? AND status = 'failed'
                          AND error_class = 'artifact_read_failed'
                        """,
                        (f"compare:{DOC_ID}",),
                    ).fetchone()[0]
                expected = self.runtime["compare"][0]
                self.assertEqual(attempts, [(1, "completed", None)])
                self.assertEqual(calls, [
                    (1, expected.provider, expected.model, expected.reasoning_effort_requested),
                    (1, expected.provider, expected.model, expected.reasoning_effort_requested),
                ])
                self.assertEqual(failed_tools, 1)
                summaries = self._validation_summaries(f"compare:{DOC_ID}")
                self.assertEqual(summaries, [{
                    "schema_version": 1,
                    "status": "rejected",
                    "error_class": "m3_tool_input_failed",
                    **feedback,
                    "output_sha256": hashlib.sha256(
                        b"tool:read_file:artifact_read_failed"
                    ).hexdigest(),
                }])
                self.assertNotIn(wrong_path, json.dumps(summaries))

    def test_second_artifact_read_failure_fails_closed_without_fallback(self):
        with self.assertRaisesRegex(M2Error, "tool input validation failed"):
            self._run_formal_m3(artifact_read_failures={"compare": 2})
        graph = self.graphs["compare"][0]
        self.assertEqual((len(self.graphs["compare"]), graph.calls), (1, 2))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = ? ORDER BY attempt_id
                """,
                (f"compare:{DOC_ID}",),
            ).fetchall()
            tool_calls = connection.execute(
                """
                SELECT status, error_class FROM tool_calls
                WHERE task_key = ? ORDER BY call_seq
                """,
                (f"compare:{DOC_ID}",),
            ).fetchall()
        self.assertEqual(attempts, [(1, "failed", "m3_tool_input_failed")])
        self.assertEqual(tool_calls, [
            ("failed", "artifact_read_failed"),
            ("failed", "artifact_read_failed"),
        ])
        summaries = self._validation_summaries(f"compare:{DOC_ID}")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(
            value["error_class"] == "m3_tool_input_failed"
            and value["error_code"] == "artifact_read_failed"
            and value["field_paths"] == ["read_file.relative_path"]
            and value["output_sha256"] == hashlib.sha256(
                b"tool:read_file:artifact_read_failed"
            ).hexdigest()
            for value in summaries
        ))
        self.assertNotIn("invented-model-artifact", json.dumps(summaries))

    def test_tool_failure_after_schema_or_missing_repair_uses_shared_budget(self):
        for name, prior, prior_error_code in (
            (
                "schema",
                {"schema_failures": {"compare": 1}},
                "structured_output_validation_failed",
            ),
            (
                "missing",
                {"missing_failures": {"compare": 1}},
                "structured_response_missing",
            ),
        ):
            with self.subTest(name=name):
                self._prepare_formal_case()
                with self.assertRaisesRegex(M2Error, "tool input validation failed"):
                    self._run_formal_m3(
                        artifact_read_failures={"compare": 1},
                        **prior,
                    )
                graph = self.graphs["compare"][0]
                self.assertEqual((len(self.graphs["compare"]), graph.calls), (1, 2))
                self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))
                summaries = self._validation_summaries(f"compare:{DOC_ID}")
                self.assertEqual(
                    [value["error_code"] for value in summaries],
                    [prior_error_code, "artifact_read_failed"],
                )
                with sqlite3.connect(self.database) as connection:
                    error_class = connection.execute(
                        "SELECT error_class FROM attempts WHERE task_key = ?",
                        (f"compare:{DOC_ID}",),
                    ).fetchone()[0]
                self.assertEqual(error_class, "m3_tool_input_failed")

    def test_unicode_read_failure_is_not_tool_repaired(self):
        with mock.patch(
            "patent_review.runner._read_agent_file",
            side_effect=UnicodeError("invalid UTF-8"),
        ), self.assertRaisesRegex(
            M2Error, "search:round_001 model returned no valid structured output"
        ):
            self._run_formal_m3()
        self.assertEqual((len(self.graphs["search"]), self.graphs["search"][0].calls), (1, 1))
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_001"))
        self.assertEqual(self._validation_summaries("search:round_001"), [])
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'search:round_001' ORDER BY attempt_id
                """
            ).fetchall()
        self.assertEqual(attempts, [(1, "failed", "model_output_failed")])

    def test_multiple_artifact_read_failures_in_one_graph_register_one_summary(self):
        self.assertEqual(
            self._run_formal_m3(
                artifact_read_failures={"compare": 1},
                artifact_read_calls={"compare": 5},
            )["status"],
            "compare_selected",
        )
        graph = self.graphs["compare"][0]
        self.assertEqual((len(self.graphs["compare"]), graph.calls), (1, 2))
        summaries = self._validation_summaries(f"compare:{DOC_ID}")
        self.assertEqual(len(summaries), 1)
        self.assertEqual(
            (summaries[0]["error_code"], summaries[0]["field_paths"]),
            ("artifact_read_failed", ["read_file.relative_path"]),
        )
        self.assertNotIn("invented-model-artifact", json.dumps(summaries))
        with sqlite3.connect(self.database) as connection:
            failed_tools = connection.execute(
                """
                SELECT count(*) FROM tool_calls
                WHERE task_key = ? AND status = 'failed'
                  AND error_class = 'artifact_read_failed'
                """,
                (f"compare:{DOC_ID}",),
            ).fetchone()[0]
        self.assertEqual(failed_tools, 5)

    def test_provider_rejection_skips_retry_and_switches_candidate(self):
        result = self._run_formal_m3(technical_failures={
            ("search", "primary"): "model_provider_rejected_request",
        })
        self.assertEqual(result["status"], "compare_selected")
        self.assertEqual([graph.calls for graph in self.graphs["search"]], [1, 1])
        self.assertEqual(self._validation_summaries("search:round_001"), [])
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'search:round_001' ORDER BY attempt_id
                """
            ).fetchall()
        self.assertEqual(attempts, [
            (1, "failed", "model_provider_rejected_request"),
            (2, "completed", None),
        ])

    def test_second_schema_failure_fails_closed_without_fallback_or_downstream_work(self):
        with self.assertRaisesRegex(
            M2Error, "screen:round_001 structured output validation failed"
        ):
            self._run_formal_m3(schema_failures={"screen": 2})
        self.assertEqual((len(self.graphs["screen"]), self.graphs["screen"][0].calls), (1, 2))
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'screen:round_001' ORDER BY attempt_id
                """
            ).fetchall()
            fetches = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0]
        self.assertEqual(attempts, [(1, "failed", "m3_schema_validation_failed")])
        self.assertEqual(fetches, 0)
        summaries = self._validation_summaries("screen:round_001")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(
            value["error_class"] == "m3_schema_validation_failed"
            and re.fullmatch(r"[0-9a-f]{64}", value["output_sha256"])
            for value in summaries
        ))
        persisted = b"".join(
            path.read_bytes() for path in self.workspace.rglob("*") if path.is_file()
        )
        self.assertNotIn(b"raw-schema-output-screen", persisted)

    def test_search_fetch_and_compare_share_the_schema_repair_loop(self):
        for role in ("search", "compare"):
            with self.subTest(role=role):
                self._prepare_formal_case()
                self.assertEqual(
                    self._run_formal_m3(schema_failures={role: 1})["status"],
                    "compare_selected",
                )
                graphs = self.graphs[role]
                self.assertEqual((len(graphs), graphs[0].calls), (1, 2))
                self.assertEqual(len(self._validation_summaries(
                    "search:round_001" if role == "search"
                    else f"compare:{DOC_ID}"
                )), 1)

    def test_fetch_schema_failure_does_not_replay_or_fallback(self):
        with self.assertRaisesRegex(M2Error, "fetch:EP3416029A1 model returned no valid structured output"):
            self._run_formal_m3(schema_failures={"fetch": 1})
        graph = self.graphs["fetch"][0]
        self.assertEqual((len(self.graphs["fetch"]), graph.calls), (1, 1))
        self.assertEqual(self._validation_summaries(f"fetch:{DOC_ID}"), [])
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        with sqlite3.connect(self.database) as connection:
            attempt = connection.execute(
                "SELECT status, error_class FROM attempts WHERE task_key = ?",
                (f"fetch:{DOC_ID}",),
            ).fetchone()
        self.assertEqual(attempt, ("failed", "model_output_failed"))

    def test_m4_3_gap_search_repairs_only_missing_required_reads(self):
        values, follow_up_doc_id = self._m4_3_gap_kwargs()
        self.assertEqual(
            self._run_formal_m3(**values)["status"],
            "m4_3_round_complete",
        )
        resume_values = {
            **values,
            "candidate_batches": [values["candidate_batches"][1]],
            "resume": True,
        }
        result = self._run_formal_m3(
            **resume_values,
            partial_previous_compare_reads=1,
        )
        self.assertEqual(result["status"], "m4_3_coverage_closed")
        graph = next(
            graph for graph in self.graphs["search"]
            if "previous_compare_evidence" in graph.messages[0]
        )
        self.assertEqual(len(self.graphs["search"]), 1)
        self.assertEqual(graph.calls, 2)
        evidence = graph.messages[0]["previous_compare_evidence"]
        feedback = graph.messages[1]["validation_feedback"]
        self.assertEqual(feedback, {
            "role": "search",
            "error_code": "required_artifact_read_missing",
            "field_paths": ["previous_compare_evidence[1].artifact_path"],
            "missing_paths": [evidence[1]["artifact_path"]],
            "instruction": (
                "First call read_file once for each missing exact relative path, then "
                "return the original structured schema."
            ),
        })
        self.assertEqual(graph.read_paths, [
            graph.messages[0]["task_info_path"],
            graph.messages[0]["feature_path"],
            evidence[0]["artifact_path"],
            graph.messages[0]["previous_coverage_path"],
            evidence[1]["artifact_path"],
        ])
        summaries = self._validation_summaries("search:round_002")
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(
            {
                key: summary[key]
                for key in (
                    "error_class", "error_code", "field_paths", "missing_count",
                    "required_read_count", "completed_read_count",
                )
            },
            {
                "error_class": "m3_required_artifact_read_failed",
                "error_code": "required_artifact_read_missing",
                "field_paths": ["previous_compare_evidence[1].artifact_path"],
                "missing_count": 1,
                "required_read_count": 5,
                "completed_read_count": 4,
            },
        )
        self.assertNotIn("missing_paths", summary)
        self.assertNotIn("instruction", summary)
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", summary[key]) for key in (
            "required_read_set_sha256", "completed_read_set_sha256", "output_sha256",
        )))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """SELECT candidate_position, status, error_class FROM attempts
                   WHERE task_key = 'search:round_002' ORDER BY attempt_id"""
            ).fetchall()
            calls = connection.execute(
                """SELECT candidate_position, provider, model, reasoning_effort_requested
                   FROM model_calls WHERE task_key = 'search:round_002' ORDER BY call_seq"""
            ).fetchall()
            reads = connection.execute(
                """SELECT artifact_path FROM tool_calls
                   WHERE task_key = 'search:round_002' AND tool_name = 'read_file'
                     AND status = 'completed'"""
            ).fetchall()
        expected = self.runtime["search"][0]
        self.assertEqual(attempts, [(1, "completed", None)])
        self.assertEqual(calls, [
            (1, expected.provider, expected.model, expected.reasoning_effort_requested),
            (1, expected.provider, expected.model, expected.reasoning_effort_requested),
        ])
        self.assertEqual(
            {path for path, in reads},
            {
                graph.messages[0]["task_info_path"],
                graph.messages[0]["feature_path"],
                *(item["artifact_path"] for item in evidence),
                graph.messages[0]["previous_coverage_path"],
            },
        )
        self.assertIsNotNone(current_selection(self.database, CASE_ID, "search:round_002"))
        compare = next(
            graph for graph in self.graphs["compare"]
            if "previous_compares" in graph.messages[0]["packet"]["inputs"]
        )
        self.assertTrue({path for path, _sha256 in compare.messages[0]["packet"]["inputs"]["previous_compares"]} <= set(compare.read_paths))
        self.assertEqual(self._validation_summaries("screen:round_002"), [])
        self.assertEqual(self._validation_summaries(f"fetch:{follow_up_doc_id}"), [])

    def test_m4_3_required_reads_fail_closed_after_their_one_repair(self):
        values, follow_up_doc_id = self._m4_3_gap_kwargs()
        marker = "sensitive-required-read-output"

        def search(message):
            if "previous_compare_evidence" not in message:
                return {"selected_doc_id": CANDIDATE["doc_id"]}
            return {"selected_doc_id": follow_up_doc_id, "raw": marker}

        values["response_overrides"] = {**values["response_overrides"], "search": search}
        self.assertEqual(
            self._run_formal_m3(**values)["status"],
            "m4_3_round_complete",
        )
        resume_values = {
            **values,
            "candidate_batches": [values["candidate_batches"][1]],
            "resume": True,
        }
        with self.assertRaisesRegex(
            M2Error, "search:round_002 required artifact reads were incomplete"
        ):
            self._run_formal_m3(
                **resume_values,
                partial_previous_compare_reads=1,
                repeat_partial_previous_compare_reads=True,
            )
        graph = next(
            graph for graph in self.graphs["search"]
            if "previous_compare_evidence" in graph.messages[0]
        )
        self.assertEqual(len(self.graphs["search"]), 1)
        self.assertEqual(graph.calls, 2)
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_002"))
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                """SELECT candidate_position, status, error_class FROM attempts
                   WHERE task_key = 'search:round_002' ORDER BY attempt_id"""
            ).fetchall()
            downstream = connection.execute(
                """SELECT count(*) FROM attempts
                   WHERE task_key = 'screen:round_002' OR task_key = ?""",
                (f"fetch:{follow_up_doc_id}",),
            ).fetchone()[0]
        self.assertEqual(attempts, [(1, "failed", "m3_required_artifact_read_failed")])
        self.assertEqual(downstream, 0)
        summaries = self._validation_summaries("search:round_002")
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(
            value["error_class"] == "m3_required_artifact_read_failed"
            and value["error_code"] == "required_artifact_read_missing"
            and value["required_read_count"] == 5
            and value["completed_read_count"] == 4
            and value["missing_count"] == 1
            and "missing_paths" not in value
            and "instruction" not in value
            for value in summaries
        ))
        self.assertNotIn(marker.encode(), b"".join(
            path.read_bytes() for path in self.workspace.rglob("*") if path.is_file()
        ))

    def test_required_reads_share_the_existing_repair_budget(self):
        for name, failures, first_error in (
            ("schema", {"schema_failures": {"screen": 1}}, "structured_output_validation_failed"),
            ("missing", {"missing_failures": {"screen": 1}}, "structured_response_missing"),
            ("tool", {"artifact_read_failures": {"screen": 1}}, "artifact_read_failed"),
        ):
            with self.subTest(name=name):
                self._prepare_formal_case()
                with self.assertRaisesRegex(
                    M2Error, "screen:round_001 required artifact reads were incomplete"
                ):
                    self._run_formal_m3(skip_required_reads={"screen"}, **failures)
                graph = self.graphs["screen"][0]
                self.assertEqual((len(self.graphs["screen"]), graph.calls), (1, 2))
                self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
                summaries = self._validation_summaries("screen:round_001")
                self.assertEqual(
                    [value["error_code"] for value in summaries],
                    [first_error, "required_artifact_read_missing"],
                )
                with sqlite3.connect(self.database) as connection:
                    attempt = connection.execute(
                        """SELECT status, error_class FROM attempts
                           WHERE task_key = 'screen:round_001'"""
                    ).fetchone()
                    fetches = connection.execute(
                        "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
                    ).fetchone()[0]
                self.assertEqual(attempt, ("failed", "m3_required_artifact_read_failed"))
                self.assertEqual(fetches, 0)

    def test_trust_boundary_error_after_path_error_does_not_enter_repair(self):
        self._prepare_formal_case()
        state = {"path_error": False}
        original_read = runner._read_agent_file
        original_registered = runner._registered_artifact

        def read_agent_file(*args, **kwargs):
            try:
                return original_read(*args, **kwargs)
            except Exception:
                state["path_error"] = True
                raise

        def registered_artifact(*args, **kwargs):
            if state["path_error"]:
                raise M2Error("artifact selection hash mismatch: search.json")
            return original_registered(*args, **kwargs)

        with mock.patch.object(runner, "_read_agent_file", side_effect=read_agent_file), \
            mock.patch.object(runner, "_registered_artifact", side_effect=registered_artifact):
            with self.assertRaises(M2Error):
                self._run_formal_m3(trust_failure_after_path_error=True)

        graph = self.graphs["screen"][0]
        self.assertEqual((len(self.graphs["screen"]), graph.calls), (1, 1))
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        self.assertEqual(self._validation_summaries("screen:round_001"), [])
        with sqlite3.connect(self.database) as connection:
            attempt = connection.execute(
                """SELECT status, error_class FROM attempts
                   WHERE task_key = 'screen:round_001'"""
            ).fetchone()
            fetches = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0]
        self.assertEqual(attempt, ("failed", "model_output_failed"))
        self.assertEqual(fetches, 0)

    def test_business_validation_does_not_enter_schema_repair(self):
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self._run_formal_m3(response_overrides={
                "search": lambda _message: {"selected_doc_id": "US20220000001A1"},
            })
        self.assertEqual(self.graphs["search"][0].calls, 1)
        self.assertEqual(self._validation_summaries("search:round_001"), [])
        with sqlite3.connect(self.database) as connection:
            error_class = connection.execute(
                "SELECT error_class FROM attempts WHERE task_key = 'search:round_001'"
            ).fetchone()[0]
        self.assertEqual(error_class, "search_validation_failed")

    def test_m4_3_concurrent_feedback_artifacts_stay_in_their_task_attempts(self):
        candidates = [
            {**CANDIDATE, "doc_id": "US20220000001A1"},
            {**CANDIDATE, "doc_id": "US20220000002A1"},
        ]
        result = self._run_formal_m3(
            schema_failures={"fetch": 1},
            candidates=candidates,
            m4_3=True,
            barriers={"fetch": threading.Barrier(2)},
        )
        self.assertEqual(result["status"], "m4_3_round_barrier_open")
        self.assertEqual(sorted(graph.calls for graph in self.graphs["fetch"]), [1, 1])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT task_key, attempt_id, relative_path FROM artifacts
                WHERE task_key LIKE 'fetch:%' AND kind = 'validation_summary'
                ORDER BY task_key
                """
            ).fetchall()
        self.assertEqual(rows, [])
        self.assertNotIn(
            b"raw-schema-output-fetch",
            b"".join(path.read_bytes() for path in self.workspace.rglob("*") if path.is_file()),
        )


if __name__ == "__main__":
    unittest.main()
