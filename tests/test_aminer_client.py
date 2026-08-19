import contextlib
import inspect
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from langchain_core.tools import StructuredTool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli, runner  # noqa: E402
from patent_review.aminer_mcp import (  # noqa: E402
    AMINER_TOOL_SCHEMAS,
    AMINER_TOOLS,
    AminerMcpClient,
    AminerMcpError,
    AminerSource,
    load_aminer_source,
)


def _fake_server(path: Path, schemas: dict, *, tool_error: bool = False) -> None:
    schema_json = json.dumps(schemas, ensure_ascii=False)
    error_json = json.dumps("upstream private body")
    path.write_text(
        "import json, sys\n"
        f"schemas = json.loads({schema_json!r})\n"
        f"tool_error = {tool_error!r}\n"
        f"error_text = {error_json!r}\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    method = request['method']\n"
        "    if method == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05'}\n"
        "    elif method == 'tools/list':\n"
        "        result = {'tools': [{'name': name, 'inputSchema': schema} "
        "                   for name, schema in schemas.items()]}\n"
        "    elif method == 'tools/call':\n"
        "        if tool_error:\n"
        "            result = {'isError': True, 'content': [{'type': 'text', 'text': error_text}]}\n"
        "        else:\n"
        "            value = {'status': 'success', 'results': [{"
        "'paper_id': 'p1', 'title': 'Bound paper', 'doi': '10.1000/p1'}]}\n"
        "            result = {'content': [{'type': 'text', 'text': json.dumps(value)}]}\n"
        "    else:\n"
        "        result = {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )


class AminerClientTest(unittest.TestCase):
    def _client(self, parent: Path, schemas=None, *, tool_error=False):
        script = parent / "fake_aminer_mcp.py"
        _fake_server(script, schemas or json.loads(json.dumps(AMINER_TOOL_SCHEMAS)), tool_error=tool_error)
        return AminerMcpClient(
            AminerSource((sys.executable, str(script)), {}), timeout_seconds=5
        )

    def test_fake_stdio_validates_contract_and_exposes_only_flat_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self._client(Path(directory))
            self.addCleanup(client.close)
            client.validate()
            adapters = client.tool_adapters()
            self.assertEqual(set(adapters), AMINER_TOOLS)
            self.assertEqual(
                adapters["search_papers"]({"query": "object"})["results"][0]["paper_id"],
                "p1",
            )
            self.assertEqual(
                adapters["get_paper_info"]({"ids": ["p1"]})["results"][0]["doi"],
                "10.1000/p1",
            )

    def test_missing_or_drifted_tool_schema_fails_closed(self):
        for change in ("missing", "drift"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                schemas = json.loads(json.dumps(AMINER_TOOL_SCHEMAS))
                if change == "missing":
                    schemas.pop("get_paper_info")
                else:
                    schemas["search_papers"]["properties"]["query"]["type"] = "integer"
                client = self._client(Path(directory), schemas)
                with self.assertRaisesRegex(AminerMcpError, "mcp_tool_contract_mismatch"):
                    client.validate()
                self.assertIsNone(client.process)

    def test_tool_error_does_not_return_upstream_body(self):
        with tempfile.TemporaryDirectory() as directory:
            client = self._client(Path(directory), tool_error=True)
            self.addCleanup(client.close)
            client.validate()
            result = client.tool_adapters()["search_papers"]({"query": "object"})
            self.assertEqual(result, {"status": "failed", "error_class": "aminer_tool_failed"})
            self.assertNotIn("private body", json.dumps(result))

    def test_paper_formal_tools_have_flat_explicit_signatures(self):
        captured = {}

        def capture(**kwargs):
            captured.update(kwargs)
            return mock.Mock()

        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "langchain.agents.create_agent", side_effect=capture
        ):
            runner.create_langchain_paper_agent(object(), Path(directory), prompt="test")
        tools = {tool.__name__: tool for tool in captured["tools"]}
        expected = {
            "search_papers": {"query", "topic_high", "topic_middle", "topic_low", "title",
                              "year", "sci_flag", "size", "offset", "author_terms",
                              "org_terms", "force_citation_sort", "force_year_sort"},
            "search_papers_pro": {"title", "keyword", "abstract", "author", "org", "venue",
                                  "order", "page", "size"},
            "search_papers_by_title": {"title", "page", "size"},
            "get_paper_info": {"ids"},
        }
        for name, fields in expected.items():
            signature = inspect.signature(tools[name])
            self.assertNotIn(
                inspect.Parameter.VAR_KEYWORD,
                [parameter.kind for parameter in signature.parameters.values()],
            )
            schema = StructuredTool.from_function(tools[name]).args_schema.model_json_schema()
            self.assertEqual(set(schema["properties"]), fields)
        self.assertEqual(list(inspect.signature(tools["get_paper_info"]).parameters), ["ids"])

    def test_formal_paper_request_is_minimal_and_langsmith_disabled(self):
        graph = mock.Mock()
        response = {
            "structured_response": {
                "schema_version": 1, "status": "completed", "candidates": [],
            }
        }
        retrieval_calls = 0
        context = {
            "case_id": "CN115600578A", "paper_round_id": "paper_round_001",
            "paper_search_goal": "novelty_search", "task_info_path": "task_info.json",
            "task_info_sha256": "0" * 64, "feature_path": "feature.json",
            "feature_sha256": "1" * 64, "known_paper_ids": [], "known_dois": [],
            "input_contract": {"schema_version": 1}, "input_contract_sha256": "2" * 64,
            "_paper_reads": set(), "_paper_required_paths": [],
            "paper_tool_functions": {
                "search_papers": lambda *_args: {"status": "success", "results": []},
            },
        }
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "langchain.agents.create_agent", return_value=graph
        ) as create, mock.patch("langsmith.tracing_context") as tracing:
            agent = runner.create_langchain_paper_agent(
                object(), Path(directory), prompt="test prompt"
            )

            def invoke(*_args, **_kwargs):
                nonlocal retrieval_calls
                if graph.invoke.call_count == 2:
                    create.call_args.kwargs["tools"][1](query="fixture")
                    retrieval_calls += 1
                return response

            graph.invoke.side_effect = invoke
            agent(context)
        payload = graph.invoke.call_args_list[0].args[0]
        message = json.loads(payload["messages"][0]["content"])
        self.assertEqual(message["input_contract_sha256"], "2" * 64)
        self.assertNotIn("prompt", message)
        repaired = json.loads(graph.invoke.call_args.args[0]["messages"][-1]["content"])
        self.assertEqual(repaired["validation_feedback"]["error_code"], "paper_validation_failed")
        self.assertEqual(retrieval_calls, 1)
        tracing.assert_called_once_with(enabled=False)

    def test_source_loader_injects_mcp_secret_and_redacts_repr(self):
        with tempfile.TemporaryDirectory() as directory:
            secrets = Path(directory) / "secrets.toml"
            secrets.write_text(
                '[mcp.aminer]\napi_key = "toml-aminer"\n',
                encoding="utf-8",
            )
            source = load_aminer_source(ROOT, secrets_file=secrets, environ={})
            self.assertEqual(source.environment, {"AMINER_API_KEY": "toml-aminer"})
            self.assertNotIn("toml-aminer", repr(source))
            overridden = load_aminer_source(
                ROOT,
                secrets_file=secrets,
                environ={"AMINER_API_KEY": "env-aminer"},
            )
            self.assertEqual(
                overridden.environment, {"AMINER_API_KEY": "env-aminer"}
            )

    def test_formal_cli_wires_and_closes_aminer_only_for_m44(self):
        fake_client = mock.Mock()
        adapters = {name: mock.Mock() for name in AMINER_TOOLS}
        fake_client.tool_adapters.return_value = adapters
        output = io.StringIO()
        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"paper": [], "pscreen": []}),
        ), mock.patch(
            "patent_review.cli.load_aminer_source", return_value=mock.sentinel.source
        ) as load_source, mock.patch(
            "patent_review.cli.AminerMcpClient", return_value=fake_client
        ), mock.patch(
            "patent_review.cli.load_mcp_environment",
            return_value={"AMINER_API_KEY": "test-aminer"},
        ), mock.patch("patent_review.cli.formal_fetch_sources", return_value={}), mock.patch(
            "patent_review.cli.run_case",
            return_value={"case_id": "CN115600578A", "status": "ok"},
        ) as run, mock.patch("sys.stdout", output):
            self.assertEqual(cli.main([
                "case", "run", "CN115600578A", "--m4-4",
                "--patent-source-root", str(ROOT),
            ]), 0)
        self.assertEqual(load_source.call_args.args, (ROOT,))
        fake_client.validate.assert_called_once_with()
        fake_client.close.assert_called_once_with()
        self.assertIs(run.call_args.kwargs["paper_tools"], adapters)
        self.assertNotIn("epo_search", run.call_args.kwargs)

    def test_formal_cli_rejects_missing_aminer_secret_before_runner(self):
        error = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            secrets = Path(directory) / "secrets.toml"
            secrets.write_text('[mcp.aminer]\napi_key = ""\n', encoding="utf-8")
            with mock.patch(
                "patent_review.cli._runtime",
                return_value=("formal", {}, {"paper": [], "pscreen": []}),
            ), mock.patch("patent_review.cli.run_case") as run, contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit):
                    cli.main([
                        "case", "run", "CN115600578A", "--m4-4",
                        "--secrets-file", str(secrets),
                    ])
        run.assert_not_called()
        self.assertIn("mcp.aminer.api_key", error.getvalue())


if __name__ == "__main__":
    unittest.main()
