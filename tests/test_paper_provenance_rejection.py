"""Black-box tests for the explicit Paper native-provenance rejection path.

Core tests generate a small fixed old-ledger fixture and invoke
``update_workflow_state.py`` through its CLI.  An optional test below also
replays the read-only real audit sample when that local development artifact
is available.  No test points the writer at the formal case workspace.
"""

from __future__ import annotations

import hashlib
import json
import copy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "update_workflow_state.py"
RECOVERY_SCRIPT = ROOT / "scripts" / "recovery_checkpoint.py"
WORKSPACE = ROOT / "workspace"
CASE_ROOT = WORKSPACE / "websearch-repair-replay-CN116127932A-20260917"
REAL_SESSION = Path(
    "/Users/longskyli/.codex-patent-cli/sessions/2026/09/18/"
    "rollout-2026-09-18T18-09-59-01a0b3fe-8df2-7b33-9cc6-ba683322025a.jsonl"
)
REAL_ATTEMPT = CASE_ROOT / "attempts/paper_round_001/attempt_002"

TASK_KEY = "paper:round_001"
ATTEMPT_ID = "attempt_002"
RUNTIME_TASK_ID = "01a0b3fe-8df2-7b33-9cc6-ba683322025a"
RUNTIME_GENERATION = 1
ATTEMPT_DIR = "attempts/paper_round_001/attempt_002"
RESULT_REL = f"{ATTEMPT_DIR}/result.json"
LEDGER_REL = f"{ATTEMPT_DIR}/logs/call_ledger.json"
RAW_PREFIX = f"{ATTEMPT_DIR}/logs/calls"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sha_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class PaperProvenanceRejectionTest(unittest.TestCase):
    """Exercise only the new, explicit rejection transaction."""

    def setUp(self):
        # A fresh worktree has no ignored workspace directory yet.  The
        # fixture must prepare its own parent instead of depending on a prior
        # real case run or another test's side effects.
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(
            prefix="paper-provenance-rejection-", dir=str(WORKSPACE)
        )
        # The production verifier requires the explicitly supplied native
        # transcript to be a unique regular file outside the workflow root.
        self._native_tmp = tempfile.TemporaryDirectory(
            prefix="paper-provenance-native-"
        )
        self.root = Path(self._tmp.name).resolve()
        self.state_path = self.root / "workflow_state.json"
        self._copy_old_attempt()

    def tearDown(self):
        self._native_tmp.cleanup()
        self._tmp.cleanup()

    def _write_state(self, evidence):
        """Write the one bound, running, unselected Paper state fixture."""
        artifact_files = list(dict.fromkeys(evidence))
        attempt = {
            "attempt_id": ATTEMPT_ID,
            "status": "running",
            "attempt_dir": ATTEMPT_DIR,
            "output_file": RESULT_REL,
            "log_dir": f"{ATTEMPT_DIR}/logs",
            "input_files": [],
            "artifact_files": artifact_files,
            "provider_calls_used": 0,
            "attempts_used": 2,
            "completed_substantive_rounds": 0,
            "paper_call_ledger_version": 1,
            "runtime_task_id": RUNTIME_TASK_ID,
            "runtime_generation": RUNTIME_GENERATION,
        }
        marker = {
            "task_key": TASK_KEY,
            "agent": "paper",
            "attempt_id": ATTEMPT_ID,
            "attempt_dir": ATTEMPT_DIR,
            "output_file": RESULT_REL,
            "input_files": [],
            "status": "running",
            "runtime_task_id": RUNTIME_TASK_ID,
            "runtime_generation": RUNTIME_GENERATION,
        }
        state = {
            "revision": 1,
            "tasks": {
                TASK_KEY: {
                    "agent": "paper",
                    "mode": "paper_search",
                    "round_id": "paper_round_001",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [attempt],
                }
            },
            "running_tasks": [marker],
        }
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )

    def _write_json(self, relative: str, value: object) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        return path

    def _copy_old_attempt(self):
        """Generate a small ledger-v1 attempt with the real JSONL shape."""
        entries = []
        raw_paths = []
        raw_responses = []
        native_responses = []
        tools = [
            ("mcp__aminer_mcp__search_papers", "paper_qa_search")
        ] * 5 + [
            ("mcp__aminer_mcp__search_papers_pro", "paper_search_pro")
        ] * 6 + [("mcp__aminer_mcp__get_paper_info", "paper_info")]
        for ordinal, (tool, api) in enumerate(tools, 1):
            local_call_id = f"paper-r001-a002-c{ordinal:03d}"
            if api == "paper_qa_search":
                request = {"query": f"synthetic claim query {ordinal}", "size": 20}
            elif api == "paper_search_pro":
                request = {"keyword": f"synthetic narrow query {ordinal}", "page": 0, "size": 20}
            else:
                request = {"ids": [f"synthetic-paper-{index}" for index in range(ordinal)]}
            record_response = {
                "code": 200,
                "data": [{"id": f"record-{ordinal}", "title": f"synthetic paper {ordinal}"}],
                "log_id": f"synthetic-log-{ordinal}",
                "msg": "",
                "success": True,
            }
            native_response = copy.deepcopy(record_response)
            if ordinal == 9:
                native_response["data"][0]["id"] = "native-9"
            elif ordinal == 10:
                native_response["data"][0].update({
                    "venue_name": "Native venue",
                    "n_citation_bucket": "11-50",
                })
                record_response["data"][0]["venue_name"] = "Record venue"
                record_response["data"][0]["n_citation_bucket"] = "1-10"
            elif ordinal == 11:
                native_response["data"][0]["n_citation_bucket"] = "1-10"
            raw_relative = f"{RAW_PREFIX}/call-{ordinal:03d}.json"
            raw_record = {
                "schema_version": "paper-aminer-call-record-v1",
                "local_call_id": local_call_id,
                "ordinal": ordinal,
                "tool": tool,
                "api": api,
                "request": request,
                "response": record_response,
                "request_sha256": _sha_json(request),
                "response_sha256": _sha_json(record_response),
                "status": "success",
            }
            raw_path = self._write_json(raw_relative, raw_record)
            raw_paths.append(raw_relative)
            entries.append({
                "ordinal": ordinal,
                "local_call_id": local_call_id,
                "tool": tool,
                "api": api,
                "raw_file": raw_relative,
                "raw_sha256": _sha256(raw_path),
                "request_sha256": raw_record["request_sha256"],
                "response_sha256": raw_record["response_sha256"],
                "status": "success",
            })
            raw_responses.append(record_response)
            native_responses.append(native_response)

        ledger = {
            "schema_version": "paper-aminer-call-ledger-v1",
            "task_key": TASK_KEY,
            "attempt_id": ATTEMPT_ID,
            "entries": entries,
        }
        ledger_path = self._write_json(LEDGER_REL, ledger)
        evidence = [LEDGER_REL, *raw_paths]
        result = {
            "task_key": TASK_KEY,
            "attempt_id": ATTEMPT_ID,
            "status": "completed",
            "paper_call_ledger_version": 1,
            "api_calls": {
                "paper_qa_search": 5,
                "paper_search_pro": 6,
                "paper_search_free": 0,
                "paper_info": 1,
                "paper_detail": 0,
            },
            "logs": {"raw": raw_paths},
            "call_ledger": {"result_file": LEDGER_REL, "sha256": _sha256(ledger_path)},
            "evidence_manifest": [
                {"path": relative, "sha256": _sha256(self.root / relative)}
                for relative in evidence
            ],
        }
        self._write_json(RESULT_REL, result)
        self._write_state(evidence)
        self.native_source = self._write_synthetic_session(native_responses)

    def _write_synthetic_session(self, native_responses):
        """Write session_meta, direct AMiner calls, two text blocks, and task_complete."""
        rows = [{
            "timestamp": "2026-09-18T00:00:00.000Z",
            "ordinal": 0,
            "type": "session_meta",
            "payload": {
                "id": RUNTIME_TASK_ID,
                "session_id": "synthetic-parent-session",
                "parent_thread_id": "synthetic-parent-session",
                "agent_role": "paper",
            },
        }]
        for ordinal, ((tool, _api), response) in enumerate(
            zip(
                [
                    ("mcp__aminer_mcp__search_papers", "paper_qa_search")
                ] * 5 + [
                    ("mcp__aminer_mcp__search_papers_pro", "paper_search_pro")
                ] * 6 + [("mcp__aminer_mcp__get_paper_info", "paper_info")],
                native_responses,
                strict=True,
            ),
            1,
        ):
            raw = json.loads(
                (self.root / f"{RAW_PREFIX}/call-{ordinal:03d}.json").read_text(encoding="utf-8")
            )
            call_id = f"call_synthetic_{ordinal:03d}"
            rows.append({
                "timestamp": "2026-09-18T00:00:00.000Z",
                "ordinal": ordinal * 2 - 1,
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "id": f"fc_synthetic_{ordinal:03d}",
                    "name": tool.rsplit("__", 1)[-1],
                    "namespace": "mcp__aminer_mcp",
                    "arguments": json.dumps(raw["request"], ensure_ascii=False, separators=(",", ":")),
                    "call_id": call_id,
                },
            })
            output_text = json.dumps(response, ensure_ascii=False, indent=2)
            if ordinal == 12:
                output_text = output_text[: max(1, len(output_text) // 2)] + "\n…7512 tokens truncated…"
            rows.append({
                "timestamp": "2026-09-18T00:00:00.000Z",
                "ordinal": ordinal * 2,
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": [
                        {"type": "input_text", "text": "Wall time: 0.001 seconds\nOutput:"},
                        {"type": "input_text", "text": output_text},
                    ],
                },
            })
        rows.append({
            "timestamp": "2026-09-18T00:00:01.000Z",
            "ordinal": 999,
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "synthetic-turn",
                "last_agent_message": "synthetic complete",
            },
        })
        path = Path(self._native_tmp.name) / "native-template.jsonl"
        path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows) + "\n",
            encoding="utf-8",
        )
        return path

    def _copy_real_attempt(self):
        """Optional dev-only copy of the observed real attempt-015 sample."""
        result = json.loads((REAL_ATTEMPT / "result.json").read_text(encoding="utf-8"))
        evidence = [item["path"] for item in result["evidence_manifest"]]
        for relative in [RESULT_REL, *evidence]:
            source = CASE_ROOT / relative
            destination = self.root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        self._write_state(evidence)
        self.native_source = REAL_SESSION

    def _native_destination(self, name: str = "native-session.jsonl") -> Path:
        destination = Path(self._native_tmp.name) / name
        shutil.copy2(self.native_source, destination)
        return destination

    def _raw_records(self):
        ledger = json.loads((self.root / LEDGER_REL).read_text(encoding="utf-8"))
        records = []
        for entry in sorted(ledger["entries"], key=lambda item: item["ordinal"]):
            records.append(
                (
                    entry,
                    json.loads((self.root / entry["raw_file"]).read_text(encoding="utf-8")),
                )
            )
        return records

    def _rewrite_native_outputs(
        self,
        *,
        name: str,
        truncate_last: bool = False,
        mutate_call: int | None = None,
        mutate_namespace: int | None = None,
        remove_namespace: int | None = None,
        missing_output: int | None = None,
        duplicate_output: int | None = None,
        duplicate_call_id: int | None = None,
        rewrite_outputs: bool = True,
        reformat_arguments: bool = False,
    ) -> Path:
        """Make an exact/truncated/native-binding variant from the real JSONL."""
        destination = self._native_destination(name)
        rows = [json.loads(line) for line in destination.read_text(encoding="utf-8").splitlines()]
        records = self._raw_records()
        direct_calls = []
        for row in rows:
            payload = row.get("payload") if isinstance(row, dict) else None
            if (
                row.get("type") == "response_item"
                and isinstance(payload, dict)
                and payload.get("type") == "function_call"
                and payload.get("namespace") == "mcp__aminer_mcp"
                and payload.get("name") in {"search_papers", "search_papers_pro", "get_paper_info"}
            ):
                direct_calls.append(payload)
        self.assertEqual(len(direct_calls), len(records))
        call_index = {payload["call_id"]: index for index, payload in enumerate(direct_calls)}

        if reformat_arguments:
            for payload in direct_calls:
                arguments = json.loads(payload["arguments"])
                payload["arguments"] = json.dumps(
                    arguments, ensure_ascii=False, indent=2
                )

        for row in rows:
            payload = row.get("payload") if isinstance(row, dict) else None
            if not isinstance(payload, dict) or payload.get("type") != "function_call_output":
                continue
            index = call_index.get(payload.get("call_id"))
            if index is None:
                continue
            if not rewrite_outputs:
                continue
            if mutate_call is not None and index == mutate_call:
                continue
            if truncate_last and index == len(records) - 1:
                continue
            blocks = payload.get("output")
            if not isinstance(blocks, list) or len(blocks) < 2:
                raise AssertionError("real native fixture output shape changed")
            response = records[index][1]["response"]
            blocks[-1] = {
                "type": "input_text",
                "text": json.dumps(response, ensure_ascii=False, indent=2),
            }

        if mutate_call is not None:
            changed = 0
            for payload in direct_calls:
                if call_index[payload["call_id"]] == mutate_call:
                    payload["arguments"] = json.dumps(
                        {"unexpected": "request"}, ensure_ascii=False, separators=(",", ":")
                    )
                    changed += 1
                    break
            self.assertEqual(changed, 1)

        if mutate_namespace is not None or remove_namespace is not None:
            index = mutate_namespace if mutate_namespace is not None else remove_namespace
            self.assertIsNotNone(index)
            self.assertLess(index, len(direct_calls))
            payload = direct_calls[index]
            if mutate_namespace is not None:
                payload["namespace"] = "mcp__other"
            else:
                payload.pop("namespace", None)

        if duplicate_call_id is not None:
            self.assertGreaterEqual(duplicate_call_id, 1)
            self.assertLess(duplicate_call_id, len(direct_calls))
            first = direct_calls[0]["call_id"]
            original = direct_calls[duplicate_call_id]["call_id"]
            direct_calls[duplicate_call_id]["call_id"] = first
            for row in rows:
                payload = row.get("payload") if isinstance(row, dict) else None
                if (
                    isinstance(payload, dict)
                    and payload.get("type") == "function_call_output"
                    and payload.get("call_id") == original
                ):
                    payload["call_id"] = first

        if missing_output is not None or duplicate_output is not None:
            index = missing_output if missing_output is not None else duplicate_output
            self.assertIsNotNone(index)
            self.assertLess(index, len(direct_calls))
            call_id = direct_calls[index]["call_id"]
            matching_rows = [
                row
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get("payload"), dict)
                and row["payload"].get("type") == "function_call_output"
                and row["payload"].get("call_id") == call_id
            ]
            self.assertEqual(len(matching_rows), 1)
            if missing_output is not None:
                rows.remove(matching_rows[0])
            else:
                rows.append(copy.deepcopy(matching_rows[0]))

        destination.write_text(
            "\n".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows
            )
            + "\n",
            encoding="utf-8",
        )
        return destination

    def _artifact_paths(self, native: Path):
        return [
            self.state_path,
            self.root / RESULT_REL,
            self.root / LEDGER_REL,
            *(self.root / entry["raw_file"] for entry, _record in self._raw_records()),
            native,
        ]

    def _run_rejection(
        self,
        native: Path,
        *,
        expected_result: str | None = None,
        expected_native: str | None = None,
        task_key: str = TASK_KEY,
        attempt_id: str = ATTEMPT_ID,
        runtime_task_id: str = RUNTIME_TASK_ID,
        runtime_generation: int = RUNTIME_GENERATION,
        expected_revision: int = 1,
        extra: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        command = [
            sys.executable,
            str(SCRIPT),
            "--state",
            str(self.state_path),
            "--expected-revision",
            str(expected_revision),
            "--reject-paper-provenance",
            "--task-key",
            task_key,
            "--attempt-id",
            attempt_id,
            "--runtime-task-id",
            runtime_task_id,
            "--runtime-generation",
            str(runtime_generation),
            "--expected-result-sha256",
            expected_result or _sha256(self.root / RESULT_REL),
            "--native-session",
            str(native),
            "--expected-native-sha256",
            expected_native or _sha256(native),
            *extra,
        ]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    def _snapshot(self, native: Path):
        return {path: path.read_bytes() for path in self._artifact_paths(native)}

    def _assert_unchanged(self, snapshot):
        for path, before in snapshot.items():
            self.assertEqual(path.read_bytes(), before, path)

    def _state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_native_differences_reject_and_preserve_all_old_artifacts(self):
        native = self._native_destination("native-real.jsonl")
        before = self._snapshot(native)
        result = self._run_rejection(native)

        self.assertEqual(result.returncode, 0, result.stderr)
        state = self._state()
        self.assertEqual(state["revision"], 2)
        task = state["tasks"][TASK_KEY]
        attempt = task["attempts"][0]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["selected_attempt"], None)
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(state["running_tasks"], [])

        rejection = attempt["paper_provenance_rejection"]
        self.assertEqual(rejection["reason_code"], "paper_native_provider_payload_mismatch")
        self.assertEqual(rejection["task_key"], TASK_KEY)
        self.assertEqual(rejection["attempt_id"], ATTEMPT_ID)
        self.assertEqual(rejection["runtime_task_id"], RUNTIME_TASK_ID)
        self.assertEqual(rejection["runtime_generation"], RUNTIME_GENERATION)
        self.assertEqual(rejection["result_sha256"], _sha256(self.root / RESULT_REL))
        self.assertEqual(rejection["native_session_sha256"], _sha256(native))
        differences = rejection["differing_calls"]
        self.assertGreaterEqual(len(differences), 3)
        ordinals = {item["ordinal"] for item in differences}
        self.assertTrue({9, 10, 11}.issubset(ordinals))
        for item in differences:
            self.assertTrue(item.get("local_call_id"))
            self.assertTrue(item.get("native_call_id"))
            self.assertIsInstance(item.get("ordinal"), int)
            self.assertEqual(len(item["request_sha256"]), 64)
            self.assertEqual(len(item["record_response_sha256"]), 64)
            self.assertEqual(len(item["native_response_sha256"]), 64)
            self.assertTrue(item["difference_paths"])
            for difference in item["difference_paths"]:
                self.assertTrue(difference["path"].startswith("$/"))
                self.assertEqual(len(difference["record_value_sha256"]), 64)
                self.assertEqual(len(difference["native_value_sha256"]), 64)

        marker = attempt["recovery_marker"]
        self.assertEqual(marker["task_key"], TASK_KEY)
        self.assertEqual(marker["attempt_id"], ATTEMPT_ID)
        self.assertEqual(marker["runtime_task_id"], RUNTIME_TASK_ID)
        self.assertEqual(marker["runtime_generation"], RUNTIME_GENERATION)
        self.assertEqual(marker["status"], "running")
        self.assertEqual(attempt["provider_calls_used"], 0)
        self.assertEqual(attempt["attempts_used"], 2)
        self.assertEqual(attempt["completed_substantive_rounds"], 0)
        self.assertEqual(
            json.loads((self.root / RESULT_REL).read_text(encoding="utf-8"))["status"],
            "completed",
        )
        self._assert_unchanged({path: before for path, before in before.items() if path != self.state_path})

    @unittest.skipUnless(
        REAL_SESSION.is_file()
        and (REAL_ATTEMPT / "result.json").is_file()
        and (REAL_ATTEMPT / "logs/call_ledger.json").is_file(),
        "real audit sample is a development-only fixture",
    )
    def test_real_audit_sample_is_an_additional_provenance_fixture(self):
        """Keep the observed 12-call sample as extra local evidence."""
        self._copy_real_attempt()
        native = self._native_destination("native-real-audit-sample.jsonl")
        result = self._run_rejection(native)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_request_formatting_uses_canonical_request_hash(self):
        native = self._rewrite_native_outputs(
            name="native-canonical-arguments.jsonl",
            rewrite_outputs=False,
            reformat_arguments=True,
        )
        result = self._run_rejection(native)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._state()["tasks"][TASK_KEY]["status"], "failed")

    def test_exact_native_payload_is_rejected_even_with_fake_audit(self):
        native = self._rewrite_native_outputs(name="native-exact.jsonl")
        fake_audit = self.root / f"{ATTEMPT_DIR}/logs/native-payload-audit.json"
        fake_audit.write_text(
            json.dumps({"status": "complete", "response_mismatch_ordinals": [9]}),
            encoding="utf-8",
        )
        before = self._snapshot(native)
        result = self._run_rejection(native)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self._assert_unchanged(before)
        self.assertEqual(self._state()["revision"], 1)

    def test_truncation_without_verifiable_difference_is_rejected(self):
        native = self._rewrite_native_outputs(name="native-truncated-only.jsonl", truncate_last=True)
        before = self._snapshot(native)
        result = self._run_rejection(native)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self._assert_unchanged(before)
        self.assertEqual(self._state()["tasks"][TASK_KEY]["status"], "running")

    def test_native_tool_or_request_binding_mismatch_is_fail_closed(self):
        native = self._rewrite_native_outputs(name="native-request-mismatch.jsonl", mutate_call=8)
        before = self._snapshot(native)
        result = self._run_rejection(native)

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self._assert_unchanged(before)

    def test_native_namespace_call_id_and_output_pairing_are_fail_closed(self):
        cases = [
            {"name": "native-wrong-namespace.jsonl", "mutate_namespace": 8},
            {"name": "native-missing-namespace.jsonl", "remove_namespace": 8},
            {"name": "native-missing-output.jsonl", "missing_output": 8},
            {"name": "native-duplicate-output.jsonl", "duplicate_output": 8},
            {"name": "native-duplicate-call-id.jsonl", "duplicate_call_id": 8},
        ]
        for case in cases:
            with self.subTest(case=case):
                options = dict(case)
                name = options.pop("name")
                native = self._rewrite_native_outputs(name=name, **options)
                # _run_rejection calculates and passes this variant's hash;
                # the failure therefore tests structure/binding, not a stale
                # expected-native-sha256 value.
                before = self._snapshot(native)
                result = self._run_rejection(native)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self._assert_unchanged(before)

    def test_identity_hash_revision_and_selected_binding_are_fail_closed(self):
        cases = [
            {"expected_result": "0" * 64},
            {"expected_native": "0" * 64},
            {"runtime_task_id": "wrong-runtime"},
            {"runtime_generation": 2},
            {"expected_revision": 2},
            {"task_key": "paper:round_002"},
            {"attempt_id": "attempt_003"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                native = self._native_destination("native-binding.jsonl")
                before = self._snapshot(native)
                result = self._run_rejection(native, **overrides)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self._assert_unchanged(before)

        native = self._native_destination("native-selected.jsonl")
        state = self._state()
        state["tasks"][TASK_KEY]["selected_attempt"] = ATTEMPT_ID
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        before = self._snapshot(native)
        result = self._run_rejection(native)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self._assert_unchanged(before)
        self.assertEqual(self._state()["tasks"][TASK_KEY]["selected_attempt"], ATTEMPT_ID)

    def test_reject_mode_does_not_accept_reason_or_legacy_terminalize_flags(self):
        native = self._native_destination("native-cli-contract.jsonl")
        before = self._snapshot(native)
        for extra in (
            ("--reason", "pretend_success"),
            ("--terminalize-runtime",),
            ("--allow-existing-invalid-output",),
        ):
            with self.subTest(extra=extra):
                result = self._run_rejection(native, extra=extra)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self._assert_unchanged(before)

    def test_recovery_checkpoint_recommends_fresh_coordination_after_rejection(self):
        """A failed Paper runtime is preserved; recovery must not reuse it."""
        native = self._native_destination("native-recovery.jsonl")
        result = self._run_rejection(native)
        self.assertEqual(result.returncode, 0, result.stderr)
        state_before = self.state_path.read_bytes()
        result_before = (self.root / RESULT_REL).read_bytes()

        checkpoint = subprocess.run(
            [
                sys.executable,
                str(RECOVERY_SCRIPT),
                "--workspace-root",
                str(self.root),
                "--state",
                str(self.state_path),
                "--trigger",
                "continue",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(checkpoint.returncode, 0, checkpoint.stderr)
        decision = json.loads(checkpoint.stdout)
        self.assertEqual(decision["status"], "ready")
        self.assertEqual(decision["decision"], "resume_checkpoint")
        self.assertEqual(decision["running_tasks"], [])
        self.assertEqual(decision["selected_pointers"], [])
        self.assertEqual(decision["interrupted_attempts"], [])
        self.assertEqual(decision["recovery_candidates"], [])
        self.assertEqual(decision["checkpoint"]["decision"], "resume_checkpoint")
        self.assertEqual(self.state_path.read_bytes(), state_before)
        self.assertEqual((self.root / RESULT_REL).read_bytes(), result_before)
        self.assertEqual(
            json.loads((self.root / RESULT_REL).read_text(encoding="utf-8"))["status"],
            "completed",
        )
        task = self._state()["tasks"][TASK_KEY]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["attempts"][0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
