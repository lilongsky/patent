#!/usr/bin/env python3
"""Thin contract-7 coordinator actions over the established state helpers.

All writes go through update_workflow_state's locked transaction.  The
coordination subtree records intent and obligations, while tasks/attempts and
selected pointers remain the single execution truth.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]


def _module(name: str, file: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / file)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STATE = _module("coordinator_action_state", "update_workflow_state.py")
DISPATCH = _module("coordinator_action_dispatch", "prepare_agent_dispatch.py")
RESULT = _module("coordinator_action_result", "prepare_agent_result.py")
REPORT = _module("coordinator_action_report", "prepare_report_result.py")
VALIDATOR = _module("coordinator_action_validator", "validate_workflow_contract.py")
V7 = _module("coordinator_action_v7", "workflow_v7.py")
BUDGET = _module("coordinator_action_budget", "workflow_v7_budget.py")
GAP = _module("coordinator_action_gap", "workflow_v7_gap.py")
MATERIAL = _module("coordinator_action_material", "material_intake.py")
BATCH = _module("coordinator_action_batch", "prepare_screen_batch.py")
COMPLETION = _module("coordinator_action_completion", "verify_case_completion.py")


def _web_adapter() -> Any:
    # WebSearch has a separate source contract and is loaded only for that
    # route; ordinary case initialization and patent review do not need it.
    return _module("coordinator_action_web", "workflow_v7_web.py")

ATTEMPT_RE = re.compile(r"^attempt_(\d{3})$")
SAFE_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
JSON_PREFLIGHT_ROLES = frozenset({"feature", "screen", "compare", "judge"})
COUNTER_ROLES = frozenset({"search", "screen", "paper", "pscreen"})


def _state_path(value: Path) -> Path:
    value = Path(value)
    if not value.is_absolute() or value.name != "workflow_state.json":
        raise ValueError("--state must be an absolute workflow_state.json path")
    if any(part in {".", ".."} for part in value.parts):
        raise ValueError("--state may not contain traversal components")
    workspace = ROOT / "workspace"
    if value.parent.parent != workspace or not value.parent.name:
        raise ValueError("--state must be a direct case below this checkout's workspace")
    for path in (workspace, value.parent):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("workspace/case path must be a real directory")
    info = value.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("workflow state must be a unique regular file")
    return value


def _read(state_path: Path) -> dict[str, Any]:
    payload, _mode = STATE.read_state_readonly(state_path)
    state = json.loads(payload.decode("utf-8"))
    if not isinstance(state, dict):
        raise ValueError("workflow state is not an object")
    return state


def _v7(state: Mapping[str, Any]) -> None:
    if state.get("contract_version") != 7 or state.get("schema_version") != 3:
        raise ValueError("coordinator_action requires a schema-3 contract-7 state")
    problems = V7.validate_state(state)
    if problems:
        raise ValueError("v7 state invalid: " + "; ".join(problems))


def _payload(value: str | None, path: Path | None) -> dict[str, Any]:
    if value is not None and path is not None:
        raise ValueError("choose --payload-json or --payload-file")
    raw = path.read_text(encoding="utf-8") if path is not None else value or "{}"
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("payload must be a JSON object")
    return parsed


def _write_coordination(state_path: Path, transform: Any) -> tuple[int, dict[str, Any]]:
    state = _read(state_path)
    _v7(state)
    revision = state["revision"]
    result: dict[str, Any] = {}

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        _v7(current)
        updated, receipt = transform(current)
        if not isinstance(updated, dict) or not isinstance(updated.get("coordination"), dict):
            raise ValueError("coordination transform returned invalid state")
        result.update(receipt)
        return [{"op": "replace", "path": "/coordination", "value": updated["coordination"]}]

    new_revision = STATE.update_state_checked(state_path, revision, build)
    return new_revision, result


def inspect(state_path: Path) -> dict[str, Any]:
    state = _read(state_path)
    _v7(state)
    projection = _completion_projection(state_path, state)
    hard = state["coordination"].get("policy", {}).get("hard", {})
    call_limit = hard.get("provider_call_budget") if isinstance(hard, dict) else None
    used_calls = state.get("provider_calls_used", 0)
    unresolved_calls = BUDGET.unresolved_reservations(state)
    projection.update({
        "status": projection["status"],
        "revision": state["revision"],
        "workspace_root": str(state_path.parent),
        "task_id": state.get("task_id"),
        "intent": state["coordination"]["intent"].get("current"),
        "provider_budget": {
            "limit": call_limit,
            "verified_calls_used": used_calls,
            "unresolved_reservations": unresolved_calls,
            "remaining": max(0, call_limit - used_calls - unresolved_calls) if type(call_limit) is int else None,
            "provider_attempt_running": BUDGET.active_provider_attempt(state),
        },
        "recommended_source_order": [
            source for source in state["coordination"]["policy"]["defaults"].get("source_order", ["patent", "paper", "web"])
            if source not in state["coordination"]["policy"]["hard"].get("forbidden_sources", [])
        ],
        "selected_tasks": {
            key: task.get("selected_attempt")
            for key, task in state.get("tasks", {}).items()
            if isinstance(task, dict) and task.get("selected_attempt") is not None
        },
    })
    return projection


def _completion_projection(state_path: Path, state: Mapping[str, Any]) -> dict[str, Any]:
    projection = V7.readiness(state)
    if projection["evidence_conclusion_ready"]:
        completion = COMPLETION.verify_case_completion(state_path.parent)
        if not completion.get("valid"):
            projection["full_completion_ready"] = False
            projection["evidence_conclusion_ready"] = False
            projection["completion_errors"] = completion.get("errors", [])
            projection["blockers"] = [*projection["blockers"], "completion_contract_invalid"]
            projection["status"] = "blocked"
    return projection


def migrate(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Upgrade a quiescent checkout-local case without rewriting old artifacts."""
    state = _read(state_path)
    if state.get("schema_version") != 3 or state.get("contract_version") != 6:
        raise ValueError("migration requires one schema-3 contract-6 state")
    if state.get("running_tasks") or any(
        isinstance(task, dict) and (
            task.get("status") == "running"
            or any(isinstance(attempt, dict) and attempt.get("status") == "running" for attempt in task.get("attempts", []))
        )
        for task in state.get("tasks", {}).values()
    ):
        raise ValueError("migration refuses a case with active attempts")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("migration requires a recorded reason")
    coordination = V7.initial_coordination()
    coordination["decisions"].append({"kind": "migrate_v6_to_v7", "reason": reason.strip(), "previous_contract_version": 6})
    revision = STATE.update_state_checked(state_path, state["revision"], lambda current: [
        {"op": "replace", "path": "/contract_version", "value": 7},
        {"op": "add", "path": "/coordination", "value": coordination},
    ])
    return {"status": "migrated", "revision": revision, "legacy_artifacts_rewritten": False}


def record_intent(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    instruction = payload.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("record-intent requires instruction")
    scope = payload.get("scope", "specified_materials")
    if scope not in {"specified_materials", "all_registered_materials", "new_review"}:
        raise ValueError("intent scope is invalid")
    actions_explicit = "requested_actions" in payload
    requested_actions = payload.get("requested_actions", [])
    if not isinstance(requested_actions, list) or any(item not in {"resolve", "fetch", "compare"} for item in requested_actions):
        raise ValueError("requested_actions must be resolve/fetch/compare")
    requested_actions = list(dict.fromkeys(requested_actions))
    hard = payload.get("hard_policy")
    if hard is not None and not isinstance(hard, dict):
        raise ValueError("hard_policy must be an object")

    def transform(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        import copy
        updated = copy.deepcopy(current)
        coordination = updated["coordination"]
        intent = coordination["intent"]
        history = intent["history"]
        previous_intent = intent.get("current")
        effective_scope = scope
        if "scope" not in payload and isinstance(previous_intent, dict):
            # An omitted scope on a follow-up is a continuation of the current
            # scope. In particular, a prose-only addition must not silently
            # narrow an earlier all-material instruction.
            effective_scope = previous_intent.get("scope", effective_scope)
        effective_actions = requested_actions
        if not actions_explicit and isinstance(previous_intent, dict):
            previous_actions = previous_intent.get("requested_actions", [])
            if isinstance(previous_actions, list) and all(
                item in {"resolve", "fetch", "compare"} for item in previous_actions
            ):
                effective_actions = list(dict.fromkeys(previous_actions))
        scoped_material_ids = payload.get("material_ids")
        if scoped_material_ids is None and "scope" not in payload and isinstance(previous_intent, dict):
            previous_ids = previous_intent.get("material_ids")
            if isinstance(previous_ids, list):
                scoped_material_ids = list(previous_ids)
        if scoped_material_ids is not None:
            if not isinstance(scoped_material_ids, list) or any(not isinstance(item, str) for item in scoped_material_ids):
                raise ValueError("material_ids must be a list")
            if any(item not in coordination["materials"] for item in scoped_material_ids):
                raise ValueError("intent references an unregistered material")
        if actions_explicit and effective_scope == "specified_materials" and scoped_material_ids is None:
            raise ValueError("specified_materials action updates require material_ids")
        record = {
            "intent_id": f"intent_{len(history) + 1:04d}",
            "instruction": instruction.strip(),
            "scope": effective_scope,
            "requested_actions": effective_actions,
            "requested_actions_explicit": actions_explicit,
            "reason": payload.get("reason", "latest user instruction"),
        }
        if scoped_material_ids is not None and effective_scope == "specified_materials":
            record["material_ids"] = list(scoped_material_ids)
        if payload.get("source_message_id") is not None:
            record["source_message_id"] = payload["source_message_id"]
        history.append(record)
        intent["current"] = record
        if hard is not None:
            allowed = {"attempt_budget", "provider_call_budget", "forbidden_sources", "stop"}
            if set(hard) - allowed:
                raise ValueError("unknown hard_policy field")
            for key in ("attempt_budget", "provider_call_budget"):
                value = hard.get(key)
                if key in hard and value is not None and (type(value) is not int or value < 0):
                    raise ValueError(f"hard_policy.{key} must be a nonnegative integer or null")
            if "stop" in hard and type(hard["stop"]) is not bool:
                raise ValueError("hard_policy.stop must be boolean")
            if "forbidden_sources" in hard and (
                not isinstance(hard["forbidden_sources"], list)
                or any(item not in {"patent", "paper", "web", "local_material"} for item in hard["forbidden_sources"])
            ):
                raise ValueError("hard_policy.forbidden_sources must list known sources")
            coordination["policy"]["hard"].update(hard)
        if actions_explicit and effective_scope in {"specified_materials", "all_registered_materials"}:
            material_ids = coordination["materials"]
            active_material_ids = (
                set(material_ids)
                if effective_scope == "all_registered_materials"
                else set(scoped_material_ids or [])
            )
            candidates = coordination["candidates"]
            obligations = coordination["obligations"]
            desired: dict[str, dict[str, Any]] = {}
            prerequisites: dict[str, dict[str, Any]] = {}
            for candidate_id, candidate in candidates.items():
                if not isinstance(candidate, dict) or candidate.get("material_id") not in active_material_ids:
                    continue
                candidate["requested_actions"] = list(effective_actions)
                candidate["required_by"] = "user_explicit_all"
                for obligation in MATERIAL.build_candidate_obligations(candidate, required_by="user_explicit_all"):
                    obligation_id = obligation.pop("obligation_id")
                    action = obligation.get("action")
                    if action in effective_actions and obligation.get("required_by") == "user_explicit_all":
                        desired[obligation_id] = obligation
                    elif (
                        action == "resolve"
                        and obligation.get("required_by") == "coordinator_judgment"
                        and set(effective_actions).intersection({"fetch", "compare"})
                    ):
                        # An unresolved identity remains a coordinator prerequisite
                        # when Fetch/Compare is still requested, even if the user
                        # no longer requests a separate resolve action.
                        prerequisites[obligation_id] = obligation

            supersession_reason = "superseded by a later explicit requested_actions scope"
            withdrawn: list[str] = []
            for obligation_id, obligation in list(obligations.items()):
                if (
                    not isinstance(obligation, dict)
                    or obligation.get("required_by") != "user_explicit_all"
                    or obligation.get("action") not in {"resolve", "fetch", "compare"}
                ):
                    continue
                in_scope = obligation.get("material_id") in active_material_ids
                action = obligation["action"]
                template = desired.get(obligation_id) if in_scope and action in effective_actions else None
                prerequisite = prerequisites.get(obligation_id) if in_scope and action == "resolve" else None
                if template is not None or prerequisite is not None:
                    if template is None:
                        template = prerequisite
                    if template is not None and template.get("required_by") == "coordinator_judgment":
                        old_status = obligation.get("status")
                        if old_status != "fulfilled":
                            if old_status == "withdrawn":
                                obligation["restored_by_intent_id"] = record["intent_id"]
                                obligation.pop("superseded_by_intent_id", None)
                                obligation.pop("supersession_reason", None)
                                obligation.pop("superseded_status", None)
                            obligation.update(template)
                            obligation["status"] = template["status"]
                            obligation["user_action_superseded_by_intent_id"] = record["intent_id"]
                            obligation["user_action_supersession_reason"] = (
                                "user resolve action was replaced; identity resolution remains a coordinator prerequisite"
                            )
                        continue
                    self_status = obligation.get("status")
                    if self_status == "fulfilled":
                        continue
                    was_withdrawn = self_status == "withdrawn"
                    prior_status = obligation.get("superseded_status") if was_withdrawn else self_status
                    prior_reason = obligation.get("reason")
                    obligation.update(template)
                    if was_withdrawn:
                        restored_status = prior_status if prior_status in {"blocked", "in_progress"} else template["status"]
                        obligation["restored_by_intent_id"] = record["intent_id"]
                        obligation.pop("superseded_by_intent_id", None)
                        obligation.pop("supersession_reason", None)
                        obligation.pop("superseded_status", None)
                    elif self_status == "explained":
                        restored_status = template["status"]
                        obligation["reopened_by_intent_id"] = record["intent_id"]
                    elif self_status == "in_progress":
                        restored_status = "in_progress"
                    elif self_status == "blocked" and template["status"] != "blocked":
                        restored_status = "blocked"
                    else:
                        restored_status = template["status"]
                    obligation["status"] = restored_status
                    if restored_status == "blocked" and prior_reason:
                        obligation["reason"] = prior_reason
                    elif "reason" in template:
                        obligation["reason"] = template["reason"]
                    elif restored_status != "blocked":
                        obligation.pop("reason", None)
                    continue
                # Preserve completed history exactly. Unfulfilled user actions
                # leave the active scope only when a new explicit action set is
                # supplied; prose-only intents never reach this branch.
                if obligation.get("status") == "fulfilled":
                    continue
                previous_status = obligation.get("superseded_status") if obligation.get("status") == "withdrawn" else obligation.get("status")
                history_items = obligation.setdefault("supersessions", [])
                if not isinstance(history_items, list):
                    history_items = []
                    obligation["supersessions"] = history_items
                history_items.append({
                    "intent_id": record["intent_id"],
                    "reason": supersession_reason,
                    "previous_status": previous_status,
                })
                if obligation.get("status") != "withdrawn":
                    obligation["superseded_status"] = obligation.get("status", "required")
                obligation["status"] = "withdrawn"
                obligation["superseded_by_intent_id"] = record["intent_id"]
                obligation["supersession_reason"] = supersession_reason
                withdrawn.append(obligation_id)

            for obligation_id, template in desired.items():
                existing = obligations.get(obligation_id)
                if existing is None:
                    obligations[obligation_id] = template
                    continue
                if (
                    isinstance(existing, dict)
                    and existing.get("status") != "fulfilled"
                    and existing.get("required_by") != "user_explicit_all"
                ):
                    existing.update(template)
            coordination["decisions"].append({
                "kind": "intent_obligation_reconciliation",
                "intent_id": record["intent_id"],
                "scope": effective_scope,
                "material_ids": sorted(active_material_ids),
                "requested_actions": list(effective_actions),
                "withdrawn_obligations": withdrawn,
                "reason": payload.get("reason", "latest explicit requested_actions replaces active user obligations"),
            })
        return updated, {"intent": record}

    revision, receipt = _write_coordination(state_path, transform)
    return {"status": "recorded", "revision": revision, **receipt}


def register_material(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    source = payload.get("source")
    if not isinstance(source, str) or not source:
        raise ValueError("register-material requires exact source")
    source_value: str | Path = Path(source) if payload.get("source_kind") == "file" else source
    current = _read(state_path)
    _v7(current)
    target_number = current.get("target_patent", {}).get("publication_number")
    if payload.get("target_publication_number") not in {None, target_number}:
        raise ValueError("material target publication must equal the current case target")
    prepared = MATERIAL.prepare_material(
        state_path.parent, source_value,
        source_type=payload.get("source_type", "user"),
        purposes=payload.get("purposes", []),
        requested_actions=[],
        required_by="coordinator_judgment",
        target_publication_number=target_number,
        material_id=payload.get("material_id"),
        source_round_id=payload.get("source_round_id"),
        doc_type_hint=payload.get("doc_type_hint"),
    )
    def transform(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        # Material staging may take a while. Resolve inherited user scope only
        # against the state revision inside the checked write transaction so
        # a record-intent committed during staging cannot be missed.
        try:
            requirements = MATERIAL.resolve_material_requirements(
                current,
                prepared["material"]["material_id"],
                requested_actions=payload.get("requested_actions"),
                required_by=payload.get("required_by"),
            )
        except MATERIAL.MaterialIntakeError as exc:
            raise ValueError(str(exc)) from exc
        candidate_records = [dict(item) for item in prepared["candidate_records"]]
        obligation_records = [dict(item) for item in prepared["obligation_records"]]
        if candidate_records:
            obligation_records = []
        for candidate in candidate_records:
            candidate["requested_actions"] = list(requirements["requested_actions"])
            candidate["required_by"] = requirements["required_by"]
            obligation_records.extend(
                MATERIAL.build_candidate_obligations(candidate, required_by=requirements["required_by"])
            )
        if not candidate_records:
            for obligation in obligation_records:
                obligation["requested_actions"] = list(requirements["requested_actions"])
                obligation["required_by"] = requirements["required_by"]
                obligation["status"] = "blocked" if requirements["requested_actions"] else "required"

        updated = MATERIAL.register_material(current, prepared["material"])
        coordination = updated["coordination"]
        candidates = coordination["candidates"]
        obligations = coordination["obligations"]
        reused_candidate_ids: list[str] = []
        new_candidate_ids: list[str] = []
        for candidate in candidate_records:
            # The pure MATERIAL helpers return deep-copied state. Refresh all
            # nested maps for each iteration so a copy made while adding an
            # obligation cannot make the next candidate edit disappear.
            coordination = updated["coordination"]
            candidates = coordination["candidates"]
            obligations = coordination["obligations"]
            material = coordination["materials"][candidate["material_id"]]
            source_artifact = candidate.get("source_artifact")
            if source_artifact is not None:
                source_path, expected_sha = MATERIAL.resolve_candidate_normalization_source(state_path.parent, updated, material, candidate)
            else:
                source_path, expected_sha = material["path"], material["sha256"]
            _checked, source_file, digest = V7._regular_case_file(state_path.parent, source_path, "candidate material")
            if digest != expected_sha:
                raise ValueError("candidate source changed bytes")
            bytes_value = source_file.read_bytes()
            MATERIAL.validate_candidate_source_bytes(bytes_value, candidate)
            candidate_id = candidate["candidate_id"]
            existing = candidates.get(candidate_id)
            if existing is None:
                updated = MATERIAL.register_candidate(updated, candidate)
                candidates = updated["coordination"]["candidates"]
                obligations = updated["coordination"]["obligations"]
                new_candidate_ids.append(candidate_id)
                continue
            if not isinstance(existing, dict):
                raise ValueError("existing candidate record must be an object")
            immutable_fields = (
                "candidate_id", "material_id", "source_artifact", "source_span", "quote",
                "observed_identity", "candidate_kind", "bibliographic_hint", "doc_type_hint",
                "provenance", "source_round_id",
            )
            if any(existing.get(field) != candidate.get(field) for field in immutable_fields):
                raise ValueError("candidate_id is already registered with different source content")

            # A repeated material registration may add a purpose. Reuse the
            # exact source-derived candidate, preserving its independently
            # verified identity, disposition, reason, and completed work.
            merged_actions = list(dict.fromkeys([
                *(existing.get("requested_actions", []) if isinstance(existing.get("requested_actions"), list) else []),
                *(candidate.get("requested_actions", []) if isinstance(candidate.get("requested_actions"), list) else []),
            ]))
            if merged_actions != existing.get("requested_actions", []):
                existing["requested_actions"] = merged_actions
            if candidate.get("required_by") == "user_explicit_all":
                existing["required_by"] = "user_explicit_all"
            for obligation in MATERIAL.build_candidate_obligations(
                existing, required_by=existing.get("required_by", "coordinator_judgment")
            ):
                obligation_id = obligation.pop("obligation_id")
                current_obligation = obligations.get(obligation_id)
                if current_obligation is None:
                    updated = MATERIAL.register_obligation(updated, {"obligation_id": obligation_id, **obligation})
                    coordination = updated["coordination"]
                    candidates = coordination["candidates"]
                    obligations = updated["coordination"]["obligations"]
                    continue
                if not isinstance(current_obligation, dict):
                    raise ValueError("existing candidate obligation must be an object")
                if current_obligation.get("status") == "fulfilled":
                    continue
                prior_status = current_obligation.get("status")
                prior_reason = current_obligation.get("reason")
                current_obligation.update(obligation)
                if prior_status == "explained" and obligation.get("required_by") == "user_explicit_all":
                    current_obligation["status"] = obligation["status"]
                    current_obligation["reopened_by_material_registration"] = True
                    if isinstance(prior_reason, str) and prior_reason.strip():
                        current_obligation["previous_explanation"] = prior_reason
                    if "reason" not in obligation:
                        current_obligation.pop("reason", None)
                elif prior_status == "explained":
                    current_obligation["status"] = "explained"
                    if isinstance(prior_reason, str):
                        current_obligation["reason"] = prior_reason
                elif prior_status == "in_progress":
                    current_obligation["status"] = "in_progress"
                elif prior_status in {"required", "blocked"}:
                    current_obligation["status"] = obligation["status"]
            reused_candidate_ids.append(candidate_id)
        for obligation in obligation_records:
            if obligation["candidate_id"] is None:
                coordination = updated["coordination"]
                obligations = coordination["obligations"]
                obligation_id = obligation["obligation_id"]
                if obligation_id not in obligations:
                    updated = MATERIAL.register_obligation(updated, obligation)
        coordination = updated["coordination"]
        if payload.get("override_reason"):
            updated["coordination"]["decisions"].append({
                "kind": "material_scope_override",
                "material_id": prepared["material"]["material_id"],
                "reason": payload["override_reason"],
                "requested_actions": requirements["requested_actions"],
                "required_by": requirements["required_by"],
            })
        return updated, {
            "material_id": prepared["material"]["material_id"],
            "path": prepared["material"]["path"],
            "sha256": prepared["material"]["sha256"],
            "media_type": prepared["material"]["media_type"],
            "candidate_ids": [candidate["candidate_id"] for candidate in candidate_records],
            "candidate_ids_reused": reused_candidate_ids,
            "candidate_ids_new": new_candidate_ids,
            "purposes": coordination["materials"][prepared["material"]["material_id"]]["purposes"],
            "stored_bytes_identical": prepared["stored_bytes_identical"],
        }

    revision, receipt = _write_coordination(state_path, transform)
    return {"status": "registered", "revision": revision, **receipt}


def register_candidate(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(payload)
    override_reason = record.pop("override_reason", None)
    if override_reason is not None and (not isinstance(override_reason, str) or not override_reason.strip()):
        raise ValueError("override_reason must be a non-empty string when supplied")
    if record.get("identity_resolution") is not None:
        resolution = record["identity_resolution"]
        if not isinstance(resolution, dict) or resolution != {"status": "unverified"}:
            raise ValueError("candidate registration cannot claim verified identity; use resolve_identity with evidence")
    def transform(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        material = current["coordination"]["materials"].get(record.get("material_id"))
        if not isinstance(material, dict):
            raise ValueError("candidate material is not registered")
        try:
            requirements = MATERIAL.resolve_material_requirements(
                current,
                record["material_id"],
                requested_actions=record.get("requested_actions"),
                required_by=record.get("required_by"),
            )
        except (KeyError, MATERIAL.MaterialIntakeError) as exc:
            raise ValueError(str(exc)) from exc
        candidate = dict(record)
        candidate["requested_actions"] = list(requirements["requested_actions"])
        candidate["required_by"] = requirements["required_by"]
        artifact = record.get("source_artifact")
        if artifact is not None:
            source_path, expected_sha = MATERIAL.resolve_candidate_normalization_source(state_path.parent, current, material, candidate)
        else:
            source_path, expected_sha = material.get("path"), material.get("sha256")
        _path, full, digest = V7._regular_case_file(state_path.parent, source_path, "candidate material")
        if digest != expected_sha:
            raise ValueError("candidate source changed bytes")
        MATERIAL.validate_candidate_source_bytes(full.read_bytes(), candidate)
        updated = MATERIAL.register_candidate(current, candidate)
        if override_reason:
            updated["coordination"]["decisions"].append({
                "kind": "candidate_scope_override",
                "candidate_id": candidate["candidate_id"],
                "material_id": candidate["material_id"],
                "requested_actions": candidate["requested_actions"],
                "required_by": candidate["required_by"],
                "reason": override_reason.strip(),
            })
        return updated, {
            "candidate_id": candidate["candidate_id"],
            "requested_actions": candidate["requested_actions"],
            "required_by": candidate["required_by"],
        }
    revision, receipt = _write_coordination(state_path, transform)
    return {"status": "registered", "revision": revision, **receipt}


def _task_key(agent: str, payload: Mapping[str, Any]) -> str:
    supplied = payload.get("task_key")
    if supplied is not None:
        if not isinstance(supplied, str) or SAFE_TASK_RE.fullmatch(supplied) is None:
            raise ValueError("task_key must be a safe logical key")
        return supplied
    if agent == "fetch":
        if payload.get("mode") == "target_patent":
            return "target_patent"
        if payload.get("mode") == "material_normalization":
            material_id = payload.get("material_id")
            if not isinstance(material_id, str) or re.fullmatch(r"[0-9a-f]{64}", material_id) is None:
                raise ValueError("material normalization requires a registered material_id")
            return f"normalize_material_{material_id[:16]}"
        candidate_id = payload.get("candidate_id")
        if not isinstance(candidate_id, str) or SAFE_TASK_RE.fullmatch(candidate_id) is None:
            raise ValueError("candidate Fetch requires candidate_id")
        return f"fetch_candidate_{candidate_id}"
    if agent == "compare":
        candidate_id = payload.get("candidate_id")
        if not isinstance(candidate_id, str) or SAFE_TASK_RE.fullmatch(candidate_id) is None:
            raise ValueError("Compare requires candidate_id")
        return f"compare_candidate_{candidate_id}"
    if agent in {"feature", "judge", "report"}:
        return agent
    round_id = payload.get("round_id")
    if not isinstance(round_id, str) or SAFE_TASK_RE.fullmatch(round_id) is None:
        raise ValueError(f"{agent} requires a safe round_id")
    return f"{agent}:{round_id}"


def _next_attempt_id(task: object) -> str:
    if task is None:
        return "attempt_001"
    if not isinstance(task, dict) or not isinstance(task.get("attempts"), list):
        raise ValueError("existing task attempts are invalid")
    numbers = []
    for attempt in task["attempts"]:
        match = ATTEMPT_RE.fullmatch(attempt.get("attempt_id", "")) if isinstance(attempt, dict) else None
        if match is None:
            raise ValueError("existing task has malformed attempt id")
        numbers.append(int(match.group(1)))
    number = max(numbers, default=0) + 1
    if number > 999:
        raise ValueError("task has no safe next attempt id")
    return f"attempt_{number:03d}"


def _candidate_fetch_metadata(state: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    candidate_id = payload.get("candidate_id")
    coordination = state.get("coordination", {})
    candidate = coordination.get("candidates", {}).get(candidate_id) if isinstance(coordination, Mapping) else None
    if not isinstance(candidate, Mapping):
        raise ValueError("candidate is not registered")
    observed = candidate.get("observed_identity")
    if not isinstance(observed, Mapping):
        raise ValueError("candidate observed identity is missing")
    resolution = candidate.get("identity_resolution")
    resolved = resolution.get("resolved_identity") if isinstance(resolution, Mapping) and resolution.get("status") == "verified" else None
    identity = resolved if isinstance(resolved, Mapping) else observed
    identity_kind, doc_id = identity.get("kind"), identity.get("value")
    if not isinstance(identity_kind, str) or not isinstance(doc_id, str) or not doc_id:
        raise ValueError("candidate has no fetchable identity")
    if identity_kind not in {"publication_number", "doi", "url", "bibliographic", "title", "citation_text", "repository_slug"}:
        raise ValueError("ambiguous candidate identity must be resolved before Fetch")
    if identity_kind == "bibliographic":
        if not (isinstance(identity.get("title"), str) and identity["title"].strip()
                and isinstance(identity.get("authors"), list) and identity["authors"]
                and isinstance(identity.get("year"), int)):
            raise ValueError("bibliographic paper requires title, authors, and year")
    if identity_kind in {"title", "citation_text", "repository_slug"} and not isinstance(resolved, Mapping):
        # A sufficiently specific lead can be acquired to resolve its identity.
        # A table placeholder, a source-platform name, or a one-word title cannot.
        quote = candidate.get("quote")
        if not isinstance(quote, str) or len(quote.strip()) < 12 or re.fullmatch(r"[A-Z](?:\s*/\s*[A-Z])?", quote.strip()):
            raise ValueError("candidate lead is too ambiguous for Fetch")
        if identity_kind == "repository_slug" and ("/" not in doc_id or len(doc_id) < 12):
            raise ValueError("repository slug needs a specific item locator")
    if payload.get("doc_id") not in {None, doc_id}:
        raise ValueError("Fetch doc_id differs from registered identity")
    hint = candidate.get("doc_type_hint")
    inferred_type = "patent" if identity_kind == "publication_number" else "paper" if identity_kind in {"doi", "bibliographic"} else (hint if hint in {"paper", "patent", "external"} else None)
    doc_type = payload.get("doc_type", inferred_type)
    if doc_type not in {"patent", "paper", "external"}:
        raise ValueError("URL candidate needs a documented paper/external doc_type")
    if identity_kind == "publication_number" and doc_type != "patent":
        raise ValueError("publication-number candidate must be a patent")
    if identity_kind in {"doi", "bibliographic"} and doc_type != "paper":
        raise ValueError("DOI/bibliographic candidate must be a paper")
    if hint in {"paper", "patent", "external"} and doc_type != hint:
        raise ValueError("doc_type conflicts with the citation's observed type")
    material_id = candidate.get("material_id")
    material = coordination.get("materials", {}).get(material_id)
    purposes = material.get("purposes", []) if isinstance(material, Mapping) else []
    purpose = payload.get("purpose")
    if purpose not in V7.PURPOSES:
        raise ValueError("Fetch purpose is required")
    if purposes and purpose not in purposes:
        raise ValueError("Fetch purpose is not registered for source material")
    return {
        "candidate_id": candidate_id,
        "source_candidate_id": candidate_id,
        "purpose": purpose,
        "doc_type": doc_type,
        "doc_id": doc_id,
        "identity_kind": identity_kind,
        "mode": "candidate_document",
    }


def _screen_batch_preview(
    state_path: Path, state: dict[str, Any], task_key: str,
    attempt_id: str, attempt_dir: str, round_id: str,
) -> dict[str, Any]:
    try:
        return BATCH.prepare(
            state_path.parent, task_key, attempt_id, round_id=round_id,
            preview_attempt_dir=attempt_dir, state_override=state,
        )
    except BATCH.BatchError as exc:
        raise ValueError(f"Screen selected candidate batch is invalid: {exc}") from exc


def _require_open_source_round(state: Mapping[str, Any], agent: str, round_id: object) -> None:
    if agent not in {"search", "paper"}:
        return
    source_rounds = state.get("paper_rounds" if agent == "paper" else "rounds", {})
    source_round = source_rounds.get(round_id) if isinstance(source_rounds, Mapping) else None
    if isinstance(source_round, Mapping) and source_round.get("status") not in {"registered", "running"}:
        raise ValueError("source round is terminal; register a new round before starting Search or Paper")


def start(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    state = _read(state_path)
    _v7(state)
    agent = payload.get("agent")
    if agent not in V7.ROLES:
        raise ValueError("start requires one root-review business agent")
    web_round = state.get("web_search_rounds", {}).get(payload.get("round_id")) if agent == "search" else None
    web_start = _web_adapter().derive_start(state_path, state, payload) if isinstance(web_round, Mapping) else None
    task_key = web_start["task_key"] if web_start is not None else _task_key(agent, payload)
    if agent in {"search", "paper"} and web_start is None:
        _require_open_source_round(state, agent, payload.get("round_id"))
    task = state.get("tasks", {}).get(task_key)
    attempt_id = _next_attempt_id(task)
    family = task_key.replace(":", "_")
    attempt_dir = f"attempts/{family}/{attempt_id}"
    if agent == "fetch" and task_key != "target_patent" and payload.get("mode") != "material_normalization":
        role_request = {**payload, **_candidate_fetch_metadata(state, payload)}
    else:
        role_request = dict(payload)
    role_request["task_key"] = task_key
    role_request["attempt_id"] = attempt_id
    role_request["attempt_dir"] = attempt_dir
    if agent == "screen":
        round_state = state.get("rounds", {}).get(payload.get("round_id"))
        keys = round_state.get("screen_task_keys") if isinstance(round_state, dict) else None
        if not isinstance(keys, list) or task_key not in keys:
            raise ValueError("Screen task must belong to a planned selected Search batch")
        role_request["search_task_key"] = round_state.get("search_task_key")
    role_io = web_start["role_io"] if web_start is not None else V7.derive_role_io(state_path.parent, state, agent, role_request)
    if "source" in role_io and role_io["source"].get("source_candidate_id") != role_request.get("candidate_id"):
        raise ValueError("Fetch source candidate differs from registration")
    if agent == "compare":
        role_request["candidate_id"] = payload.get("candidate_id")
    executor_payload = payload.get("executor", {})
    if not isinstance(executor_payload, Mapping):
        raise ValueError("executor must be an object")
    mode = executor_payload.get("mode", "specialist")
    if mode not in V7.EXECUTOR_MODES:
        raise ValueError("executor.mode must be specialist or coordinator")
    execution_id = executor_payload.get("execution_id") or f"exec_{uuid.uuid4().hex}"
    if not isinstance(execution_id, str) or V7.SAFE_ID.fullmatch(execution_id) is None:
        raise ValueError("executor.execution_id is invalid")
    executor = {"mode": mode, "execution_id": execution_id}
    requested_runtime_id = executor_payload.get("runtime_task_id")
    if requested_runtime_id is not None and (not isinstance(requested_runtime_id, str) or not requested_runtime_id.strip()):
        raise ValueError("runtime_task_id must be a real nonempty native ID")
    hard = state["coordination"].get("policy", {}).get("hard", {})
    if hard.get("stop") is True:
        raise ValueError("user stop policy blocks new attempts")
    budget = hard.get("attempt_budget")
    if type(budget) is int and state.get("attempts_used", 0) >= budget:
        raise ValueError("user attempt budget is exhausted")
    if agent == "fetch":
        source_name = "local_material" if role_request.get("mode") == "material_normalization" or isinstance(role_io.get("local_pdf_source"), Mapping) else "patent" if task_key == "target_patent" or role_request.get("doc_type") == "patent" else "paper" if role_request.get("doc_type") == "paper" else "web"
    elif agent == "paper" or agent == "pscreen":
        source_name = "paper"
    elif agent in {"search", "screen"}:
        round_id = payload.get("round_id")
        round_state = web_round if web_start is not None else state.get("rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("source") not in {"patent", "web", "paper"}:
            raise ValueError("Search/Screen requires an authoritative round source")
        source_name = round_state["source"]
    elif agent == "compare":
        candidate_id = payload.get("candidate_id")
        fetches = [item for item in role_io["selected_inputs"] if isinstance(item, dict) and item.get("kind") == "fetch"]
        if len(fetches) != 1:
            raise ValueError("Compare needs one selected source Fetch")
        fetched = json.loads((state_path.parent / fetches[0]["path"]).read_text(encoding="utf-8"))
        documents = state.get("documents", {})
        document = documents.get(candidate_id) if isinstance(documents, dict) else None
        if not isinstance(document, dict) and isinstance(documents, dict):
            document = documents.get(fetched.get("doc_id"))
        if not isinstance(document, dict):
            raise ValueError("Compare requires a registered candidate document")
        if document.get("doc_id") not in {None, fetched.get("doc_id")} or document.get("selected_f_attempt") != fetches[0]["attempt_id"]:
            raise ValueError("Compare candidate document does not bind selected Fetch identity")
        source_name = {"patent": "patent", "paper": "paper", "external": "web"}.get(document.get("doc_type"))
        if source_name is None:
            raise ValueError("Compare document type is invalid")
    else:
        source_name = None
    if source_name is not None and source_name in hard.get("forbidden_sources", []):
        raise ValueError("user forbidden source blocks this attempt")
    provider_capable = BUDGET.can_call_provider(agent, role_io)
    output_file = f"{attempt_dir}/report.md" if agent == "report" else f"{attempt_dir}/result.json"
    screen_preview: dict[str, Any] | None = None
    if agent == "screen":
        screen_preview = _screen_batch_preview(state_path, state, task_key, attempt_id, attempt_dir, payload["round_id"])
        batch_binding = {
            "kind": "screen_batch", "path": screen_preview["candidate_input_file"],
            "sha256": screen_preview["candidate_input_sha256"],
        }
        role_io["selected_inputs"].append(batch_binding)
        role_io["input_files"].append(batch_binding["path"])
        role_io.update({
            "candidate_input_file": batch_binding["path"],
            "search_result_file": screen_preview["search_result_file"],
            "candidate_count": screen_preview["candidate_count"],
            "batch_index": screen_preview["batch_index"],
            "batch_count": screen_preview["batch_count"],
        })
    selected_by_kind: dict[str, list[dict[str, Any]]] = {}
    for item in role_io["selected_inputs"]:
        if isinstance(item, dict):
            selected_by_kind.setdefault(str(item.get("kind")), []).append(item)
    if agent in {"feature", "search", "screen", "paper", "pscreen", "compare", "judge", "report"}:
        role_io["task_info_file"] = "task_info.json"
        role_io["publication_number"] = state.get("task_id")
    if agent in {"search", "screen", "paper", "pscreen", "compare", "judge", "report"}:
        features = selected_by_kind.get("feature", [])
        if len(features) != 1:
            raise ValueError(f"{agent} requires one selected claim-only Feature")
        role_io["feature_result_file"] = features[0]["path"]
        role_io["feature_result_sha256"] = features[0]["sha256"]
    if agent == "feature":
        fetches = selected_by_kind.get("fetch", [])
        if len(fetches) != 1:
            raise ValueError("Feature requires one selected target Fetch")
        role_io["target_fetch_result_file"] = fetches[0]["path"]
    if agent == "compare":
        fetches = selected_by_kind.get("fetch", [])
        fulltexts = selected_by_kind.get("comparative_fulltext", [])
        if len(fetches) != 1 or len(fulltexts) != 1:
            raise ValueError("Compare requires selected Fetch result and hash-bound fulltext")
        role_io["f_result_file"] = fetches[0]["path"]
        role_io["selected_fulltext_file"] = fulltexts[0]["path"]
        role_io["selected_fulltext_sha256"] = fulltexts[0]["sha256"]
        fetched = json.loads((state_path.parent / fetches[0]["path"]).read_text(encoding="utf-8"))
        role_io["doc_id"] = fetched.get("doc_id")
        role_io["candidate_id"] = payload.get("candidate_id")
        if fetched.get("mode") == "candidate_document":
            role_io["source"] = fetched.get("source")
            role_io["purpose"] = fetched.get("purpose")
        elif fetched.get("mode") == "comparative_docs" and fetched.get("search_goal") == "user_provided":
            role_io["source"] = {"provenance": "user", "source_material_id": None, "source_candidate_id": payload.get("candidate_id"), "source_round_id": None}
            role_io["purpose"] = "document_review"
        role_io["source_result_file"] = None
    if agent in {"judge", "report"}:
        role_io["compare_result_files"] = [item["path"] for item in selected_by_kind.get("compare", [])]
        role_io["a_result_files"] = list(role_io["compare_result_files"])
        role_io["selected_fulltext_files"] = [
            doc["selected_fulltext_file"] for doc in state.get("documents", {}).values()
            if isinstance(doc, dict) and isinstance(doc.get("selected_fulltext_file"), str)
        ]
        if agent == "report":
            judges = selected_by_kind.get("judge", [])
            if len(judges) != 1:
                raise ValueError("Report requires one selected Judge")
            role_io["judge_result_file"] = judges[0]["path"]
            role_io["report_context"] = V7.report_context(state)
            role_io["selected_evidence_results"] = [
                dict(item) for item in role_io["selected_inputs"]
                if item.get("kind") in {"fetch", "search", "screen", "paper", "pscreen", "compare", "judge"}
            ]
    if agent in {"screen", "pscreen"}:
        source_kind = "search" if agent == "screen" else "paper"
        source_items = selected_by_kind.get(source_kind, [])
        if len(source_items) != 1:
            raise ValueError(f"{agent} requires one selected {source_kind} result")
        if agent == "screen":
            role_io["c_result_file"] = source_items[0]["path"]
        else:
            round_state = state.get("paper_rounds", {}).get(payload.get("round_id"))
            expected_paper_task = round_state.get("paper_task_key") if isinstance(round_state, dict) else None
            if source_items[0].get("task_key") != expected_paper_task or role_io.get("g_result_file") != source_items[0]["path"]:
                raise ValueError("PScreen G input differs from the paper selected for its registered round")
            role_io["paper_result_file"] = source_items[0]["path"]
        role_io["round_id"] = payload.get("round_id")
    if agent in {"paper", "pscreen"}:
        round_state = state.get("paper_rounds", {}).get(payload.get("round_id"))
        if not isinstance(round_state, dict):
            raise ValueError("Paper/PScreen requires an authoritative paper round")
        role_io["paper_search_goal"] = round_state.get("search_goal")
        role_io["round_id"] = payload.get("round_id")
        if agent == "paper":
            role_io["paper_call_ledger_version"] = 1
            role_io["paper_call_capture_version"] = 1
    if agent == "search" and web_start is None:
        round_id = payload.get("round_id")
        round_state = state.get("rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("search_task_key") != task_key:
            raise ValueError("Search requires its registered authoritative round")
        feature = next((item for item in role_io["selected_inputs"] if item.get("kind") == "feature"), None)
        if feature is None:
            raise ValueError("Search requires selected Feature input")
        info = json.loads((state_path.parent / "task_info.json").read_text(encoding="utf-8"))
        known_ids = sorted({doc.get("doc_id") for doc in state.get("documents", {}).values() if isinstance(doc, dict) and isinstance(doc.get("doc_id"), str) and doc.get("selected_f_attempt")})
        prior_screens = [item["path"] for item in role_io["selected_inputs"] if item.get("kind") == "screen"]
        role_io.update({
            "task_id": state.get("task_id"), "round_id": round_id,
            "search_goal": round_state.get("search_goal"), "search_source": round_state.get("source"),
            "source_order": round_state.get("source_order"),
            "source_priority_index": round_state.get("source_priority_index"),
            "retrieval_contract_version": round_state.get("retrieval_contract_version"),
            "feature_result_file": feature["path"], "task_info_file": "task_info.json",
            "semantic_handoff_file": f"{attempt_dir}/semantic_handoff.json",
            "known_doc_ids": known_ids, "previous_d_result_files": prior_screens,
            "publication_number": info.get("publication_number"),
            "prior_art_cutoff_date": info.get("prior_art_cutoff_date"),
        })
        for field in ("gap_route_id", "retrieval_target_feature_ids", "target_features", "base_docs", "exclude_doc_ids", "search_focus", "previous_a_result_files", "previous_a_confirmation"):
            if field in round_state:
                role_io[field] = round_state[field]
        if round_state.get("search_goal") == "common_knowledge_evidence":
            judge = next((item for item in role_io["selected_inputs"] if item.get("kind") == "judge"), None)
            if judge is None:
                raise ValueError("common-knowledge Search requires selected Judge input")
            role_io["judge_result_file"] = judge["path"]
    if agent == "fetch":
        role_io.update({
            "task_id": state.get("task_id"),
            "candidate_file": f"{attempt_dir}/candidate.md",
            "candidate_file_path": str(state_path.parent / attempt_dir / "candidate.md"),
            "fulltext_output_file": f"{attempt_dir}/fulltext.md",
            "fulltext_output_file_path": str(state_path.parent / attempt_dir / "fulltext.md"),
        })
        if task_key == "target_patent":
            role_io["doc_id"] = role_io["publication_number"]
            role_io["target_patent_task"] = dict(state["target_patent"])
    if (state_path.parent / attempt_dir).exists():
        raise ValueError("attempt directory already exists")
    input_signature = hashlib.sha256(json.dumps(role_io["selected_inputs"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    strategy = payload.get("strategy", {})
    if not isinstance(strategy, dict):
        raise ValueError("strategy must be an object")
    strategy_signature = hashlib.sha256(json.dumps(strategy, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if isinstance(task, dict):
        if task.get("selected_attempt") is not None or task.get("status") == "running":
            raise ValueError("task is selected or already running; use a recorded reopen intervention")
        prior_attempts = task.get("attempts", [])
        latest = prior_attempts[-1] if prior_attempts else None
        if isinstance(latest, dict) and latest.get("prelaunch_failure") is not None:
            STATE.validate_prelaunch_v7_failure(state_path, state, task_key, task, latest)
        for prior in task.get("attempts", []):
            if (
                isinstance(prior, dict) and prior.get("status") in {"failed", "interrupted"}
                and prior.get("input_signature") == input_signature
                and prior.get("strategy_signature") == strategy_signature
                and prior.get("failure_signature")
            ):
                if prior.get("prelaunch_failure") is not None:
                    failure = STATE.validate_prelaunch_v7_failure(state_path, state, task_key, task, prior)
                    if execution_id == failure["execution_id"]:
                        raise ValueError("pre-launch retry requires a fresh execution_id")
                    continue
                raise ValueError("same input, same failure, same strategy cannot be retried without a changed plan")
    attempt: dict[str, Any] = {
        "attempt_id": attempt_id,
        "status": "running",
        "contract_version": 7,
        "executor": executor,
        "attempt_dir": attempt_dir,
        "output_file": output_file,
        "input_files": role_io["input_files"],
        "artifact_files": [],
        "selected_inputs": role_io["selected_inputs"],
        "role_io": role_io,
        "input_signature": input_signature,
        "strategy": strategy,
        "strategy_signature": strategy_signature,
    }
    if agent == "compare":
        attempt["candidate_id"] = role_request["candidate_id"]
        attempt["source_fetch_task_key"] = role_request.get("fetch_task_key") or f"fetch_candidate_{role_request['candidate_id']}"
    if agent == "fetch":
        for field in ("mode", "doc_id", "doc_type", "identity_kind", "source_candidate_id", "purpose"):
            if field in role_request:
                attempt[field] = role_request[field]
        if "source" in role_io:
            attempt["source"] = role_io["source"]
        if task_key == "target_patent":
            attempt["mode"] = "target_patent"
            attempt["publication_number"] = role_io["publication_number"]
            if isinstance(role_io.get("local_pdf_source"), Mapping):
                attempt["local_pdf_source"] = dict(role_io["local_pdf_source"])
                attempt["local_parse_only"] = role_io.get("local_parse_only") is True
        if role_request.get("mode") == "material_normalization":
            attempt["mode"] = "material_normalization"
            attempt["material_id"] = role_request["material_id"]
        attempt["candidate_file"] = f"{attempt_dir}/candidate.md"
        attempt["fulltext_output_file"] = f"{attempt_dir}/fulltext.md"
    if agent in COUNTER_ROLES:
        attempt.update(provider_calls_used=0, attempts_used=0, completed_substantive_rounds=0)
    if agent in {"fetch", "search", "paper"}:
        attempt.setdefault("provider_calls_used", 0)
        attempt["provider_call_capable"] = provider_capable
    if agent in {"paper", "pscreen"}:
        paper_round = state.get("paper_rounds", {}).get(payload.get("round_id"))
        if not isinstance(paper_round, dict):
            raise ValueError("Paper/PScreen requires an authoritative paper round")
        attempt["paper_search_goal"] = paper_round.get("search_goal")
        attempt["paper_round_id"] = payload.get("round_id")
        if agent == "paper":
            attempt["paper_call_ledger_version"] = 1
            attempt["paper_call_capture_version"] = 1
            for field in (
                "log_dir", "known_paper_ids", "known_dois", "prior_art_cutoff_date",
                "previous_h_result_file", "previous_a_result_files", "previous_a_confirmation",
                "target_features", "base_docs",
            ):
                if field in role_io:
                    attempt[field] = role_io[field]
        else:
            attempt["g_result_file"] = role_io["g_result_file"]
            attempt["known_dois"] = role_io["known_dois"]
    if agent == "search" and web_start is None:
        round_state = state["rounds"][payload["round_id"]]
        if round_state.get("epo_candidate_policy"):
            attempt["epo_candidate_policy"] = round_state["epo_candidate_policy"]
        for field in ("semantic_handoff_file", "feature_result_file", "task_info_file", "known_doc_ids"):
            if field in role_io:
                attempt[field] = role_io[field]
    if web_start is not None:
        attempt.update(web_start["attempt_metadata"])
    retry_limit = state["coordination"].get("policy", {}).get("defaults", {}).get("retry_limit")
    if type(retry_limit) is int and retry_limit >= 1 and agent in JSON_PREFLIGHT_ROLES:
        attempt["repair_limit"] = retry_limit
    if source_name is not None:
        attempt["source_name"] = source_name
    for field in ("round_id", "search_goal"):
        if field in payload:
            attempt[field] = payload[field]
    marker = {
        "task_key": task_key, "agent": agent, "attempt_id": attempt_id,
        "status": "running", "contract_version": 7, "executor": executor,
        "attempt_dir": attempt_dir, "output_file": output_file,
        "input_files": role_io["input_files"],
    }
    revision = state["revision"]

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        _v7(current)
        if current.get("attempts_used", 0) != state.get("attempts_used", 0):
            raise ValueError("attempt budget changed; inspect again")
        fresh_web_start = _web_adapter().derive_start(state_path, current, payload) if web_start is not None else None
        fresh_io = fresh_web_start["role_io"] if fresh_web_start is not None else V7.derive_role_io(state_path.parent, current, agent, role_request)
        if fresh_web_start is not None and (fresh_web_start["task_key"] != task_key or fresh_web_start["attempt_metadata"] != web_start["attempt_metadata"] or fresh_web_start["round_ops"] != web_start["round_ops"]):
            raise ValueError("WebSearch authoritative registration changed before start")
        if agent == "screen":
            fresh_preview = _screen_batch_preview(state_path, current, task_key, attempt_id, attempt_dir, payload["round_id"])
            fresh_binding = {
                "kind": "screen_batch", "path": fresh_preview["candidate_input_file"],
                "sha256": fresh_preview["candidate_input_sha256"],
            }
            fresh_io["selected_inputs"].append(fresh_binding)
            fresh_io["input_files"].append(fresh_binding["path"])
        if any(role_io.get(key) != value for key, value in fresh_io.items()):
            raise ValueError("authoritative role IO changed before registration")
        current_hard = current.get("coordination", {}).get("policy", {}).get("hard", {})
        current_budget = current_hard.get("provider_call_budget") if isinstance(current_hard, dict) else None
        if agent in BUDGET.PROVIDER_ROLES and type(current_budget) is int:
            used = current.get("provider_calls_used", 0)
            remaining = current_budget - used - BUDGET.unresolved_reservations(current)
            if provider_capable and BUDGET.active_provider_attempt(current):
                raise ValueError("hard provider-call budget has an active provider attempt; finish it before dispatching another")
            if provider_capable and remaining <= 0:
                raise ValueError("user provider-call budget is exhausted")
            allowance = remaining if provider_capable else 0
            role_io["provider_calls_remaining"] = allowance
            attempt["provider_calls_remaining"] = allowance
        current_task = current.get("tasks", {}).get(task_key)
        if _next_attempt_id(current_task) != attempt_id:
            raise ValueError("attempt sequence changed before registration")
        ops: list[dict[str, Any]] = []
        if agent in {"search", "screen", "paper", "pscreen"}:
            task_info = json.loads((state_path.parent / "task_info.json").read_text(encoding="utf-8"))
            cutoff = task_info.get("prior_art_cutoff_date")
            if not isinstance(cutoff, str):
                raise ValueError("retrieval requires task_info prior-art cutoff")
            if current.get("prior_art_cutoff_date") not in {None, cutoff}:
                raise ValueError("workflow cutoff differs from authoritative task_info")
            if current.get("prior_art_cutoff_date") is None:
                ops.append({"op": "add", "path": "/prior_art_cutoff_date", "value": cutoff})
        if current_task is None:
            new_task = {
                "agent": agent, "status": "running", "selected_attempt": None,
                "attempts": [attempt],
            }
            if agent == "compare":
                new_task["source_fetch_task_key"] = attempt["source_fetch_task_key"]
            if agent == "fetch":
                new_task["mode"] = attempt["mode"]
                if task_key == "target_patent":
                    new_task["publication_number"] = attempt["publication_number"]
            if agent in {"search", "screen"} and web_start is None:
                new_task.update(
                    round_id=payload.get("round_id"),
                    search_goal=state["rounds"][payload["round_id"]].get("search_goal"),
                    search_source=state["rounds"][payload["round_id"]].get("source"),
                )
                if agent == "search" and attempt.get("epo_candidate_policy"):
                    new_task["epo_candidate_policy"] = attempt["epo_candidate_policy"]
            if web_start is not None:
                new_task.update(
                    round_id=payload["round_id"], web_search_round_id=payload["round_id"],
                    search_goal=attempt["search_goal"], search_source="web",
                    retrieval_contract_version=1,
                )
            if agent in {"paper", "pscreen"}:
                paper_round = state["paper_rounds"][payload["round_id"]]
                new_task.update(
                    round_id=payload["round_id"],
                    paper_round_id=payload["round_id"],
                    paper_search_goal=paper_round.get("search_goal"),
                )
                if agent == "pscreen":
                    new_task["paper_task_key"] = paper_round.get("paper_task_key")
            ops.append({"op": "add", "path": f"/tasks/{STATE.json_pointer_token(task_key)}", "value": new_task})
        else:
            if current_task.get("selected_attempt") is not None or current_task.get("status") == "running":
                raise ValueError("task is not restartable")
            if agent == "compare" and current_task.get("source_fetch_task_key") != attempt["source_fetch_task_key"]:
                raise ValueError("Compare source Fetch task changed across attempts")
            token = STATE.json_pointer_token(task_key)
            ops.extend([
                {"op": "replace", "path": f"/tasks/{token}/status", "value": "running"},
                {"op": "add", "path": f"/tasks/{token}/attempts/-", "value": attempt},
            ])
            if web_start is not None:
                ops.extend([
                    {"op": "replace", "path": f"/tasks/{token}/round_id", "value": payload["round_id"]},
                    {"op": "replace", "path": f"/tasks/{token}/web_search_round_id", "value": payload["round_id"]},
                ])
        ops.extend([
            {"op": "add", "path": "/running_tasks/-", "value": marker},
            {"op": "replace", "path": "/attempts_used", "value": current.get("attempts_used", 0) + 1},
        ])
        if fresh_web_start is not None:
            ops.extend(fresh_web_start["round_ops"])
        if agent == "fetch" and task_key != "target_patent" and role_request.get("mode") != "material_normalization":
            candidate_id = role_request["candidate_id"]
            if candidate_id not in current.get("documents", {}):
                docs = {
                    "doc_id": role_request["doc_id"],
                    "doc_type": role_request["doc_type"],
                    "task_key": task_key,
                    "source_candidate_id": candidate_id,
                    "status": "fetch_running",
                    "selected_f_attempt": None,
                    "selected_result_file": None,
                    "selected_fulltext_file": None,
                }
                ops.append({"op": "add", "path": f"/documents/{STATE.json_pointer_token(candidate_id)}", "value": docs})
        return ops

    revision = STATE.update_state_checked(state_path, revision, build)
    (state_path.parent / attempt_dir).mkdir(parents=True, exist_ok=False)
    if screen_preview is not None:
        candidate_path = state_path.parent / screen_preview["candidate_input_file"]
        with candidate_path.open("xb") as handle:
            handle.write(screen_preview["candidate_input_bytes"])
    if requested_runtime_id is not None:
        revision = STATE.bind_runtime_task(state_path, revision, task_key, attempt_id, requested_runtime_id)
    dispatch = DISPATCH.prepare_dispatch(
        state_path, workspace_root=state_path.parent,
        task_key=task_key, attempt_id=attempt_id,
        required_tools=payload.get("required_tools"),
        available_tools=payload.get("available_tools"),
        branch=payload.get("branch"),
        record_capability=bool(payload.get("required_tools")),
    )
    revision = dispatch["revision"]
    if agent in JSON_PREFLIGHT_ROLES and (mode == "coordinator" or requested_runtime_id is not None):
        init = RESULT._init(state_path.parent, task_key, attempt_id)
        dispatch["draft_file"] = init["draft_file"]
        dispatch["template_id"] = init["template_id"]
    if agent == "report":
        dispatch.update(REPORT.init(state_path.parent, task_key, attempt_id))
    return {"status": "started", "revision": revision, "dispatch": dispatch}


def _result_errors(state_path: Path, state: dict[str, Any], task: dict[str, Any], attempt: dict[str, Any], data: bytes) -> list[str]:
    root = state_path.parent
    task_key = next(key for key, value in state["tasks"].items() if value is task)
    attempt_id = attempt["attempt_id"]
    path = root / attempt["output_file"]
    agent = task["agent"]
    errors: list[str] = []
    if agent == "report":
        try:
            data.decode("utf-8")
        except UnicodeError:
            return ["Report Markdown is not UTF-8"]
        VALIDATOR.validate_report_markdown(path, errors, state=state, task_dir=root, strict=True)
        return errors
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return ["official result is not valid UTF-8 JSON"]
    if not isinstance(result, dict):
        return ["official result must be a JSON object"]
    if result.get("task_key") != task_key or result.get("attempt_id") != attempt_id:
        errors.append("result task_key/attempt_id differs from registered attempt")
    if agent == "fetch":
        if result.get("status") != "success":
            errors.append("selected Fetch result must be success")
        VALIDATOR.validate_fetch_attempt(root, root / attempt["attempt_dir"], path, task_key, attempt_id, attempt, result, errors, state)
    elif agent == "feature":
        task_info = VALIDATOR.load_json(root / "task_info.json", errors)
        VALIDATOR.validate_feature_result(path, result, errors, task_info, root / "task_info.json")
        if result.get("feature_scope") != "claim_only":
            errors.append("v7 root Feature must remain claim-only")
    elif agent == "search":
        if task.get("search_source") in {"web", "web_search"}:
            return [*errors, *_web_adapter().validate_result(root, state, task, attempt, result)]
        receipts = attempt.get("retrieval_artifacts")
        if not isinstance(receipts, list) or [item.get("path") for item in receipts if isinstance(item, dict)] != attempt.get("artifact_files"):
            errors.append("Search raw artifacts lack an exact coordinator registration")
        else:
            for item in receipts:
                if not isinstance(item, dict):
                    errors.append("Search raw artifact registration is invalid")
                    continue
                try:
                    _relative, _full, digest = V7._regular_case_file(root, item.get("path"), "registered Search raw artifact")
                except ValueError as exc:
                    errors.append(str(exc))
                    continue
                if digest != item.get("sha256"):
                    errors.append("registered Search raw artifact changed bytes")
        if result.get("status") not in {"completed", "partial"} or (
            result.get("status") == "partial" and result.get("outcome") != "accepted"
        ):
            errors.append("selected Search must contain a completed provider window or accepted partial evidence")
        errors.extend(VALIDATOR._validate_search_attempt_draft_loaded(root, path, state, result))
    elif agent == "screen":
        VALIDATOR.validate_screen_result(path, result, errors)
    elif agent == "paper":
        task_info = VALIDATOR.load_json(root / "task_info.json", errors)
        cutoff = task_info.get("prior_art_cutoff_date") if isinstance(task_info, dict) else None
        VALIDATOR._validate_stage_result(agent, task_key, result, path, errors, new_profile=True, task_dir=root, expected_cutoff=cutoff)
        VALIDATOR._validate_paper_call_ledger(root, root / attempt["attempt_dir"], path, task_key, attempt_id, attempt, result, errors)
    elif agent == "pscreen":
        task_info = VALIDATOR.load_json(root / "task_info.json", errors)
        cutoff = task_info.get("prior_art_cutoff_date") if isinstance(task_info, dict) else None
        VALIDATOR._validate_stage_result(agent, task_key, result, path, errors, new_profile=True, task_dir=root, expected_cutoff=cutoff)
    elif agent == "compare":
        task_info = VALIDATOR.load_json(root / "task_info.json", errors)
        if isinstance(task_info, dict):
            errors.extend(VALIDATOR._validate_compare_attempt_draft(
                root, path, state, task_info, result, official_result=True,
            ))
    elif agent == "judge":
        task_info = VALIDATOR.load_json(root / "task_info.json", errors)
        if isinstance(task_info, dict):
            errors.extend(VALIDATOR._validate_judge_attempt_draft(
                root, path, state, task_info, result, official_result=True,
            ))
    else:
        errors.append(f"unsupported business role {agent!r}")
    return errors


def _report_delivery_files(root: Path, state: Mapping[str, Any], task_key: str, attempt_id: str) -> tuple[dict[str, bytes], dict[str, bytes] | None]:
    task = state.get("tasks", {}).get(task_key)
    attempts = task.get("attempts", []) if isinstance(task, Mapping) else []
    current = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None)
    if not isinstance(current, dict) or task.get("agent") != "report":
        raise ValueError("selected Report attempt is missing")

    def bytes_for(attempt: Mapping[str, Any]) -> dict[str, bytes]:
        output = REPORT.SECURITY.read_relative(root, attempt["output_file"], "immutable Report Markdown")
        manifest = REPORT.SECURITY.read_relative(root, f"{attempt['attempt_dir']}/report.json", "immutable Report manifest")
        if attempt.get("result_sha256") is not None and output.digest != attempt["result_sha256"]:
            raise ValueError("selected Report Markdown differs from registered hash")
        if attempt.get("report_manifest_sha256") is not None and manifest.digest != attempt["report_manifest_sha256"]:
            raise ValueError("selected Report manifest differs from registered hash")
        return {"report.md": output.data, "report.json": manifest.data}

    new_files = bytes_for(current)
    decisions = state.get("coordination", {}).get("decisions", [])
    previous_id = next((
        item.get("from_attempt_id") for item in reversed(decisions)
        if isinstance(item, Mapping) and item.get("kind") == "reopen_selection" and item.get("task_key") == task_key
    ), None) if isinstance(decisions, list) else None
    previous = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == previous_id), None)
    old_files = bytes_for(previous) if isinstance(previous, dict) else None
    return new_files, old_files


def _check_report_delivery(root: Path, new_files: Mapping[str, bytes], old_files: Mapping[str, bytes] | None) -> None:
    for leaf, new_bytes in new_files.items():
        path = root / leaf
        if path.is_symlink():
            raise ValueError(f"root {leaf} is an untrusted symlink")
        if not path.exists():
            continue
        if not path.is_file() or path.read_bytes() not in ({new_bytes, old_files[leaf]} if old_files is not None else {new_bytes}):
            raise ValueError(f"root {leaf} conflicts with registered Report delivery")


def _deliver_selected_report(state_path: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    root = state_path.parent

    def deliver(payload: bytes, _mode: int) -> dict[str, Any]:
        state = json.loads(payload.decode("utf-8"))
        task = state.get("tasks", {}).get(task_key)
        if not isinstance(task, dict) or task.get("selected_attempt") != attempt_id:
            raise ValueError("Report delivery requires the exact selected attempt")
        attempts = task.get("attempts", [])
        selected_attempt = next((
            item for item in attempts
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ), None)
        if not isinstance(selected_attempt, dict) or selected_attempt.get("contract_version") != 7:
            raise ValueError("Report delivery requires the selected v7 attempt")
        V7.validate_frozen_io(root, state, selected_attempt)
        if selected_attempt.get("role_io", {}).get("report_context") != V7.report_context(state):
            raise ValueError("Report delivery is stale because material, obligation, intent, or evidence context changed")
        readiness = V7.readiness(state)
        stale_blockers = [
            item for item in readiness["blockers"]
            if item.startswith("stale_judge:") or item.startswith("stale_report:")
        ]
        if stale_blockers:
            raise ValueError("Report delivery is stale: " + "; ".join(stale_blockers[:4]))
        new_files, old_files = _report_delivery_files(root, state, task_key, attempt_id)
        validation_errors = _result_errors(state_path, state, task, selected_attempt, new_files["report.md"])
        if validation_errors:
            raise ValueError("selected Report no longer passes strict validation: " + "; ".join(validation_errors[:8]))
        _check_report_delivery(root, new_files, old_files)
        for leaf, new_bytes in new_files.items():
            path = root / leaf
            if path.is_file() and path.read_bytes() == new_bytes:
                continue
            if not path.exists():
                REPORT.SECURITY.install_bytes(path, new_bytes, allow_existing_same=True, label=f"selected root {leaf}")
                continue
            descriptor, temporary_name = tempfile.mkstemp(prefix=f".{leaf}.", suffix=".tmp", dir=root)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(new_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                if path.is_symlink() or old_files is None or path.read_bytes() != old_files[leaf]:
                    raise ValueError(f"root {leaf} changed during Report delivery")
                os.replace(temporary_name, path)
            finally:
                Path(temporary_name).unlink(missing_ok=True)
        return {"status": "delivered", "task_key": task_key, "attempt_id": attempt_id}

    return STATE.with_recovered_state(state_path, deliver)


def accept(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    state = _read(state_path)
    _v7(state)
    task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
    if not isinstance(task_key, str) or not isinstance(attempt_id, str):
        raise ValueError("accept requires task_key and attempt_id")
    task = state.get("tasks", {}).get(task_key)
    if not isinstance(task, dict):
        raise ValueError("accept task is unregistered")
    matching = [item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if len(matching) != 1 or matching[0].get("contract_version") != 7:
        raise ValueError("accept requires one v7 registered attempt")
    attempt = matching[0]
    if task["agent"] in JSON_PREFLIGHT_ROLES:
        output = state_path.parent / attempt["output_file"]
        draft = state_path.parent / attempt["attempt_dir"] / "result.preflight.json"
        if not output.exists():
            if not draft.is_file():
                raise ValueError("result preflight draft is missing")
            receipt = RESULT._publish(state_path.parent, task_key, attempt_id)
            if receipt.get("status") != "published":
                raise ValueError("result preflight validation rejected draft: " + json.dumps(receipt.get("issues", []), ensure_ascii=False))
        receipt = RESULT.verify_published_result(state_path.parent, task_key, attempt_id)
        if receipt.get("status") != "published":
            raise ValueError("official result lacks a valid catalog publication receipt")
    if task["agent"] == "search":
        if task.get("search_source") in {"web", "web_search"}:
            receipt = _web_adapter().publish_result(state_path, task_key, attempt_id)
            if receipt.get("status") != "published":
                raise ValueError("WebSearch publication rejected: " + json.dumps(receipt, ensure_ascii=False))
        else:
            output = state_path.parent / attempt["output_file"]
            if not output.exists():
                draft = state_path.parent / attempt["attempt_dir"] / "result.preflight.json"
                if not draft.is_file():
                    raise ValueError("Search assembler draft is missing")
                issues = VALIDATOR.publish_search_attempt_draft(state_path.parent, draft)
                if issues and not output.is_file():
                    raise ValueError("Search publisher rejected assembler draft: " + "; ".join(issues[:8]))
    report_publication: dict[str, Any] | None = None
    if task["agent"] == "report":
        report_publication = REPORT.publish(state_path.parent, task_key, attempt_id)
        new_files, old_files = _report_delivery_files(state_path.parent, state, task_key, attempt_id)
        _check_report_delivery(state_path.parent, new_files, old_files)

    def validate(current: dict[str, Any], current_task: dict[str, Any], current_attempt: dict[str, Any], data: bytes) -> None:
        errors = _result_errors(state_path, current, current_task, current_attempt, data)
        if errors:
            raise ValueError("business result rejected: " + "; ".join(errors[:8]))
        if current_task["agent"] == "compare":
            candidate_id = current_attempt.get("candidate_id")
            candidate = current["coordination"]["candidates"].get(candidate_id)
            resolution = candidate.get("identity_resolution") if isinstance(candidate, dict) else None
            if not isinstance(resolution, dict) or resolution.get("status") != "verified":
                raise ValueError("Compare candidate identity is not verified")
            if resolution.get("publication_date_status") not in {"verified", "not_applicable"}:
                raise ValueError("Compare candidate publication date is not verified")
        if current_task["agent"] == "report":
            new_files, old_files = _report_delivery_files(state_path.parent, current, task_key, attempt_id)
            _check_report_delivery(state_path.parent, new_files, old_files)
            expected_context = current_attempt.get("role_io", {}).get("report_context")
            if expected_context != V7.report_context(current):
                raise ValueError("Report material, obligation, intent, or evidence context changed after dispatch")
            readiness = V7.readiness(current)
            if any(item.startswith("stale_judge") for item in readiness["blockers"]):
                raise ValueError("Report cannot accept a stale Judge")

    revision = STATE.accept_v7_attempt(state_path, state["revision"], task_key, attempt_id, validate)
    if report_publication is not None:
        _deliver_selected_report(state_path, task_key, attempt_id)
    return {"status": "accepted", "revision": revision, "task_key": task_key, "attempt_id": attempt_id}


def _record_paper_artifacts(state_path: Path, payload: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """Register the exact artifacts declared by one running Paper result.

    Paper call ledgers and their source receipts are business evidence. They
    must be tied to the attempt before acceptance, just like Search receipts,
    so the selected result cannot name unregistered or changed files.
    """
    state = _read(state_path)
    _v7(state)
    task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
    if not isinstance(task_key, str) or not isinstance(attempt_id, str):
        raise ValueError("record_paper_artifacts requires task_key and attempt_id")
    task = state.get("tasks", {}).get(task_key)
    attempts = task.get("attempts", []) if isinstance(task, dict) else []
    found = [(index, item) for index, item in enumerate(attempts) if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if (not isinstance(task, dict) or task.get("agent") != "paper" or len(found) != 1
            or found[0][1].get("contract_version") != 7 or found[0][1].get("status") != "running"):
        raise ValueError("Paper artifact registration requires one running v7 Paper attempt")
    attempt_index, attempt = found[0]
    round_id = attempt.get("paper_round_id") or task.get("paper_round_id") or task.get("round_id")
    paper_round = state.get("paper_rounds", {}).get(round_id)
    if not isinstance(paper_round, dict) or paper_round.get("paper_task_key") != task_key:
        raise ValueError("Paper evidence is not bound to its authoritative paper round")
    output_relative = attempt.get("output_file")
    _output_relative, output_path, _output_sha = V7._regular_case_file(state_path.parent, output_relative, "Paper result")
    try:
        raw = output_path.read_bytes()
        result = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Paper result must be valid JSON before artifact registration") from exc
    if not isinstance(result, dict) or result.get("status") != "completed":
        raise ValueError("Paper artifact registration requires a completed Paper result")
    manifest = result.get("evidence_manifest")
    if not isinstance(manifest, list) or not manifest:
        raise ValueError("Paper result must declare a nonempty evidence_manifest")
    receipts: list[dict[str, str]] = []
    seen: set[str] = set()
    attempt_dir = attempt.get("attempt_dir")
    if not isinstance(attempt_dir, str):
        raise ValueError("Paper attempt directory is invalid")
    for item in manifest:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ValueError("Paper evidence_manifest entries must contain exact path and sha256")
        relative, expected_sha = item["path"], item["sha256"]
        if (not isinstance(relative, str) or not relative.startswith(attempt_dir + "/")
                or relative in seen or not isinstance(expected_sha, str)):
            raise ValueError("Paper evidence must use unique attempt-local paths")
        _checked_relative, _full, digest = V7._regular_case_file(state_path.parent, relative, "Paper evidence artifact")
        if digest != expected_sha:
            raise ValueError(f"Paper evidence artifact {relative!r} differs from its declared SHA-256")
        seen.add(relative)
        receipts.append({"path": relative, "sha256": digest})
    artifact_paths = [item["path"] for item in receipts]
    existing_receipts = attempt.get("paper_evidence_artifacts")
    if attempt.get("artifact_files"):
        if attempt.get("artifact_files") == artifact_paths and existing_receipts == receipts:
            return {
                "status": "already_registered", "revision": state["revision"],
                "task_key": task_key, "attempt_id": attempt_id,
                "provider_calls_used": attempt.get("provider_calls_used", 0),
            }
        raise ValueError("Paper artifact registration differs from its existing receipt")

    attempt_for_validation = {**attempt, "artifact_files": artifact_paths}
    errors = _result_errors(state_path, state, task, attempt_for_validation, raw)
    if errors:
        raise ValueError("Paper result rejected before artifact registration: " + "; ".join(errors[:8]))
    api_calls = result.get("api_calls")
    if not isinstance(api_calls, dict) or any(type(value) is not int or value < 0 for value in api_calls.values()):
        raise ValueError("Paper api_calls counters are invalid")
    provider_calls = sum(api_calls.values())

    revision = state["revision"]
    token = STATE.json_pointer_token(task_key)
    round_token = STATE.json_pointer_token(round_id)

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        current_task = current.get("tasks", {}).get(task_key)
        current_attempts = current_task.get("attempts", []) if isinstance(current_task, dict) else []
        current_matches = [item for item in current_attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
        if len(current_matches) != 1 or current_matches[0] != attempt:
            raise ValueError("Paper attempt changed before artifact registration")
        if current.get("paper_rounds", {}).get(round_id) != paper_round:
            raise ValueError("Paper round changed before artifact registration")
        current_index = next(index for index, item in enumerate(current_attempts) if item.get("attempt_id") == attempt_id)
        base = f"/tasks/{token}/attempts/{current_index}"
        return [
            {"op": "replace", "path": f"{base}/artifact_files", "value": artifact_paths},
            {"op": "add", "path": f"{base}/paper_evidence_artifacts", "value": receipts},
            {"op": "replace", "path": f"/paper_rounds/{round_token}/provider_calls_used", "value": paper_round.get("provider_calls_used", 0) + provider_calls},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "record_paper_artifacts", "task_key": task_key, "attempt_id": attempt_id,
                "paths": artifact_paths, "provider_calls_used": provider_calls, "reason": reason.strip(),
            }},
        ] + BUDGET.settlement_operations(current, current_matches[0], base, provider_calls)

    revision = STATE.update_state_checked(state_path, revision, build)
    return {
        "status": "recorded", "revision": revision, "task_key": task_key,
        "attempt_id": attempt_id, "provider_calls_used": provider_calls,
        "artifact_count": len(artifact_paths),
    }


def _selected_round_result(state_path: Path, state: dict, task_key: str, agent: str) -> tuple[dict, dict, dict]:
    task = state.get("tasks", {}).get(task_key)
    if not isinstance(task, dict) or task.get("agent") != agent or task.get("status") != "completed":
        raise ValueError(f"round needs completed {agent} task {task_key}")
    binding = V7._selected_task(state_path.parent, state, agent, task_key=task_key)
    attempt = next(item for item in task["attempts"] if item.get("attempt_id") == binding["attempt_id"])
    raw = (state_path.parent / binding["path"]).read_bytes()
    if agent == "compare":
        errors: list[str] = []
        own_state = copy.deepcopy(state)
        for key, other in own_state["tasks"].items():
            if other.get("agent") == "compare" and key != task_key:
                other["selected_attempt"] = None
        info = VALIDATOR.load_json(state_path.parent / "task_info.json", errors)
        VALIDATOR.validate_selected_compare_chain(state_path.parent, own_state, info, errors)
    else:
        errors = _result_errors(state_path, state, task, attempt, raw)
    if errors:
        raise ValueError(f"selected {agent} is not eligible: " + "; ".join(errors[:8]))
    V7.validate_frozen_io(state_path.parent, state, attempt)
    return binding, attempt, json.loads(raw)


def _patent_queue_chain(state_path: Path, state: dict, round_id: str, screen_binding: dict, queue: dict) -> dict:
    """Join one Screen queue occurrence to its own Fetch and Compare receipts."""
    doc_id = queue.get("doc_id")
    if (not isinstance(doc_id, str) or queue.get("source_round_id") != round_id
            or queue.get("d_result_file") != screen_binding["path"]):
        raise ValueError("Screen fulltext queue source pointer differs from its selected round")
    candidates = state.get("coordination", {}).get("candidates", {})
    matches = []
    for candidate_id, candidate in candidates.items():
        if not isinstance(candidate, dict) or candidate.get("source_round_id") != round_id:
            continue
        observed = candidate.get("observed_identity", {})
        if observed.get("kind") != "publication_number" or not V7._same_retrieval_identity(observed.get("value"), doc_id, "publication_number"):
            continue
        document = state.get("documents", {}).get(candidate_id)
        fetch_key = document.get("task_key") if isinstance(document, dict) else None
        task = state.get("tasks", {}).get(fetch_key)
        if not isinstance(task, dict) or task.get("agent") != "fetch":
            continue
        selected = task.get("selected_attempt")
        terminal = [item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("status") == "failed"]
        attempt = next((item for item in task.get("attempts", []) if item.get("attempt_id") == selected), None) if isinstance(selected, str) else terminal[-1] if terminal else None
        if not isinstance(attempt, dict) or attempt.get("contract_version") != 7:
            continue
        source = attempt.get("source", {})
        frozen_screens = [item for item in attempt.get("selected_inputs", []) if item.get("kind") == "screen"]
        if (source.get("provenance") != "retrieval" or source.get("source_round_id") != round_id
                or source.get("source_candidate_id") != candidate_id or source.get("source_material_id") != candidate.get("material_id")
                or frozen_screens != [screen_binding]):
            continue
        material_bindings = [item for item in attempt.get("selected_inputs", []) if item.get("kind") == "material"]
        if len(material_bindings) != 1:
            raise ValueError("Screen queue candidate lacks its exact source material binding")
        snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, material_bindings[0]["path"], "candidate source occurrence")
        if snapshot.digest != material_bindings[0]["sha256"]:
            raise ValueError("Screen queue candidate source hash changed")
        MATERIAL.validate_candidate_source_bytes(snapshot.data, candidate)
        V7.validate_frozen_io(state_path.parent, state, attempt)
        snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, attempt["output_file"], "Screen queue Fetch")
        if snapshot.digest != attempt.get("result_sha256"):
            raise ValueError("Screen queue Fetch result changed bytes")
        if task.get("status") == "running" or any(item.get("status") == "running" for item in task.get("attempts", [])) or any(item.get("task_key") == fetch_key for item in state.get("running_tasks", [])):
            raise ValueError("Screen queue Fetch still has an active execution")
        result = json.loads(snapshot.data)
        receipt = {"candidate_id": candidate_id, "task_key": fetch_key, "attempt_id": attempt["attempt_id"], "result_file": attempt["output_file"], "result_sha256": snapshot.digest, "screen_binding": screen_binding}
        if selected is None:
            if task.get("status") != "failed" or document.get("status", document.get("f_status")) != "failed":
                raise ValueError("Screen queue failure lacks exact terminal task/document")
            _validate_failed_v7_result(state_path, state, task, attempt, snapshot.data, fetch_key, attempt["attempt_id"], attempt.get("failure_code"))
            receipt.update(status="failed", failure_code=result.get("error_code"))
        else:
            if document.get("selected_f_attempt") != selected or result.get("status") != "success":
                raise ValueError("Screen queue selected Fetch pointer is inconsistent")
            errors = _result_errors(state_path, state, task, attempt, snapshot.data)
            if errors:
                raise ValueError("Screen queue Fetch rejected: " + "; ".join(errors[:8]))
            compares = [(key, other) for key, other in state.get("tasks", {}).items() if other.get("agent") == "compare" and other.get("source_fetch_task_key") == fetch_key and isinstance(other.get("selected_attempt"), str)]
            if len(compares) != 1:
                raise ValueError(f"Screen fulltext queue needs one selected Compare for {doc_id}")
            compare_key, compare_task = compares[0]
            binding, compare_attempt, compare_result = _selected_round_result(state_path, state, compare_key, "compare")
            if compare_attempt.get("candidate_id") != candidate_id or compare_result.get("source") != source or compare_result.get("doc_id") != result.get("doc_id"):
                raise ValueError("Screen queue Compare differs from its source candidate Fetch")
            receipt.update(status="completed", compare_binding=binding)
        matches.append(receipt)
    if len(matches) != 1:
        raise ValueError(f"Screen fulltext queue needs exactly one source-bound Fetch for {doc_id}")
    return matches[0]


def _validated_gap_source_targets(
    state_path: Path,
    state: Mapping[str, Any],
    route_id: str,
    route: Mapping[str, Any],
    round_state: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return the route's revalidated unresolved targets for one source round."""
    errors: list[str] = []
    covered = GAP.validate_route_state(state_path.parent, state, route_id, route, errors)
    if errors:
        raise ValueError("gap route is not valid for source dispatch: " + "; ".join(errors[:4]))
    targets = route.get("target_feature_ids")
    remaining = route.get("remaining_feature_ids")
    if (not isinstance(targets, list) or not targets
            or any(not isinstance(item, str) or not item for item in targets)
            or len(targets) != len(set(targets))
            or not isinstance(remaining, list) or not remaining
            or any(not isinstance(item, str) or not item for item in remaining)
            or len(remaining) != len(set(remaining))):
        raise ValueError("gap route has no valid unresolved source targets")
    if remaining != sorted(set(targets) - covered):
        raise ValueError("gap route remaining_feature_ids differ from its revalidated coverage witnesses")
    if round_state is not None:
        if round_state.get("gap_route_id") != route_id or round_state.get("target_features") != remaining:
            raise ValueError("gap source round frozen targets differ from the route's current unresolved targets")
        if (round_state.get("source") == "patent"
                and round_state.get("retrieval_target_feature_ids") != remaining):
            raise ValueError("gap Search retrieval targets differ from the round's frozen targets")
    return list(remaining)


def _gap_source_residual_features(
    result: Mapping[str, Any],
    route: Mapping[str, Any],
    frozen_targets: list[str] | None = None,
) -> set[str]:
    """Read only explicit, selected-result feature IDs left by one source."""
    remaining = route.get("remaining_feature_ids", route.get("target_feature_ids"))
    if not isinstance(remaining, list) or any(not isinstance(item, str) for item in remaining):
        raise ValueError("gap route remaining feature IDs are invalid")
    remaining_set = set(remaining)
    if frozen_targets is None:
        source_targets = remaining_set
    else:
        if (not isinstance(frozen_targets, list) or any(not isinstance(item, str) for item in frozen_targets)
                or len(frozen_targets) != len(set(frozen_targets))
                or set(frozen_targets) != remaining_set):
            raise ValueError("gap source frozen targets differ from the route's current unresolved targets")
        source_targets = set(frozen_targets)
    coverage = result.get("coverage_observations")
    if not isinstance(coverage, Mapping):
        raise ValueError("gap source result lacks coverage_observations")
    residual: set[str] = set()
    fields = (
        (result, "gap_features_for_search"),
        (coverage, "gap_features_for_search"),
        (coverage, "unsearched_essential_feature_ids"),
        (coverage, "ungrounded_covered_feature_ids"),
    )
    for owner, field in fields:
        values = owner.get(field)
        if values is None:
            continue
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise ValueError(f"gap source {field} must be an array of exact Feature IDs")
        residual.update(values)
    narrowing = coverage.get("narrowing_terms_required_by_all_accepted_queries")
    if narrowing is not None and (not isinstance(narrowing, list) or any(not isinstance(item, str) for item in narrowing)):
        raise ValueError("gap source narrowing requirements must be an array")
    if narrowing:
        # The selected result's own validator binds these terms to every
        # accepted query, but they are not Feature IDs. Conservatively leave
        # every current target unresolved for the next source.
        residual.update(remaining_set)
    if residual - source_targets:
        raise ValueError("gap source residual IDs differ from the route's current unresolved targets")
    incomplete_query = result.get("query_diagnostics")
    search_diagnostics = result.get("search_diagnostics")
    for diagnostics in (incomplete_query, search_diagnostics):
        if isinstance(diagnostics, Mapping) and diagnostics.get("unavailable_positions"):
            raise ValueError("gap source has unavailable provider positions; finish the query before advancing")
    if result.get("runtime_failure"):
        raise ValueError("gap source has an incomplete provider query")
    if result.get("re_search_needed") is True and not residual:
        raise ValueError("gap source requests more search without exact residual Feature IDs")
    if result.get("coverage_complete") is False and not residual:
        raise ValueError("gap source reports incomplete coverage without exact residual Feature IDs")
    if (result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True) and not residual:
        raise ValueError("gap source reports an unresolved gap without exact residual Feature IDs")
    return residual


def _source_round_task_keys(state: Mapping[str, Any], source: str, round_id: str) -> set[str]:
    roles = {"search", "screen"} if source == "patent" else {"paper", "pscreen"}
    return {
        key for key, task in state.get("tasks", {}).items()
        if isinstance(task, dict) and task.get("agent") in roles
        and task.get("paper_round_id", task.get("round_id")) == round_id
    }


def _no_output_round_can_close(state: Mapping[str, Any], source: str, round_id: str) -> None:
    """A failed source cannot erase work already handed to downstream roles."""
    keys = _source_round_task_keys(state, source, round_id)
    downstream = "screen" if source == "patent" else "pscreen"
    for key in keys:
        task = state["tasks"][key]
        if task.get("status") == "running":
            raise ValueError(f"failed source closure cannot skip active round task {key}")
        if task.get("agent") == downstream:
            raise ValueError("failed source closure cannot discard a registered screening task")
    if any(isinstance(marker, dict) and marker.get("task_key") in keys
           for marker in state.get("running_tasks", [])):
        raise ValueError("failed source closure requires no active round runtime marker")
    candidates = state.get("coordination", {}).get("candidates", {})
    if any(isinstance(candidate, dict) and candidate.get("source_round_id") == round_id
           for candidate in candidates.values()):
        raise ValueError("failed source closure cannot discard registered round candidates")


def _close_no_output_source_round(
    state_path: Path, payload: Mapping[str, Any], reason: str, source: str,
) -> dict[str, Any]:
    """Explicitly close a source after its exact execution has ended without a result."""
    state = _read(state_path)
    _v7(state)
    round_id = payload.get("round_id")
    bucket = "rounds" if source == "patent" else "paper_rounds"
    loop_bucket = "search_loops" if source == "patent" else "paper_search_loops"
    round_state = state.get(bucket, {}).get(round_id)
    if (not isinstance(round_id, str) or not isinstance(round_state, dict)
            or round_state.get("source") != source
            or round_state.get("status") not in {"registered", "running"}):
        raise ValueError("failed source closure requires one active registered source round")
    task_key = round_state.get("search_task_key" if source == "patent" else "paper_task_key")
    receipt = payload.get("terminal_receipt")
    if (not isinstance(task_key, str) or not isinstance(receipt, dict)
            or receipt.get("task_key") != task_key
            or round_state.get("screen_task_keys") not in (None, [])):
        raise ValueError("failed source closure requires its exact terminal source task and no Screen batches")
    route_id = round_state.get("gap_route_id")
    route = state.get("gap_source_routes", {}).get(route_id) if isinstance(route_id, str) else None
    if route_id is not None and (
        not isinstance(route, dict) or not isinstance(route.get("source_order"), list)
        or route.get("source_progress", {}).get(source) != "running"
    ):
        raise ValueError("failed source closure requires the active registered gap source")
    transition_result: dict[str, Any] = {}

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        if current.get(bucket, {}).get(round_id) != round_state:
            raise ValueError("source round changed before failed closure")
        _no_output_round_can_close(current, source, round_id)
        GAP.validate_no_output_source_terminal(state_path.parent, current, source, round_id, receipt)
        loop = current.get(loop_bucket, {}).get(round_state.get("search_goal"))
        if not isinstance(loop, dict):
            raise ValueError("failed source loop is not bound to this round")
        prior_id = loop.get("round_id")
        if prior_id not in {None, round_id}:
            prior_round = current.get(bucket, {}).get(prior_id)
            prior_route_id = prior_round.get("gap_route_id") if isinstance(prior_round, dict) else None
            prior_route = current.get("gap_source_routes", {}).get(prior_route_id)
            prior_keys = _source_round_task_keys(current, source, prior_id)
            if (loop.get("status") not in {"completed", "failed", "blocked"}
                    or not isinstance(prior_round, dict) or prior_round.get("source") != source
                    or prior_round.get("search_goal") != round_state.get("search_goal")
                    or prior_round.get("status") not in {"completed", "failed", "blocked", "abandoned"}
                    or (prior_route_id is not None and (
                        prior_route_id == route_id or not isinstance(prior_route, dict)
                        or prior_route.get("status") not in {"completed", "superseded"}))
                    or (route_id is not None and prior_route_id is None)
                    or any(isinstance(marker, dict) and marker.get("task_key") in prior_keys
                           for marker in current.get("running_tasks", []))
                    or any(current["tasks"][key].get("status") == "running" for key in prior_keys)):
                raise ValueError("failed source loop is not bound to this round")
        transition = GAP.prepare_source_transition(
            state_path, current, route_id, source, round_id, "failed", reason,
            terminal_receipt=receipt,
        ) if route_id is not None else None
        attempt = next(item for item in current["tasks"][task_key]["attempts"]
                       if item.get("attempt_id") == receipt.get("attempt_id"))
        termination = "cancelled_source_terminal" if attempt.get("status") == "interrupted" else "failed_source_terminal"
        goal = round_state["search_goal"]
        ops = [
            {"op": "replace", "path": f"/{bucket}/{STATE.json_pointer_token(round_id)}/status", "value": "failed"},
            {"op": "replace", "path": f"/{loop_bucket}/{STATE.json_pointer_token(goal)}", "value": {
                "status": "failed", "round_id": round_id,
                "termination_reason": termination, "coverage_complete": False,
            }},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "close_round" if source == "patent" else "close_paper_round",
                "round_id": round_id, "source_status": "failed",
                "terminal_receipt": dict(receipt), "reason": reason.strip(),
            }},
        ]
        if transition is not None:
            transition_result.update(transition)
            ops.extend([
                {"op": "replace", "path": f"/gap_source_routes/{STATE.json_pointer_token(route_id)}", "value": transition["route"]},
                {"op": "replace", "path": "/coverage_gap_exists", "value": transition["coverage_gap_exists"]},
                {"op": "replace", "path": "/search_work_pending", "value": transition["search_work_pending"]},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "advance_gap_route", "gap_route_id": route_id,
                    "source": source, "round_id": round_id,
                    "outcome": transition["outcome"], "next_source": transition["next_source"],
                    "remaining_feature_ids": transition["route"]["remaining_feature_ids"], "reason": reason.strip(),
                }},
            ])
        return ops

    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {
        "status": "round_closed", "revision": revision, "round_id": round_id, "source_status": "failed",
        **({"gap_route_outcome": transition_result["outcome"], "next_source": transition_result["next_source"]}
           if transition_result else {}),
    }


def _selected_no_candidates_receipt(
    state_path: Path, state: dict[str, Any], round_id: str,
) -> dict[str, Any]:
    """Prove that every selected EPO window genuinely returned zero results."""
    round_state = state.get("rounds", {}).get(round_id)
    if (not isinstance(round_state, dict) or round_state.get("source") != "patent"
            or round_state.get("status") not in {"registered", "running"}
            or round_state.get("screen_task_keys") not in (None, [])
            or round_state.get("screen_task_key") is not None):
        raise ValueError("no_candidates closure requires an open Patent round without Screen batches")
    _no_output_round_can_close(state, "patent", round_id)
    task_key = round_state.get("search_task_key")
    task = state.get("tasks", {}).get(task_key)
    if (not isinstance(task, dict) or task.get("agent") != "search"
            or task.get("search_source") != "patent" or task.get("round_id") != round_id
            or task.get("status") != "completed" or not isinstance(task.get("selected_attempt"), str)):
        raise ValueError("no_candidates closure requires this round's completed selected Search")
    matches = [item for item in task.get("attempts", []) if isinstance(item, dict)
               and item.get("attempt_id") == task["selected_attempt"]]
    if (len(matches) != 1 or matches[0].get("contract_version") != 7
            or matches[0].get("status") != "completed" or matches[0].get("round_id") != round_id):
        raise ValueError("no_candidates closure requires the exact selected v7 Search attempt")
    attempt = matches[0]
    relative, output, digest = V7._regular_case_file(state_path.parent, attempt.get("output_file"), "selected zero-result Search")
    if digest != attempt.get("result_sha256"):
        raise ValueError("selected zero-result Search changed bytes")
    data = output.read_bytes()
    result = json.loads(data.decode("utf-8"))
    errors = _result_errors(state_path, state, task, attempt, data)
    if errors:
        raise ValueError("selected zero-result Search is not eligible: " + "; ".join(errors[:8]))
    V7.validate_frozen_io(state_path.parent, state, attempt)
    queries = result.get("search_queries", {}).get("epo")
    diagnostics = result.get("query_diagnostics", {})
    if (result.get("status") != "completed" or result.get("runtime_failure")
            or not isinstance(queries, list) or not queries
            or not isinstance(diagnostics, dict) or diagnostics.get("truncated")
            or diagnostics.get("truncated_query_ids") or diagnostics.get("unavailable_positions")
            or diagnostics.get("accepted_tracks")
            or (result.get("retrieval_contract_version") != 4
                and result.get("epo_results", {}).get("count") != 0)
            or (result.get("retrieval_contract_version") == 4 and result.get("outcome") != "zero_results")
            or result.get("epo_results", {}).get("preview")
            or result.get("orderedPN", result.get("ordered_pn", [])) != []):
        raise ValueError("no_candidates closure requires completed zero-result windows without provider errors or unread results")
    receipts = attempt.get("retrieval_artifacts")
    if not isinstance(receipts, list) or not receipts:
        raise ValueError("zero-result Search has no registered raw evidence")
    by_path = {item["path"]: item for item in receipts}
    provider_paths: set[str] = set()
    for receipt in receipts:
        snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, receipt["path"], "registered zero-result Search evidence")
        raw = json.loads(snapshot.data.decode("utf-8"))
        if snapshot.digest != receipt["sha256"] or not isinstance(raw, dict):
            raise ValueError("registered zero-result Search evidence changed bytes")
        if GAP.is_local_retrieval_diagnostic(raw):
            GAP.validate_local_retrieval_diagnostic(raw)
        else:
            provider_paths.add(receipt["path"])
    query_paths: list[str] = []
    calls = 0
    for query in queries:
        if (not isinstance(query, dict) or query.get("status") != "completed"
                or query.get("outcome") != "zero_results" or query.get("accepted") is not False
                or any(query.get(field) != 0 for field in ("returned_results", "total_results", "retrieved_through"))
                or query.get("truncated") is not False or query.get("continuation_error")
                or query.get("unavailable_positions")):
            raise ValueError("no_candidates closure cannot treat provider failure or partial results as zero hits")
        path = query.get("evidence_file") or query.get("log_file")
        receipt = by_path.get(path)
        if not isinstance(receipt, dict):
            raise ValueError("zero-result query lacks its exact registered raw receipt")
        snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, path, "zero-result Search raw receipt")
        raw = json.loads(snapshot.data.decode("utf-8"))
        if (snapshot.digest != receipt["sha256"] or not isinstance(raw, dict)
                or raw.get("results") != [] or raw.get("total_results") != 0
                or raw.get("retrieved_through", 0) != 0 or raw.get("upstream_called") is False
                or raw.get("status") not in {None, "success", "completed"}
                or raw.get("provider_status") not in {None, "success"}
                or raw.get("continuation_error")):
            raise ValueError("zero-result raw receipt changed bytes or contains a provider failure")
        count = raw.get("provider_calls_used", 1)
        if type(count) is not int or count < 1 or query.get("provider_calls_used") != count:
            raise ValueError("zero-result provider-call count differs from its raw receipt")
        calls += count
        query_paths.append(path)
    if (len(query_paths) != len(set(query_paths)) or set(query_paths) != provider_paths
            or len(by_path) != len(receipts) or attempt.get("provider_calls_accounted") != calls
            or attempt.get("provider_calls_used") != calls or result.get("provider_calls_used") != calls
            or round_state.get("provider_calls_used") != calls
            or attempt.get("provider_calls_unresolved", 0) != 0
            or attempt.get("completed_substantive_rounds") != 0
            or round_state.get("completed_substantive_rounds") != 0):
        raise ValueError("zero-result Search raw evidence or settled provider ledger is inconsistent")
    return {"task_key": task_key, "attempt_id": attempt["attempt_id"],
            "result_file": relative, "result_sha256": digest,
            "retrieval_artifacts": receipts, "provider_calls_used": calls}


def _close_no_candidates_round(state_path: Path, round_id: str, reason: str) -> dict[str, Any]:
    state = _read(state_path)
    _v7(state)
    round_state = state.get("rounds", {}).get(round_id)
    if not isinstance(round_state, dict):
        raise ValueError("no_candidates closure requires one registered Patent round")
    route_id = round_state.get("gap_route_id")
    transition_result: dict[str, Any] = {}

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        if current.get("rounds", {}).get(round_id) != round_state:
            raise ValueError("zero-result round changed before closure")
        receipt = _selected_no_candidates_receipt(state_path, current, round_id)
        goal = round_state["search_goal"]
        loop = current.get("search_loops", {}).get(goal)
        if not isinstance(loop, dict) or (loop.get("round_id") not in {None, round_id}
                and loop.get("status") not in {"completed", "failed", "blocked"}):
            raise ValueError("zero-result closure cannot replace another active Search loop")
        transition = None
        if route_id is not None:
            route = current.get("gap_source_routes", {}).get(route_id)
            targets = _validated_gap_source_targets(state_path, current, route_id, route, round_state)
            attempt = next(item for item in current["tasks"][receipt["task_key"]]["attempts"]
                           if item.get("attempt_id") == receipt["attempt_id"])
            if (attempt.get("role_io", {}).get("target_features") != targets
                    or attempt.get("role_io", {}).get("retrieval_target_feature_ids") != targets):
                raise ValueError("zero-result Search differs from the round's frozen gap targets")
            transition = GAP.prepare_source_transition(state_path, current, route_id, "patent", round_id, "completed", reason)
            transition_result.update(transition)
        ops = [
            {"op": "replace", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/status", "value": "completed"},
            {"op": "add", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/no_candidates_receipt", "value": receipt},
            {"op": "replace", "path": f"/search_loops/{STATE.json_pointer_token(goal)}", "value": {
                "status": "completed", "round_id": round_id,
                "termination_reason": "no_relevant_candidates", "coverage_complete": False,
            }},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "close_round", "round_id": round_id, "disposition": "no_candidates",
                "no_candidates_receipt": receipt, "reason": reason.strip(),
            }},
        ]
        if transition is not None:
            ops.extend([
                {"op": "replace", "path": f"/gap_source_routes/{STATE.json_pointer_token(route_id)}", "value": transition["route"]},
                {"op": "replace", "path": "/coverage_gap_exists", "value": transition["coverage_gap_exists"]},
                {"op": "replace", "path": "/search_work_pending", "value": transition["search_work_pending"]},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "advance_gap_route", "gap_route_id": route_id, "source": "patent", "round_id": round_id,
                    "outcome": transition["outcome"], "next_source": transition["next_source"],
                    "remaining_feature_ids": transition["route"]["remaining_feature_ids"], "reason": reason.strip(),
                }},
            ])
        return ops

    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {"status": "round_closed", "revision": revision, "round_id": round_id, "disposition": "no_candidates",
            **({"gap_route_outcome": transition_result["outcome"], "next_source": transition_result["next_source"]}
               if transition_result else {})}


def _close_paper_round(state_path: Path, payload: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """Close one selected Paper/PScreen round after its required queues settle."""
    if "source_status" in payload:
        if payload.get("source_status") != "failed":
            raise ValueError("close_paper_round source_status only supports explicit failed source closure")
        return _close_no_output_source_round(state_path, payload, reason, "paper")
    state = _read(state_path)
    _v7(state)
    round_id = payload.get("round_id")
    rounds = state.get("paper_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    if not isinstance(round_id, str) or not isinstance(round_state, dict) or round_state.get("source", "paper") != "paper":
        raise ValueError("close_paper_round requires one registered Paper round")
    if round_state.get("status") in {"completed", "a_confirmed"}:
        raise ValueError("Paper round is already closed")
    goal = round_state.get("search_goal")
    route_id = round_state.get("gap_route_id")
    route = state.get("gap_source_routes", {}).get(route_id) if isinstance(route_id, str) else None
    if isinstance(route_id, str) and (
        not isinstance(route, dict) or route.get("source_order") is None
        or route.get("source_progress", {}).get("paper") != "running"
    ):
        raise ValueError("Paper gap round is not the active source in its registered gap route")
    if goal not in {"novelty_search", "gap_search"}:
        raise ValueError("only novelty or gap Paper rounds can be closed by PScreen")
    paper_key = round_state.get("paper_task_key") or f"paper:{round_id}"
    pscreen_key = round_state.get("pscreen_task_key") or f"pscreen:{round_id}"
    if paper_key != f"paper:{round_id}" or pscreen_key != f"pscreen:{round_id}":
        raise ValueError("Paper round task pointers are not canonical")

    def selected_result(agent: str, task_key: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bytes]:
        task = state.get("tasks", {}).get(task_key)
        if not isinstance(task, dict) or task.get("agent") != agent or task.get("status") != "completed":
            raise ValueError(f"Paper round cannot close without completed {agent} task {task_key}")
        binding = V7._selected_task(state_path.parent, state, agent, task_key=task_key)
        attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == binding["attempt_id"]), None)
        if not isinstance(attempt, dict) or attempt.get("contract_version") != 7:
            raise ValueError(f"Paper round requires a selected v7 {agent} attempt")
        if agent in {"paper", "pscreen"} and (
            attempt.get("round_id", task.get("round_id")) != round_id
            or attempt.get("paper_round_id", task.get("paper_round_id")) != round_id
        ):
            raise ValueError(f"selected {agent} attempt belongs to another Paper round")
        _relative, output, digest = V7._regular_case_file(state_path.parent, binding["path"], f"selected {agent} result")
        if digest != attempt.get("result_sha256"):
            raise ValueError(f"selected {agent} result changed bytes")
        try:
            raw = output.read_bytes()
            result = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"selected {agent} result is not valid JSON") from exc
        if not isinstance(result, dict) or result.get("task_key") != task_key or result.get("attempt_id") != binding["attempt_id"]:
            raise ValueError(f"selected {agent} result identity differs from its state pointer")
        if agent in {"paper", "pscreen"} and result.get("round_id") != round_id:
            raise ValueError(f"selected {agent} result belongs to another Paper round")
        if agent == "compare":
            task_info = VALIDATOR.load_json(state_path.parent / "task_info.json", [])
            errors = []
            if not isinstance(task_info, dict):
                errors.append("selected Compare has no valid task_info")
            else:
                VALIDATOR.validate_selected_compare_chain(state_path.parent, state, task_info, errors)
        else:
            errors = _result_errors(state_path, state, task, attempt, raw)
        if errors:
            raise ValueError(f"selected {agent} result is not eligible: " + "; ".join(errors[:8]))
        V7.validate_frozen_io(state_path.parent, state, attempt)
        return task, attempt, result, raw

    paper_task, paper_attempt, paper_result, _paper_raw = selected_result("paper", paper_key)
    pscreen_task, pscreen_attempt, pscreen_result, _pscreen_raw = selected_result("pscreen", pscreen_key)
    if paper_result.get("status") != "completed" or paper_result.get("paper_search_goal") != goal:
        raise ValueError("selected Paper result is not a completed result for this search goal")
    if pscreen_result.get("paper_search_goal") != goal:
        raise ValueError("selected PScreen belongs to another Paper search goal")
    if pscreen_result.get("novelty_stop_blocker") is True:
        raise ValueError("selected PScreen reports a novelty stop blocker")
    coverage = pscreen_result.get("coverage_observations")
    if not isinstance(coverage, dict):
        raise ValueError("selected PScreen lacks coverage observations")
    if VALIDATOR.result_has_unavailable_evidence(pscreen_result):
        raise ValueError("selected PScreen leaves required evidence unavailable")
    residual_features: set[str] = set()
    source_target_features: list[str] | None = None
    if isinstance(route, dict):
        source_target_features = _validated_gap_source_targets(
            state_path, state, route_id, route, round_state,
        )
        paper_role_io = paper_attempt.get("role_io")
        if (not isinstance(paper_role_io, dict)
                or paper_role_io.get("target_features") != source_target_features
                or paper_attempt.get("target_features") != source_target_features):
            raise ValueError("selected Paper attempt differs from this round's frozen gap targets")
        residual_features = _gap_source_residual_features(
            pscreen_result, route, source_target_features,
        )
        if (goal == "gap_search" and not residual_features
                and (pscreen_result.get("re_search_needed") is not False
                     or pscreen_result.get("coverage_complete") is False)):
            raise ValueError("Paper gap source cannot advance without exact residual Feature IDs")
    else:
        for field in (
            "gap_features_for_search", "unsearched_essential_feature_ids",
            "ungrounded_covered_feature_ids", "narrowing_terms_required_by_all_accepted_queries",
        ):
            if coverage.get(field):
                raise ValueError(f"selected PScreen leaves {field} unresolved")
        if pscreen_result.get("re_search_needed") is not False or pscreen_result.get("coverage_complete") is False:
            raise ValueError("selected PScreen reports unresolved retrieval work")

    paper_bindings = [
        item for item in pscreen_attempt.get("selected_inputs", [])
        if isinstance(item, dict) and item.get("kind") == "paper" and item.get("task_key") == paper_key
    ]
    if (len(paper_bindings) != 1 or paper_bindings[0].get("attempt_id") != paper_task.get("selected_attempt")
            or paper_bindings[0].get("sha256") != paper_attempt.get("result_sha256")):
        raise ValueError("selected PScreen is not bound to this round's selected Paper result")

    required_queue = pscreen_result.get("need_fulltext")
    if not isinstance(required_queue, list):
        raise ValueError("selected PScreen need_fulltext queue is invalid")
    required_by_id: dict[str, Mapping[str, Any]] = {}
    for item in required_queue:
        if not isinstance(item, dict) or not isinstance(item.get("doc_id"), str) or not item["doc_id"]:
            raise ValueError("selected PScreen required fulltext item has no doc_id")
        if item["doc_id"] in required_by_id:
            raise ValueError("selected PScreen need_fulltext queue contains duplicate doc_id")
        required_by_id[item["doc_id"]] = item

    reviewed: list[str] = []
    documents = state.get("documents")
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, dict) else None
    pscreen_binding = V7._selected_task(state_path.parent, state, "pscreen", task_key=pscreen_key)

    def v7_document_for_queue(
        document_key: str, document: Mapping[str, Any], queue_item: Mapping[str, Any],
    ) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        """Join a v7 candidate Fetch to a PScreen item by its declared identity.

        PScreen may retain an external-catalog doc_id (for example NPL:...),
        while candidate_document uses the DOI or URL actually registered and
        fetched. The exact identifier recorded in both receipts is the join;
        neither a filename nor a guessed namespace alias is used.
        """
        candidate_id = document.get("source_candidate_id") or document_key
        candidate = candidates.get(candidate_id) if isinstance(candidates, dict) else None
        if not isinstance(candidate, dict) or candidate.get("source_round_id") != round_id:
            return None
        fetch_key = document.get("task_key")
        fetch_task = state.get("tasks", {}).get(fetch_key) if isinstance(fetch_key, str) else None
        if (not isinstance(fetch_task, dict) or fetch_task.get("agent") != "fetch"
                or not isinstance(fetch_task.get("selected_attempt"), str)
                or document.get("selected_f_attempt") != fetch_task.get("selected_attempt")):
            return None
        fetch_attempt = next((
            item for item in fetch_task.get("attempts", [])
            if isinstance(item, dict) and item.get("attempt_id") == fetch_task["selected_attempt"]
        ), None)
        if not isinstance(fetch_attempt, dict) or fetch_attempt.get("contract_version") != 7:
            return None
        source = fetch_attempt.get("source")
        if (not isinstance(source, dict) or source.get("provenance") != "retrieval"
                or source.get("source_candidate_id") != candidate_id
                or source.get("source_round_id") != round_id):
            return None
        selected_source = [
            item for item in fetch_attempt.get("selected_inputs", [])
            if isinstance(item, dict) and item.get("kind") == "pscreen"
            and item.get("task_key") == pscreen_key
        ]
        if (len(selected_source) != 1
                or selected_source[0].get("attempt_id") != pscreen_binding.get("attempt_id")
                or selected_source[0].get("path") != pscreen_binding.get("path")
                or selected_source[0].get("sha256") != pscreen_binding.get("sha256")):
            return None
        _task, _attempt, fetch_result, _raw = selected_result("fetch", fetch_key)
        identity = fetch_result.get("identity_check")
        observed = identity.get("observed_identity") if isinstance(identity, dict) else None
        if (fetch_result.get("status") != "success" or not isinstance(identity, dict)
                or identity.get("status") != "verified" or not isinstance(observed, dict)
                or observed.get("kind") != fetch_result.get("identity_kind")
                or not isinstance(observed.get("value"), str)
                or fetch_result.get("doc_id") != observed.get("value")):
            return None
        resolution = candidate.get("identity_resolution")
        resolved = resolution.get("resolved_identity") if isinstance(resolution, dict) else None
        if (not isinstance(resolution, dict) or resolution.get("status") != "verified"
                or not isinstance(resolved, dict)
                or not V7._same_retrieval_identity(
                    resolved.get("value"), observed.get("value"), observed.get("kind")
                )):
            return None
        declared_ids = [
            queue_item.get(field) for field in ("doc_id", "doi", "url", "source_url", "title")
            if isinstance(queue_item.get(field), str) and queue_item.get(field)
        ]
        if not any(
            V7._same_retrieval_identity(value, observed.get("value"), observed.get("kind"))
            for value in declared_ids
        ):
            return None
        return candidate_id, fetch_key, fetch_task, fetch_result, candidate

    for doc_id, queue_item in required_by_id.items():
        matches: list[tuple[str, dict[str, Any], tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]] | None]] = []
        if isinstance(documents, dict):
            for document_key, document in documents.items():
                if not isinstance(document_key, str) or not isinstance(document, dict):
                    continue
                v7_binding = v7_document_for_queue(document_key, document, queue_item)
                if document.get("doc_id") == doc_id or v7_binding is not None:
                    matches.append((document_key, document, v7_binding))
        if len(matches) != 1:
            raise ValueError(f"PScreen required fulltext queue needs exactly one registered document for {doc_id}")
        candidate_id, document, v7_binding = matches[0]
        fetch_key = document.get("task_key")
        fetch_task = state.get("tasks", {}).get(fetch_key) if isinstance(fetch_key, str) else None
        if (not isinstance(fetch_task, dict) or fetch_task.get("agent") != "fetch"
                or not isinstance(fetch_task.get("selected_attempt"), str)
                or document.get("selected_f_attempt") != fetch_task.get("selected_attempt")):
            raise ValueError(f"PScreen required fulltext queue has no selected Fetch for {doc_id}")
        if v7_binding is not None:
            _candidate_id, bound_fetch_key, _fetch_task, fetch_result, candidate = v7_binding
            if bound_fetch_key != fetch_key:
                raise ValueError(f"selected Fetch source candidate differs from required fulltext {doc_id}")
        else:
            _fetch_task, _fetch_attempt, fetch_result, _fetch_raw = selected_result("fetch", fetch_key)
            candidate = candidates.get(candidate_id) if isinstance(candidates, dict) else None
        if fetch_result.get("status") != "success":
            raise ValueError(f"selected Fetch is not successful for required fulltext {doc_id}")
        resolution = candidate.get("identity_resolution") if isinstance(candidate, dict) else None
        if (not isinstance(resolution, dict) or resolution.get("status") != "verified"
                or resolution.get("publication_date_status") not in {"verified", "not_applicable"}):
            raise ValueError(f"PScreen required fulltext identity/date is not verified for {doc_id}")
        compare_tasks = [
            (key, task) for key, task in state.get("tasks", {}).items()
            if isinstance(task, dict) and task.get("agent") == "compare"
            and task.get("source_fetch_task_key") == fetch_key
            and isinstance(task.get("selected_attempt"), str)
            and any(
                isinstance(item, dict) and item.get("attempt_id") == task.get("selected_attempt")
                and item.get("candidate_id") == candidate_id
                for item in task.get("attempts", [])
            )
        ]
        if len(compare_tasks) != 1:
            raise ValueError(f"PScreen required fulltext queue needs one selected Compare for {doc_id}")
        compare_key, _compare_task = compare_tasks[0]
        _compare_task, _compare_attempt, compare_result, _compare_raw = selected_result("compare", compare_key)
        if v7_binding is not None:
            fetch_identity = fetch_result.get("identity_check", {}).get("observed_identity", {})
            if not V7._same_retrieval_identity(
                compare_result.get("doc_id"), fetch_identity.get("value"), fetch_identity.get("kind")
            ):
                raise ValueError(f"selected Compare identity differs from required fulltext {doc_id}")
        elif compare_result.get("doc_id") != doc_id:
            raise ValueError(f"selected Compare identity differs from required fulltext {doc_id}")
        ext_id = queue_item.get("external_doc_id")
        if v7_binding is None and ext_id is not None and compare_result.get("external_doc_id") != ext_id:
            raise ValueError(f"selected Compare external identity differs from required fulltext {doc_id}")
        if compare_result.get("source_round_id") != round_id:
            raise ValueError(f"selected Compare is not bound to PScreen round {round_id}")
        reviewed.append(doc_id)

    route_id = round_state.get("gap_route_id")
    route = state.get("gap_source_routes", {}).get(route_id) if isinstance(route_id, str) else None
    if isinstance(route_id, str) and (not isinstance(route, dict) or route.get("source_progress", {}).get("paper") != "running"):
        raise ValueError("Paper gap round is not the active source in its registered gap route")

    loop = state.get("paper_search_loops", {}).get(goal)
    if not isinstance(loop, dict):
        raise ValueError("paper_search_loops does not contain this round's search goal")
    if loop.get("status") == "completed" and loop.get("round_id") not in {None, round_id}:
        raise ValueError("another Paper round already owns the completed search-loop pointer")

    round_token = STATE.json_pointer_token(round_id)
    goal_token = STATE.json_pointer_token(goal)
    route_token = STATE.json_pointer_token(route_id) if isinstance(route_id, str) else None
    decision = {
        "kind": "close_paper_round", "round_id": round_id, "reason": reason.strip(),
        "paper_task_key": paper_key, "pscreen_task_key": pscreen_key,
        "reviewed_fulltext_doc_ids": sorted(reviewed),
    }

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        if current.get("paper_rounds", {}).get(round_id) != round_state:
            raise ValueError("Paper round changed before closing")
        for task_key, selected_attempt in ((paper_key, paper_task["selected_attempt"]), (pscreen_key, pscreen_task["selected_attempt"])):
            fresh_task = current.get("tasks", {}).get(task_key)
            if not isinstance(fresh_task, dict) or fresh_task.get("selected_attempt") != selected_attempt:
                raise ValueError("selected Paper or PScreen task changed before closing")
        route_transition = None
        if route_id is not None:
            route_transition = GAP.prepare_source_transition(
                state_path, current, route_id, "paper", round_id, "completed", reason,
            )
            if residual_features and not residual_features <= set(route_transition["route"].get("remaining_feature_ids", [])):
                raise ValueError("selected Paper residual IDs conflict with selected Compare coverage")
        ops = [
            {"op": "replace", "path": f"/paper_rounds/{round_token}/status", "value": "completed"},
            {"op": "replace", "path": f"/paper_search_loops/{goal_token}", "value": {
                "status": "completed", "round_id": round_id,
                "termination_reason": "coverage_confirmed" if route_transition is None or not route_transition["route"].get("remaining_feature_ids") else "stagnation_with_incomplete_coverage",
                "coverage_complete": route_transition is None or not route_transition["route"].get("remaining_feature_ids"),
            }},
            {"op": "add", "path": "/coordination/decisions/-", "value": decision},
        ]
        if route_token is not None:
            assert route_transition is not None
            ops.extend([
                {"op": "replace", "path": f"/gap_source_routes/{route_token}", "value": route_transition["route"]},
                {"op": "replace", "path": "/coverage_gap_exists", "value": route_transition["coverage_gap_exists"]},
                {"op": "replace", "path": "/search_work_pending", "value": route_transition["search_work_pending"]},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "advance_gap_route", "gap_route_id": route_id,
                    "source": "paper", "round_id": round_id,
                    "outcome": route_transition["outcome"], "next_source": route_transition["next_source"],
                    "remaining_feature_ids": route_transition["route"]["remaining_feature_ids"],
                    "reason": reason.strip(),
                }},
            ])
        return ops

    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {
        "status": "round_closed", "revision": revision, "round_id": round_id,
        "reviewed_fulltext_doc_ids": sorted(reviewed),
    }


def _validate_failed_v7_result(
    state_path: Path, current: dict[str, Any], task: dict[str, Any],
    attempt: dict[str, Any], data: bytes, task_key: str, attempt_id: str,
    failure_code: str | None,
) -> dict[str, Any]:
    """Validate a role's official failure before either local or native ending."""
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("failed official result is not UTF-8 JSON") from exc
    if not isinstance(result, dict):
        raise ValueError("failed official result must be an object")
    if task.get("agent") == "paper":
        code = result.get("error", {}).get("code") if isinstance(result.get("error"), dict) else None
        if (result.get("status") != "failed_mcp_unavailable" or code != "failed_mcp_unavailable"
                or failure_code not in {None, code}):
            raise ValueError("failed Paper result must have status/error.code=failed_mcp_unavailable")
        round_id = attempt.get("paper_round_id")
        paper_round = current.get("paper_rounds", {}).get(round_id)
        if (not isinstance(paper_round, dict) or paper_round.get("paper_task_key") != task_key
                or result.get("round_id") != round_id
                or result.get("paper_search_goal") != paper_round.get("search_goal")
                or result.get("task_id") != current.get("task_id")
                or result.get("task_key") != task_key or result.get("attempt_id") != attempt_id):
            raise ValueError("failed Paper result differs from its registered task, round, or case")
        if (attempt.get("paper_call_ledger_version") != 1 or attempt.get("paper_call_capture_version") != 1
                or result.get("paper_call_ledger_version") != 1 or result.get("paper_call_capture_version") != 1
                or any(type(result.get(field)) is not int or result[field] != 0 for field in (
                    "candidate_count", "doi_present_count", "doi_missing_count"
                ))):
            raise ValueError("failed Paper result requires v7 capture and zero candidate counts")
        selected_inputs = attempt.get("selected_inputs")
        input_manifest = result.get("input_manifest")
        if (not isinstance(selected_inputs, list) or not isinstance(input_manifest, list)
                or [{"path": item.get("path"), "sha256": item.get("sha256")} for item in selected_inputs if isinstance(item, dict)] != input_manifest):
            raise ValueError("failed Paper input manifest differs from its frozen selected inputs")
        manifest = result.get("evidence_manifest")
        if not isinstance(manifest, list) or not manifest:
            raise ValueError("failed Paper result requires exact capture evidence")
        receipts: list[dict[str, str]] = []
        seen: set[str] = set()
        prefix = attempt.get("attempt_dir")
        if not isinstance(prefix, str):
            raise ValueError("failed Paper attempt directory is invalid")
        for item in manifest:
            if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
                raise ValueError("failed Paper evidence_manifest entries require path and sha256")
            relative, expected_sha = item["path"], item["sha256"]
            if (not isinstance(relative, str) or not relative.startswith(prefix + "/")
                    or relative in seen or not isinstance(expected_sha, str)):
                raise ValueError("failed Paper evidence must use unique attempt-local paths")
            _relative, _full, digest = V7._regular_case_file(state_path.parent, relative, "failed Paper evidence")
            if digest != expected_sha:
                raise ValueError("failed Paper evidence hash mismatch")
            seen.add(relative)
            receipts.append({"path": relative, "sha256": digest})
        artifact_paths = [item["path"] for item in receipts]
        if attempt.get("artifact_files") not in (None, [], artifact_paths):
            raise ValueError("failed Paper capture differs from registered artifacts")
        if attempt.get("paper_evidence_artifacts") not in (None, receipts):
            raise ValueError("failed Paper capture differs from registered receipts")
        checked_attempt = {**attempt, "artifact_files": artifact_paths}
        errors = _result_errors(state_path, current, task, checked_attempt, data)
        if errors:
            raise ValueError("failed Paper result rejected: " + "; ".join(errors[:8]))
        ledger_path = result.get("call_ledger", {}).get("result_file") if isinstance(result.get("call_ledger"), dict) else None
        if not isinstance(ledger_path, str):
            raise ValueError("failed Paper call ledger is missing")
        ledger_receipt = next((item for item in receipts if item["path"] == ledger_path), None)
        if ledger_receipt is None:
            raise ValueError("failed Paper call ledger lacks a capture receipt")
        ledger_snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, ledger_path, "failed Paper call ledger")
        if ledger_snapshot.digest != ledger_receipt["sha256"]:
            raise ValueError("failed Paper call ledger changed bytes")
        ledger = json.loads(ledger_snapshot.data.decode("utf-8"))
        if ledger.get("entries") != [] or any(value != 0 for value in result.get("api_calls", {}).values()):
            raise ValueError("failed Paper MCP-unavailable result must prove zero calls")
        return {"paper_evidence_artifacts": receipts, "provider_calls_used": 0}
    if result.get("status") != "failed":
        raise ValueError("official result must be failed")
    if task.get("agent") == "search" and task.get("search_source") in {"web", "web_search"}:
        code = result.get("outcome")
        if not isinstance(code, str) or not code or (failure_code is not None and code != failure_code):
            raise ValueError("failed WebSearch outcome must match the recorded failure_code")
        if result.get("provider_status") != "error":
            raise ValueError("failed WebSearch provider_status must be error")
        errors = _web_adapter().validate_result(state_path.parent, current, task, attempt, result)
        if errors:
            raise ValueError("failed WebSearch result rejected: " + "; ".join(errors[:8]))
        return {}
    if task.get("agent") != "fetch":
        raise ValueError("official failed result is unsupported for this business role")
    code = result.get("error_code")
    if not isinstance(code, str) or not code or (failure_code is not None and code != failure_code):
        raise ValueError("failed Fetch result must match the recorded failure_code")
    errors: list[str] = []
    VALIDATOR.validate_fetch_attempt(
        state_path.parent, state_path.parent / attempt["attempt_dir"],
        state_path.parent / attempt["output_file"],
        task_key, attempt_id, attempt, result, errors, current,
    )
    if errors:
        raise ValueError("failed Fetch result rejected: " + "; ".join(errors[:8]))
    BUDGET.verified_fetch_calls(result)
    return {}


def intervene(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    kind = payload.get("kind")
    reason = payload.get("reason")
    if kind == "bind_runtime":
        task_key, attempt_id, runtime_task_id = payload.get("task_key"), payload.get("attempt_id"), payload.get("runtime_task_id")
        if not all(isinstance(value, str) and value for value in (task_key, attempt_id, runtime_task_id)):
            raise ValueError("bind_runtime requires task_key, attempt_id, and real runtime_task_id")
        state = _read(state_path)
        revision = STATE.bind_runtime_task(state_path, state["revision"], task_key, attempt_id, runtime_task_id)
        current = _read(state_path)
        task = current["tasks"][task_key]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == attempt_id)
        receipt: dict[str, Any] = {"status": "bound", "revision": revision, "runtime_generation": attempt["runtime_generation"]}
        if task["agent"] in JSON_PREFLIGHT_ROLES:
            init = RESULT._init(state_path.parent, task_key, attempt_id)
            receipt.update({"draft_file": init["draft_file"], "template_id": init["template_id"]})
        return receipt
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("intervention requires a recorded reason")
    if kind == "open_web_round":
        return _web_adapter().open_round(state_path, payload)
    if kind == "record_web_artifacts":
        return _web_adapter().register_raw_receipts(state_path, payload)
    if kind == "close_web_round":
        return _web_adapter().close_round(state_path, payload)
    if kind == "deliver_report":
        task_key = payload.get("task_key", "report")
        state = _read(state_path)
        task = state.get("tasks", {}).get(task_key)
        selected_id = task.get("selected_attempt") if isinstance(task, dict) else None
        if not isinstance(selected_id, str):
            raise ValueError("deliver_report requires a selected Report attempt")
        return _deliver_selected_report(state_path, task_key, selected_id)
    if kind == "register_gap_route":
        state = _read(state_path)
        _v7(state)
        route_id, source_file = payload.get("gap_route_id"), payload.get("source_result_file")
        supersedes_id = payload.get("supersedes_route_id")
        if not isinstance(route_id, str) or SAFE_TASK_RE.fullmatch(route_id) is None or not isinstance(source_file, str):
            raise ValueError("gap route needs a safe gap_route_id and exact selected source_result_file")
        if supersedes_id is not None and (
            not isinstance(supersedes_id, str) or SAFE_TASK_RE.fullmatch(supersedes_id) is None
            or supersedes_id == route_id
        ):
            raise ValueError("supersedes_route_id must identify a different registered route")
        if route_id in state.get("gap_source_routes", {}):
            raise ValueError("gap route ID is already registered")
        selected_sources = []
        for key, task in state.get("tasks", {}).items():
            if not isinstance(task, dict) or task.get("agent") not in {"screen", "pscreen", "compare"} or not isinstance(task.get("selected_attempt"), str):
                continue
            selected_attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == task["selected_attempt"]), None)
            if isinstance(selected_attempt, dict) and selected_attempt.get("output_file") == source_file:
                selected_sources.append((key, selected_attempt))
        if len(selected_sources) != 1:
            raise ValueError("gap source must be exactly one selected Screen/PScreen/Compare result")
        source_key, source_attempt = selected_sources[0]
        source_task = state.get("tasks", {}).get(source_key)
        source_agent = source_task.get("agent") if isinstance(source_task, dict) else None
        _path, full, digest = V7._regular_case_file(state_path.parent, source_file, "selected gap source")
        if digest != source_attempt.get("result_sha256"):
            raise ValueError("selected gap source changed bytes")
        source_result = json.loads(full.read_text(encoding="utf-8"))
        if not isinstance(source_result, dict):
            raise ValueError("selected gap source result must be a JSON object")
        compare_origin = source_agent == "compare"
        compare_evidence: dict[str, Any] | None = None
        if compare_origin:
            if "target_feature_ids" not in payload:
                raise ValueError("Compare gap route requires explicit target_feature_ids selected by the coordinator")
            if source_attempt.get("contract_version") != 7:
                raise ValueError("Compare gap route requires a selected contract-7 Compare with frozen inputs")
            compare_source = source_result.get("source")
            if not isinstance(compare_source, dict):
                raise ValueError("selected Compare gap source lacks its registered candidate provenance")
            compare_evidence = {
                "evidence_kind": "compare_feature_selection",
                "task_key": source_key,
                "attempt_id": source_attempt["attempt_id"],
                "result_file": source_file,
                "result_sha256": digest,
                "source_round_id": compare_source.get("source_round_id"),
                "selected_feature_ids": payload.get("target_feature_ids"),
            }
            gap_features: set[str] = set()
        else:
            if not VALIDATOR.result_has_explicit_gap(source_result):
                raise ValueError("selected source result does not record an explicit coverage gap")
            observations = source_result.get("coverage_observations")
            gap_features = set(source_result.get("gap_features_for_search", [])) if isinstance(source_result.get("gap_features_for_search"), list) else set()
            if isinstance(observations, dict):
                for field in ("gap_features_for_search", "unsearched_essential_feature_ids"):
                    values = observations.get(field)
                    if isinstance(values, list):
                        gap_features.update(values)
        feature_task = state.get("tasks", {}).get("feature")
        feature_attempt = next((item for item in feature_task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == feature_task.get("selected_attempt")), None) if isinstance(feature_task, dict) else None
        if not isinstance(feature_attempt, dict):
            raise ValueError("gap route needs one selected claim-only Feature")
        _feature_path, feature_file, feature_sha = V7._regular_case_file(state_path.parent, feature_attempt.get("output_file"), "selected Feature")
        if feature_sha != feature_attempt.get("result_sha256"):
            raise ValueError("selected Feature changed bytes")
        feature = json.loads(feature_file.read_text(encoding="utf-8"))
        feature_ids = {item.get("id") for item in feature.get("atomic_features", []) if isinstance(item, dict)}
        targets = payload.get("target_feature_ids", sorted(gap_features))
        if (not isinstance(targets, list) or not targets
                or any(not isinstance(item, str) for item in targets)
                or len(set(targets)) != len(targets)
                or any(item not in feature_ids for item in targets)):
            raise ValueError("gap route targets must be unique selected Feature IDs")
        if compare_origin:
            assert compare_evidence is not None
            predecessor = state.get("gap_source_routes", {}).get(supersedes_id) if supersedes_id is not None else None
            predecessor_targets = predecessor.get("target_feature_ids") if isinstance(predecessor, dict) else None
            old_target_ids = set(predecessor_targets) if isinstance(predecessor_targets, list) and all(isinstance(item, str) for item in predecessor_targets) else None
            rows = source_result.get("feature_matrix")
            current_status = {
                item.get("feature_id"): item.get("match_status")
                for item in rows if isinstance(item, dict)
            } if isinstance(rows, list) else {}
            resolved_ids = sorted(item for item in targets if current_status.get(item) in {"full", "equivalent"})
            if supersedes_id is not None and resolved_ids:
                compare_evidence["evidence_kind"] = "compare_route_revalidation"
                compare_evidence["resolved_feature_ids"] = resolved_ids
                compare_evidence["unresolved_feature_ids"] = sorted(set(targets) - set(resolved_ids))
            compare_errors: list[str] = []
            selected_compare_targets = GAP._compare_feature_selection_features(
                state_path.parent, state, compare_evidence, targets, compare_errors,
                predecessor_targets=old_target_ids,
            )
            if compare_errors or selected_compare_targets != set(targets):
                details = "; ".join(compare_errors[:5]) or "selected Compare targets are not eligible"
                raise ValueError("selected Compare cannot source this gap route: " + details)
            gap_features = selected_compare_targets
        elif any(item not in gap_features for item in targets):
            raise ValueError("gap route targets must be exposed by the selected source's explicit gap")
        confidence = payload.get("confidence", "low")
        reason_codes = payload.get("reason_codes", ["mixed_or_uncertain_default"])
        if confidence not in VALIDATOR.GAP_ROUTE_CONFIDENCE or not isinstance(reason_codes, list) or not reason_codes or any(item not in VALIDATOR.GAP_ROUTE_REASONS for item in reason_codes):
            raise ValueError("gap route confidence/reason_codes are invalid")
        defaults = state["coordination"].get("policy", {}).get("defaults", {})
        order = defaults.get("source_order", ["patent", "paper", "web"])
        if not isinstance(order, list) or len(order) != 3 or set(order) != {"patent", "paper", "web"}:
            raise ValueError("gap source order is invalid")
        source_order = list(order)
        priority = state.get("search_source_priority")
        decisions = state.get("coordination", {}).get("decisions", [])
        explicit_order = (
            source_order != ["patent", "paper", "web"]
            or any(
                isinstance(item, dict) and item.get("kind") == "adjust_default"
                and item.get("field") == "source_order"
                for item in decisions
            )
        )
        if isinstance(priority, dict) and priority.get("status") == "resolved" and not explicit_order:
            ranked = [priority.get("preferred"), priority.get("fallback")]
            if set(ranked) != {"patent", "paper"}:
                raise ValueError("resolved search source priority is invalid")
            web_index = source_order.index("web")
            source_order = list(ranked)
            source_order.insert(web_index, "web")
        ranked = [item for item in source_order if item in {"patent", "paper"}]
        preferred, fallback = ranked
        source_evidence = {
            "task_key": source_key, "attempt_id": source_attempt["attempt_id"],
            "result_file": source_file, "result_sha256": digest,
        }
        if compare_evidence is not None:
            source_evidence.update(compare_evidence)
        revalidated_ids = compare_evidence.get("resolved_feature_ids", []) if compare_evidence is not None else []
        route_basis = {
            "target_feature_ids": list(targets),
            "source_files": [source_file], "preferred": preferred, "fallback": fallback,
            "source_order": source_order, "remaining_feature_ids": sorted(set(targets) - set(revalidated_ids)),
            "source_evidence": [source_evidence],
            "coverage_witnesses": [],
            "confidence": confidence, "reason_codes": list(reason_codes),
            "origin_gap_feature_ids": sorted(gap_features),
        }
        if supersedes_id is not None:
            route_basis["supersedes_route_id"] = supersedes_id
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            routes = current.get("gap_source_routes")
            if not isinstance(routes, dict) or route_id in routes:
                raise ValueError("gap route changed before registration")
            current_task = current.get("tasks", {}).get(source_key)
            current_attempt = next((
                item for item in current_task.get("attempts", [])
                if isinstance(item, dict) and item.get("attempt_id") == source_attempt["attempt_id"]
            ), None) if isinstance(current_task, dict) else None
            if (not isinstance(current_attempt, dict)
                    or current_task.get("selected_attempt") != source_attempt["attempt_id"]
                    or current_attempt.get("output_file") != source_file
                    or current_attempt.get("result_sha256") != digest
                    or V7._regular_case_file(state_path.parent, source_file, "selected gap source")[2] != digest):
                raise ValueError("gap source changed before registration")
            if current_attempt.get("contract_version") == 7:
                V7.validate_frozen_io(state_path.parent, current, current_attempt)
            retired_route: dict[str, Any] | None = None
            current_old_targets: set[str] | None = None
            if supersedes_id is not None:
                predecessor = routes.get(supersedes_id)
                if (not isinstance(predecessor, dict)
                        or predecessor.get("status") not in {"running", "resolved", "completed"}
                        or not isinstance(predecessor.get("source_order"), list)
                        or predecessor.get("superseded_by_route_id") is not None):
                    raise ValueError("supersession requires the current unsuperseded contract-7 route")
                old_targets = predecessor.get("target_feature_ids")
                if (not isinstance(old_targets, list) or any(not isinstance(item, str) for item in old_targets)
                        or not set(old_targets) <= set(targets)):
                    raise ValueError("replacement route must retain every predecessor target Feature ID")
                current_old_targets = set(old_targets)
                link_errors: list[str] = []
                GAP.validate_supersession_links(current, link_errors)
                if link_errors:
                    raise ValueError("predecessor supersession history is invalid: " + "; ".join(link_errors[:4]))
                retired_route = {**predecessor, "status": "superseded",
                                 "status_before_superseded": predecessor["status"],
                                 "superseded_by_route_id": route_id,
                                 "supersession_reason": reason.strip(),
                                 "archived_source_receipts": GAP.capture_archived_source_receipts(
                                     state_path.parent, current, supersedes_id,
                                 )}
                archive_errors: list[str] = []
                GAP.validate_route_state(state_path.parent, current, supersedes_id, retired_route, archive_errors)
                if archive_errors:
                    raise ValueError("predecessor route has invalid historical evidence: " + "; ".join(archive_errors[:4]))
                predecessor_rounds: set[str] = set()
                predecessor_tasks: set[str] = set()
                for origin in predecessor.get("source_evidence", []):
                    if isinstance(origin, dict) and isinstance(origin.get("task_key"), str):
                        predecessor_tasks.add(origin["task_key"])
                for witness in predecessor.get("coverage_witnesses", []):
                    if not isinstance(witness, dict):
                        continue
                    for receipt in witness.get("selected_evidence", []):
                        if isinstance(receipt, dict) and isinstance(receipt.get("task_key"), str):
                            predecessor_tasks.add(receipt["task_key"])
                for field in ("rounds", "paper_rounds", "web_search_rounds"):
                    table = current.get(field)
                    if not isinstance(table, dict):
                        continue
                    for old_round_id, old_round in table.items():
                        if not isinstance(old_round, dict) or old_round.get("gap_route_id") != supersedes_id:
                            continue
                        predecessor_rounds.add(old_round_id)
                        source = old_round.get("source")
                        if source in {"patent", "paper", "web"}:
                            predecessor_tasks.update(key for _role, key in GAP._round_task_specs(source, old_round))
                        if old_round.get("status") in {"registered", "running"}:
                            raise ValueError("predecessor route still has an active source round")
                        if source in {"patent", "paper", "web"} and GAP._pending_route_obligations(
                            current, supersedes_id, source, old_round_id,
                        ):
                            raise ValueError("predecessor route still has required Fetch/Compare obligations")
                for field in ("search_loops", "paper_search_loops", "web_search_loops"):
                    loops = current.get(field)
                    if isinstance(loops, dict) and any(
                        isinstance(loop, dict) and loop.get("round_id") in predecessor_rounds
                        and loop.get("status") in {"registered", "running"}
                        for loop in loops.values()
                    ):
                        raise ValueError("predecessor route still has an active source loop")
                candidates = current.get("coordination", {}).get("candidates", {})
                for task_key, task in current.get("tasks", {}).items():
                    if not isinstance(task_key, str) or not isinstance(task, dict):
                        continue
                    attempts = task.get("attempts")
                    attempt_rows = attempts if isinstance(attempts, list) else []
                    source = task.get("source")
                    round_ids = {task.get("round_id"), task.get("source_round_id")}
                    if isinstance(source, dict):
                        round_ids.add(source.get("source_round_id"))
                    for attempt in attempt_rows:
                        if not isinstance(attempt, dict):
                            continue
                        attempt_source = attempt.get("source")
                        round_ids.update((attempt.get("round_id"), attempt.get("source_round_id")))
                        if isinstance(attempt_source, dict):
                            round_ids.add(attempt_source.get("source_round_id"))
                        candidate = candidates.get(attempt.get("candidate_id")) if isinstance(candidates, dict) else None
                        if isinstance(candidate, dict):
                            round_ids.add(candidate.get("source_round_id"))
                    if round_ids & predecessor_rounds:
                        predecessor_tasks.add(task_key)
                if any(
                    isinstance(marker, dict) and (
                        marker.get("round_id") in predecessor_rounds
                        or marker.get("task_key") in predecessor_tasks
                    ) for marker in current.get("running_tasks", [])
                ):
                    raise ValueError("predecessor route still has a running task marker")
                for task_key in predecessor_tasks:
                    task = current.get("tasks", {}).get(task_key)
                    if (isinstance(task, dict) and isinstance(task.get("attempts"), list)
                            and any(isinstance(attempt, dict) and attempt.get("status") == "running"
                                    for attempt in task["attempts"])):
                        raise ValueError("predecessor route still has an active task attempt")
            if compare_evidence is not None:
                current_compare_errors: list[str] = []
                current_features = GAP._compare_feature_selection_features(
                    state_path.parent, current, compare_evidence, targets,
                    current_compare_errors, predecessor_targets=current_old_targets,
                )
                if current_compare_errors or current_features != set(targets):
                    raise ValueError("selected Compare changed before gap route registration: " + "; ".join(current_compare_errors[:4]))
            files = current.get("search_gap_source_files", [])
            if not isinstance(files, list):
                raise ValueError("search gap source files are invalid")
            source_progress = {item: "not_started" for item in ("patent", "paper", "web")}
            source_skip_reasons: dict[str, str] = {}
            policy_block: dict[str, str] | None = None
            next_source: str | None = None
            if len(revalidated_ids) == len(targets):
                source_progress = {item: "not_needed" for item in ("patent", "paper", "web")}
                route_status = "completed"
                completion_reason = "covered_by_compare_revalidation"
            else:
                for candidate_source in source_order:
                    block_reason = GAP._next_source_block(current, candidate_source)
                    if block_reason is None:
                        next_source = candidate_source
                        source_progress[candidate_source] = "running"
                        break
                    source_progress[candidate_source] = "blocked"
                    if block_reason == f"user hard policy forbids {candidate_source}":
                        source_skip_reasons[candidate_source] = block_reason
                        continue
                    policy_block = {"source": candidate_source, "reason": block_reason}
                    break
                route_status = "running" if next_source is not None or policy_block is not None else "completed"
                completion_reason = None if route_status == "running" else "all_sources_terminated"
            route = {
                **route_basis, "status": route_status,
                "source_progress": source_progress,
                "completion_reason": completion_reason,
            }
            if source_skip_reasons:
                route["source_skip_reasons"] = source_skip_reasons
            if policy_block is not None:
                route["policy_block"] = policy_block
            updated_files = list(dict.fromkeys([*files, source_file]))
            projected_routes = {**routes, route_id: route}
            if retired_route is not None:
                projected_routes[supersedes_id] = retired_route
            decision = {
                "kind": "register_gap_route", "gap_route_id": route_id,
                "source_task_key": source_key, "source_attempt_id": source_attempt["attempt_id"],
                "source_result_file": source_file, "source_result_sha256": digest,
                "source_order": list(source_order), "target_feature_ids": list(targets),
                **({"supersedes_route_id": supersedes_id} if supersedes_id is not None else {}),
                **({"resolved_feature_ids": list(revalidated_ids),
                    "unresolved_feature_ids": list(compare_evidence["unresolved_feature_ids"])}
                   if compare_evidence is not None and compare_evidence.get("evidence_kind") == "compare_route_revalidation" else {}),
                "initial_source": next_source, "policy_block": policy_block,
                "reason": reason.strip(),
            }
            projected = {**current, "gap_source_routes": projected_routes,
                         "search_gap_source_files": updated_files,
                         "coordination": {**current["coordination"],
                                          "decisions": [*current["coordination"]["decisions"], decision]}}
            coverage_gap, search_pending = GAP._all_route_flags(projected, state_path.parent)
            ops = [
                *([{"op": "replace", "path": f"/gap_source_routes/{STATE.json_pointer_token(supersedes_id)}", "value": retired_route}]
                  if retired_route is not None else []),
                {"op": "add", "path": f"/gap_source_routes/{STATE.json_pointer_token(route_id)}", "value": route},
                {"op": "replace", "path": "/search_gap_source_files", "value": updated_files},
                {"op": "replace", "path": "/coverage_gap_exists", "value": coverage_gap},
                {"op": "replace", "path": "/search_work_pending", "value": search_pending},
                {"op": "add", "path": "/coordination/decisions/-", "value": decision},
            ]
            if isinstance(priority, dict) and priority.get("status") == "pending":
                ops.append({"op": "replace", "path": "/search_source_priority", "value": {
                    "status": "resolved", "preferred": preferred, "fallback": fallback,
                    "basis": reason.strip(),
                }})
            return ops
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "gap_route_registered", "revision": revision, "gap_route_id": route_id, "target_feature_ids": targets}
    if kind == "open_round":
        source, goal, round_id = payload.get("source"), payload.get("search_goal"), payload.get("round_id")
        if source not in {"patent", "paper"} or goal not in {"novelty_search", "gap_search", "common_knowledge_evidence"}:
            raise ValueError("open_round source/search_goal is invalid")
        if source == "paper" and goal == "common_knowledge_evidence":
            raise ValueError("Paper common_knowledge_evidence rounds are not supported; use a supported source/goal")
        if not isinstance(round_id, str) or SAFE_TASK_RE.fullmatch(round_id) is None:
            raise ValueError("open_round requires a safe round_id")
        state = _read(state_path)
        _v7(state)
        hard = state["coordination"].get("policy", {}).get("hard", {})
        if hard.get("stop") or source in hard.get("forbidden_sources", []):
            raise ValueError("user hard policy blocks this source round")
        bucket = "paper_rounds" if source == "paper" else "rounds"
        defaults = state["coordination"]["policy"].get("defaults", {})
        round_limit = defaults.get("round_limit", 3)
        if type(round_limit) is not int or round_limit < 1:
            raise ValueError("registered round limit is invalid")
        existing_count = sum(
            1 for item in state.get(bucket, {}).values()
            if isinstance(item, dict) and item.get("source") == source and item.get("search_goal") == goal
        )
        if existing_count >= round_limit:
            raise ValueError("source/goal round limit reached; adjust_default with a reason before opening another")
        source_order = defaults.get("source_order", ["patent", "paper", "web"])
        if not isinstance(source_order, list) or set(source_order) != {"patent", "paper", "web"} or len(source_order) != 3:
            raise ValueError("registered source order is invalid")
        marker = payload.get("retrieval_contract_version", 4 if source == "patent" and goal == "gap_search" else 2)
        if type(marker) is not int or marker not in {2, 3, 4}:
            raise ValueError("round retrieval_contract_version is invalid")
        record = {
            "round_id": round_id, "source": source, "search_goal": goal, "status": "registered",
            "retrieval_contract_version": marker,
            "search_task_key": f"search:{round_id}" if source != "paper" else None,
            "screen_task_key": f"screen:{round_id}" if source != "paper" else None,
            "paper_task_key": f"paper:{round_id}" if source == "paper" else None,
            "pscreen_task_key": f"pscreen:{round_id}" if source == "paper" else None,
            "provider_calls_used": 0, "attempts_used": 0, "completed_substantive_rounds": 0,
            "source_order": list(source_order), "source_priority_index": source_order.index(source),
        }
        if source == "patent":
            record["epo_candidate_policy"] = BATCH.POLICY
            record["screen_task_key"] = None
        if goal == "gap_search":
            route_id = payload.get("gap_route_id")
            route = state.get("gap_source_routes", {}).get(route_id)
            if not isinstance(route_id, str) or not isinstance(route, dict) or route.get("status") not in {"resolved", "running"}:
                raise ValueError("gap Search requires a registered evidence-bound gap route")
            route_order = route.get("source_order")
            if (not isinstance(route_order, list) or len(route_order) != 3
                    or set(route_order) != {"patent", "paper", "web"}):
                raise ValueError("gap route has no frozen source_order")
            source_progress = route.get("source_progress", {})
            resume_policy_block = (
                isinstance(source_progress, dict) and source_progress.get(source) == "blocked"
                and isinstance(route.get("policy_block"), dict) and route["policy_block"].get("source") == source
                and GAP._next_source_block(state, source) is None
            )
            if source_progress.get(source) != "running" and not resume_policy_block:
                raise ValueError("gap route has not authorized this source")
            if any(source_progress.get(prior) not in {"completed", "failed", "blocked", "not_needed"}
                   for prior in route_order[:route_order.index(source)]):
                raise ValueError("gap route source is not next in its frozen source_order")
            record["source_order"] = list(route_order)
            record["source_priority_index"] = route_order.index(source)
            if source == "patent" and state.get("current_patent_gap_round_id") is not None:
                prior_gap_id = state["current_patent_gap_round_id"]
                prior_gap = state.get("rounds", {}).get(prior_gap_id)
                if isinstance(prior_gap, dict) and prior_gap.get("status") not in {"completed", "failed", "abandoned"}:
                    raise ValueError("prior patent gap round is still active")
            selected_compares = [
                (key, item) for key, item in state.get("tasks", {}).items()
                if isinstance(item, dict) and item.get("agent") == "compare" and item.get("selected_attempt")
            ]
            base_docs: list[str] = []
            prior_results: list[str] = []
            for key, item in selected_compares:
                selected_id = item["selected_attempt"]
                selected_attempt = next((entry for entry in item.get("attempts", []) if isinstance(entry, dict) and entry.get("attempt_id") == selected_id), None)
                if not isinstance(selected_attempt, dict):
                    raise ValueError("selected gap Compare attempt is missing")
                _path, full, digest = V7._regular_case_file(state_path.parent, selected_attempt.get("output_file"), "gap selected Compare")
                if digest != selected_attempt.get("result_sha256"):
                    raise ValueError("selected gap Compare changed bytes")
                compared = json.loads(full.read_text(encoding="utf-8"))
                if isinstance(compared.get("doc_id"), str):
                    base_docs.append(compared["doc_id"])
                prior_results.append(selected_attempt["output_file"])
            targets = _validated_gap_source_targets(state_path, state, route_id, route)
            record.update({
                "gap_route_id": route_id, "target_features": list(targets),
                "retrieval_target_feature_ids": list(targets),
                "base_docs": sorted(set(base_docs)),
                "exclude_doc_ids": sorted(set(base_docs)),
                "search_focus": reason.strip(),
                "previous_a_result_files": prior_results,
                "previous_a_confirmation": {"status": "confirmed", "result_files": prior_results},
            })
        ranked_review_sources = [item for item in source_order if item in {"patent", "paper"}]
        preferred, fallback = ranked_review_sources
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            if round_id in current.get(bucket, {}):
                raise ValueError("round_id is already registered")
            decision = {
                "kind": "open_round", "round_id": round_id, "source": source,
                "search_goal": goal, "reason": reason.strip(),
            }
            ops = [
                {"op": "add", "path": f"/{bucket}/{STATE.json_pointer_token(round_id)}", "value": record},
                {"op": "add", "path": "/coordination/decisions/-", "value": decision},
            ]
            if goal == "gap_search" and resume_policy_block:
                fresh_route = current.get("gap_source_routes", {}).get(route_id)
                if fresh_route != route:
                    raise ValueError("gap route changed before policy-block resume")
                resumed_route = dict(fresh_route)
                resumed_progress = dict(resumed_route.get("source_progress", {}))
                resumed_progress[source] = "running"
                resumed_route["source_progress"] = resumed_progress
                resumed_route.pop("policy_block", None)
                route_token = STATE.json_pointer_token(route_id)
                ops.append({"op": "replace", "path": f"/gap_source_routes/{route_token}", "value": resumed_route})
                ops.append({"op": "replace", "path": "/search_work_pending", "value": True})
            priority = current.get("search_source_priority")
            if isinstance(priority, dict) and priority.get("status") == "pending":
                ops.append({"op": "replace", "path": "/search_source_priority", "value": {
                    "status": "resolved", "preferred": preferred, "fallback": fallback,
                    "basis": reason.strip(),
                }})
            elif not isinstance(priority, dict) or priority.get("status") != "resolved":
                raise ValueError("search source priority has an invalid state")
            if goal == "gap_search" and source == "patent":
                pointer_op = "replace" if "current_patent_gap_round_id" in current else "add"
                ops.append({"op": pointer_op, "path": "/current_patent_gap_round_id", "value": round_id})
            return ops
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "round_opened", "revision": revision, "round_id": round_id, "source": source}
    if kind == "plan_screen_batches":
        round_id = payload.get("round_id")
        if not isinstance(round_id, str):
            raise ValueError("plan_screen_batches requires round_id")
        state = _read(state_path)
        _v7(state)
        round_state = state.get("rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("source") != "patent" or round_state.get("epo_candidate_policy") != BATCH.POLICY:
            raise ValueError("Screen planning requires a registered patent candidate round")
        if "screen_task_keys" in round_state:
            raise ValueError("Screen batches are already planned")
        try:
            plan = BATCH.prepare(state_path.parent, "", "", plan=True, round_id=round_id, state_override=state)
        except BATCH.BatchError as exc:
            raise ValueError(f"selected Search cannot be planned for Screen: {exc}") from exc
        count = plan["batch_count"]
        keys = [f"screen:{round_id}" if count == 1 else f"screen:{round_id}:batch_{i:02d}" for i in range(1, count + 1)]
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            active = current.get("rounds", {}).get(round_id)
            if not isinstance(active, dict) or "screen_task_keys" in active:
                raise ValueError("Screen planning state changed")
            return [
                {"op": "add", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/screen_task_keys", "value": keys},
                {"op": "replace", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/screen_task_key", "value": keys[0] if count == 1 else None},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "plan_screen_batches", "round_id": round_id, "reason": reason.strip(),
                    "search_task_key": plan["search_task_key"], "search_attempt_id": plan["search_attempt_id"],
                    "candidate_count": plan["candidate_count"], "screen_task_keys": keys,
                }},
            ]
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "screen_batches_planned", "revision": revision, "round_id": round_id, "screen_task_keys": keys, **plan}
    if kind == "record_retrieval_artifacts":
        state = _read(state_path)
        _v7(state)
        task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
        entries = payload.get("artifacts")
        if not isinstance(task_key, str) or not isinstance(attempt_id, str) or not isinstance(entries, list) or not entries:
            raise ValueError("record_retrieval_artifacts needs task_key, attempt_id, and nonempty artifacts")
        task = state.get("tasks", {}).get(task_key)
        attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None) if isinstance(task, dict) else None
        if not isinstance(task, dict) or task.get("agent") != "search" or not isinstance(attempt, dict) or attempt.get("contract_version") != 7 or attempt.get("status") != "running":
            raise ValueError("raw retrieval registration requires one running v7 Search attempt")
        round_id = task.get("round_id")
        round_state = state.get("rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("search_task_key") != task_key or round_state.get("source") != "patent":
            raise ValueError("Search raw evidence is not bound to a patent round")
        attempt_dir = attempt.get("attempt_dir")
        if not isinstance(attempt_dir, str):
            raise ValueError("Search attempt directory is invalid")
        prior = attempt.get("retrieval_artifacts", [])
        if not isinstance(prior, list) or attempt.get("artifact_files") != [item.get("path") for item in prior if isinstance(item, dict)]:
            raise ValueError("Search existing raw registration is inconsistent")
        combined = list(prior)
        seen_paths = {item.get("path") for item in prior if isinstance(item, dict)}
        provider_calls = 0
        substantive = False
        for item in [*prior, *entries]:
            if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
                raise ValueError("raw artifact needs exact path and sha256")
            relative = item["path"]
            if not isinstance(relative, str) or not relative.startswith(attempt_dir + "/evidence/") or not relative.endswith(".json"):
                raise ValueError("raw artifact must be current Search attempt evidence JSON")
            _relative, full, digest = V7._regular_case_file(state_path.parent, relative, "Search raw artifact")
            if digest != item["sha256"]:
                raise ValueError("raw artifact bytes differ from supplied SHA-256")
            raw = json.loads(full.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("raw artifact must be a JSON object")
            if GAP.is_local_retrieval_diagnostic(raw):
                continue
            request = raw.get("request")
            if (raw.get("evidence_schema_version") != 3 or raw.get("provider") != "epo"
                    or raw.get("tool") != "search_patents" or not isinstance(request, dict)
                    or request.get("output_path") != str(full) or not isinstance(raw.get("query_id"), str)
                    or not isinstance(raw.get("results"), list)):
                raise ValueError("raw EPO artifact identity or request binding is invalid")
            calls = raw.get("provider_calls_used", 1)
            if type(calls) is not int or calls < 0:
                raise ValueError("raw EPO provider-call count is invalid")
            provider_calls += calls
            substantive = substantive or bool(raw["results"])
        for item in entries:
            if item["path"] in seen_paths:
                raise ValueError("raw artifact is already registered")
            seen_paths.add(item["path"])
            combined.append(dict(item))
        if len(seen_paths) != len(combined):
            raise ValueError("duplicate raw artifact registration")
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            current_task = current.get("tasks", {}).get(task_key)
            current_attempts = current_task.get("attempts", []) if isinstance(current_task, dict) else []
            matches = [(index, value) for index, value in enumerate(current_attempts) if isinstance(value, dict) and value.get("attempt_id") == attempt_id]
            if len(matches) != 1 or matches[0][1] != attempt or current.get("rounds", {}).get(round_id) != round_state:
                raise ValueError("Search evidence registration changed before transaction")
            index = matches[0][0]
            base = f"/tasks/{STATE.json_pointer_token(task_key)}/attempts/{index}"
            return [
                {"op": "add", "path": f"{base}/retrieval_artifacts", "value": combined},
                {"op": "replace", "path": f"{base}/artifact_files", "value": [item["path"] for item in combined]},
                {"op": "replace", "path": f"{base}/completed_substantive_rounds", "value": int(substantive)},
                {"op": "replace", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/provider_calls_used", "value": provider_calls},
                {"op": "replace", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/completed_substantive_rounds", "value": int(substantive)},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "record_retrieval_artifacts", "task_key": task_key, "attempt_id": attempt_id,
                    "paths": [item["path"] for item in entries], "reason": reason.strip(),
                }},
            ] + BUDGET.settlement_operations(current, matches[0][1], base, provider_calls)
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "recorded", "revision": revision, "provider_calls_used": provider_calls, "completed_substantive_rounds": int(substantive)}
    if kind == "record_paper_artifacts":
        return _record_paper_artifacts(state_path, payload, reason)
    if kind == "close_paper_round":
        return _close_paper_round(state_path, payload, reason)
    if kind == "close_round":
        round_id = payload.get("round_id")
        state = _read(state_path)
        _v7(state)
        round_state = state.get("rounds", {}).get(round_id)
        if not isinstance(round_state, dict) or round_state.get("source") != "patent":
            raise ValueError("close_round requires one registered patent round")
        if "source_status" in payload and payload.get("source_status") != "failed":
            raise ValueError("close_round source_status only supports explicit failed Patent closure")
        if "disposition" in payload:
            if payload.get("disposition") != "no_candidates" or "source_status" in payload:
                raise ValueError("close_round disposition only supports an unambiguous no_candidates closure")
            return _close_no_candidates_round(state_path, round_id, reason)
        if payload.get("source_status") == "failed":
            return _close_no_output_source_round(state_path, payload, reason, "patent")
        if round_state.get("status") in {"completed", "a_confirmed"}:
            raise ValueError("round is already closed")
        search_key = round_state.get("search_task_key")
        search = state.get("tasks", {}).get(search_key)
        if not isinstance(search, dict) or not isinstance(search.get("selected_attempt"), str):
            raise ValueError("round cannot close without selected Search")
        route_id = round_state.get("gap_route_id")
        route = state.get("gap_source_routes", {}).get(route_id) if isinstance(route_id, str) else None
        if isinstance(route_id, str) and (
            not isinstance(route, dict) or route.get("source_order") is None
            or route.get("source_progress", {}).get("patent") != "running"
        ):
            raise ValueError("patent gap round is not the active source in its registered gap route")
        source_target_features = (
            _validated_gap_source_targets(state_path, state, route_id, route, round_state)
            if isinstance(route, dict) and isinstance(route_id, str) else None
        )
        if isinstance(route, dict):
            search_attempt = next((item for item in search.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == search["selected_attempt"]), None)
            if not isinstance(search_attempt, dict):
                raise ValueError("selected Search attempt is missing")
            _search_relative, search_path, search_digest = V7._regular_case_file(
                state_path.parent, search_attempt.get("output_file"), "selected gap Search result",
            )
            if search_digest != search_attempt.get("result_sha256"):
                raise ValueError("selected gap Search result changed bytes")
            search_result = json.loads(search_path.read_text(encoding="utf-8"))
            search_errors = _result_errors(state_path, state, search, search_attempt, search_path.read_bytes())
            if search_errors:
                raise ValueError("selected gap Search is not eligible: " + "; ".join(search_errors[:8]))
            if (not isinstance(search_result, dict) or search_result.get("status") != "completed"
                    or search_result.get("runtime_failure")
                    or isinstance(search_result.get("query_diagnostics"), dict)
                    and search_result["query_diagnostics"].get("unavailable_positions")):
                raise ValueError("patent gap Search has an incomplete or unavailable query")
            V7.validate_frozen_io(state_path.parent, state, search_attempt)
            search_role_io = search_attempt.get("role_io")
            if (not isinstance(search_role_io, dict)
                    or search_role_io.get("target_features") != source_target_features
                    or search_role_io.get("retrieval_target_feature_ids") != source_target_features):
                raise ValueError("selected gap Search differs from this round's frozen targets")
        screen_keys = round_state.get("screen_task_keys")
        if not isinstance(screen_keys, list) or not screen_keys:
            raise ValueError("round cannot close without planned Screen batches")
        required_doc_ids: set[str] = set()
        residual_feature_ids: set[str] = set()
        queue_receipts: list[dict] = []
        for screen_key in screen_keys:
            task = state.get("tasks", {}).get(screen_key)
            if not isinstance(task, dict) or not isinstance(task.get("selected_attempt"), str):
                raise ValueError("round cannot close with an unselected Screen batch")
            attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == task["selected_attempt"]), None)
            if not isinstance(attempt, dict):
                raise ValueError("selected Screen attempt is missing")
            _path, full, digest = V7._regular_case_file(state_path.parent, attempt.get("output_file"), "selected Screen result")
            if digest != attempt.get("result_sha256"):
                raise ValueError("selected Screen result changed bytes")
            binding, _checked_attempt, result = _selected_round_result(state_path, state, screen_key, "screen")
            coverage = result.get("coverage_observations")
            if isinstance(route, dict):
                screen_errors = _result_errors(state_path, state, task, attempt, full.read_bytes())
                if screen_errors:
                    raise ValueError("selected gap Screen is not eligible: " + "; ".join(screen_errors[:8]))
                residual_feature_ids.update(_gap_source_residual_features(
                    result, route, source_target_features,
                ))
                if result.get("novelty_stop_blocker") is True:
                    raise ValueError("Screen reports a stop blocker for the patent source")
            elif (result.get("re_search_needed") is not False or result.get("novelty_stop_blocker") is not False
                    or not isinstance(coverage, dict) or coverage.get("gap_features_for_search")
                    or coverage.get("unsearched_essential_feature_ids") or coverage.get("ungrounded_covered_feature_ids")):
                raise ValueError("Screen reports an unresolved search or coverage gap")
            for pointer in result.get("need_fulltext", []):
                if not isinstance(pointer, dict) or not isinstance(pointer.get("doc_id"), str):
                    raise ValueError("Screen fulltext queue is invalid")
                required_doc_ids.add(pointer["doc_id"])
                queue_receipts.append(_patent_queue_chain(state_path, state, round_id, binding, pointer))
        failed_receipts = [item for item in queue_receipts if item["status"] == "failed"]
        source_status = "failed" if failed_receipts else "completed"
        goal = round_state.get("search_goal")
        transition_result: dict[str, Any] = {}
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            if current.get("rounds", {}).get(round_id) != round_state:
                raise ValueError("round changed before closing")
            for queue_receipt in queue_receipts:
                current_screen = V7._selected_task(state_path.parent, current, "screen", task_key=queue_receipt["screen_binding"]["task_key"])
                if current_screen != queue_receipt["screen_binding"]:
                    raise ValueError("Screen changed before source closure")
                snapshot = STATE.REPLY_SECURITY.read_relative(state_path.parent, queue_receipt["result_file"], "queue Fetch before closure")
                if snapshot.digest != queue_receipt["result_sha256"]:
                    raise ValueError("Fetch changed before source closure")
            route_transition = None
            if route_id is not None:
                route_transition = GAP.prepare_source_transition(
                    state_path, current, route_id, "patent", round_id, source_status, reason,
                    downstream_failure_receipts=failed_receipts or None,
                )
                if residual_feature_ids and not residual_feature_ids <= set(route_transition["route"].get("remaining_feature_ids", [])):
                    raise ValueError("selected Screen residual IDs conflict with selected Compare coverage")
                transition_result.update(route_transition)
            route_complete = not failed_receipts and (route_transition is None or not route_transition["route"].get("remaining_feature_ids"))
            ops = [
                {"op": "replace", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/status", "value": source_status},
                {"op": "add", "path": f"/rounds/{STATE.json_pointer_token(round_id)}/downstream_failure_receipts", "value": failed_receipts},
                {"op": "replace", "path": f"/search_loops/{STATE.json_pointer_token(goal)}", "value": {
                    "status": source_status, "round_id": round_id,
                    "termination_reason": "downstream_fetch_failed" if failed_receipts else "coverage_confirmed" if route_complete else "stagnation_with_incomplete_coverage",
                    "coverage_complete": route_complete,
                }},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "close_round", "round_id": round_id, "reason": reason.strip(),
                    "screen_task_keys": list(screen_keys), "reviewed_fulltext_doc_ids": sorted(required_doc_ids),
                    "source_status": source_status, "downstream_failure_receipts": failed_receipts,
                }},
            ]
            if failed_receipts and route_transition is None:
                ops.append({"op": "add", "path": "/coverage_gap_exists", "value": True})
            if route_transition is not None:
                route_token = STATE.json_pointer_token(route_id)
                ops.extend([
                    {"op": "replace", "path": f"/gap_source_routes/{route_token}", "value": route_transition["route"]},
                    {"op": "replace", "path": "/coverage_gap_exists", "value": route_transition["coverage_gap_exists"]},
                    {"op": "replace", "path": "/search_work_pending", "value": route_transition["search_work_pending"]},
                    {"op": "add", "path": "/coordination/decisions/-", "value": {
                        "kind": "advance_gap_route", "gap_route_id": route_id,
                        "source": "patent", "round_id": round_id,
                        "outcome": route_transition["outcome"], "next_source": route_transition["next_source"],
                        "remaining_feature_ids": route_transition["route"]["remaining_feature_ids"],
                        "reason": reason.strip(),
                    }},
                ])
            return ops
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "round_closed", "revision": revision, "round_id": round_id, "reviewed_fulltext_doc_ids": sorted(required_doc_ids),
                **({"gap_route_outcome": transition_result["outcome"], "next_source": transition_result["next_source"]} if transition_result else {})}
    if kind == "reopen_selection":
        task_key = payload.get("task_key")
        state = _read(state_path)
        _v7(state)
        task = state.get("tasks", {}).get(task_key)
        if not isinstance(task, dict) or not isinstance(task.get("selected_attempt"), str):
            raise ValueError("reopen_selection requires one selected task")
        if task.get("search_source") not in {"web", "web_search"}:
            _require_open_source_round(state, task.get("agent"), task.get("paper_round_id", task.get("round_id")))
        if any(item.get("task_key") == task_key for item in state.get("running_tasks", []) if isinstance(item, dict)):
            raise ValueError("selected task still has a running marker")
        old_attempt = task["selected_attempt"]
        token = STATE.json_pointer_token(task_key)
        decision = {"kind": "reopen_selection", "task_key": task_key, "from_attempt_id": old_attempt, "reason": reason.strip()}
        def build(current: dict[str, Any]) -> list[dict[str, Any]]:
            current_task = current.get("tasks", {}).get(task_key)
            if not isinstance(current_task, dict) or current_task.get("selected_attempt") != old_attempt:
                raise ValueError("selected task changed before reopen")
            if current_task.get("search_source") not in {"web", "web_search"}:
                _require_open_source_round(current, current_task.get("agent"), current_task.get("paper_round_id", current_task.get("round_id")))
            return [
                {"op": "replace", "path": f"/tasks/{token}/selected_attempt", "value": None},
                {"op": "replace", "path": f"/tasks/{token}/status", "value": "reopened"},
                {"op": "add", "path": "/coordination/decisions/-", "value": decision},
            ]
        revision = STATE.update_state_checked(state_path, state["revision"], build)
        return {"status": "reopened", "revision": revision, "task_key": task_key, "previous_attempt_id": old_attempt}
    if kind == "end_prelaunch_execution":
        state = _read(state_path)
        _v7(state)
        revision = STATE.end_prelaunch_v7_execution(
            state_path, state["revision"],
            payload.get("task_key"), payload.get("attempt_id"),
            payload.get("execution_id"), payload.get("failure_code"), reason,
            runtime_not_started=payload.get("runtime_not_started"),
            provider_calls_not_started=payload.get("provider_calls_not_started"),
            evidence_path=payload.get("evidence_path"),
            evidence_sha256=payload.get("evidence_sha256"),
        )
        return {"status": "prelaunch_ended", "revision": revision, "terminal_status": "interrupted"}
    if kind == "terminate_runtime":
        state = _read(state_path)
        task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
        terminal_status = payload.get("terminal_status", "interrupted")
        def validate_failed(current: dict[str, Any], current_task: dict[str, Any], current_attempt: dict[str, Any], data: bytes) -> dict[str, Any]:
            return _validate_failed_v7_result(
                state_path, current, current_task, current_attempt, data,
                task_key, attempt_id, payload.get("failure_code"),
            )
        revision = STATE.terminalize_runtime_task(
            state_path, state["revision"],
            task_key, attempt_id,
            payload["runtime_task_id"], payload["runtime_generation"],
            terminal_status,
            validate_failed_result=validate_failed if terminal_status == "failed" else None,
        )
        return {"status": "terminalized", "revision": revision}
    if kind == "end_local_execution":
        state = _read(state_path)
        failure_code = payload.get("failure_code")
        task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
        task = state.get("tasks", {}).get(task_key)
        selected_attempt = next((
            item for item in task.get("attempts", [])
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ), None) if isinstance(task, dict) else None
        web_failure = isinstance(task, dict) and task.get("agent") == "search" and task.get("search_source") in {"web", "web_search"}
        if web_failure and isinstance(selected_attempt, dict):
            draft = state_path.parent / selected_attempt["attempt_dir"] / "result.preflight.json"
            official = state_path.parent / selected_attempt["output_file"]
            if draft.exists() or official.exists():
                _web_adapter().publish_result(state_path, task_key, attempt_id)
        def validate_failed(current: dict[str, Any], current_task: dict[str, Any], current_attempt: dict[str, Any], data: bytes) -> dict[str, Any]:
            return _validate_failed_v7_result(
                state_path, current, current_task, current_attempt, data,
                task_key, attempt_id, failure_code,
            )
        revision = STATE.end_local_v7_execution(
            state_path, state["revision"],
            payload.get("task_key"), payload.get("attempt_id"),
            payload.get("terminal_status", "failed"),
            failure_code, reason,
            evidence_path=payload.get("evidence_path"),
            evidence_sha256=payload.get("evidence_sha256"),
            provider_calls_not_started=payload.get("provider_calls_not_started", False),
            validate_failed_result=validate_failed,
        )
        return {"status": "execution_ended", "revision": revision}

    def transform(current: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        import copy
        updated = copy.deepcopy(current)
        coordination = updated["coordination"]
        decision = {"kind": kind, "reason": reason.strip()}
        for field in ("task_key", "attempt_id", "candidate_id", "obligation_id", "status", "source_name"):
            if field in payload:
                decision[field] = payload[field]
        if kind == "maintenance":
            coordination["maintenance"].append({
                "status": "awaiting_maintenance", "reason": reason.strip(),
                "task_key": payload.get("task_key"), "scope": payload.get("scope", "local"),
            })
        elif kind == "resolve_maintenance":
            index = payload.get("maintenance_index")
            records = coordination.get("maintenance")
            if type(index) is not int or not isinstance(records, list) or not 0 <= index < len(records):
                raise ValueError("resolve_maintenance requires a registered maintenance_index")
            item = records[index]
            if not isinstance(item, dict) or item.get("status") != "awaiting_maintenance":
                raise ValueError("maintenance item is not awaiting resolution")
            evidence_path, evidence_sha = payload.get("evidence_path"), payload.get("evidence_sha256")
            if not isinstance(evidence_path, str) or not isinstance(evidence_sha, str):
                raise ValueError("maintenance resolution requires exact validation evidence path/hash")
            _path, _full, digest = V7._regular_case_file(state_path.parent, evidence_path, "maintenance validation evidence")
            if digest != evidence_sha:
                raise ValueError("maintenance validation evidence hash mismatch")
            item.update(status="resolved", resolution_reason=reason.strip(), evidence_path=evidence_path, evidence_sha256=digest)
            decision.update(maintenance_index=index, evidence_path=evidence_path, evidence_sha256=digest)
        elif kind == "candidate_disposition":
            updated = MATERIAL.set_candidate_disposition(updated, payload["candidate_id"], payload["disposition"], reason)
        elif kind == "explain_obligation":
            obligation = coordination["obligations"].get(payload.get("obligation_id"))
            if not isinstance(obligation, dict):
                raise ValueError("obligation is unregistered")
            if obligation.get("required_by") == "user_explicit_all" and obligation.get("action") in {"fetch", "compare"}:
                obligation["status"] = "blocked"
            else:
                obligation["status"] = "explained"
            obligation["reason"] = reason.strip()
        elif kind == "resolve_identity":
            candidate = coordination["candidates"].get(payload.get("candidate_id"))
            receipt = payload.get("verification")
            if not isinstance(candidate, dict) or not isinstance(receipt, dict):
                raise ValueError("resolve_identity requires candidate and verification receipt")
            if receipt.get("status") != "verified" or not isinstance(receipt.get("resolved_identity"), dict) or not receipt.get("evidence_path") or not receipt.get("evidence_sha256"):
                raise ValueError("identity resolution requires independent typed evidence")
            _path, _full, digest = V7._regular_case_file(state_path.parent, receipt["evidence_path"], "identity verification evidence")
            if digest != receipt["evidence_sha256"]:
                raise ValueError("identity verification evidence hash mismatch")
            candidate["identity_resolution"] = receipt
            key = f"obl_{payload['candidate_id']}_resolve"
            if key in coordination["obligations"]:
                coordination["obligations"][key]["status"] = "fulfilled"
                coordination["obligations"][key]["evidence_path"] = receipt["evidence_path"]
                coordination["obligations"][key]["evidence_sha256"] = digest
            unblocked: list[str] = []
            preserved_failures: list[dict[str, Any]] = []
            for action in ("fetch", "compare"):
                obligation_id = f"obl_{payload['candidate_id']}_{action}"
                obligation = coordination["obligations"].get(obligation_id)
                if not MATERIAL.is_identity_blocked(obligation):
                    continue
                task_key = f"{action}_candidate_{payload['candidate_id']}"
                task = updated.get("tasks", {}).get(task_key)
                attempts = task.get("attempts", []) if isinstance(task, dict) else []
                latest = next((item for item in reversed(attempts) if isinstance(item, dict)), None)
                # A failed/in-progress/selected attempt is a separate piece of
                # execution history.  Identity resolution must not erase its
                # failure or turn an active action into a fresh start.
                if isinstance(task, dict) and (
                    task.get("selected_attempt") is not None
                    or task.get("status") == "running"
                    or isinstance(latest, dict)
                    and latest.get("status") in {"running", "failed", "interrupted", "completed", "late_completed"}
                ):
                    if isinstance(latest, dict) and latest.get("status") in {"failed", "interrupted"}:
                        recorded_failure_code = latest.get("failure_code")
                        failure_code = None
                        failure_file = latest.get("output_file")
                        failure_sha256 = latest.get("result_sha256")
                        failure_digest_matches = False
                        # v7 Fetch records the failure code in its immutable
                        # result rather than copying it onto the attempt.  A
                        # missing or unreadable result must not prevent the
                        # identity transition; retain the task/attempt as the
                        # recovery anchor and use a generic code in that case.
                        if isinstance(failure_file, str):
                            try:
                                _failure_path, failure_full, _digest = V7._regular_case_file(
                                    state_path.parent, failure_file, "failed action result"
                                )
                                # A terminal attempt's registered result hash
                                # is the evidence boundary.  Do not adopt an
                                # error code from a changed result file.
                                failure_digest_matches = (
                                    isinstance(failure_sha256, str) and _digest == failure_sha256
                                )
                                if failure_digest_matches:
                                    failure_code = recorded_failure_code
                                    failure_data = json.loads(failure_full.read_text(encoding="utf-8"))
                                    if isinstance(failure_data, dict):
                                        failure_code = failure_code or failure_data.get("error_code") or failure_data.get("failure_code")
                            except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                                pass
                        if not isinstance(failure_code, str) or not failure_code.strip():
                            failure_code = "task_failed"
                        failure_code = failure_code.strip()
                        task_attempt = f"{task_key}/{latest.get('attempt_id')}"
                        obligation.update({
                            "status": "blocked",
                            "reason": f"{action.capitalize()} attempt {task_attempt} failed ({failure_code}); review the failed attempt before retrying",
                            "blocker": "failed_attempt",
                            "failure_task_key": task_key,
                            "failure_attempt_id": latest.get("attempt_id"),
                            "failure_code": failure_code,
                            "next_step": f"review:failed_attempt:{task_attempt}",
                        })
                        if isinstance(failure_file, str):
                            obligation["failure_output_file"] = failure_file
                        if isinstance(failure_sha256, str):
                            obligation["failure_output_sha256"] = failure_sha256
                        preserved_failures.append({
                            "obligation_id": obligation_id,
                            "task_key": task_key,
                            "attempt_id": latest.get("attempt_id"),
                            "failure_code": failure_code,
                        })
                    continue
                obligation["status"] = "required"
                obligation.pop("reason", None)
                obligation.pop("blocker", None)
                unblocked.append(obligation_id)
            if unblocked:
                decision["identity_unblocked_obligations"] = unblocked
            if preserved_failures:
                decision["identity_preserved_failures"] = preserved_failures
        elif kind == "adjust_default":
            field = payload.get("field")
            if field not in {"retry_limit", "round_limit", "source_order"}:
                raise ValueError("adjust_default supports retry_limit, round_limit, source_order")
            value = payload.get("value")
            if field in {"retry_limit", "round_limit"} and (type(value) is not int or value < 1):
                raise ValueError(f"{field} must be a positive integer")
            if field == "source_order" and (
                not isinstance(value, list) or set(value) != {"patent", "paper", "web"} or len(value) != 3
            ):
                raise ValueError("source_order must be one permutation of patent/paper/web")
            coordination["policy"]["defaults"][field] = value
            decision.update({"field": field, "value": value})
        else:
            raise ValueError(f"unknown intervention kind {kind!r}")
        coordination["decisions"].append(decision)
        return updated, {"decision": decision}

    revision, receipt = _write_coordination(state_path, transform)
    return {"status": "recorded", "revision": revision, **receipt}


def settle(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    state = _read(state_path)
    _v7(state)
    projection = _completion_projection(state_path, state)
    request_full = payload.get("full_completion") is True
    if not request_full:
        return {**projection, "status": "phase_result", "revision": state["revision"]}
    if not projection["full_completion_ready"]:
        return {**projection, "status": "phase_result", "revision": state["revision"]}
    completion = COMPLETION.verify_case_completion(state_path.parent)
    if not completion.get("valid"):
        return {**projection, "status": "phase_result", "revision": state["revision"], "completion_errors": completion.get("errors", [])}
    revision = STATE.update_state_checked(state_path, state["revision"], lambda _state: [
        {"op": "replace", "path": "/phase", "value": "completed"},
    ])
    return {**projection, "status": "full_complete", "revision": revision}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("action", choices=(
        "inspect", "record-intent", "register-material", "register-candidate",
        "start", "accept", "settle", "intervene", "migrate",
    ))
    parser.add_argument("--payload-json")
    parser.add_argument("--payload-file", type=Path)
    args = parser.parse_args(argv)
    try:
        state_path = _state_path(args.state)
        payload = _payload(args.payload_json, args.payload_file)
        actions = {
            "inspect": lambda: inspect(state_path),
            "record-intent": lambda: record_intent(state_path, payload),
            "register-material": lambda: register_material(state_path, payload),
            "register-candidate": lambda: register_candidate(state_path, payload),
            "start": lambda: start(state_path, payload),
            "accept": lambda: accept(state_path, payload),
            "settle": lambda: settle(state_path, payload),
            "intervene": lambda: intervene(state_path, payload),
            "migrate": lambda: migrate(state_path, payload),
        }
        print(json.dumps(actions[args.action](), ensure_ascii=False))
        return 0
    except (ValueError, OSError, UnicodeError, json.JSONDecodeError, KeyError, MATERIAL.MaterialIntakeError, DISPATCH.DispatchError, RESULT.FatalError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
