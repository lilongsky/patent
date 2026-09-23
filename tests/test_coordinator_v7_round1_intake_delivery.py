"""Round-one regressions for material obligations and Report re-delivery."""

from __future__ import annotations

import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "round1_acceptance_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py"
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)
INTENT_SPEC = importlib.util.spec_from_file_location(
    "round1_intent_fixture", ROOT / "tests" / "test_coordinator_v7_intent.py"
)
assert INTENT_SPEC and INTENT_SPEC.loader
INTENT_FIXTURE = importlib.util.module_from_spec(INTENT_SPEC)
INTENT_SPEC.loader.exec_module(INTENT_FIXTURE)


def _accepted_report_case():
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    selected_fetches = case.install_legacy_selected_review_basis()
    doc_id, selected = next(iter(selected_fetches.items()))
    candidate_id = case.register_and_resolve_legacy_fetch_candidate(doc_id, selected)
    compare = case.start_compare_from_selected_fetch(doc_id, candidate_id, selected["task_key"])
    case.publish_legacy_fetch_compare(doc_id, candidate_id, selected, compare["dispatch"])
    case.publish_selected_judge(legal_reference=doc_id)
    report = case.complete_selected_report()
    return case, report["dispatch"]


def _candidate(candidate_id: str, material_id: str, text: str, start: int, end: int, *, actions=None):
    quote = text[start:end]
    return {
        "candidate_id": candidate_id,
        "material_id": material_id,
        "source_span": {
            "unit": "unicode_codepoint", "start": start, "end": end,
            "start_line": 1, "start_column": start + 1,
            "end_line": 1, "end_column": end + 1,
        },
        "quote": quote,
        "observed_identity": {"kind": "title", "value": quote},
        "candidate_kind": "title", "doc_type": "paper",
        "provenance": "material_citation", "source_round_id": None,
        **({"requested_actions": actions} if actions is not None else {}),
        "disposition": "proceed", "reason": "manual exact citation registration",
        "identity_resolution": {"status": "unverified"},
    }


def _rejected_action(case, action: str, payload: dict) -> str:
    run = subprocess.run([
        "python3", str(case.checkout / "scripts" / "coordinator_action.py"),
        "--state", str(case.state_path), action,
        "--payload-json", json.dumps(payload, ensure_ascii=False),
    ], capture_output=True, text=True, check=False)
    assert run.returncode != 0, run.stdout
    return run.stderr


def test_stale_report_delivery_does_not_recreate_or_mutate_published_files() -> None:
    case, dispatch = _accepted_report_case()
    try:
        report_path = case.case / dispatch["output_file"]
        manifest_path = case.case / dispatch["manifest_file"]
        root_report = case.case / "report.md"
        root_manifest = case.case / "report.json"
        frozen_attempt_bytes = (report_path.read_bytes(), manifest_path.read_bytes())
        frozen_root_manifest = root_manifest.read_bytes()

        repeated = case.run_action("intervene", {
            "kind": "deliver_report", "task_key": "report",
            "reason": "repeat the current byte-identical selected delivery",
        })
        assert repeated["status"] == "delivered"
        assert root_report.read_bytes() == frozen_attempt_bytes[0]
        assert root_manifest.read_bytes() == frozen_attempt_bytes[1]

        case.run_action("record-intent", {
            "instruction": "Add a separate review question after this report was issued.",
            "scope": "new_review",
        })
        root_report.unlink()
        stale = case.run_action("intervene", {
            "kind": "deliver_report", "task_key": "report",
            "reason": "retry the selected delivery after a user intent update",
        }, success=False)
        assert "Report delivery is stale" in stale["error"]
        assert not root_report.exists()
        assert root_manifest.read_bytes() == frozen_root_manifest
        assert (report_path.read_bytes(), manifest_path.read_bytes()) == frozen_attempt_bytes
        state = case.read_state()
        assert state["tasks"]["report"]["selected_attempt"] == dispatch["attempt_id"]
    finally:
        case.tearDown()


def test_prose_followup_inherits_last_explicit_material_scope_for_candidate_registration() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        case.run_action("record-intent", {
            "instruction": "Fetch and compare every citation registered from the supplied material.",
            "scope": "all_registered_materials",
            "requested_actions": ["fetch", "compare"],
        })
        case.run_action("record-intent", {
            "instruction": "Also explain any identity uncertainty in the report.",
            "hard_policy": {"provider_call_budget": 0},
        })
        source = case.case / "manual_inputs" / "materials"
        source.mkdir(parents=True, exist_ok=True)
        payload = b"References\n1. Doe, A. 2022. Carbon methods in regional power systems.\n"
        material_id = hashlib.sha256(payload).hexdigest()
        material_path = source / f"{material_id}.md"
        material_path.write_bytes(payload)
        registered = case.run_action("register-material", {
            "source": str(material_path), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })
        candidate_id = registered["candidate_ids"][0]
        state = case.read_state()
        obligations = state["coordination"]["obligations"]
        for action in ("fetch", "compare"):
            obligation = obligations[f"obl_{candidate_id}_{action}"]
            assert obligation["required_by"] == "user_explicit_all"
            assert obligation["status"] == "blocked"

        # Action arrays are sets: an identical explicit declaration in another
        # order still inherits, while a true narrowing requires a newer intent.
        other = case.case / "manual_inputs" / "materials" / "explicit-candidate-source.md"
        other_payload = b"A separately cited work for a registration check."
        other.write_bytes(other_payload)
        added = case.run_action("register-material", {
            "source": str(other), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })
        manual_candidate = {
            "candidate_id": "manual-round1-candidate",
            "material_id": added["material_id"],
            "source_span": {
                "unit": "unicode_codepoint", "start": 0, "end": len(other_payload.decode()),
                "start_line": 1, "start_column": 1, "end_line": 1,
                "end_column": len(other_payload) + 1,
            },
            "quote": other_payload.decode(),
            "observed_identity": {"kind": "title", "value": "A separately cited work for a registration check."},
            "candidate_kind": "title", "provenance": "material_citation", "source_round_id": None,
            "requested_actions": ["compare", "fetch"],
            "required_by": "user_explicit_all",
            "disposition": "proceed", "reason": "registered citation for the current all-material request",
            "identity_resolution": {"status": "unverified"},
        }
        refused = case.run_action("register-candidate", {
            **manual_candidate, "requested_actions": [],
            "override_reason": "candidate appears low relevance",
        }, success=False)
        assert "record a new explicit intent first" in refused["error"]
        case.run_action("register-candidate", manual_candidate)
        state = case.read_state()
        for action in ("fetch", "compare"):
            assert state["coordination"]["obligations"][f"obl_manual-round1-candidate_{action}"]["required_by"] == "user_explicit_all"
    finally:
        case.tearDown()


def test_register_material_resolves_intent_committed_during_material_staging() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        action_spec = importlib.util.spec_from_file_location(
            "round1_coordinator_action", case.checkout / "scripts" / "coordinator_action.py"
        )
        assert action_spec and action_spec.loader
        action = importlib.util.module_from_spec(action_spec)
        action_spec.loader.exec_module(action)
        original_prepare = action.MATERIAL.prepare_material
        source = case.case / "seed" / "late-scope-report.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "References\n1. Doe, A. 2022. Carbon methods in regional power systems.\n",
            encoding="utf-8",
        )

        def prepare_then_record_scope(*args, **kwargs):
            prepared = original_prepare(*args, **kwargs)
            action.record_intent(case.state_path, {
                "instruction": "Fetch and compare every citation in the report currently being imported.",
                "scope": "all_registered_materials",
                "requested_actions": ["fetch", "compare"],
            })
            return prepared

        with patch.object(action.MATERIAL, "prepare_material", side_effect=prepare_then_record_scope):
            receipt = action.register_material(case.state_path, {
                "source": str(source), "source_kind": "file", "source_type": "user",
                "purposes": ["document_review"],
            })

        assert len(receipt["candidate_ids"]) == 1
        candidate_id = receipt["candidate_ids"][0]
        state = case.read_state()
        for action_name in ("fetch", "compare"):
            obligation = state["coordination"]["obligations"][f"obl_{candidate_id}_{action_name}"]
            assert obligation["required_by"] == "user_explicit_all"
            assert obligation["status"] == "blocked"
    finally:
        case.tearDown()


def test_specified_material_scope_survives_followup_and_only_explicit_change_reduces_it() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        source_text = "First cited research title. Second cited research title.\n"
        source = case.case / "seed" / "specified-material.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(source_text, encoding="utf-8")
        material = case.run_action("register-material", {
            "source": str(source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })
        material_id = material["material_id"]
        case.run_action("record-intent", {
            "instruction": "Fetch and compare citations from this material.",
            "scope": "specified_materials", "material_ids": [material_id],
            "requested_actions": ["fetch", "compare"],
        })
        case.run_action("record-intent", {
            "instruction": "The report should explain unresolved citations.",
            "hard_policy": {"provider_call_budget": 0},
        })
        first_end = source_text.index(".") + 1
        first = case.run_action("register-candidate", _candidate(
            "specified-candidate-one", material_id, source_text, 0, first_end,
        ))
        assert first["requested_actions"] == ["fetch", "compare"]
        assert first["required_by"] == "user_explicit_all"
        state = case.read_state()
        assert state["coordination"]["obligations"]["obl_specified-candidate-one_compare"]["status"] == "blocked"

        case.run_action("record-intent", {
            "instruction": "For this material, only fetch the exact citation; comparison is no longer requested.",
            "scope": "specified_materials", "material_ids": [material_id],
            "requested_actions": ["fetch"],
        })
        state = case.read_state()
        assert state["coordination"]["obligations"]["obl_specified-candidate-one_compare"]["status"] == "withdrawn"
        second_start = source_text.index("Second")
        second_end = source_text.index(".", second_start) + 1
        second = case.run_action("register-candidate", _candidate(
            "specified-candidate-two", material_id, source_text, second_start, second_end,
        ))
        assert second["requested_actions"] == ["fetch"]
        state = case.read_state()
        assert "obl_specified-candidate-two_fetch" in state["coordination"]["obligations"]
        assert "obl_specified-candidate-two_compare" not in state["coordination"]["obligations"]
    finally:
        case.tearDown()


def test_target_local_pdf_dispatch_is_exact_registered_input_and_keeps_identity_validation() -> None:
    case = INTENT_FIXTURE.CoordinatorV7IntentTest()
    case.setUp()
    try:
        case.run_action("record-intent", {
            "instruction": "Use the registered target PDF and permit no network source.",
            "scope": "new_review",
            "hard_policy": {"provider_call_budget": 0, "forbidden_sources": ["web"]},
        })
        source = case.base / "target.pdf"
        pdf_bytes = b"%PDF-1.7\nregistered target bytes\n%%EOF\n"
        source.write_bytes(pdf_bytes)
        registered = case.run_action("register-material", {
            "source": str(source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })
        material_id = registered["material_id"]
        material = case.read_state()["coordination"]["materials"][material_id]
        local_path = material["path"]
        request = {
            "agent": "fetch", "mode": "target_patent", "material_id": material_id,
            "local_pdf_path": local_path, "executor": {"mode": "coordinator"},
        }

        second_source = case.base / "other-target.pdf"
        second_source.write_bytes(b"%PDF-1.7\nother registered PDF\n%%EOF\n")
        second_id = case.run_action("register-material", {
            "source": str(second_source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })["material_id"]
        second_path = case.read_state()["coordination"]["materials"][second_id]["path"]
        wrong_pair = _rejected_action(case, "start", {**request, "local_pdf_path": second_path})
        assert "exactly match the registered target PDF path" in wrong_pair
        non_pdf_source = case.base / "target.txt"
        non_pdf_source.write_text("not a PDF", encoding="utf-8")
        non_pdf = case.run_action("register-material", {
            "source": str(non_pdf_source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"],
        })
        non_pdf_path = case.read_state()["coordination"]["materials"][non_pdf["material_id"]]["path"]
        non_pdf_attempt = _rejected_action(case, "start", {
            **request, "material_id": non_pdf["material_id"], "local_pdf_path": non_pdf_path,
        })
        assert "registered PDF material" in non_pdf_attempt

        staged = case.case / local_path
        staged.write_bytes(b"%PDF-1.7\ntampered after registration\n%%EOF\n")
        changed_hash = _rejected_action(case, "start", request)
        assert "registered target PDF changed bytes" in changed_hash
        staged.write_bytes(pdf_bytes)

        default_budget = _rejected_action(case, "start", request)
        assert "provider-call budget is exhausted" in default_budget
        dispatch = case.run_action("start", {**request, "local_parse_only": True})["dispatch"]
        assert dispatch["role_io"]["local_pdf_source"] == {
            "material_id": material_id, "path": local_path, "sha256": material_id,
        }
        assert dispatch["role_io"]["local_parse_only"] is True
        assert dispatch["role_io"]["provider_calls_remaining"] == 0
        assert dispatch["role_io"]["input_files"] == [local_path]
        attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        assert attempt["source"] == {
            "provenance": "user", "source_material_id": material_id,
            "source_candidate_id": None, "source_round_id": None,
        }

        fixture_root = ROOT / "tests" / "fixtures" / "coordinator-v7-case" / "attempts" / "target_patent" / "attempt_001"
        result = json.loads((fixture_root / "result.json").read_text(encoding="utf-8"))
        fulltext_bytes = (fixture_root / "fulltext.md").read_bytes()
        fulltext = case.case / attempt["fulltext_output_file"]
        fulltext.parent.mkdir(parents=True, exist_ok=True)
        fulltext.write_bytes(fulltext_bytes)
        result.update({
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "task_id": INTENT_FIXTURE.PUBLICATION, "doc_id": INTENT_FIXTURE.PUBLICATION,
            "method": "public_pdf", "file_path": attempt["fulltext_output_file"],
            "char_count": len(fulltext_bytes.decode("utf-8")),
            "source": attempt["source"], "local_pdf_source": attempt["local_pdf_source"],
            "local_parse_only": True,
        })
        result["attempts"] = [{
            "source": "local_public_pdf", "status": "success",
            "application_identity_status": "not_requested",
            "source_copy_path": local_path, "source_copy_sha256": material_id,
            "observed_publication_number": "CN999999999A",
            "expected_title": result["patent_title"], "observed_title": result["patent_title"],
        }, {"source": "pypdf", "status": "success"}]
        result_path = case.case / attempt["output_file"]
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rejected = _rejected_action(case, "accept", {
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        })
        assert "observed publication identity differs from the case target" in rejected
        assert case.read_state()["tasks"][dispatch["task_key"]]["selected_attempt"] is None

        result["attempts"][0]["observed_publication_number"] = INTENT_FIXTURE.PUBLICATION
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        accepted = case.run_action("accept", {
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        })
        assert accepted["status"] == "accepted"
    finally:
        case.tearDown()
