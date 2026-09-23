"""Real CLI regression paths for v7 provider accounting and failed runtimes."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _fixture(name: str, leaf: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / leaf)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ACCEPTANCE = _fixture("provider_runtime_acceptance", "test_coordinator_v7_acceptance.py")
PAPER = _fixture("provider_runtime_paper", "test_coordinator_v7_paper_dispatch.py")
PAPER_FAILURE = _fixture("provider_runtime_paper_failure", "test_coordinator_v7_paper_failure.py")
RAW = _fixture("provider_runtime_raw", "test_assemble_search_v2_result.py")
INTENT = _fixture("provider_runtime_intent", "test_coordinator_v7_intent.py")
WEB = _fixture("provider_runtime_web", "test_coordinator_v7_web.py")


def _case(*, budget: int = 1):
    case = ACCEPTANCE.CoordinatorV7AcceptanceTest()
    case.setUp()
    case.install_legacy_selected_review_basis()
    case.run_action("record-intent", {
        "instruction": "Controlled provider call allowance.",
        "scope": "new_review", "hard_policy": {"provider_call_budget": budget},
    })
    return case


def _candidate(case, doc_id: str) -> str:
    return case.run_action("register-material", {
        "source": doc_id, "source_kind": "reference", "source_type": "user",
        "purposes": ["document_review"],
    })["candidate_ids"][0]


def _start_fetch(case, candidate_id: str, *, mode: str = "coordinator", runtime_id: str | None = None, strategy=None):
    executor = {"mode": mode, "execution_id": f"controlled-{candidate_id}-{mode}"}
    if runtime_id is not None:
        executor["runtime_task_id"] = runtime_id
    return case.run_action("start", {
        "agent": "fetch", "candidate_id": candidate_id, "purpose": "document_review",
        "executor": executor, **({"strategy": strategy} if strategy is not None else {}),
    })["dispatch"]


def _failed_fetch(case, dispatch) -> bytes:
    attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    result = {
        "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        "task_id": ACCEPTANCE.PUBLICATION, "mode": "candidate_document",
        "status": "failed", "method": "epo_mcp", "file_path": None, "char_count": 0,
        "attempts": [{"source": "epo_mcp", "status": "failed", "error": "provider service unavailable"}],
        "error_code": "SERVICE_UNAVAILABLE", "error": "The provider returned a typed service failure.",
        "fetch_contract_version": 7, "source": attempt["source"], "purpose": "document_review",
        "doc_type": "patent", "doc_id": attempt["doc_id"], "identity_kind": "publication_number",
        "identity_check": {"status": "unverified"},
        "publication_date_status": "unavailable", "publication_date_evidence": None,
        "fulltext_sha256": None,
    }
    data = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (case.case / attempt["output_file"]).write_bytes(data)
    return data


def test_paper_one_call_registration_acceptance_and_retry_bill_once() -> None:
    fixture = PAPER.CoordinatorV7PaperDispatchTest()
    fixture.setUp()
    try:
        case = fixture.case
        case.run_action("record-intent", {
            "instruction": "At most one Paper provider call.", "scope": "new_review",
            "hard_policy": {"provider_call_budget": 1},
        })
        fixture.run_paper_then_pscreen("paper_round_budget", need_fulltext=[])
        state = case.read_state()
        attempt = state["tasks"]["paper:paper_round_budget"]["attempts"][0]
        assert attempt["status"] == "completed"
        assert attempt["provider_calls_used"] == attempt["provider_calls_accounted"] == 1
        assert state["provider_calls_used"] == 1
        assert state["paper_rounds"]["paper_round_budget"]["provider_calls_used"] == 1
        registered = [decision for decision in state["coordination"]["decisions"] if decision.get("kind") == "record_paper_artifacts"]
        assert len(registered) == 1
    finally:
        fixture.tearDown()


def test_failed_fetch_remote_acquisition_is_charged_before_retry() -> None:
    case = _case()
    try:
        candidate_id = _candidate(case, "CN115034454A")
        dispatch = _start_fetch(case, candidate_id)
        data = _failed_fetch(case, dispatch)
        ended = case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "terminal_status": "failed",
            "failure_code": "SERVICE_UNAVAILABLE", "reason": "Validated remote failure.",
        })
        assert ended["status"] == "execution_ended"
        state = case.read_state()
        attempt = state["tasks"][dispatch["task_key"]]["attempts"][0]
        assert attempt["provider_calls_used"] == attempt["provider_calls_accounted"] == 1
        assert state["provider_calls_used"] == 1
        assert attempt["result_sha256"] == hashlib.sha256(data).hexdigest()
        assert (case.case / attempt["output_file"]).read_bytes() == data
        refused = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "document_review",
            "strategy": {"alternative_source": "another provider"},
            "executor": {"mode": "coordinator", "execution_id": "retry-after-failed-call"},
        }, success=False)
        assert "provider-call budget is exhausted" in refused["error"]
    finally:
        case.tearDown()


def test_specialist_official_fetch_failure_uses_exact_runtime_and_preserves_hash() -> None:
    case = _case()
    try:
        candidate_id = _candidate(case, "CN115034454A")
        dispatch = _start_fetch(case, candidate_id, mode="specialist", runtime_id="controlled-runtime-001")
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        generation = attempt["runtime_generation"]
        data = _failed_fetch(case, dispatch)
        request = {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "runtime_task_id": "controlled-runtime-001",
            "runtime_generation": generation, "terminal_status": "failed",
            "failure_code": "SERVICE_UNAVAILABLE", "reason": "Controlled native runtime terminated.",
        }
        bad_id = case.run_action("intervene", {**request, "runtime_task_id": "wrong-runtime"}, success=False)
        assert "identity does not exactly match" in bad_id["error"]
        bad_generation = case.run_action("intervene", {**request, "runtime_generation": generation + 1}, success=False)
        assert "identity does not exactly match" in bad_generation["error"]
        assert case.read_state()["tasks"][dispatch["task_key"]]["status"] == "running"
        ended = case.run_action("intervene", request)
        assert ended["status"] == "terminalized"
        state = case.read_state()
        attempt = state["tasks"][dispatch["task_key"]]["attempts"][0]
        assert state["tasks"][dispatch["task_key"]]["status"] == "failed"
        assert attempt["result_sha256"] == hashlib.sha256(data).hexdigest()
        assert attempt["runtime_task_id"] == "controlled-runtime-001"
        assert attempt["runtime_generation"] == generation
        assert attempt["recovery_marker"]["runtime_task_id"] == "controlled-runtime-001"
        assert attempt["provider_calls_used"] == 1 and state["provider_calls_used"] == 1
        assert (case.case / attempt["output_file"]).read_bytes() == data
        assert not any(marker.get("task_key") == dispatch["task_key"] for marker in state["running_tasks"])
    finally:
        case.tearDown()


def test_specialist_success_official_cannot_be_terminalized_as_failure() -> None:
    case = _case()
    try:
        candidate_id = _candidate(case, "CN115659845A")
        dispatch = _start_fetch(case, candidate_id, mode="specialist", runtime_id="controlled-runtime-success")
        case.write_candidate_fetch_receipt(dispatch["task_key"], dispatch["attempt_id"])
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        output = case.case / attempt["output_file"]
        original = output.read_bytes()
        refused = case.run_action("intervene", {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "runtime_task_id": "controlled-runtime-success",
            "runtime_generation": attempt["runtime_generation"], "terminal_status": "failed",
            "failure_code": "SERVICE_UNAVAILABLE", "reason": "Controlled native runtime terminated.",
        }, success=False)
        assert "official result must be failed" in refused["error"]
        assert output.read_bytes() == original
        assert case.read_state()["tasks"][dispatch["task_key"]]["status"] == "running"
    finally:
        case.tearDown()


def test_specialist_paper_zero_call_failure_preserves_capture_and_releases_allowance() -> None:
    fixture = PAPER.CoordinatorV7PaperDispatchTest()
    fixture.setUp()
    try:
        case = fixture.case
        case.run_action("record-intent", {
            "instruction": "At most one provider call.", "scope": "new_review",
            "hard_policy": {"provider_call_budget": 1},
        })
        capture_helpers = case.checkout / "mcp_servers_mac"
        capture_helpers.mkdir()
        shutil.copy2(ROOT / "mcp_servers_mac" / "mcp_workspace.py", capture_helpers / "mcp_workspace.py")
        round_id = "paper_runtime_failed"
        fixture.open_paper_round(round_id, "novelty_search")
        dispatch = case.run_action("start", {
            "agent": "paper", "round_id": round_id,
            "executor": {"mode": "specialist", "runtime_task_id": "controlled-paper-runtime"},
        })["dispatch"]
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        helper = PAPER_FAILURE.CoordinatorV7PaperFailureTest()
        helper.case = case
        helper.round_id = round_id
        helper.dispatch = dispatch
        helper.task_key = dispatch["task_key"]
        helper.attempt_id = dispatch["attempt_id"]
        helper.attempt = attempt
        helper.attempt_dir = attempt["attempt_dir"]
        _result, files = helper.prepare_failure()
        ended = case.run_action("intervene", {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "runtime_task_id": "controlled-paper-runtime",
            "runtime_generation": attempt["runtime_generation"], "terminal_status": "failed",
            "failure_code": "failed_mcp_unavailable", "reason": "Controlled native Paper runtime terminated.",
        })
        assert ended["status"] == "terminalized"
        state = case.read_state()
        recorded = state["tasks"][dispatch["task_key"]]["attempts"][0]
        assert recorded["result_sha256"] == hashlib.sha256(files[attempt["output_file"]]).hexdigest()
        assert state["paper_rounds"][round_id]["status"] == "failed"
        assert recorded["provider_calls_used"] == recorded["provider_calls_accounted"] == 0
        assert recorded.get("provider_calls_unresolved", 0) == 0
        assert state["provider_calls_used"] == 0
        assert (case.case / attempt["output_file"]).read_bytes() == files[attempt["output_file"]]
    finally:
        fixture.tearDown()


def test_specialist_web_failure_preserves_formal_receipt_and_zero_call_ledger() -> None:
    fixture = WEB.CoordinatorV7WebTest()
    fixture.setUp()
    try:
        fixture.action("record-intent", {
            "instruction": "At most one provider call.", "scope": "new_review",
            "hard_policy": {"provider_call_budget": 1},
        })
        fixture.action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "novelty_search",
            "round_id": "web_round_001", "strategy": {},
            "reason": "Controlled native WebSearch failure.",
        })
        dispatch = fixture.action("start", {
            "agent": "search", "round_id": "web_round_001", "strategy": {},
            "executor": {"mode": "specialist", "runtime_task_id": "controlled-web-runtime"},
        })["dispatch"]
        receipt_rel = "attempts/web_search_novelty_search/attempt_001/evidence/q1.json"
        result_rel = "attempts/web_search_novelty_search/attempt_001/result.json"
        receipt = (WEB.FAILURE_SNAPSHOT / receipt_rel).read_bytes()
        result = (WEB.FAILURE_SNAPSHOT / result_rel).read_bytes()
        receipt_path = fixture.case / receipt_rel
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_bytes(receipt)
        fixture.action("intervene", {
            "kind": "record_web_artifacts", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"],
            "artifacts": [{"path": receipt_rel, "sha256": hashlib.sha256(receipt).hexdigest()}],
            "reason": "Captured the exact failed WebSearch receipt.",
        })
        output = fixture.case / result_rel
        output.write_bytes(result)
        attempt = fixture.state()["tasks"][dispatch["task_key"]]["attempts"][0]
        (fixture.case / attempt["attempt_dir"] / "result.preflight.json").write_bytes(result)
        ended = fixture.action("intervene", {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "runtime_task_id": "controlled-web-runtime",
            "runtime_generation": attempt["runtime_generation"], "terminal_status": "failed",
            "failure_code": "service_failure", "reason": "Controlled native WebSearch runtime terminated.",
        })
        assert ended["status"] == "terminalized"
        state = fixture.state()
        recorded = state["tasks"][dispatch["task_key"]]["attempts"][0]
        assert recorded["result_sha256"] == hashlib.sha256(result).hexdigest()
        assert recorded["provider_calls_used"] == recorded["provider_calls_accounted"] == 0
        assert state["provider_calls_used"] == 0
        assert output.read_bytes() == result
        fixture.action("intervene", {
            "kind": "close_web_round", "round_id": "web_round_001",
            "reason": "Typed zero-call service failure closes the Web source.",
        })
        closed = fixture.state()
        assert closed["web_search_rounds"]["web_round_001"]["status"] == "failed"
        assert closed["web_search_loops"]["novelty_search"]["status"] == "failed"
    finally:
        fixture.doCleanups()


def test_local_not_started_releases_allowance_but_unknown_cancellation_retains_it() -> None:
    case = _case()
    try:
        first_id = _candidate(case, "CN115034454A")
        second_id = _candidate(case, "CN115659845A")
        third_id = _candidate(case, "CN100001A")
        first = _start_fetch(case, first_id)
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": first["task_key"], "attempt_id": first["attempt_id"],
            "terminal_status": "interrupted", "failure_code": "LOCAL_CANCELLED",
            "provider_calls_not_started": True, "reason": "Cancelled before any provider call began.",
        })
        after_first = case.read_state()
        first_attempt = after_first["tasks"][first["task_key"]]["attempts"][0]
        assert first_attempt.get("provider_calls_unresolved", 0) == 0
        assert first_attempt["execution_ended"]["provider_calls_not_started"] is True
        second = _start_fetch(case, second_id)
        assert second["role_io"]["provider_calls_remaining"] == 1
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": second["task_key"], "attempt_id": second["attempt_id"],
            "terminal_status": "interrupted", "failure_code": "LOCAL_CANCELLED",
            "reason": "Stopped after work began; provider use cannot be ruled out.",
        })
        state = case.read_state()
        assert state["provider_calls_used"] == 0
        assert state["tasks"][second["task_key"]]["attempts"][0]["provider_calls_unresolved"] == 1
        denied = case.run_action("start", {
            "agent": "fetch", "candidate_id": third_id, "purpose": "document_review",
            "executor": {"mode": "coordinator"},
        }, success=False)
        assert "provider-call budget is exhausted" in denied["error"]
    finally:
        case.tearDown()


def test_not_started_claim_rejected_after_unaccepted_search_provider_receipt() -> None:
    case = _case()
    raw = RAW.SearchV2AssemblyTests()
    raw.setUp()
    try:
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
            "round_id": "raw_before_cancel", "reason": "Controlled raw provider receipt.",
        })
        dispatch = case.run_action("start", {
            "agent": "search", "round_id": "raw_before_cancel",
            "executor": {"mode": "coordinator"},
        })["dispatch"]
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        path = f"{attempt['attempt_dir']}/evidence/q_machine.json"
        output = case.case / path
        output.parent.mkdir(parents=True, exist_ok=True)
        raw_result = raw._raw("q_machine", "acquiring", 0, [], 1)
        raw_result["request"]["cutoff"] = dispatch["prior_art_cutoff_date"]
        raw_result["request"]["output_path"] = str(output)
        data = (json.dumps(raw_result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        output.write_bytes(data)
        case.run_action("intervene", {
            "kind": "record_retrieval_artifacts", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"],
            "artifacts": [{"path": path, "sha256": hashlib.sha256(data).hexdigest()}],
            "reason": "Register the actual raw provider receipt before assembly.",
        })
        assert not (case.case / attempt["output_file"]).exists()
        refused = case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "terminal_status": "interrupted",
            "failure_code": "LOCAL_CANCELLED", "provider_calls_not_started": True,
            "reason": "Incorrect attempt to release an already recorded call.",
        }, success=False)
        assert "provider_calls_not_started conflicts" in refused["error"]
        state = case.read_state()
        assert state["tasks"][dispatch["task_key"]]["status"] == "running"
        assert state["provider_calls_used"] == 1
        assert output.read_bytes() == data
    finally:
        raw.tearDown()
        case.tearDown()


def test_native_interruption_without_ledger_keeps_unknown_authorization_reserved() -> None:
    case = _case()
    try:
        first_id = _candidate(case, "CN115034454A")
        next_id = _candidate(case, "CN115659845A")
        dispatch = _start_fetch(case, first_id, mode="specialist", runtime_id="controlled-interrupted-runtime")
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        case.run_action("intervene", {
            "kind": "terminate_runtime", "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"], "runtime_task_id": "controlled-interrupted-runtime",
            "runtime_generation": attempt["runtime_generation"], "terminal_status": "interrupted",
            "reason": "Controlled native runtime ended without a provider ledger.",
        })
        state = case.read_state()
        recorded = state["tasks"][dispatch["task_key"]]["attempts"][0]
        assert recorded["provider_calls_unresolved"] == 1
        assert state["provider_calls_used"] == 0
        budget = case.run_action("inspect")["provider_budget"]
        assert budget["unresolved_reservations"] == 1
        assert budget["remaining"] == 0
        denied = case.run_action("start", {
            "agent": "fetch", "candidate_id": next_id, "purpose": "document_review",
            "executor": {"mode": "coordinator"},
        }, success=False)
        assert "provider-call budget is exhausted" in denied["error"]
    finally:
        case.tearDown()


def test_local_target_zero_budget_requires_frozen_parse_only_and_rejects_remote_ocr() -> None:
    case = INTENT.CoordinatorV7IntentTest()
    case.setUp()
    try:
        case.run_action("record-intent", {
            "instruction": "Use the supplied target PDF with zero provider calls.",
            "scope": "new_review", "hard_policy": {"provider_call_budget": 0},
        })
        supplied = case.base / "target.pdf"
        supplied.write_bytes(b"%PDF-1.7\ncontrolled registered target PDF\n%%EOF\n")
        material_id = case.run_action("register-material", {
            "source": str(supplied), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })["material_id"]
        local_path = case.read_state()["coordination"]["materials"][material_id]["path"]
        request = {
            "agent": "fetch", "mode": "target_patent", "material_id": material_id,
            "local_pdf_path": local_path, "executor": {"mode": "coordinator"},
        }

        def rejected(action: str, payload: dict) -> str:
            run = subprocess.run([
                "python3", str(case.checkout / "scripts" / "coordinator_action.py"),
                "--state", str(case.state_path), action,
                "--payload-json", json.dumps(payload, ensure_ascii=False),
            ], capture_output=True, text=True, check=False)
            assert run.returncode != 0, run.stdout
            return run.stderr

        assert "provider-call budget is exhausted" in rejected("start", request)
        dispatch = case.run_action("start", {**request, "local_parse_only": True})["dispatch"]
        assert dispatch["role_io"]["provider_calls_remaining"] == 0
        assert dispatch["role_io"]["local_parse_only"] is True
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        target_result = json.loads((ROOT / "tests" / "fixtures" / "coordinator-v7-case" /
                                    "attempts" / "target_patent" / "attempt_001" / "result.json").read_text(encoding="utf-8"))
        source_text = (ROOT / "tests" / "fixtures" / "coordinator-v7-case" /
                       "attempts" / "target_patent" / "attempt_001" / "fulltext.md").read_bytes()
        (case.case / attempt["fulltext_output_file"]).write_bytes(source_text)
        target_result.update({
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "method": "public_pdf", "file_path": attempt["fulltext_output_file"],
            "char_count": len(source_text.decode("utf-8")),
            "local_pdf_source": attempt["local_pdf_source"], "local_parse_only": True,
            "source": attempt["source"],
            "attempts": [
                {
                    "source": "local_public_pdf", "status": "success",
                    "application_identity_status": "not_requested",
                    "source_copy_path": local_path, "source_copy_sha256": material_id,
                    "observed_publication_number": INTENT.PUBLICATION,
                    "expected_title": target_result["patent_title"],
                    "observed_title": target_result["patent_title"],
                },
                {"source": "paddleocr_vl", "status": "success"},
            ],
        })
        output = case.case / attempt["output_file"]
        data = (json.dumps(target_result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        output.write_bytes(data)
        error = rejected("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        assert "local_parse_only target Fetch cannot use remote OCR" in error
        assert case.read_state()["provider_calls_used"] == 0
        assert output.read_bytes() == data
    finally:
        case.tearDown()
