"""WebSearch v7 adapter acceptance in a disposable checkout and case."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CASE_SNAPSHOT = ROOT / "tests/fixtures/coordinator-v7-case"
FAILURE_SNAPSHOT = ROOT / "tests/fixtures/coordinator-v7-web-failure"
PUBLICATION = "CN116541649A"
URL = "https://example.test/public-article"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CoordinatorV7WebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="coordinator-v7-web-", dir="/private/tmp")
        self.addCleanup(self.temp.cleanup)
        self.checkout = Path(self.temp.name) / "checkout"
        self.case = self.checkout / "workspace" / PUBLICATION
        self.case.parent.mkdir(parents=True)
        (self.checkout / ".git").write_text("gitdir: /tmp/web-acceptance-worktree\n", encoding="utf-8")
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts")
        shutil.copytree(ROOT / ".codex/result-templates", self.checkout / ".codex/result-templates")
        shutil.copytree(ROOT / ".agents/skills/fetch-document", self.checkout / ".agents/skills/fetch-document")
        self._run_script("start_workflow_case.py", "--workspace-root", str(self.case), "--publication-number", PUBLICATION)
        self.state_path = self.case / "workflow_state.json"
        self._copy_manifest_files(CASE_SNAPSHOT)
        self._install_controlled_source_state()

    def _run_script(self, name: str, *args: str, success: bool = True) -> subprocess.CompletedProcess[str]:
        completed = subprocess.run(
            [sys.executable, str(self.checkout / "scripts" / name), *args],
            cwd=self.checkout, capture_output=True, text=True, check=False,
        )
        if success:
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        else:
            self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return completed

    def action(self, action: str, payload: dict[str, Any], *, success: bool = True) -> dict[str, Any]:
        completed = self._run_script(
            "coordinator_action.py", "--state", str(self.state_path), action,
            "--payload-json", json.dumps(payload, ensure_ascii=False), success=success,
        )
        return json.loads(completed.stdout) if success else {"error": completed.stderr}

    def state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, state: dict[str, Any]) -> None:
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _copy_manifest_files(self, snapshot: Path) -> None:
        manifest = json.loads((snapshot / "snapshot-manifest.json").read_text(encoding="utf-8"))
        for relative, expected in manifest["files"].items():
            data = (snapshot / relative).read_bytes()
            self.assertEqual((len(data), _sha(data)), (expected["bytes"], expected["sha256"]))
            output = self.case / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(data)

    def _install_controlled_source_state(self) -> None:
        """Select the real Feature snapshot; mark unrelated sources explicitly blocked.

        These controlled source status inputs do not claim EPO, Paper, Search,
        or Screen receipts. The Web attempt itself uses the real publisher and
        validators below.
        """
        state = self.state()
        feature_file = "attempts/feature/attempt_001/result.json"
        feature_hash = _sha((self.case / feature_file).read_bytes())
        state["tasks"]["feature"] = {
            "agent": "feature", "status": "completed", "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "contract_version": 6,
                "attempt_dir": "attempts/feature/attempt_001", "output_file": feature_file,
                "input_files": [], "artifact_files": [], "result_sha256": feature_hash,
            }],
        }
        state["coverage_gap_exists"] = True
        state["search_work_pending"] = False
        for field in ("search_loops", "paper_search_loops"):
            state[field]["novelty_search"] = {
                "status": "blocked", "coverage_complete": False,
                "termination_reason": "user_instruction_skip_search",
            }
        self.write_state(state)

    def _feature_ids(self) -> list[str]:
        feature = json.loads((self.case / "attempts/feature/attempt_001/result.json").read_text(encoding="utf-8"))
        return [item["id"] for item in feature["atomic_features"]]

    def _open_start(self, *, goal: str = "novelty_search", round_id: str = "web_round_001",
                    strategy: dict[str, Any] | None = None,
                    route_source_status: str = "blocked") -> tuple[str, str, dict[str, Any]]:
        route_id = "gap_route_001" if goal == "gap_search" else None
        if route_id:
            state = self.state()
            state["gap_source_routes"][route_id] = {
                "status": "running", "target_feature_ids": self._feature_ids()[:2],
                "remaining_feature_ids": [self._feature_ids()[1]],
                "source_files": [], "preferred": "patent", "fallback": "paper",
                "confidence": "high", "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": route_source_status, "paper": route_source_status,
                                    "web": "not_started"},
            }
            self.write_state(state)
        self.action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": goal,
            "round_id": round_id, "gap_route_id": route_id,
            "strategy": strategy or {},
            "reason": "remaining claim features need a bounded public candidate search",
        })
        started = self.action("start", {
            "agent": "search", "round_id": round_id, "strategy": strategy or {},
            "executor": {"mode": "coordinator", "execution_id": f"controlled-web-search-{round_id}"},
        })
        dispatch = started["dispatch"]
        return dispatch["task_key"], dispatch["attempt_id"], dispatch

    def _write_success(self, task_key: str, attempt_id: str, goal: str,
                       *, round_id: str = "web_round_001", provider_calls_used: int = 1) -> dict[str, Any]:
        state = self.state()
        attempt = next(item for item in state["tasks"][task_key]["attempts"]
                       if item["attempt_id"] == attempt_id)
        attempt_dir = Path(attempt["attempt_dir"])
        query = "selected claim feature public technical article"
        organic = [{"title": "Public technical article", "url": URL,
                    "snippet": "A public lead requiring identity, date and full-text verification.",
                    "published_at": "2019-01-01"}]
        receipt = {
            "schema_version": 1, "evidence_schema_version": 1,
            "provider": "minimax", "tool": "mcp__minimax__web_search",
            "recorded_at": "2026-09-23T00:00:00Z", "query": query,
            "query_sha256": _sha(query.encode("utf-8")),
            "provider_status": "success", "outcome": "accepted", "organic": organic,
            "provider_raw": {"base_resp": {"status_code": 0, "status_msg": "success"},
                             "organic": [{"title": organic[0]["title"], "link": URL,
                                          "snippet": organic[0]["snippet"], "date": "2019-01-01"}]},
        }
        receipt_relative = str(attempt_dir / "evidence/q1.json")
        receipt_path = self.case / receipt_relative
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_bytes = json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        receipt_path.write_bytes(receipt_bytes)
        self.action("intervene", {"kind": "record_web_artifacts", "reason": "registered raw Web response",
                                  "task_key": task_key, "attempt_id": attempt_id,
                                  "artifacts": [{"path": receipt_relative, "sha256": _sha(receipt_bytes)}]})
        targets = state["web_search_rounds"][round_id]["target_feature_ids"]
        info = json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))
        result = {
            "retrieval_contract_version": 1, "task_key": task_key, "attempt_id": attempt_id,
            "round_id": round_id, "source": "web", "search_goal": goal,
            "gap_route_id": "gap_route_001" if goal == "gap_search" else None,
            "retrieval_target_feature_ids": targets,
            "prior_art_cutoff_date": info["prior_art_cutoff_date"],
            "provider": "minimax", "tool": "mcp__minimax__web_search",
            "provider_status": "success", "status": "completed", "outcome": "accepted",
            "provider_calls_used": provider_calls_used,
            "queries": [{
                "query_id": "q1", "query": query, "status": "completed", "outcome": "accepted",
                "receipt_file": receipt_relative, "receipt_sha256": _sha(receipt_bytes),
                "candidates": [{"candidate_id": "web:q1:0", **organic[0],
                                "classification": "candidate_lead", "evidence_level": "abstract_only"}],
            }],
        }
        draft = self.case / attempt_dir / "result.preflight.json"
        draft.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result

    def test_novelty_success_publish_accept_close_and_exact_url_binding(self) -> None:
        task_key, attempt_id, dispatch = self._open_start()
        role_io = dispatch["role_io"]
        info = json.loads((self.case / "task_info.json").read_text(encoding="utf-8"))
        self.assertEqual(role_io["retrieval_contract_version"], 1)
        self.assertEqual(role_io["retrieval_target_feature_ids"], self._feature_ids())
        self.assertEqual(role_io["prior_art_cutoff_date"], info["prior_art_cutoff_date"])
        self.assertEqual(role_io["purpose"], "novelty_search")
        self.assertEqual(role_io["web_receipt_file_pattern"], f"attempts/{task_key.replace(':', '_')}/{attempt_id}/evidence/q{{n}}.json")
        self._write_success(task_key, attempt_id, "novelty_search")
        accepted = self.action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.assertEqual(accepted["status"], "accepted")
        self.action("intervene", {"kind": "close_web_round", "round_id": "web_round_001",
                                  "reason": "selected accepted candidate leads"})
        state = self.state()
        self.assertEqual(state["web_search_rounds"]["web_round_001"]["retrieval_contract_version"], 1)
        self.assertEqual(state["web_search_loops"]["novelty_search"]["status"], "completed")
        self.assertEqual(state["web_search_rounds"]["web_round_001"]["result_sha256"],
                         state["tasks"][task_key]["attempts"][0]["result_sha256"])
        self._assert_web_binding(state, URL)
        registered = self.action("register-material", {
            "source": URL, "source_kind": "reference", "source_type": "retrieval",
            "source_round_id": "web_round_001", "doc_type_hint": "external",
            "purposes": ["novelty_search"], "requested_actions": ["fetch"],
            "required_by": "coordinator_judgment",
        })
        candidate_id = registered["candidate_ids"][0]
        fetched = self.action("start", {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "novelty_search",
            "doc_type": "external",
            "executor": {"mode": "coordinator", "execution_id": "controlled-web-fetch"},
        })["dispatch"]
        self.assertEqual(fetched["role_io"]["source"]["source_round_id"], "web_round_001")
        self.assertEqual(fetched["role_io"]["source_result_file"],
                         state["web_search_rounds"]["web_round_001"]["result_file"])
        selected_web = [item for item in fetched["selected_inputs"] if item.get("kind") == "search"]
        self.assertEqual(len(selected_web), 1)
        self.assertEqual(selected_web[0]["web_search_binding"]["url"], URL)
        self.assertEqual(selected_web[0]["sha256"],
                         state["web_search_rounds"]["web_round_001"]["result_sha256"])
        for bad_url in ("https://example.test/other", "http://example.test/public-article"):
            with self.assertRaisesRegex(ValueError, "match exactly one"):
                self._assert_web_binding(state, bad_url)
        changed = json.loads(json.dumps(state))
        changed["web_search_rounds"]["web_round_001"]["result_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "stale"):
            self._assert_web_binding(changed, URL)
        with self.assertRaisesRegex(ValueError, "completed real"):
            self._assert_web_binding(state, URL, round_id="web_round_999")

    def _assert_web_binding(self, state: dict[str, Any], url: str, *, round_id: str = "web_round_001") -> None:
        code = (
            "import json,sys; sys.path.insert(0," + repr(str(self.checkout / "scripts")) + "); "
            "import workflow_v7_web as w; "
            "s=json.loads(open(" + repr(str(self.state_path)) + ").read()); "
            "s=json.loads(" + repr(json.dumps(state)) + "); "
            "print(json.dumps(w.bind_retrieval_candidate(__import__('pathlib').Path(" + repr(str(self.case)) + "),s,"
            + repr(round_id) + "," + repr(url) + ",'url')))"
        )
        completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            raise ValueError(completed.stderr.strip())
        selected = json.loads(completed.stdout)
        self.assertEqual(selected[0]["web_search_binding"]["url"], url)

    def test_gap_round_freezes_remaining_feature_subset(self) -> None:
        task_key, _attempt_id, dispatch = self._open_start(goal="gap_search")
        self.assertEqual(task_key, "web_search:gap_search:gap_route_001")
        self.assertEqual(dispatch["role_io"]["retrieval_target_feature_ids"], [self._feature_ids()[1]])
        state = self.state()
        self.assertEqual(state["gap_source_routes"]["gap_route_001"]["web_round_id"], "web_round_001")
        self.assertEqual(state["gap_source_routes"]["gap_route_001"]["source_progress"]["web"], "running")

    def test_gap_web_first_keeps_other_route_sources_unstarted(self) -> None:
        self.action("intervene", {"kind": "adjust_default", "field": "source_order",
                                  "value": ["web", "patent", "paper"],
                                  "reason": "public lead first for unresolved route target"})
        task_key, _attempt_id, dispatch = self._open_start(
            goal="gap_search", route_source_status="not_started",
        )
        self.assertEqual(task_key, "web_search:gap_search:gap_route_001")
        self.assertEqual(dispatch["role_io"]["source_priority_index"], 0)
        progress = self.state()["gap_source_routes"]["gap_route_001"]["source_progress"]
        self.assertEqual(progress, {"patent": "not_started", "paper": "not_started", "web": "running"})

    def test_hard_policy_blocks_web_round_and_does_not_mutate_state(self) -> None:
        before = self.state()
        self.action("record-intent", {"instruction": "Do not use web sources", "scope": "new_review",
                                      "hard_policy": {"forbidden_sources": ["web"]}})
        blocked = self.state()
        error = self.action("intervene", {"kind": "open_web_round", "round_id": "web_round_001",
                                          "search_goal": "novelty_search", "reason": "test hard policy"}, success=False)
        self.assertIn("hard policy", error["error"])
        self.assertEqual(self.state()["web_search_rounds"], before["web_search_rounds"])
        self.assertEqual(self.state()["revision"], blocked["revision"])

    def test_stop_and_provider_budget_block_web_round(self) -> None:
        for policy, expected in (({"stop": True}, "hard policy"),
                                 ({"stop": False, "provider_call_budget": 0}, "provider-call budget")):
            with self.subTest(policy=policy):
                self.action("record-intent", {"instruction": "Apply current Web source limits",
                                              "scope": "new_review", "hard_policy": policy})
                before = self.state()
                refused = self.action("intervene", {
                    "kind": "open_web_round", "round_id": "web_round_001",
                    "search_goal": "novelty_search", "reason": "test recorded limit",
                }, success=False)
                self.assertIn(expected, refused["error"])
                self.assertEqual(self.state()["revision"], before["revision"])
                self.assertEqual(self.state()["web_search_rounds"], {})

    def test_web_first_recorded_default_starts_before_other_sources(self) -> None:
        self.action("intervene", {"kind": "adjust_default", "field": "source_order",
                                  "value": ["web", "patent", "paper"],
                                  "reason": "controlled source-order override"})
        state = self.state()
        for field in ("search_loops", "paper_search_loops"):
            state[field]["novelty_search"] = {"status": "not_started"}
        self.write_state(state)
        task_key, attempt_id, dispatch = self._open_start()
        self.assertEqual(dispatch["role_io"]["source_order"], ["web", "patent", "paper"])
        self.assertEqual(dispatch["role_io"]["source_priority_index"], 0)
        self.assertEqual(self.state()["search_loops"]["novelty_search"]["status"], "not_started")
        self.assertEqual(self.state()["paper_search_loops"]["novelty_search"]["status"], "not_started")
        self._write_success(task_key, attempt_id, "novelty_search")
        self.action("accept", {"task_key": task_key, "attempt_id": attempt_id})
        self.action("intervene", {"kind": "close_web_round", "round_id": "web_round_001",
                                  "reason": "Web-first candidate leads accepted"})
        self.assertEqual(self.state()["web_search_loops"]["novelty_search"]["status"], "completed")

    def test_web_middle_waits_only_for_its_recorded_predecessor(self) -> None:
        self.action("intervene", {"kind": "adjust_default", "field": "source_order",
                                  "value": ["patent", "web", "paper"],
                                  "reason": "prioritize public leads after patent source"})
        state = self.state()
        state["paper_search_loops"]["novelty_search"] = {"status": "not_started"}
        self.write_state(state)
        _task_key, _attempt_id, dispatch = self._open_start()
        self.assertEqual(dispatch["role_io"]["source_order"], ["patent", "web", "paper"])
        self.assertEqual(dispatch["role_io"]["source_priority_index"], 1)
        self.assertEqual(self.state()["paper_search_loops"]["novelty_search"]["status"], "not_started")

    def test_exact_missing_credential_failure_receipt_preserved_and_closed(self) -> None:
        task_key, attempt_id, _dispatch = self._open_start()
        manifest = json.loads((FAILURE_SNAPSHOT / "snapshot-manifest.json").read_text(encoding="utf-8"))
        receipt_rel = "attempts/web_search_novelty_search/attempt_001/evidence/q1.json"
        result_rel = "attempts/web_search_novelty_search/attempt_001/result.json"
        receipt_bytes = (FAILURE_SNAPSHOT / receipt_rel).read_bytes()
        result_bytes = (FAILURE_SNAPSHOT / result_rel).read_bytes()
        for relative, data in ((receipt_rel, receipt_bytes), (result_rel, result_bytes)):
            registered = manifest["files"][relative]
            self.assertEqual((len(data), _sha(data)), (registered["bytes"], registered["sha256"]))
        receipt_path = self.case / receipt_rel
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_bytes(receipt_bytes)
        self.action("intervene", {"kind": "record_web_artifacts", "reason": "exact observed service failure receipt",
                                  "task_key": task_key, "attempt_id": attempt_id,
                                  "artifacts": [{"path": receipt_rel, "sha256": _sha(receipt_bytes)}]})
        state = self.state()
        attempt = state["tasks"][task_key]["attempts"][0]
        draft = self.case / attempt["attempt_dir"] / "result.preflight.json"
        draft.write_bytes(result_bytes)
        ended = self.action("intervene", {"kind": "end_local_execution", "task_key": task_key,
                                          "attempt_id": attempt_id, "terminal_status": "failed",
                                          "failure_code": "service_failure",
                                          "reason": "observed local credential service failure"})
        self.assertEqual(ended["status"], "execution_ended")
        self.action("intervene", {"kind": "close_web_round", "round_id": "web_round_001",
                                  "reason": "typed service failure ends only the web branch"})
        state = self.state()
        self.assertEqual((self.case / result_rel).read_bytes(), result_bytes)
        self.assertEqual(state["web_search_rounds"]["web_round_001"]["result_sha256"],
                         manifest["files"][result_rel]["sha256"])
        self.assertEqual(state["web_search_loops"]["novelty_search"]["outcome"], "service_failure")
        self.assertEqual(state["tasks"][task_key]["status"], "failed")
        self.assertIsNone(state["tasks"][task_key]["selected_attempt"])
        with self.assertRaisesRegex(ValueError, "completed real"):
            self._assert_web_binding(state, URL)
        registered = self.action("register-material", {
            "source": URL, "source_kind": "reference", "source_type": "retrieval",
            "source_round_id": "web_round_001", "doc_type_hint": "external",
            "purposes": ["novelty_search"], "requested_actions": ["fetch"],
        })
        refused = self.action("start", {
            "agent": "fetch", "candidate_id": registered["candidate_ids"][0],
            "purpose": "novelty_search", "doc_type": "external",
            "executor": {"mode": "coordinator", "execution_id": "failed-web-fetch"},
        }, success=False)
        self.assertIn("completed real Web round", refused["error"])
        repeated = self.action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "novelty_search",
            "round_id": "web_round_002", "reason": "repeat the failed query",
        }, success=False)
        self.assertIn("changed recorded strategy", repeated["error"])
        changed_strategy = {"query_direction": "feature relationship technical article"}
        retry_key, retry_id, retry_dispatch = self._open_start(
            round_id="web_round_002", strategy=changed_strategy,
        )
        self.assertEqual((retry_key, retry_id), (task_key, "attempt_002"))
        self.assertEqual(retry_dispatch["role_io"]["round_id"], "web_round_002")
        self.assertEqual(self.state()["web_search_rounds"]["web_round_002"]["retry_of_round_id"],
                         "web_round_001")
        self._write_success(retry_key, retry_id, "novelty_search", round_id="web_round_002")
        self.action("accept", {"task_key": retry_key, "attempt_id": retry_id})
        self.action("intervene", {"kind": "close_web_round", "round_id": "web_round_002",
                                  "reason": "changed-strategy result supplied an accepted candidate"})
        final = self.state()
        self.assertEqual(final["tasks"][task_key]["selected_attempt"], "attempt_002")
        self.assertEqual(final["web_search_rounds"]["web_round_001"]["status"], "failed")
        self.assertEqual(final["web_search_rounds"]["web_round_002"]["status"], "completed")
        self.assertEqual((self.case / result_rel).read_bytes(), result_bytes)
        self.assertEqual((self.case / receipt_rel).read_bytes(), receipt_bytes)
        self.assertEqual(final["web_search_rounds"]["web_round_001"]["result_sha256"],
                         manifest["files"][result_rel]["sha256"])
        self._assert_web_binding(final, URL, round_id="web_round_002")

    def test_success_receipt_cannot_claim_zero_provider_calls(self) -> None:
        task_key, attempt_id, _dispatch = self._open_start()
        self._write_success(task_key, attempt_id, "novelty_search", provider_calls_used=0)
        rejected = self.action("accept", {"task_key": task_key, "attempt_id": attempt_id}, success=False)
        self.assertIn("explicit count equal to receipt count", rejected["error"])
        self.assertEqual(self.state()["tasks"][task_key]["status"], "running")

    def _write_provider_service_failure(self, *, calls: int | None = None) -> tuple[str, str]:
        task_key, attempt_id, _dispatch = self._open_start()
        original_rel = "attempts/web_search_novelty_search/attempt_001/result.json"
        result = json.loads((FAILURE_SNAPSHOT / original_rel).read_text(encoding="utf-8"))
        receipt = json.loads((FAILURE_SNAPSHOT / result["queries"][0]["receipt_file"]).read_text(encoding="utf-8"))
        receipt["error"] = "provider service error after request"
        receipt["provider_raw"] = {"base_resp": {"status_code": 1001, "status_msg": "provider service error"}}
        receipt_bytes = json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        relative = result["queries"][0]["receipt_file"]
        path = self.case / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(receipt_bytes)
        result["queries"][0]["receipt_sha256"] = _sha(receipt_bytes)
        if calls is not None:
            result["provider_calls_used"] = calls
        self.action("intervene", {"kind": "record_web_artifacts", "reason": "provider error raw receipt",
                                  "task_key": task_key, "attempt_id": attempt_id,
                                  "artifacts": [{"path": relative, "sha256": _sha(receipt_bytes)}]})
        attempt = self.state()["tasks"][task_key]["attempts"][0]
        draft = self.case / attempt["attempt_dir"] / "result.preflight.json"
        draft.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return task_key, attempt_id

    def test_provider_service_failure_requires_explicit_count(self) -> None:
        task_key, attempt_id = self._write_provider_service_failure()
        rejected = self.action("intervene", {"kind": "end_local_execution", "task_key": task_key,
                                            "attempt_id": attempt_id, "terminal_status": "failed",
                                            "failure_code": "service_failure",
                                            "reason": "provider error is a counted call"}, success=False)
        self.assertIn("failed WebSearch", rejected["error"])
        self.assertEqual(self.state()["tasks"][task_key]["status"], "running")

    def test_provider_service_failure_cannot_claim_zero_calls(self) -> None:
        task_key, attempt_id = self._write_provider_service_failure(calls=0)
        rejected = self.action("intervene", {"kind": "end_local_execution", "task_key": task_key,
                                            "attempt_id": attempt_id, "terminal_status": "failed",
                                            "failure_code": "service_failure",
                                            "reason": "provider error is a counted call"}, success=False)
        self.assertIn("failed WebSearch", rejected["error"])
        self.assertEqual(self.state()["tasks"][task_key]["status"], "running")


if __name__ == "__main__":
    unittest.main()
