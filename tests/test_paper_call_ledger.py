"""Focused structural tests for the opt-in Paper AMiner call ledger.

These tests cover only the immutable ledger/receipt/result bindings.  They do
not claim that a local ledger proves native transcript completeness; that is a
separate runtime audit.
"""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "validate_workflow_contract_paper_ledger",
    ROOT / "scripts" / "validate_workflow_contract.py",
)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


_MISSING = object()


class PaperCallLedgerTest(unittest.TestCase):
    task_key = "paper:round_001"
    attempt_id = "attempt_001"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        # The validator resolves the task root before joining relative paths;
        # pass the same canonical path so macOS /var -> /private/var aliases
        # do not make an in-workspace artifact look external.
        self.attempt_dir = (
            self.root / "attempts" / "paper_round_001" / self.attempt_id
        ).resolve()
        self.attempt_dir.mkdir(parents=True)
        self.result_path = self.attempt_dir / "result.json"

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _bytes(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    def _sha_file(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _write_json(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self._bytes(value))
        return path

    def _build(self, calls, *, attempt_marker=_MISSING, result_marker=_MISSING):
        """Build a complete modern attempt from structural call specifications."""
        entries = []
        raw_paths = []
        for index, call in enumerate(calls, 1):
            raw_relative = (
                f"attempts/paper_round_001/{self.attempt_id}/logs/calls/call-{index}.json"
            )
            request = {
                "query": call.get("query", "same query"),
                "page": call.get("page", index),
            }
            response = call.get("response", {"papers": [{"id": f"P{index}"}]})
            record = {
                "schema_version": VALIDATOR.PAPER_CALL_RECORD_SCHEMA,
                "local_call_id": f"local-call-{index}",
                "native_call_id": f"native-call-{index}",
                "ordinal": index,
                "tool": call.get("tool", "mcp__aminer_mcp__search_papers"),
                "api": call.get("api", "paper_qa_search"),
                "request": request,
                "response": response,
                "request_sha256": VALIDATOR.sha256_json(request),
                "response_sha256": VALIDATOR.sha256_json(response),
                "status": call.get("status", "success"),
            }
            raw_path = self._write_json(raw_relative, record)
            raw_paths.append(raw_relative)
            entries.append(
                {
                    "ordinal": index,
                    "local_call_id": record["local_call_id"],
                    "native_call_id": record["native_call_id"],
                    "tool": record["tool"],
                    "api": record["api"],
                    "raw_file": raw_relative,
                    "raw_sha256": self._sha_file(raw_path),
                    "request_sha256": record["request_sha256"],
                    "response_sha256": record["response_sha256"],
                    "status": record["status"],
                }
            )

        ledger_relative = (
            f"attempts/paper_round_001/{self.attempt_id}/logs/call_ledger.json"
        )
        ledger = {
            "schema_version": VALIDATOR.PAPER_CALL_LEDGER_SCHEMA,
            "task_key": self.task_key,
            "attempt_id": self.attempt_id,
            "entries": entries,
        }
        ledger_path = self._write_json(ledger_relative, ledger)

        result = {
            "task_key": self.task_key,
            "attempt_id": self.attempt_id,
            "logs": {"raw": raw_paths},
            "api_calls": {
                api: sum(entry["api"] == api for entry in entries)
                for api in VALIDATOR.PAPER_CALL_API_KEYS
            },
            "call_ledger": {
                "result_file": ledger_relative,
                "sha256": self._sha_file(ledger_path),
            },
            "evidence_manifest": [
                {"path": relative, "sha256": self._sha_file(self.root / relative)}
                for relative in [ledger_relative, *raw_paths]
            ],
        }
        if result_marker is not _MISSING:
            result["paper_call_ledger_version"] = result_marker
        self.result_path.write_bytes(self._bytes(result))

        attempt = {
            "artifact_files": [ledger_relative, *raw_paths],
        }
        if attempt_marker is not _MISSING:
            attempt["paper_call_ledger_version"] = attempt_marker
        return {
            "attempt": attempt,
            "result": result,
            "ledger": ledger,
            "ledger_relative": ledger_relative,
            "raw_paths": raw_paths,
        }

    def _errors(self, context):
        errors = []
        VALIDATOR._validate_paper_call_ledger(
            self.root,
            self.attempt_dir,
            self.result_path,
            self.task_key,
            self.attempt_id,
            context["attempt"],
            context["result"],
            errors,
        )
        return errors

    def test_modern_ledger_accepts_repeated_query_as_distinct_calls(self):
        context = self._build(
            [
                {"query": "same query", "response": {"papers": [{"id": "P1"}]}},
                {"query": "same query", "response": {"papers": [{"id": "P2"}]}},
            ],
            attempt_marker=1,
            result_marker=1,
        )

        self.assertEqual(self._errors(context), [])
        self.assertEqual(context["result"]["api_calls"]["paper_qa_search"], 2)
        self.assertEqual(
            context["result"]["logs"]["raw"],
            context["raw_paths"],
        )
        self.assertEqual(len({entry["local_call_id"] for entry in context["ledger"]["entries"]}), 2)

    def test_multiple_no_data_calls_each_need_a_receipt_and_count(self):
        context = self._build(
            [
                {
                    "query": "no result query",
                    "status": "no_data",
                    "response": {"papers": [], "page": 1},
                },
                {
                    "query": "no result query",
                    "status": "no_data",
                    "response": {"papers": [], "page": 2},
                },
            ],
            attempt_marker=1,
            result_marker=1,
        )

        self.assertEqual(self._errors(context), [])
        self.assertEqual(
            [entry["status"] for entry in context["ledger"]["entries"]],
            ["no_data", "no_data"],
        )
        self.assertEqual(context["result"]["api_calls"]["paper_qa_search"], 2)

    def test_api_call_count_mismatch_is_rejected(self):
        context = self._build([{}], attempt_marker=1, result_marker=1)
        context["result"]["api_calls"]["paper_qa_search"] = 0

        errors = self._errors(context)

        self.assertTrue(any("api_calls.paper_qa_search must equal the call ledger count" in error for error in errors))

    def test_raw_record_request_hash_binding_is_rejected(self):
        context = self._build([{"query": "original query"}], attempt_marker=1, result_marker=1)
        raw_relative = context["raw_paths"][0]
        raw_path = self.root / raw_relative
        record = json.loads(raw_path.read_text())
        record["request"]["query"] = "tampered query"
        raw_path.write_bytes(self._bytes(record))

        # Keep the ledger and result bound to the modified raw bytes so the
        # assertion reaches the request-derived hash check itself.
        context["ledger"]["entries"][0]["raw_sha256"] = self._sha_file(raw_path)
        ledger_path = self.root / context["ledger_relative"]
        ledger_path.write_bytes(self._bytes(context["ledger"]))
        context["result"]["call_ledger"]["sha256"] = self._sha_file(ledger_path)

        errors = self._errors(context)

        self.assertTrue(any("request_sha256 is not derived from request" in error for error in errors))

    def test_legacy_result_without_marker_remains_readable(self):
        context = self._build([{}], attempt_marker=_MISSING, result_marker=_MISSING)
        context["attempt"]["artifact_files"] = []
        context["result"].pop("call_ledger")
        context["result"].pop("evidence_manifest")

        self.assertEqual(self._errors(context), [])

    def test_result_marker_cannot_downgrade_when_state_attempt_marker_is_missing(self):
        context = self._build([{}], attempt_marker=_MISSING, result_marker=1)

        errors = self._errors(context)

        self.assertTrue(any("state attempt must register paper_call_ledger_version=1" in error for error in errors))

    def test_state_marker_cannot_downgrade_when_result_marker_is_missing(self):
        context = self._build([{}], attempt_marker=1, result_marker=_MISSING)

        errors = self._errors(context)

        self.assertTrue(any("Paper result must declare paper_call_ledger_version=1" in error for error in errors))

    def test_modern_marker_requires_ledger_pointer(self):
        context = self._build([{}], attempt_marker=1, result_marker=1)
        context["result"].pop("call_ledger")

        errors = self._errors(context)

        self.assertTrue(any("call_ledger" in error and "must be an object" in error for error in errors))

    def test_zero_call_capability_failure_accepts_an_empty_ledger(self):
        context = self._build([], attempt_marker=1, result_marker=1)
        context["result"].update(
            {
                "status": "failed_mcp_unavailable",
                "error": {"code": "failed_mcp_unavailable"},
            }
        )

        self.assertEqual(self._errors(context), [])
        self.assertEqual(context["ledger"]["entries"], [])
        self.assertEqual(context["result"]["logs"]["raw"], [])
        self.assertTrue(all(value == 0 for value in context["result"]["api_calls"].values()))

    def test_empty_ledger_is_not_a_successful_modern_attempt(self):
        context = self._build([], attempt_marker=1, result_marker=1)
        context["result"]["status"] = "success"

        errors = self._errors(context)

        self.assertTrue(any("entries must be non-empty" in error for error in errors))

    def test_bad_marker_types_are_rejected_without_exception(self):
        for value in (True, False, 0, 2, "1", [], {}):
            with self.subTest(value=repr(value)):
                context = self._build([{}], attempt_marker=value, result_marker=1)
                errors = self._errors(context)
                self.assertTrue(
                    any("state attempt must register paper_call_ledger_version=1" in error for error in errors)
                )

        for value in (True, False, 0, 2, "1", [], {}):
            with self.subTest(result_value=repr(value)):
                context = self._build([{}], attempt_marker=1, result_marker=value)
                errors = self._errors(context)
                self.assertTrue(
                    any("Paper result must declare paper_call_ledger_version=1" in error for error in errors)
                )


if __name__ == "__main__":
    unittest.main()
