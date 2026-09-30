"""Project the exact local target-PDF decision without authorizing acquisitions."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys

import pytest

from tests import test_coordinator_v7_intent as INTENT


@pytest.fixture
def case():
    fixture = INTENT.CoordinatorV7IntentTest()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.tearDown()


def _action(case, action, payload=None, *, success=True):
    completed = subprocess.run([
        sys.executable, str(case.checkout / "scripts/coordinator_action.py"),
        "--state", str(case.state_path), action,
        "--payload-json", json.dumps(payload or {}),
    ], capture_output=True, text=True, check=False)
    if success:
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return json.loads(completed.stdout)
    assert completed.returncode != 0, completed.stdout
    return completed.stderr


def _policy(case, **limits):
    _action(case, "record-intent", {
        "scope": "new_review",
        "instruction": "Review the supplied exact PDF before choosing local-only target acquisition.",
        "hard_policy": {"provider_call_budget": 0, **limits},
    })


def _register_pdf(case):
    path = case.base / "supplied.pdf"
    path.write_bytes(b"%PDF-1.7\ncontrolled supplied PDF; identity needs review\n%%EOF\n")
    material_id = _action(case, "register-material", {
        "source": str(path), "source_kind": "file", "source_type": "user",
        "purposes": ["document_review"],
    })["material_id"]
    material = case.read_state()["coordination"]["materials"][material_id]
    return material_id, material


def _request(material_id, material, **changes):
    return {
        "agent": "fetch", "mode": "target_patent",
        "material_id": material_id, "local_pdf_path": material["path"],
        "local_parse_only": True, "executor": {"mode": "coordinator"},
        **changes,
    }


def _hint(material_id):
    return f"review:local_target_pdf:{material_id}"


@pytest.mark.parametrize("forbidden", [[], ["patent"]])
def test_registered_pdf_projects_local_review_with_zero_calls_and_exact_start(case, forbidden):
    _policy(case, forbidden_sources=forbidden)
    material_id, material = _register_pdf(case)
    before = case.state_path.read_bytes()
    projection = _action(case, "inspect")
    assert _hint(material_id) in projection["ready"]
    assert "start:target_fetch" not in projection["ready"]
    assert case.state_path.read_bytes() == before
    assert not case.read_state()["tasks"]
    assert case.read_state()["target_patent"]["publication_number"] == INTENT.PUBLICATION

    # A review hint does not waive the provider gate for ordinary/remote OCR.
    error = _action(case, "start", _request(material_id, material, local_parse_only=False), success=False)
    assert "provider-call budget is exhausted" in error
    assert case.state_path.read_bytes() == before

    dispatch = _action(case, "start", _request(material_id, material))["dispatch"]
    io = dispatch["role_io"]
    assert io["local_pdf_source"] == {"material_id": material_id, "path": material["path"], "sha256": material_id}
    assert io["local_parse_only"] is True and io["provider_calls_remaining"] == 0
    state = case.read_state()
    attempt = state["tasks"]["target_patent"]["attempts"][0]
    assert attempt["source_name"] == "local_material"
    assert attempt["provider_call_capable"] is False
    assert state["provider_calls_used"] == attempt["provider_calls_used"] == 0
    assert not any(value.startswith("review:local_target_pdf:") for value in _action(case, "inspect")["ready"])


@pytest.mark.parametrize("limits, error_text", [
    ({"stop": True}, "user stop policy"),
    ({"attempt_budget": 0}, "user attempt budget"),
    ({"forbidden_sources": ["local_material"]}, "user forbidden source"),
])
def test_local_hint_and_start_obey_stop_attempt_and_local_source_limits(case, limits, error_text):
    _policy(case, **limits)
    material_id, material = _register_pdf(case)
    before = case.state_path.read_bytes()
    assert _hint(material_id) not in _action(case, "inspect")["ready"]
    error = _action(case, "start", _request(material_id, material), success=False)
    assert error_text in error
    assert case.state_path.read_bytes() == before


def test_existing_unregistered_pdf_is_not_a_local_target_option(case):
    _policy(case)
    unregistered = case.case / "unregistered.pdf"
    payload = b"%PDF-1.7\nnot registered\n%%EOF\n"
    unregistered.write_bytes(payload)
    material_id = hashlib.sha256(payload).hexdigest()
    before = case.state_path.read_bytes()
    assert not any(value.startswith("review:local_target_pdf:") for value in _action(case, "inspect")["ready"])
    error = _action(case, "start", _request(material_id, {"path": "unregistered.pdf"}), success=False)
    assert "material_id is not registered" in error
    assert case.state_path.read_bytes() == before


def test_registered_non_pdf_and_invalid_provenance_cannot_supply_local_hint(case):
    _policy(case)
    plain = case.base / "supplied.txt"
    plain.write_text("CN116541649A\ncontrolled non-PDF material\n", encoding="utf-8")
    material_id = _action(case, "register-material", {
        "source": str(plain), "source_kind": "file", "source_type": "user", "purposes": ["document_review"],
    })["material_id"]
    material = case.read_state()["coordination"]["materials"][material_id]
    before = case.state_path.read_bytes()
    assert _hint(material_id) not in _action(case, "inspect")["ready"]
    assert "registered PDF material" in _action(case, "start", _request(material_id, material), success=False)
    assert "source_type" in _action(case, "register-material", {
        "source": str(plain), "source_kind": "file", "source_type": "paper", "purposes": ["document_review"],
    }, success=False)
    assert case.state_path.read_bytes() == before


def test_review_does_not_waive_exact_registered_path_or_hash_checks(case):
    _policy(case)
    material_id, material = _register_pdf(case)
    assert _hint(material_id) in _action(case, "inspect")["ready"]
    before = case.state_path.read_bytes()
    wrong = _request(material_id, material, local_pdf_path="supplied.pdf")
    assert "exactly match" in _action(case, "start", wrong, success=False)
    path = case.case / material["path"]
    path.write_bytes(path.read_bytes() + b"\n")
    assert "changed bytes" in _action(case, "start", _request(material_id, material), success=False)
    assert case.state_path.read_bytes() == before


def test_parse_only_flag_cannot_turn_online_target_fetch_into_local_acquisition(case):
    _policy(case)
    before = case.state_path.read_bytes()
    assert _action(case, "inspect")["ready"] == []
    assert "exact registered target PDF" in _action(case, "start", {
        "agent": "fetch", "mode": "target_patent", "local_parse_only": True,
        "executor": {"mode": "coordinator"},
    }, success=False)
    assert "provider-call budget is exhausted" in _action(case, "start", {
        "agent": "fetch", "mode": "target_patent", "executor": {"mode": "coordinator"},
    }, success=False)
    assert case.state_path.read_bytes() == before
