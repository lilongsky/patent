"""Real CLI checks for local v7 execution and maintenance transitions."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("v7_lifecycle_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py")
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


def _case():
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    case.install_legacy_selected_review_basis()
    return case


def test_failed_fetch_official_is_preserved_and_retry_requires_changed_strategy() -> None:
    case = _case()
    try:
        registered = case.run_action("register-material", {
            "source": "CN115034454A", "source_kind": "reference", "source_type": "user",
            "purposes": ["document_review"], "requested_actions": ["fetch", "compare"],
        })
        candidate_id = registered["candidate_ids"][0]
        request = {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "local-session-first-call"},
        }
        started = case.run_action("start", request)["dispatch"]
        attempt = case.read_state()["tasks"][started["task_key"]]["attempts"][0]
        failed = {
            "task_key": started["task_key"], "attempt_id": started["attempt_id"],
            "task_id": FIXTURE.PUBLICATION, "mode": "candidate_document",
            "status": "failed", "method": "epo_mcp", "file_path": None, "char_count": 0,
            "attempts": [{"source": "epo_mcp", "status": "failed", "error": "provider service unavailable"}],
            "error_code": "SERVICE_UNAVAILABLE", "error": "The provider returned a typed service failure.",
            "fetch_contract_version": 7, "source": attempt["source"], "purpose": "document_review",
            "doc_type": "patent", "doc_id": "CN115034454A", "identity_kind": "publication_number",
            "identity_check": {"status": "unverified"},
            "publication_date_status": "unavailable", "publication_date_evidence": None,
            "fulltext_sha256": None,
        }
        output = case.case / attempt["output_file"]
        payload = (json.dumps(failed, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        output.write_bytes(payload)
        rejected = case.run_action("accept", {"task_key": started["task_key"], "attempt_id": started["attempt_id"]}, success=False)
        assert "success" in rejected["error"]
        ended = case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": started["task_key"], "attempt_id": started["attempt_id"],
            "terminal_status": "failed", "failure_code": "SERVICE_UNAVAILABLE",
            "reason": "typed provider failure; selected source is still unresolved",
        })
        assert ended["status"] == "execution_ended"
        state = case.read_state()
        recorded = state["tasks"][started["task_key"]]["attempts"][0]
        assert recorded["status"] == "failed"
        assert recorded["result_sha256"] == hashlib.sha256(payload).hexdigest()
        assert output.read_bytes() == payload
        assert state["tasks"][started["task_key"]]["selected_attempt"] is None
        assert state["documents"][candidate_id]["status"] == "failed"
        assert "runtime_task_id" not in recorded
        same = case.run_action("start", request, success=False)
        assert "same input, same failure, same strategy" in same["error"]

        second = case.run_action("start", {
            **request, "executor": {"mode": "coordinator", "execution_id": "local-session-second-call"},
            "strategy": {"alternative_source": "verified local copy"},
        })["dispatch"]
        assert second["attempt_id"] == "attempt_002"
        second_attempt = case.read_state()["tasks"][second["task_key"]]["attempts"][1]
        assert "runtime_task_id" not in second_attempt
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": second["task_key"], "attempt_id": second["attempt_id"],
            "terminal_status": "interrupted", "failure_code": "LOCAL_CANCELLED",
            "reason": "end the second local call while unrelated work continues",
        })
        maintenance = case.run_action("intervene", {
            "kind": "maintenance", "task_key": second["task_key"], "scope": "local",
            "reason": "a separate helper defect was recorded for maintenance",
        })
        assert maintenance["status"] == "recorded"
        evidence = "task_info.json"
        case.run_action("intervene", {
            "kind": "resolve_maintenance", "maintenance_index": 0,
            "reason": "the repaired helper passed the task-info validation case",
            "evidence_path": evidence,
            "evidence_sha256": hashlib.sha256((case.case / evidence).read_bytes()).hexdigest(),
        })
        assert case.read_state()["coordination"]["maintenance"][0]["status"] == "resolved"
    finally:
        case.tearDown()


def test_success_official_cannot_use_failure_terminalization() -> None:
    case = _case()
    try:
        registered = case.run_action("register-material", {
            "source": "CN115659845A", "source_kind": "reference", "source_type": "user",
            "purposes": ["document_review"],
        })
        candidate_id = registered["candidate_ids"][0]
        dispatch = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "success-cannot-fail"},
        })["dispatch"]
        case.write_candidate_fetch_receipt(dispatch["task_key"], dispatch["attempt_id"])
        rejected = case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "terminal_status": "failed", "failure_code": "SERVICE_UNAVAILABLE",
            "reason": "attempt to bypass a successful official result",
        }, success=False)
        assert "official result must be failed" in rejected["error"]
        assert case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]["status"] == "running"
    finally:
        case.tearDown()


def test_parallel_started_fetches_cannot_double_spend_provider_budget() -> None:
    case = _case()
    try:
        case.run_action("record-intent", {
            "instruction": "The user authorizes at most one provider call in this controlled case.",
            "scope": "new_review", "hard_policy": {"provider_call_budget": 1},
        })
        candidates = []
        for doc_id in ("CN115034454A", "CN115659845A"):
            candidate_id = case.run_action("register-material", {
                "source": doc_id, "source_kind": "reference", "source_type": "user",
                "purposes": ["document_review"],
            })["candidate_ids"][0]
            candidates.append(candidate_id)
        first = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidates[0], "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "budget-first"},
        })["dispatch"]
        assert first["role_io"]["provider_calls_remaining"] == 1
        before_second = case.read_state()
        refused = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidates[1], "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "budget-second"},
        }, success=False)
        assert "active provider attempt" in refused["error"]
        after_second = case.read_state()
        assert after_second["attempts_used"] == before_second["attempts_used"]
        assert after_second["running_tasks"] == before_second["running_tasks"]
        assert f"fetch_candidate_{candidates[1]}" not in after_second["tasks"]
        assert case.read_state()["provider_calls_used"] == 0
        result = case.write_candidate_fetch_receipt(first["task_key"], first["attempt_id"])
        result["method"] = "epo_mcp"
        result["attempts"][0].update(source="epo_mcp", source_url="https://example.test/patent/CN115034454A")
        (case.case / first["output_file"]).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        assert case.run_action("accept", {"task_key": first["task_key"], "attempt_id": first["attempt_id"]})["status"] == "accepted"
        rejected = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidates[1], "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "budget-second-after-accept"},
        }, success=False)
        assert "provider-call budget is exhausted" in rejected["error"]
        state = case.read_state()
        assert state["provider_calls_used"] == 1
        assert f"fetch_candidate_{candidates[1]}" not in state["tasks"]
    finally:
        case.tearDown()


def test_selected_report_can_be_republished_after_reopen_without_changing_old_attempt() -> None:
    case = _case()
    try:
        selected = case.read_state()["documents"]["CN115034454A"]
        old_fetch = {
            "task_key": selected["task_key"], "attempt_id": selected["selected_f_attempt"],
            "result_file": selected["selected_result_file"],
            "fulltext_file": selected["selected_fulltext_file"],
            "fulltext_sha256": selected["selected_fulltext_sha256"],
            "fetch_result": json.loads((case.case / selected["selected_result_file"]).read_text(encoding="utf-8")),
        }
        candidate_id = case.register_and_resolve_legacy_fetch_candidate("CN115034454A", old_fetch)
        compare = case.start_compare_from_selected_fetch("CN115034454A", candidate_id, old_fetch["task_key"])["dispatch"]
        case.publish_legacy_fetch_compare("CN115034454A", candidate_id, old_fetch, compare)
        case.publish_selected_judge()
        first = case.complete_selected_report(extra_sentence="第一次修订：保留原始材料说明。")
        old_report_path = case.case / first["dispatch"]["output_file"]
        old_manifest_path = case.case / first["dispatch"]["manifest_file"]
        old_report, old_manifest = old_report_path.read_bytes(), old_manifest_path.read_bytes()

        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "correct the narrative after a second review without changing selected evidence",
        })
        second = case.complete_selected_report(extra_sentence="第二次修订：补充阶段性结论的边界。")
        assert second["dispatch"]["attempt_id"] == "attempt_002"
        assert old_report_path.read_bytes() == old_report
        assert old_manifest_path.read_bytes() == old_manifest
        assert (case.case / "report.md").read_bytes() != old_report
        assert (case.case / "report.md").read_bytes() == (case.case / second["dispatch"]["output_file"]).read_bytes()
        assert (case.case / "report.json").read_bytes() == (case.case / second["dispatch"]["manifest_file"]).read_bytes()

        # Simulate a partial root-copy interruption: one root file is still
        # the exact previous selected attempt, while the other is current.
        (case.case / "report.md").write_bytes(old_report)
        retried = case.run_action("intervene", {
            "kind": "deliver_report", "task_key": "report",
            "reason": "finish an interrupted byte-identical root delivery",
        })
        assert retried["status"] == "delivered"
        assert (case.case / "report.md").read_bytes() == (case.case / second["dispatch"]["output_file"]).read_bytes()

        foreign = b"foreign root report; not selected attempt bytes\n"
        (case.case / "report.md").write_bytes(foreign)
        rejected = case.run_action("intervene", {
            "kind": "deliver_report", "task_key": "report",
            "reason": "retry a delivery only when root bytes still match an accepted attempt",
        }, success=False)
        assert "conflicts with registered Report delivery" in rejected["error"]
        assert (case.case / "report.md").read_bytes() == foreign
    finally:
        case.tearDown()
