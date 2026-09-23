"""CLI regressions for explicit failure closure of a v7 patent gap source."""

from __future__ import annotations

import hashlib
import json

from tests import test_coordinator_v7_retrieval as RETRIEVAL


def _close_request(dispatch, attempt, **overrides):
    receipt = {
        "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"],
        "failure_signature": attempt["failure_signature"],
    }
    receipt.update(overrides)
    return {
        "kind": "close_round", "round_id": "round_002", "source_status": "failed",
        "terminal_receipt": receipt,
        "reason": "Close the failed EPO source with its exact terminal attempt.",
    }


def test_local_epo_preflight_failure_explicitly_hands_off_to_paper() -> None:
    def check(case, dispatch, _origin_gap_attempt, _raw_fixture):
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        before = case.read_state()
        denied = case.run_action("intervene", {
            "kind": "close_round", "round_id": "round_002", "source_status": "failed",
            "terminal_receipt": {"task_key": task_key, "attempt_id": attempt_id, "failure_signature": "0" * 64},
            "reason": "An active Search cannot be closed by assertion.",
        }, success=False)
        assert denied["error"].startswith("ERROR:")
        assert case.read_state()["revision"] == before["revision"]

        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": task_key, "attempt_id": attempt_id,
            "terminal_status": "failed", "failure_code": "EPO_MCP_UNAVAILABLE",
            "provider_calls_not_started": True,
            "reason": "Controlled local preflight found no EPO MCP before any provider call.",
        })
        ended = case.read_state()
        attempt = ended["tasks"][task_key]["attempts"][-1]
        assert ended["tasks"][task_key]["status"] == "failed"
        assert not any(marker.get("task_key") == task_key for marker in ended["running_tasks"])
        assert not (case.case / attempt["output_file"]).exists()
        assert attempt["execution_ended"]["provider_calls_not_started"] is True

        forged = case.run_action("intervene", _close_request(dispatch, attempt, failure_signature="f" * 64), success=False)
        assert "signature" in forged["error"] or "receipt" in forged["error"]
        wrong_attempt = case.run_action("intervene", _close_request(dispatch, attempt, attempt_id="attempt_999"), success=False)
        assert "attempt" in wrong_attempt["error"]
        output = case.case / attempt["output_file"]
        output.write_bytes(b'{"status":"completed"}\n')
        hidden_success = case.run_action("intervene", _close_request(dispatch, attempt), success=False)
        assert "official Search result" in hidden_success["error"]
        output.unlink()
        assert case.read_state()["revision"] == ended["revision"]

        closed = case.run_action("intervene", _close_request(dispatch, attempt))
        assert closed["status"] == "round_closed"
        assert closed["next_source"] == "paper"
        state = case.read_state()
        route = state["gap_source_routes"]["route_001"]
        assert state["rounds"]["round_002"]["status"] == "failed"
        assert state["search_loops"]["gap_search"]["status"] == "failed"
        assert route["source_progress"]["patent"] == "failed"
        assert route["source_progress"]["paper"] == "running"
        assert route["remaining_feature_ids"] == ["F3"]
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is True
        assert state["tasks"][task_key]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == ended["provider_calls_used"]
        assert state["coordination"]["decisions"][-1]["kind"] == "advance_gap_route"
        assert any(item.get("kind") == "end_local_execution" and item.get("failure_signature") == attempt["failure_signature"]
                   for item in state["coordination"]["decisions"])

        opened = case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "gap_search",
            "round_id": "paper_gap_after_epo_failure", "gap_route_id": "route_001",
            "reason": "Continue with the frozen Paper fallback.",
        })
        assert opened["status"] == "round_opened"
        paper = case.run_action("start", {
            "agent": "paper", "round_id": "paper_gap_after_epo_failure",
            "executor": {"mode": "coordinator", "execution_id": "paper-after-epo-failure"},
        })["dispatch"]
        assert paper["task_key"] == "paper:paper_gap_after_epo_failure"

    RETRIEVAL._run_v7_retrieval_scenario(check)


def test_registered_epo_receipt_is_billed_before_failed_source_close() -> None:
    def check(case, dispatch, _origin_gap_attempt, raw_fixture):
        task_key, attempt_id = dispatch["task_key"], dispatch["attempt_id"]
        attempt = case.read_state()["tasks"][task_key]["attempts"][-1]
        relative = f"{attempt['attempt_dir']}/evidence/q_machine.json"
        path = case.case / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = raw_fixture._raw("q_machine", "acquiring", 0, [], 1)
        raw["request"]["cutoff"] = dispatch["prior_art_cutoff_date"]
        raw["request"]["output_path"] = str(path)
        data = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        case.run_action("intervene", {
            "kind": "record_retrieval_artifacts", "task_key": task_key, "attempt_id": attempt_id,
            "artifacts": [{"path": relative, "sha256": digest}],
            "reason": "Register a real failed Search's sole EPO raw response.",
        })
        claimed_zero = case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": task_key, "attempt_id": attempt_id,
            "terminal_status": "failed", "failure_code": "EPO_MCP_UNAVAILABLE",
            "provider_calls_not_started": True, "reason": "Incorrect zero-call claim.",
        }, success=False)
        assert "provider_calls_not_started conflicts" in claimed_zero["error"]
        before = case.read_state()["provider_calls_used"]
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": task_key, "attempt_id": attempt_id,
            "terminal_status": "failed", "failure_code": "EPO_MCP_UNAVAILABLE",
            "reason": "Provider returned raw evidence but Search could not finish.",
        })
        ended = case.read_state()
        attempt = ended["tasks"][task_key]["attempts"][-1]
        assert ended["provider_calls_used"] == before
        assert attempt["provider_calls_used"] == attempt["provider_calls_accounted"] == 1
        path.write_bytes(b"{}\n")
        tampered = case.run_action("intervene", _close_request(dispatch, attempt), success=False)
        assert "changed bytes" in tampered["error"]
        assert case.read_state()["revision"] == ended["revision"]
        path.write_bytes(data)
        case.run_action("intervene", _close_request(dispatch, attempt))
        state = case.read_state()
        assert state["provider_calls_used"] == before
        assert state["tasks"][task_key]["attempts"][-1]["retrieval_artifacts"] == [{"path": relative, "sha256": digest}]
        assert path.read_bytes() == data

    RETRIEVAL._run_v7_retrieval_scenario(check)


def test_native_no_output_failure_closes_source_without_refunding_unknown_budget() -> None:
    def check(case, first, _origin_gap_attempt, _raw_fixture):
        task_key = first["task_key"]
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": task_key,
            "attempt_id": first["attempt_id"], "terminal_status": "failed",
            "failure_code": "EPO_MCP_UNAVAILABLE", "provider_calls_not_started": True,
            "reason": "Controlled first attempt ended before the native retry.",
        })
        used = case.read_state()["provider_calls_used"]
        case.run_action("record-intent", {
            "instruction": "Authorize exactly one further provider call for the native retry.",
            "scope": "new_review", "hard_policy": {"provider_call_budget": used + 1},
        })
        native = case.run_action("start", {
            "agent": "search", "round_id": "round_002",
            "strategy": {"retry_with": "bound_native_runtime_after_local_preflight"},
            "executor": {"mode": "specialist", "runtime_task_id": "controlled-gap-epo-native"},
        })["dispatch"]
        assert native["task_key"] == task_key
        running = case.read_state()
        attempt = running["tasks"][task_key]["attempts"][-1]
        generation = attempt["runtime_generation"]
        assert attempt["provider_calls_remaining"] == 1
        assert attempt["runtime_task_id"] == "controlled-gap-epo-native"
        assert any(marker.get("task_key") == task_key and marker.get("runtime_generation") == generation
                   for marker in running["running_tasks"])
        terminal = {
            "kind": "terminate_runtime", "task_key": task_key,
            "attempt_id": native["attempt_id"], "runtime_task_id": "controlled-gap-epo-native",
            "runtime_generation": generation, "terminal_status": "failed",
            "failure_code": "EPO_MCP_UNAVAILABLE",
            "reason": "The controlled native runtime has ended with no formal result.",
        }
        wrong_id = case.run_action("intervene", {**terminal, "runtime_task_id": "different-native"}, success=False)
        assert "identity does not exactly match" in wrong_id["error"]
        wrong_generation = case.run_action("intervene", {**terminal, "runtime_generation": generation + 1}, success=False)
        assert "identity does not exactly match" in wrong_generation["error"]
        assert case.read_state()["revision"] == running["revision"]
        case.run_action("intervene", terminal)
        ended = case.read_state()
        attempt = ended["tasks"][task_key]["attempts"][-1]
        assert ended["tasks"][task_key]["status"] == "failed"
        assert attempt["recovery_marker"]["runtime_task_id"] == "controlled-gap-epo-native"
        assert attempt["recovery_marker"]["runtime_generation"] == generation
        assert attempt["execution_ended"]["runtime_task_id"] == "controlled-gap-epo-native"
        assert attempt["provider_calls_unresolved"] == 1
        assert ended["provider_calls_used"] == used
        assert not any(marker.get("task_key") == task_key for marker in ended["running_tasks"])

        stale = case.run_action("intervene", _close_request(first, ended["tasks"][task_key]["attempts"][0]), success=False)
        assert "attempt" in stale["error"]
        closed = case.run_action("intervene", _close_request(native, attempt))
        assert closed["gap_route_outcome"] == "policy_blocked"
        state = case.read_state()
        assert state["rounds"]["round_002"]["status"] == "failed"
        assert state["gap_source_routes"]["route_001"]["source_progress"]["patent"] == "failed"
        assert state["gap_source_routes"]["route_001"]["policy_block"]["source"] == "paper"
        assert state["tasks"][task_key]["attempts"][-1] == attempt
        assert state["provider_calls_used"] == used
        assert case.run_action("inspect")["provider_budget"]["unresolved_reservations"] == 1
        assert case.run_action("inspect")["provider_budget"]["remaining"] == 0
        denied_paper = case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "gap_search",
            "round_id": "paper_gap_native_budget_blocked", "gap_route_id": "route_001",
            "reason": "Unknown native provider allowance cannot be silently refunded.",
        }, success=False)
        assert "not authorized" in denied_paper["error"]

    RETRIEVAL._run_v7_retrieval_scenario(check)
