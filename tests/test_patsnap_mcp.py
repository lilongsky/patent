import json
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))

import patent_review.patsnap_mcp as patsnap_mcp  # noqa: E402
from patent_review.patsnap_mcp import (  # noqa: E402
    PATSNAP_TOOL_SCHEMAS,
    PatsnapMcpClient,
    PatsnapMcpError,
    PatsnapSource,
    load_patsnap_converter,
    load_patsnap_source,
    project_patsnap_materialize_publication_numbers,
    project_patsnap_probe_receipt,
)


def _fake_server(path: Path, log: Path, *, mode: str = "success", schemas=None) -> None:
    schema_json = json.dumps(schemas or PATSNAP_TOOL_SCHEMAS, ensure_ascii=False)
    path.write_text(
        "import json, sys\n"
        f"schemas = json.loads({schema_json!r})\n"
        f"mode = {mode!r}\n"
        f"log = {str(log)!r}\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    with open(log, 'a', encoding='utf-8') as file:\n"
        "        file.write(json.dumps(request, ensure_ascii=False) + '\\n')\n"
        "    method = request['method']\n"
        "    if method == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05'}\n"
        "    elif method == 'tools/list':\n"
        "        result = {'tools': [{'name': name, 'inputSchema': schema} for name, schema in schemas.items()]}\n"
        "    elif method == 'tools/call' and mode == 'malformed':\n"
        "        result = {'content': [{'type': 'text', 'text': 'not-json'}]}\n"
        "    elif method == 'tools/call' and mode == 'tool_error':\n"
        "        result = {'isError': True, 'content': [{'type': 'text', 'text': 'private upstream body'}]}\n"
        "    elif method == 'tools/call':\n"
        "        args = request['params']['arguments']\n"
        "        value = {'provider': 'patsnap', 'tool': 'search_patents', 'probe': False,\n"
        "                 'total_results': 2, 'limit': args.get('max_results', 100),\n"
        "                 'query_sha256': '0' * 64, 'saved_to': args['output_file'],\n"
        "                 'returned_results': 2}\n"
        "        result = {'content': [{'type': 'text', 'text': json.dumps(value)}]}\n"
        "    else:\n"
        "        result = {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )


def _workspace(parent: Path, *, state: bool = True) -> Path:
    workspace = parent / "project" / "workspace" / "CN1"
    workspace.mkdir(parents=True)
    if state:
        (workspace / "workflow_state.json").write_text("{}", encoding="utf-8")
    return workspace


class PatsnapClientTest(unittest.TestCase):
    def _client(self, parent: Path, *, mode: str = "success", schemas=None):
        parent.mkdir(parents=True, exist_ok=True)
        script = parent / "patsnap-server.py"
        log = parent / "requests.jsonl"
        _fake_server(script, log, mode=mode, schemas=schemas)
        return PatsnapMcpClient(
            PatsnapSource((sys.executable, str(script)), {"PATSNAP_API_KEY": "test-only-key"}),
            timeout_seconds=5,
        ), log

    def test_contract_and_one_search_call(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            client, log = self._client(parent)
            self.addCleanup(client.close)
            client.validate()
            workspace = _workspace(parent)
            output = workspace / "evidence.json"
            result = client.search({
                "query_text": "TACD:(battery)",
                "max_results": 2,
                "output_file": str(output),
                "workspace_root": str(workspace),
            })
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["total_results"], 2)
            requests = [json.loads(line) for line in log.read_text().splitlines()]
            calls = [request for request in requests if request["method"] == "tools/call"]
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["params"]["name"], "search_patents")
            self.assertEqual(calls[0]["params"]["arguments"]["query_text"], "TACD:(battery)")

    def test_nested_sqlite_workspace_call(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            client, _ = self._client(parent)
            self.addCleanup(client.close)
            workspace = parent / "project" / "workspace" / "run-001" / "CN1"
            workspace.mkdir(parents=True)
            (workspace / "workflow.sqlite").write_bytes(b"SQLite format 3\x00")
            result = client.search({
                "query_text": "TACD:(battery)",
                "output_file": str(workspace / "evidence.json"),
                "workspace_root": str(workspace),
            })
            self.assertEqual(result["status"], "success")
            self.assertEqual(client.process_caller_root, (parent / "project").resolve())

    def test_schema_drift_and_malformed_response_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            drifted = json.loads(json.dumps(PATSNAP_TOOL_SCHEMAS))
            drifted["search_patents"]["properties"]["max_results"]["maximum"] = 149
            client, _ = self._client(parent, schemas=drifted)
            with self.assertRaisesRegex(PatsnapMcpError, "mcp_tool_contract_mismatch"):
                client.validate()
            client.close()

            client, _ = self._client(parent, mode="malformed")
            self.addCleanup(client.close)
            workspace = _workspace(parent / "malformed")
            result = client.search({
                "query_text": "TACD:(battery)",
                "output_file": str(workspace / "evidence.json"),
                "workspace_root": str(workspace),
            })
            self.assertEqual(result, {"status": "failed", "error_class": "mcp_protocol_error"})

    def test_workspace_contract_is_not_fabricated_and_tool_error_is_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            client, log = self._client(parent)
            bad_workspace = _workspace(parent, state=False)
            result = client.search({
                "query_text": "TACD:(battery)",
                "output_file": str(bad_workspace / "evidence.json"),
                "workspace_root": str(bad_workspace),
            })
            self.assertEqual(result, {
                "status": "failed",
                "error_class": "patsnap_workspace_contract_unsupported",
            })
            self.assertFalse(log.exists())

            client, _ = self._client(parent / "tool-error", mode="tool_error")
            self.addCleanup(client.close)
            workspace = _workspace(parent / "tool-error")
            result = client.search({
                "query_text": "TACD:(battery)",
                "output_file": str(workspace / "evidence.json"),
                "workspace_root": str(workspace),
            })
            self.assertEqual(result, {"status": "failed", "error_class": "patsnap_tool_failed"})

    def test_source_loader_uses_mcp_secret_without_exposing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            binary = parent / "mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o700)
            secrets = parent / "secrets.toml"
            secrets.write_text('[mcp.patsnap]\napi_key = "test-only-key"\n', encoding="utf-8")
            source = load_patsnap_source(parent, secrets_file=secrets, environ={})
            self.assertEqual(source.environment, {"PATSNAP_API_KEY": "test-only-key"})
            self.assertNotIn("test-only-key", repr(source))

    def test_converter_loader_uses_temporary_pinned_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "scripts/patsnap_results_to_publication_numbers.py"
            script.parent.mkdir(parents=True)
            script.write_text("def convert(*args):\n    return {}\n", encoding="utf-8")
            digest = hashlib.sha256(script.read_bytes()).hexdigest()
            with mock.patch.object(patsnap_mcp, "PATSNAP_CONVERTER_SHA256", digest):
                self.assertTrue(callable(load_patsnap_converter(root)))

    def test_converter_loader_rejects_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "scripts/patsnap_results_to_publication_numbers.py"
            script.parent.mkdir(parents=True)
            script.write_text("def convert(*args):\n    return {}\n", encoding="utf-8")
            with self.assertRaisesRegex(PatsnapMcpError, "patsnap_converter_unavailable"):
                load_patsnap_converter(Path(directory))

    def test_materialize_projects_canonical_numbers_in_first_seen_order(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "materialize.json"
            evidence.write_text(json.dumps({
                "provider": "patsnap",
                "tool": "search_patents",
                "call_role": "materialize",
                "response": {
                    "http_status": 200,
                    "body": json.dumps({
                        "status": True,
                        "error_code": 0,
                        "data": {"results": [
                            {"pn": "cn 123.a-1", "publicationNumber": "CN123A1"},
                            {"patent_number": "EP 23 A1"},
                            {"publication_number": "CN.123-A1"},
                        ]},
                    }),
                },
            }), encoding="utf-8")
            self.assertEqual(
                project_patsnap_materialize_publication_numbers(evidence),
                ["CN123A1", "EP23A1"],
            )

    def test_materialize_malformed_evidence_fails_closed(self):
        cases = [
            {"body": "not-json"},
            {"results": [{"pn": "CN123A1", "publication_number": "CN124A1"}]},
            {"results": [{"title": "not an identity"}]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            for index, case in enumerate(cases):
                with self.subTest(index=index):
                    evidence = Path(directory) / f"malformed-{index}.json"
                    body = case.get("body")
                    if body is None:
                        body = json.dumps({
                            "status": True,
                            "error_code": 0,
                            "data": {"results": case["results"]},
                        })
                    evidence.write_text(json.dumps({
                        "provider": "patsnap",
                        "tool": "search_patents",
                        "call_role": "materialize",
                        "response": {"http_status": 200, "body": body},
                    }), encoding="utf-8")
                    with self.assertRaisesRegex(PatsnapMcpError, "patsnap_evidence_invalid"):
                        project_patsnap_materialize_publication_numbers(evidence)

    def test_probe_acceptance_comes_from_registered_provider_body(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / "probe.json"
            cutoff = "20220102"
            normalized_query = "TACD:(sensor) AND PBDT:[* TO 20220101]"
            query_sha256 = hashlib.sha256(normalized_query.encode()).hexdigest()
            evidence.write_text(json.dumps({
                "schema_version": "patsnap-mcp-evidence-v1",
                "evidence_schema_version": 3,
                "provider": "patsnap",
                "tool": "search_patents",
                "query_sha256": query_sha256,
                "pub_date_before": cutoff,
                "call_role": "probe",
                "query_validation": {
                    "normalized_query": normalized_query, "has_tacd": True,
                },
                "request": {
                    "method": "POST",
                    "path": "/search/patent/query-search-patent/v2",
                    "body": json.dumps({
                        "query_text": normalized_query, "limit": 1, "offset": 0,
                    }),
                    "probe": True, "call_role": "probe", "output_file": str(evidence),
                },
                "response": {
                    "http_status": 200,
                    "body": json.dumps({
                        "status": True, "error_code": 0,
                        "data": {
                            "results": [], "result_count": 0,
                            "total_search_result_count": 1,
                        },
                    }),
                },
            }), encoding="utf-8")
            self.assertTrue(project_patsnap_probe_receipt(
                evidence,
                query_text="TACD:(sensor)",
                pub_date_before=cutoff,
                output_file=str(evidence),
            )["accepted"])
            value = json.loads(evidence.read_text(encoding="utf-8"))
            with self.assertRaisesRegex(PatsnapMcpError, "patsnap_evidence_invalid"):
                project_patsnap_probe_receipt(
                    evidence,
                    query_text="TACD:(other)",
                    pub_date_before=cutoff,
                    output_file=str(evidence),
                )
            with self.assertRaisesRegex(PatsnapMcpError, "patsnap_evidence_invalid"):
                project_patsnap_probe_receipt(
                    evidence,
                    query_text="TACD:(sensor)",
                    pub_date_before="20220103",
                    output_file=str(evidence),
                )
            with self.assertRaisesRegex(PatsnapMcpError, "patsnap_evidence_invalid"):
                project_patsnap_probe_receipt(
                    evidence,
                    query_text="TACD:(sensor)",
                    pub_date_before=cutoff,
                    output_file=str(evidence.with_name("other.json")),
                )
            value["response"]["body"] = json.dumps({
                "status": True, "error_code": 0,
                "data": {
                    "results": [], "result_count": 0,
                    "total_search_result_count": 101,
                },
            })
            evidence.write_text(json.dumps(value), encoding="utf-8")
            self.assertFalse(project_patsnap_probe_receipt(
                evidence,
                query_text="TACD:(sensor)",
                pub_date_before=cutoff,
                output_file=str(evidence),
            )["accepted"])


if __name__ == "__main__":
    unittest.main()
