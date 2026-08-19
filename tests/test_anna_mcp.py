import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from patent_review import cli
from patent_review.anna_mcp import (
    ANNA_TOOL_SCHEMAS,
    AnnaMcpClient,
    AnnaMcpError,
    AnnaSource,
    load_anna_source,
)


def _fake_server(path: Path, schemas: dict, *, tool_error: bool = False) -> None:
    path.write_text(
        "import json, os, sys\n"
        f"schemas = json.loads({json.dumps(schemas)!r})\n"
        f"tool_error = {tool_error!r}\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    if request['method'] == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05'}\n"
        "    elif request['method'] == 'tools/list':\n"
        "        result = {'tools': [{'name': name, 'inputSchema': schema} for name, schema in schemas.items()]}\n"
        "    elif request['method'] == 'tools/call':\n"
        "        name = request['params']['name']\n"
        "        if name == 'article_search':\n"
        "            value = {'status': 'success', 'results': [{'doi': '10.1000/p1', 'title': 'P1', 'year': 2020, 'authors': ['Author']}]}\n"
        "        else:\n"
        "            target = os.path.abspath('candidate.pdf')\n"
        "            with open(target, 'wb') as output: output.write(b'%PDF-1.7 fake')\n"
        "            value = {'status': 'success', 'doi': '10.1000/p1', 'file_path': target}\n"
        "        result = {'isError': tool_error, 'content': [{'type': 'text', 'text': json.dumps(value)}]}\n"
        "    else:\n"
        "        result = {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )


class AnnaClientTest(unittest.TestCase):
    def _client(self, parent: Path, schemas=None, *, tool_error=False):
        script = parent / "fake_anna_mcp.py"
        _fake_server(
            script, schemas or json.loads(json.dumps(ANNA_TOOL_SCHEMAS)),
            tool_error=tool_error,
        )
        return AnnaMcpClient(
            AnnaSource((sys.executable, str(script)), {}), timeout_seconds=5
        )

    def test_stdio_contract_atomic_fetch_and_close(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            client = self._client(parent)
            client.validate()
            self.assertEqual(set(client.tool_adapters()), {"fetch_source"})
            root = parent / "attempt-root"
            root.mkdir()
            value = client.tool_adapters()["fetch_source"]({
                "doi": "10.1000/p1", "download_root": str(root),
            })
            self.assertEqual(value["status"], "success")
            self.assertEqual(value["schema_version"], 1)
            self.assertEqual(Path(value["file_path"]).parent, root.resolve())
            self.assertEqual(value["doi"], "10.1000/p1")
            client.close()
            self.assertIsNone(client.process)

    def test_atomic_client_uses_exact_doi_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "attempt"
            root.mkdir()
            candidate = root / "candidate.pdf"
            candidate.write_bytes(b"%PDF-1.7 fake")
            client = AnnaMcpClient(AnnaSource(("missing",), {}))
            search = {
                "status": "success",
                "results": [{
                    "doi": "10.1000/p1", "title": "P1",
                    "year": 2020, "authors": ["Author"],
                }],
            }
            download = {
                "status": "success", "doi": "10.1000/p1",
                "file_path": str(candidate),
            }
            with mock.patch.object(client, "_start") as start, mock.patch.object(
                client, "_safe_call", side_effect=[search, download]
            ) as call:
                value = client.fetch_source({
                    "doi": "10.1000/p1", "download_root": str(root),
                })
            self.assertEqual(value["status"], "success")
            start.assert_called_once_with(root.resolve())
            self.assertEqual(
                call.call_args_list,
                [
                    mock.call("article_search", {"query": "10.1000/p1"}),
                    mock.call("article_download", {"doi": "10.1000/p1"}),
                ],
            )

    def test_official_plain_text_no_match_is_business_failure(self):
        client = AnnaMcpClient(AnnaSource(("missing",), {}))
        response = {
            "content": [{
                "type": "text",
                "text": "No paper found for DOI: 10.1000/p1",
            }],
        }
        with mock.patch.object(client, "_start"), mock.patch.object(
            client, "_exchange", return_value=response,
        ):
            self.assertEqual(
                client._safe_call("article_search", {"query": "10.1000/p1"}),
                {"status": "failed", "error_class": "anna_no_exact_match"},
            )
            self.assertEqual(
                client._safe_call("article_search", {"query": "10.1000/other"}),
                {"status": "failed", "error_class": "mcp_protocol_error"},
            )

    def test_missing_source_schema_drift_and_error_body_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(AnnaMcpError, "anna_mcp_unavailable"):
                load_anna_source(Path(directory))
        schemas = json.loads(json.dumps(ANNA_TOOL_SCHEMAS))
        schemas["article_download"]["properties"]["doi"]["type"] = "integer"
        with tempfile.TemporaryDirectory() as directory:
            client = self._client(Path(directory), schemas)
            with self.assertRaisesRegex(AnnaMcpError, "mcp_tool_contract_mismatch"):
                client.validate()
            self.assertIsNone(client.process)
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            client = self._client(parent, tool_error=True)
            root = parent / "attempt"
            root.mkdir()
            value = client.fetch_source({
                "doi": "10.1000/p1", "download_root": str(root),
            })
            self.assertEqual(value, {"status": "failed", "error_class": "anna_tool_failed"})
            self.assertNotIn("10.1000/p1", json.dumps(value))
            client.close()

    def test_source_loader_starts_mcp_subcommand(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "mcp_servers_mac/annas-mcp/annas-mcp"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"fake anna binary")
            binary.chmod(0o700)
            digest = hashlib.sha256(binary.read_bytes()).hexdigest()
            with mock.patch("patent_review.anna_mcp.ANNA_BINARY_SHA256", digest):
                source = load_anna_source(Path(directory), environment={})
            self.assertEqual(source.command, (str(binary.resolve()), "mcp"))

    def test_validation_ignores_unexposed_upstream_tools(self):
        schemas = json.loads(json.dumps(ANNA_TOOL_SCHEMAS))
        schemas["book_search"] = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        with tempfile.TemporaryDirectory() as directory:
            client = self._client(Path(directory), schemas)
            client.validate()
            client.close()

    def test_attempt_root_overrides_configured_download_path(self):
        client = AnnaMcpClient(AnnaSource(
            ("annas-mcp", "mcp"),
            {"ANNAS_DOWNLOAD_PATH": "/configured/downloads"},
        ))
        tools = [
            {"name": name, "inputSchema": schema}
            for name, schema in ANNA_TOOL_SCHEMAS.items()
        ]
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "patent_review.anna_mcp.subprocess.Popen"
        ) as popen, mock.patch.object(
            client, "_exchange", side_effect=[{}, {"tools": tools}]
        ):
            client._start(Path(directory))
        self.assertEqual(
            popen.call_args.kwargs["env"]["ANNAS_DOWNLOAD_PATH"],
            str(Path(directory).resolve()),
        )

    def test_download_root_and_path_escape_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "attempt"
            root.mkdir()
            outside = parent / "outside.pdf"
            outside.write_bytes(b"%PDF-1.7 fake")
            client = AnnaMcpClient(AnnaSource(("missing",), {}))
            search = {
                "status": "success",
                "results": [{"doi": "10.1000/p1", "authors": []}],
            }
            download = {
                "status": "success", "doi": "10.1000/p1",
                "file_path": str(outside),
            }
            with mock.patch.object(client, "_start"), mock.patch.object(
                client, "_safe_call", side_effect=[search, download]
            ):
                value = client.fetch_source({
                    "doi": "10.1000/p1", "download_root": str(root),
                })
            self.assertEqual(value["error_class"], "anna_download_path_invalid")
            self.assertEqual(
                client.fetch_source({"doi": "not-doi", "download_root": str(root)}),
                {"status": "failed", "error_class": "invalid_tool_args"},
            )

    def test_source_repr_redacts_injected_mcp_values(self):
        source = AnnaSource(
            ("annas-mcp",),
            {
                "ANNAS_SECRET_KEY": "anna-secret",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
                "ANNAS_BASE_URL": "annas-archive.li",
            },
        )
        self.assertNotIn("anna-secret", repr(source))
        self.assertNotIn("/portable/downloads", repr(source))
        self.assertNotIn("annas-archive.li", repr(source))

    def test_formal_cli_wires_only_atomic_anna_for_m45(self):
        fake_client = mock.Mock()
        adapters = {"fetch_source": mock.Mock()}
        fake_client.tool_adapters.return_value = adapters
        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch(
            "patent_review.cli.load_anna_source", return_value=mock.sentinel.source
        ) as load_source, mock.patch(
            "patent_review.cli.AnnaMcpClient", return_value=fake_client
        ), mock.patch(
            "patent_review.cli.load_mcp_environment",
            return_value={
                "ANNAS_SECRET_KEY": "test-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
                "ANNAS_BASE_URL": "annas-archive.li",
            },
        ), mock.patch(
            "patent_review.cli.formal_fetch_sources", return_value={}
        ), mock.patch(
            "patent_review.cli.run_case",
            return_value={"case_id": "CN115600578A", "status": "ok"},
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(cli.main([
                "case", "run", "CN115600578A", "--m4-5",
                "--patent-source-root", str(ROOT),
            ]), 0)
        fake_client.validate.assert_called_once_with()
        fake_client.close.assert_called_once_with()
        self.assertEqual(
            load_source.call_args.kwargs["environment"],
            {
                "ANNAS_SECRET_KEY": "test-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
                "ANNAS_BASE_URL": "annas-archive.li",
            },
        )
        self.assertEqual(load_source.call_args.args, (ROOT,))
        self.assertEqual(run.call_args.kwargs["anna_tools"], adapters)
        self.assertTrue(run.call_args.kwargs["m4_5"])
        self.assertNotIn("paper_tools", run.call_args.kwargs)

    def test_formal_cli_rejects_missing_anna_secret_before_runner(self):
        error = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            secrets = Path(directory) / "secrets.toml"
            secrets.write_text(
                '[mcp.anna]\nsecret_key = ""\ndownload_path = "/portable/downloads"\n',
                encoding="utf-8",
            )
            with mock.patch(
                "patent_review.cli._runtime",
                return_value=("formal", {}, {"fetch": [], "compare": []}),
            ), mock.patch("patent_review.cli.run_case") as run, contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit):
                    cli.main([
                        "case", "run", "CN115600578A", "--m4-5",
                        "--secrets-file", str(secrets),
                    ])
        run.assert_not_called()
        self.assertIn("mcp.anna.secret_key", error.getvalue())


if __name__ == "__main__":
    unittest.main()
