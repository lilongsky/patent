"""Focused coordinator gates that must hold before any state mutation."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("coordinator_v7_projection_test", ROOT / "scripts" / "coordinator_action.py")
assert SPEC and SPEC.loader
COORDINATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COORDINATOR)


def test_evidence_chain_checked_even_with_unfulfilled_user_obligations() -> None:
    readiness = {
        "status": "ready", "ready": [], "waiting": [], "blockers": [],
        "required_obligations": ["obl_candidate_compare"],
        "user_tasks_fulfilled": False,
        "evidence_conclusion_ready": True,
        "full_completion_ready": False,
    }
    with patch.object(COORDINATOR.V7, "readiness", return_value=readiness), patch.object(
        COORDINATOR.COMPLETION, "verify_case_completion",
        return_value={"valid": False, "errors": ["selected Judge source is stale"]},
    ) as verify:
        result = COORDINATOR._completion_projection(Path("/tmp/unused/workflow_state.json"), {})
    verify.assert_called_once()
    assert result["user_tasks_fulfilled"] is False
    assert result["evidence_conclusion_ready"] is False
    assert result["full_completion_ready"] is False
    assert "completion_contract_invalid" in result["blockers"]


def test_migration_rejects_hidden_running_attempt() -> None:
    legacy = {
        "schema_version": 3, "contract_version": 6, "revision": 1,
        "running_tasks": [],
        "tasks": {"feature": {"status": "completed", "attempts": [
            {"attempt_id": "attempt_002", "status": "running"},
        ]}},
    }
    with patch.object(COORDINATOR, "_read", return_value=legacy), patch.object(
        COORDINATOR.STATE, "update_state_checked"
    ) as update:
        with pytest.raises(ValueError, match="active attempts"):
            COORDINATOR.migrate(Path("/tmp/unused/workflow_state.json"), {"reason": "test"})
    update.assert_not_called()
