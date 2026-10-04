"""Contract-7 coordination invariants and read-only readiness projection.

The established tasks/attempts tree remains the execution ledger.  This
module only defines the new coordination records and guards new attempts; it
does not reinterpret or rewrite a contract-6 attempt or its result bytes.
"""

from __future__ import annotations

import copy
import re
import hashlib
import importlib.util
import json
import stat
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


CONTRACT_VERSION = 7
SCHEMA_VERSION = 3
ROLES = frozenset({
    "fetch", "feature", "search", "screen", "paper", "pscreen",
    "compare", "judge", "report",
})
SOURCE_TYPES = frozenset({"user", "material_citation", "retrieval"})
PURPOSES = frozenset({
    "document_review", "novelty_search", "gap_search",
    "common_knowledge_evidence",
})
EXECUTOR_MODES = frozenset({"specialist", "coordinator"})
OBLIGATION_TERMINAL = frozenset({"fulfilled", "explained", "withdrawn"})
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def initial_coordination() -> dict[str, Any]:
    return {
        "intent": {"current": None, "history": []},
        "materials": {},
        "candidates": {},
        "obligations": {},
        "decisions": [],
        "policy": {
            "hard": {
                "attempt_budget": None,
                "provider_call_budget": None,
                "forbidden_sources": [],
                "stop": False,
            },
            "defaults": {},
        },
        "evidence_revision": 0,
        "selection_basis": {},
        "maintenance": [],
    }


def _attempts(state: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    tasks = state.get("tasks")
    if not isinstance(tasks, Mapping):
        return found
    for task_key, task in tasks.items():
        records = task.get("attempts") if isinstance(task, Mapping) else None
        if not isinstance(task_key, str) or not isinstance(records, list):
            continue
        for attempt in records:
            attempt_id = attempt.get("attempt_id") if isinstance(attempt, dict) else None
            if isinstance(attempt_id, str):
                key = (task_key, attempt_id)
                if key in found:
                    raise ValueError(f"duplicate attempt identity {key!r}")
                found[key] = attempt
    return found


def _executor(attempt: Mapping[str, Any], label: str) -> tuple[str, str]:
    value = attempt.get("executor")
    if not isinstance(value, Mapping):
        raise ValueError(f"{label}: executor must be an object")
    mode, execution_id = value.get("mode"), value.get("execution_id")
    if mode not in EXECUTOR_MODES:
        raise ValueError(f"{label}: executor.mode is invalid")
    if not isinstance(execution_id, str) or SAFE_ID.fullmatch(execution_id) is None:
        raise ValueError(f"{label}: executor.execution_id must be a safe unique ID")
    return mode, execution_id


def _legacy_extension(task_key: str, task: object) -> bool:
    """Reply and proactive side contracts retain their specialist lifecycle."""
    return (
        isinstance(task, Mapping)
        and (
            isinstance(task.get("reply_round_id"), str)
            or task_key.startswith(("reply-", "case-document:", "amendment-review:"))
            or task.get("mode") == "proactive_amendment"
            or (task_key == "proactive_amended_claims" and task.get("agent") == "fetch"
                and task.get("mode") == "proactive_amended_claims")
        )
    )


def legacy_extension_version_operations(before: Mapping[str, Any], projected: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Stamp explicitly versioned v6 side-contract records registered by old helpers.

    Called only inside the locked writer.  It does not change existing bytes or
    reinterpret root-review attempts.
    """
    if before.get("contract_version", 0) < CONTRACT_VERSION:
        return []
    old_attempts = _attempts(before)
    extra: list[dict[str, Any]] = []
    tasks = projected.get("tasks", {})
    if not isinstance(tasks, Mapping):
        return []
    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not _legacy_extension(task_key, task):
            continue
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            continue
        for index, attempt in enumerate(attempts):
            if not isinstance(attempt, dict) or (task_key, attempt.get("attempt_id")) in old_attempts or "contract_version" in attempt:
                continue
            token = task_key.replace("~", "~0").replace("/", "~1")
            extra.append({"op": "add", "path": f"/tasks/{token}/attempts/{index}/contract_version", "value": 6})
            running = projected.get("running_tasks", [])
            if isinstance(running, list):
                for marker_index, marker in enumerate(running):
                    if isinstance(marker, dict) and marker.get("task_key") == task_key and marker.get("attempt_id") == attempt.get("attempt_id") and "contract_version" not in marker:
                        extra.append({"op": "add", "path": f"/running_tasks/{marker_index}/contract_version", "value": 6})
    return extra


def validate_state(state: Mapping[str, Any]) -> list[str]:
    """Report v7 structural problems without requiring a case to be complete."""
    if state.get("contract_version", 0) < CONTRACT_VERSION:
        return []
    errors: list[str] = []
    if state.get("schema_version") != SCHEMA_VERSION:
        errors.append("v7 keeps schema_version=3")
    coordination = state.get("coordination")
    if not isinstance(coordination, Mapping):
        return [*errors, "coordination must be an object"]
    for name, kind in (
        ("intent", Mapping), ("materials", Mapping), ("candidates", Mapping),
        ("obligations", Mapping), ("decisions", list), ("policy", Mapping),
        ("selection_basis", Mapping), ("maintenance", list),
    ):
        if not isinstance(coordination.get(name), kind):
            errors.append(f"coordination.{name} has invalid shape")
    revision = coordination.get("evidence_revision")
    if type(revision) is not int or revision < 0:
        errors.append("coordination.evidence_revision must be nonnegative")
    materials = coordination.get("materials", {})
    if isinstance(materials, Mapping):
        for material_id, material in materials.items():
            if not isinstance(material_id, str) or SAFE_ID.fullmatch(material_id) is None:
                errors.append(f"material ID {material_id!r} is unsafe")
                continue
            if not isinstance(material, Mapping):
                errors.append(f"material {material_id!r} is not an object")
                continue
            if material.get("source_type") not in SOURCE_TYPES:
                errors.append(f"material {material_id!r} source_type is invalid")
            purposes = material.get("purposes")
            if not isinstance(purposes, list) or any(p not in PURPOSES for p in purposes) or len(set(purposes)) != len(purposes):
                errors.append(f"material {material_id!r} purposes are invalid")
    candidates = coordination.get("candidates", {})
    if isinstance(candidates, Mapping):
        for candidate_id, candidate in candidates.items():
            if not isinstance(candidate_id, str) or SAFE_ID.fullmatch(candidate_id) is None or not isinstance(candidate, Mapping):
                errors.append(f"candidate {candidate_id!r} is invalid")
            elif not isinstance(materials, Mapping) or candidate.get("material_id") not in materials:
                errors.append(f"candidate {candidate_id!r} material is missing")
    obligations = coordination.get("obligations", {})
    if isinstance(obligations, Mapping):
        for obligation_id, obligation in obligations.items():
            if not isinstance(obligation_id, str) or SAFE_ID.fullmatch(obligation_id) is None or not isinstance(obligation, Mapping):
                errors.append(f"obligation {obligation_id!r} is invalid")
                continue
            if obligation.get("status") not in {"required", "in_progress", "blocked", *OBLIGATION_TERMINAL}:
                errors.append(f"obligation {obligation_id!r} status is invalid")
            if obligation.get("action") not in {"review", "resolve", "fetch", "compare"}:
                errors.append(f"obligation {obligation_id!r} action is invalid")
            if obligation.get("required_by") not in {"user_explicit_all", "coordinator_judgment"}:
                errors.append(f"obligation {obligation_id!r} required_by is invalid")
            if obligation.get("status") == "explained" and not obligation.get("reason"):
                errors.append(f"obligation {obligation_id!r} explanation is missing")
    try:
        attempts = _attempts(state)
    except ValueError as exc:
        errors.append(str(exc))
        attempts = {}
    seen_execution_ids: set[str] = set()
    tasks = state.get("tasks", {})
    for (task_key, attempt_id), attempt in attempts.items():
        if attempt.get("contract_version") != CONTRACT_VERSION:
            continue
        label = f"attempt {task_key!r}/{attempt_id}"
        task = tasks.get(task_key) if isinstance(tasks, Mapping) else None
        if not isinstance(task, Mapping) or task.get("agent") not in ROLES:
            errors.append(f"{label}: business agent is invalid")
        try:
            _mode, execution_id = _executor(attempt, label)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if execution_id in seen_execution_ids:
            errors.append(f"{label}: execution_id is duplicated")
        seen_execution_ids.add(execution_id)
    running = state.get("running_tasks", [])
    if isinstance(running, list):
        for marker in running:
            if not isinstance(marker, Mapping):
                continue
            key = (marker.get("task_key"), marker.get("attempt_id"))
            attempt = attempts.get(key)
            if isinstance(attempt, Mapping) and attempt.get("contract_version") == CONTRACT_VERSION:
                if marker.get("contract_version") != CONTRACT_VERSION or marker.get("executor") != attempt.get("executor"):
                    errors.append(f"running marker {key!r} has a different v7 execution identity")
    return errors


def validate_transition(
    before: Mapping[str, Any], after: Mapping[str, Any],
    *, accepted: tuple[str, str] | None = None,
) -> None:
    """Guard new v7 registrations and immutable executor identities in every writer."""
    if after.get("contract_version", 0) < CONTRACT_VERSION:
        return
    problems = validate_state(after)
    if problems:
        raise ValueError("v7 state invalid: " + "; ".join(problems))
    old_attempts, new_attempts = _attempts(before), _attempts(after)
    tasks = after.get("tasks", {})
    for key, attempt in new_attempts.items():
        old = old_attempts.get(key)
        if old is None:
            task = tasks.get(key[0]) if isinstance(tasks, Mapping) else None
            legacy = _legacy_extension(key[0], task)
            if attempt.get("contract_version") != (6 if legacy else CONTRACT_VERSION):
                raise ValueError(f"new attempt {key!r} requires contract_version=7")
        elif old.get("contract_version") != attempt.get("contract_version") or old.get("executor") != attempt.get("executor"):
            raise ValueError(f"attempt {key!r} contract/executor identity is immutable")
        if old is not None and old.get("contract_version") == CONTRACT_VERSION:
            if old.get("status") == "running" and attempt.get("status") in {"completed", "late_completed"} and accepted != key:
                raise ValueError(f"v7 attempt {key!r} may only complete through validated accept")
    old_tasks, new_tasks = before.get("tasks", {}), after.get("tasks", {})
    if isinstance(old_tasks, Mapping) and isinstance(new_tasks, Mapping):
        for key, old in old_tasks.items():
            new = new_tasks.get(key)
            if not isinstance(old, Mapping) or not isinstance(new, Mapping):
                continue
            old_selected, new_selected = old.get("selected_attempt"), new.get("selected_attempt")
            if new_selected is not None and new_selected != old_selected:
                selected_attempt = new_attempts.get((key, new_selected))
                if isinstance(selected_attempt, Mapping) and selected_attempt.get("contract_version") == CONTRACT_VERSION and accepted != (key, new_selected):
                    raise ValueError(f"v7 selection {key!r}/{new_selected} requires validated accept")
            if old_selected is not None and new_selected != old_selected and any(
                attempt.get("contract_version") == CONTRACT_VERSION
                for attempt in old.get("attempts", []) if isinstance(attempt, Mapping)
            ):
                before_decisions = before.get("coordination", {}).get("decisions", []) if isinstance(before.get("coordination"), Mapping) else []
                after_decisions = after.get("coordination", {}).get("decisions", []) if isinstance(after.get("coordination"), Mapping) else []
                authorized = new_selected is None and isinstance(before_decisions, list) and isinstance(after_decisions, list) and any(
                    isinstance(decision, Mapping)
                    and decision.get("kind") == "reopen_selection"
                    and decision.get("task_key") == key
                    and decision.get("from_attempt_id") == old_selected
                    and isinstance(decision.get("reason"), str) and decision["reason"].strip()
                    for decision in after_decisions[len(before_decisions):]
                )
                if not authorized:
                    raise ValueError(f"v7 selected task {key!r} may only be reopened by a recorded intervention")


def _paper_round_requires_history(
    state: Mapping[str, Any], round_id: str, round_state: Mapping[str, Any],
) -> bool:
    """A closed failure without accepted output has no H result to pass on."""
    if round_state.get("status") not in {"failed", "abandoned"}:
        return True
    tasks = state.get("tasks", {})
    keys = {
        round_state.get("paper_task_key") or f"paper:{round_id}",
        round_state.get("pscreen_task_key") or f"pscreen:{round_id}",
    }
    for key in keys:
        task = tasks.get(key) if isinstance(tasks, Mapping) else None
        if isinstance(task, Mapping) and (
            task.get("selected_attempt") or task.get("status") == "running"
            or any(isinstance(item, Mapping) and item.get("status") == "running" for item in task.get("attempts", []))
        ):
            return True
    return any(
        isinstance(item, Mapping) and item.get("task_key") in keys
        for item in state.get("running_tasks", [])
    )


def _paper_previous_round(
    state: Mapping[str, Any], earlier: list[tuple[str, Mapping[str, Any]]], requested: str | None,
) -> str | None:
    if requested is not None:
        positions = [index for index, (key, _item) in enumerate(earlier) if key == requested]
        if len(positions) != 1:
            raise ValueError("Paper previous_round_id must name an earlier registered Paper round")
        earlier = earlier[:positions[0] + 1]
    return next((
        key for key, item in reversed(earlier)
        if _paper_round_requires_history(state, key, item)
    ), None)


def _local_target_pdf_review_options(state: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Suggest exact registered PDFs for identity review, without choosing one."""
    target = state.get("target_patent")
    if not isinstance(target, Mapping) or not isinstance(target.get("publication_number"), str) or not target["publication_number"]:
        return []
    materials = state.get("coordination", {}).get("materials", {})
    if not isinstance(materials, Mapping):
        return []
    options: list[tuple[str, dict[str, Any]]] = []
    for material_id, material in materials.items():
        if (not isinstance(material_id, str) or re.fullmatch(r"[0-9a-f]{64}", material_id) is None
                or not isinstance(material, Mapping) or material.get("material_id") != material_id
                or material.get("sha256") != material_id or material.get("media_type") != "application/pdf"
                or material.get("source_type") not in SOURCE_TYPES):
            continue
        path = material.get("path")
        if not isinstance(path, str) or any(part in {"", ".", ".."} for part in path.split("/")):
            continue
        if material.get("source_type") == "retrieval" and (
            not isinstance(material.get("source_round_id"), str) or not material["source_round_id"].strip()
        ):
            continue
        options.append((material_id, {
            "local_pdf_source": {"material_id": material_id, "path": path, "sha256": material_id},
            "local_parse_only": True,
        }))
    return options


def required_obligation_ids(state: Mapping[str, Any]) -> list[str]:
    coordination = state.get("coordination", {})
    obligations = coordination.get("obligations", {}) if isinstance(coordination, Mapping) else {}
    return sorted(
        key for key, item in obligations.items()
        if isinstance(item, Mapping) and (
            item.get("status") not in OBLIGATION_TERMINAL
            or (item.get("required_by") == "user_explicit_all" and item.get("action") in {"fetch", "compare"} and item.get("status") not in {"fulfilled", "withdrawn"})
        )
    ) if isinstance(obligations, Mapping) else []


def readiness(state: Mapping[str, Any]) -> dict[str, Any]:
    """Project legal next steps separately from user-obligation completion.

    ``review:`` entries require the coordinator to examine the exact selected
    result or terminal receipt before choosing the corresponding intervention.
    They do not assert that a result-dependent close action will pass validation.
    """
    coordination = state.get("coordination")
    if not isinstance(coordination, Mapping):
        return {"status": "legacy", "ready": [], "waiting": [], "blockers": []}
    obligations = coordination.get("obligations", {})
    required = required_obligation_ids(state)
    tasks = state.get("tasks", {})
    running = state.get("running_tasks", [])
    waiting = [f"runtime:{item.get('task_key')}/{item.get('attempt_id')}" for item in running if isinstance(item, Mapping)] if isinstance(running, list) else []
    running_keys = {item.get("task_key") for item in running if isinstance(item, Mapping)} if isinstance(running, list) else set()
    # A pre-registered specialist is active before it has a native binding.
    # Do not advertise a second start when a marker is missing or unbound.
    if isinstance(tasks, Mapping):
        for task_key, task in tasks.items():
            if not isinstance(task, Mapping):
                continue
            active = [
                item for item in task.get("attempts", [])
                if isinstance(item, Mapping) and item.get("status") == "running"
            ]
            if task.get("status") == "running" or active:
                if task_key not in running_keys:
                    waiting.extend(f"runtime:{task_key}/{item.get('attempt_id')}" for item in active)
                running_keys.add(task_key)
    selected = {key: task.get("selected_attempt") for key, task in tasks.items() if isinstance(task, Mapping) and task.get("selected_attempt") is not None} if isinstance(tasks, Mapping) else {}
    hard = coordination.get("policy", {}).get("hard", {}) if isinstance(coordination.get("policy"), Mapping) else {}
    blockers: list[str] = []
    if isinstance(hard, Mapping) and hard.get("stop") is True:
        blockers.append("user_stop")
    if isinstance(obligations, Mapping):
        for key in required:
            obligation = obligations.get(key)
            if isinstance(obligation, Mapping) and obligation.get("status") == "blocked":
                blockers.append(f"obligation:{key}:{obligation.get('reason', 'blocked')}")
    basis = coordination.get("selection_basis", {})
    evidence_revision = coordination.get("evidence_revision", 0)
    for role in ("judge", "report"):
        for task_key, attempt_id in selected.items():
            task = tasks.get(task_key)
            if isinstance(task, Mapping) and task.get("agent") == role:
                key = f"{task_key}/{attempt_id}"
                if not isinstance(basis, Mapping) or basis.get(key) != evidence_revision:
                    blockers.append(f"stale_{role}:{key}")
                if role == "report":
                    attempt = next((
                        item for item in task.get("attempts", [])
                        if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id
                    ), None)
                    if isinstance(attempt, Mapping) and attempt.get("contract_version") == 7:
                        frozen = attempt.get("role_io", {}).get("report_context") if isinstance(attempt.get("role_io"), Mapping) else None
                        if frozen != report_context(state):
                            blockers.append(f"stale_report_context:{key}")
    maintenance = coordination.get("maintenance", [])
    if isinstance(maintenance, list):
        blockers.extend(f"awaiting_maintenance:{i}" for i, item in enumerate(maintenance) if isinstance(item, Mapping) and item.get("status") == "awaiting_maintenance")
    ready: list[str] = []
    # Use the same provider reservation rules as the start transaction.  This
    # module is also loaded by file path, so a package import is not assumed.
    spec = importlib.util.spec_from_file_location(
        "workflow_v7_readiness_budget", Path(__file__).with_name("workflow_v7_budget.py")
    )
    assert spec and spec.loader
    budget_rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(budget_rules)
    attempt_budget = hard.get("attempt_budget") if isinstance(hard, Mapping) else None
    provider_budget = hard.get("provider_call_budget") if isinstance(hard, Mapping) else None
    forbidden = hard.get("forbidden_sources", []) if isinstance(hard, Mapping) else []
    attempts_available = type(attempt_budget) is not int or state.get("attempts_used", 0) < attempt_budget
    provider_available = type(provider_budget) is not int or (
        state.get("provider_calls_used", 0) + budget_rules.unresolved_reservations(state) < provider_budget
        and not budget_rules.active_provider_attempt(state)
    )

    def add_start(action: str, task_key: str, *, source: str | None = None, provider: bool = False) -> None:
        task = tasks.get(task_key) if isinstance(tasks, Mapping) else None
        if task_key in running_keys or (isinstance(task, Mapping) and task.get("selected_attempt")):
            return
        attempts = task.get("attempts", []) if isinstance(task, Mapping) else []
        latest = next((item for item in reversed(attempts) if isinstance(item, Mapping)), None)
        if isinstance(latest, Mapping) and latest.get("status") in {"failed", "interrupted"}:
            ready.append(f"review:failed_attempt:{task_key}/{latest.get('attempt_id')}")
            return
        if attempts_available and source not in forbidden and (not provider or provider_available):
            ready.append(action)

    selected_feature = any(
        isinstance(task, Mapping) and task.get("agent") == "feature" and task.get("selected_attempt")
        for task in tasks.values()
    ) if isinstance(tasks, Mapping) else False

    def source_round_authorized(round_state: Mapping[str, Any], source: str) -> bool:
        if round_state.get("search_goal") != "gap_search":
            return round_state.get("search_goal") in {"novelty_search", "common_knowledge_evidence"}
        route = state.get("gap_source_routes", {}).get(round_state.get("gap_route_id"))
        if not isinstance(route, Mapping) or route.get("status") not in {"resolved", "running"}:
            return False
        progress, order = route.get("source_progress", {}), route.get("source_order", [])
        return (
            isinstance(progress, Mapping) and isinstance(order, list) and source in order
            and progress.get(source) == "running"
            and all(progress.get(prior) in {"completed", "failed", "blocked", "not_needed"} for prior in order[:order.index(source)])
        )

    if not (isinstance(hard, Mapping) and hard.get("stop") is True):
        target = tasks.get("target_patent") if isinstance(tasks, Mapping) else None
        if not isinstance(target, Mapping) or target.get("selected_attempt") is None:
            add_start("start:target_fetch", "target_patent", source="patent", provider=True)
            if attempts_available and "local_material" not in forbidden and "target_patent" not in running_keys:
                for material_id, local_io in _local_target_pdf_review_options(state):
                    if not budget_rules.can_call_provider("fetch", local_io) or provider_available:
                        ready.append(f"review:local_target_pdf:{material_id}")
        else:
            if not selected_feature:
                add_start("start:feature", "feature")
        candidates = coordination.get("candidates", {})
        if isinstance(candidates, Mapping) and isinstance(obligations, Mapping):
            for candidate_id, candidate in candidates.items():
                if not isinstance(candidate_id, str) or not isinstance(candidate, Mapping):
                    continue
                fetch_key = f"fetch_candidate_{candidate_id}"
                compare_key = f"compare_candidate_{candidate_id}"
                resolve = obligations.get(f"obl_{candidate_id}_resolve")
                fetch = obligations.get(f"obl_{candidate_id}_fetch")
                compare = obligations.get(f"obl_{candidate_id}_compare")
                if isinstance(resolve, Mapping) and resolve.get("status") in {"required", "blocked"}:
                    ready.append(f"resolve_candidate:{candidate_id}")
                if isinstance(fetch, Mapping) and fetch.get("status") == "required" and fetch_key not in running_keys:
                    resolution = candidate.get("identity_resolution")
                    identity = (
                        resolution.get("resolved_identity")
                        if isinstance(resolution, Mapping) and resolution.get("status") == "verified"
                        else candidate.get("observed_identity")
                    )
                    kind = identity.get("kind") if isinstance(identity, Mapping) else None
                    if kind == "publication_number":
                        source = "patent"
                    elif kind in {"doi", "bibliographic"}:
                        source = "paper"
                    else:
                        source = {"paper": "paper", "patent": "patent", "external": "web"}.get(candidate.get("doc_type_hint"))
                    add_start(f"start:fetch_candidate:{candidate_id}", fetch_key, source=source, provider=True)
                if isinstance(fetch, Mapping) and fetch.get("status") == "blocked" and fetch.get("blocker") == "failed_attempt":
                    failed_task_key = fetch.get("failure_task_key") or fetch_key
                    failed_attempt_id = fetch.get("failure_attempt_id")
                    failed_task = tasks.get(failed_task_key) if isinstance(tasks, Mapping) else None
                    if isinstance(failed_task, Mapping):
                        failed_attempt = next((
                            item for item in failed_task.get("attempts", [])
                            if isinstance(item, Mapping) and item.get("attempt_id") == failed_attempt_id
                        ), None)
                        if isinstance(failed_attempt, Mapping) and failed_attempt.get("status") in {"failed", "interrupted"}:
                            ready.append(f"review:failed_attempt:{failed_task_key}/{failed_attempt_id}")
                if isinstance(compare, Mapping) and compare.get("status") in {"required", "blocked"} and compare_key not in running_keys:
                    fetch_task = tasks.get(fetch_key) if isinstance(tasks, Mapping) else None
                    if isinstance(fetch_task, Mapping) and fetch_task.get("selected_attempt"):
                        if selected_feature:
                            source = {"paper": "paper", "patent": "patent", "external": "web"}.get(fetch_task.get("doc_type"))
                            add_start(f"start:compare_candidate:{candidate_id}", compare_key, source=source)
        materials = coordination.get("materials", {})
        if isinstance(materials, Mapping):
            for material_id, material in materials.items():
                if not isinstance(material, Mapping):
                    continue
                normalization = material.get("normalization")
                normalize_key = f"normalize_material_{str(material_id)[:16]}"
                if not normalization and normalize_key not in running_keys:
                    if material.get("media_type") in {"application/pdf", "text/markdown", "text/plain", "text/html"}:
                        add_start(f"start:normalize_material:{material_id}", normalize_key, source="local_material", provider=True)
                if isinstance(normalization, Mapping) and normalization.get("status") == "completed":
                    review_obligations = [
                        (obligation_id, obligation)
                        for obligation_id, obligation in obligations.items()
                        if isinstance(obligation, Mapping)
                        and obligation.get("material_id") == material_id
                        and obligation.get("candidate_id") is None
                        and obligation.get("action") == "review"
                        and obligation.get("status") not in OBLIGATION_TERMINAL
                    ]
                    if review_obligations:
                        candidate_ids = sorted({
                            candidate_id
                            for candidate_id, candidate in coordination.get("candidates", {}).items()
                            if isinstance(candidate, Mapping) and candidate.get("material_id") == material_id
                        }) if isinstance(coordination.get("candidates"), Mapping) else []
                        ready.append(
                            f"review:normalized_material_candidates:{material_id}"
                            if candidate_ids
                            else f"review:normalized_material:{material_id}"
                        )
        rounds = state.get("rounds", {})
        if selected_feature and isinstance(rounds, Mapping):
            for round_id, round_state in rounds.items():
                if (
                    not isinstance(round_state, Mapping) or round_state.get("status") != "registered"
                    or not source_round_authorized(round_state, "patent")
                ):
                    continue
                if round_state.get("search_goal") == "common_knowledge_evidence" and not any(
                    isinstance(task, Mapping) and task.get("agent") == "judge" and task.get("selected_attempt") for task in tasks.values()
                ):
                    continue
                search_key = round_state.get("search_task_key")
                if not isinstance(search_key, str) or search_key in running_keys:
                    continue
                if search_key not in selected:
                    add_start(f"start:search:{round_id}", search_key, source=round_state.get("source"), provider=True)
                    continue
                if "screen_task_keys" not in round_state:
                    ready.append(f"review:selected_search:{round_id}")
                    continue
                screen_keys = round_state.get("screen_task_keys")
                if not isinstance(screen_keys, list):
                    continue
                for screen_key in screen_keys:
                    if isinstance(screen_key, str):
                        add_start(f"start:screen:{screen_key}", screen_key, source=round_state.get("source"))
                if all(key in selected for key in screen_keys) and not any(key in running_keys for key in screen_keys):
                    ready.append(f"review:round_closure:patent:{round_id}")
        paper_rounds = state.get("paper_rounds", {})
        if selected_feature and isinstance(paper_rounds, Mapping):
            earlier: list[tuple[str, Mapping[str, Any]]] = []
            for round_id, round_state in paper_rounds.items():
                if not isinstance(round_state, Mapping):
                    continue
                if (
                    round_state.get("status") == "registered"
                    and round_state.get("search_goal") in {"novelty_search", "gap_search"}
                    and source_round_authorized(round_state, "paper")
                ):
                    paper_key = round_state.get("paper_task_key") or f"paper:{round_id}"
                    pscreen_key = round_state.get("pscreen_task_key") or f"pscreen:{round_id}"
                    if paper_key not in selected:
                        try:
                            previous_id = _paper_previous_round(state, earlier, round_state.get("previous_round_id"))
                        except ValueError:
                            ready.append(f"review:paper_history:{round_id}")
                            earlier.append((round_id, round_state))
                            continue
                        previous = next((item for key, item in earlier if key == previous_id), None)
                        previous_key = (previous.get("paper_task_key") or f"paper:{previous_id}") if isinstance(previous, Mapping) else None
                        if previous_id is not None and previous_key not in selected and paper_key not in running_keys:
                            ready.append(f"review:paper_history:{round_id}")
                        else:
                            add_start(f"start:paper:{round_id}", paper_key, source="paper", provider=True)
                    elif pscreen_key not in selected:
                        add_start(f"start:pscreen:{round_id}", pscreen_key, source="paper")
                    elif paper_key not in running_keys and pscreen_key not in running_keys:
                        ready.append(f"review:round_closure:paper:{round_id}")
                earlier.append((round_id, round_state))
        if selected_feature:
            novelty_rounds = [
                item for bucket in (rounds, paper_rounds, state.get("web_search_rounds", {}))
                for item in (bucket.values() if isinstance(bucket, Mapping) else [])
                if isinstance(item, Mapping) and item.get("search_goal") == "novelty_search"
            ]
            if not novelty_rounds and attempts_available and provider_available:
                defaults = coordination.get("policy", {}).get("defaults", {})
                order = defaults.get("source_order", ["patent", "paper", "web"]) if isinstance(defaults, Mapping) else []
                first_source = next((source for source in order if source not in forbidden), None)
                if first_source in {"patent", "paper"}:
                    ready.append(f"open_round:{first_source}:novelty_search")
                elif first_source == "web":
                    ready.append("review:web_source:novelty_search")
            elif novelty_rounds and all(
                item.get("status") in {"failed", "abandoned"}
                or (item.get("status") == "completed" and isinstance(item.get("no_candidates_receipt"), Mapping))
                for item in novelty_rounds
            ) and not any(
                isinstance(task, Mapping) and task.get("agent") == "judge" and task.get("selected_attempt")
                for task in tasks.values()
            ):
                ready.append("review:retrieval_plan:novelty_search")
    obligations_ready = not required
    selected_judges = [
        (key, task.get("selected_attempt")) for key, task in tasks.items()
        if isinstance(task, Mapping) and task.get("agent") == "judge" and task.get("selected_attempt")
    ] if isinstance(tasks, Mapping) else []
    selected_reports = [
        (key, task.get("selected_attempt")) for key, task in tasks.items()
        if isinstance(task, Mapping) and task.get("agent") == "report" and task.get("selected_attempt")
    ] if isinstance(tasks, Mapping) else []
    evidence_ready = bool(selected_judges and selected_reports) and not any(value.startswith("stale_") for value in blockers)
    return {
        "status": "blocked" if blockers else "waiting" if waiting else "ready",
        "ready": sorted(set(ready)),
        "waiting": waiting,
        "blockers": blockers,
        "required_obligations": required,
        "user_tasks_fulfilled": obligations_ready,
        "evidence_conclusion_ready": evidence_ready,
        "full_completion_ready": obligations_ready and evidence_ready and not blockers and not waiting,
    }


def _regular_case_file(root: Path, relative: object, label: str) -> tuple[str, Path, str]:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError(f"{label} must be a case-relative file")
    path = Path(relative)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"{label} must be a safe case-relative file")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{label} contains a symlink")
    full = root / path
    info = full.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"{label} must be a unique regular file")
    data = full.read_bytes()
    if full.stat().st_ino != info.st_ino or full.stat().st_size != info.st_size:
        raise ValueError(f"{label} changed while reading")
    return relative, full, hashlib.sha256(data).hexdigest()


def _selected_task(root: Path, state: Mapping[str, Any], agent: str, *, task_key: str | None = None, allow_legacy_unhashed: bool = False) -> dict[str, Any]:
    tasks = state.get("tasks")
    if not isinstance(tasks, Mapping):
        raise ValueError("tasks are missing")
    matches: list[tuple[str, Mapping[str, Any]]] = []
    for key, task in tasks.items():
        if (isinstance(key, str) and isinstance(task, Mapping) and task.get("agent") == agent
                and task.get("selected_attempt") and not _legacy_extension(key, task)):
            if task_key is None or key == task_key:
                matches.append((key, task))
    if len(matches) != 1:
        raise ValueError(f"{agent} requires exactly one selected task" + (f" {task_key!r}" if task_key else ""))
    key, task = matches[0]
    selected = task["selected_attempt"]
    attempts = task.get("attempts")
    matching = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected] if isinstance(attempts, list) else []
    if len(matching) != 1 or matching[0].get("status") not in {"completed", "late_completed"}:
        raise ValueError(f"selected {agent} attempt is invalid")
    attempt = matching[0]
    path, _full, digest = _regular_case_file(root, attempt.get("output_file"), f"selected {agent} result")
    registered = attempt.get("result_sha256")
    if registered != digest and not (allow_legacy_unhashed and registered is None and attempt.get("contract_version") != 7):
        raise ValueError(f"selected {agent} result hash differs from state")
    return {"kind": agent, "task_key": key, "attempt_id": selected, "path": path, "sha256": digest}


def _unique_bindings(bindings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return list({item["path"]: item for item in bindings}.values())


def _same_retrieval_identity(observed: object, requested: object, kind: object) -> bool:
    if not isinstance(observed, str) or not isinstance(requested, str) or not observed or not requested:
        return False
    if kind == "publication_number":
        return observed.casefold() == requested.casefold()
    if kind == "doi":
        def doi(value: str) -> str:
            value = value.strip()
            if value.lower().startswith("https://doi.org/"):
                value = value[len("https://doi.org/"):]
            elif value.lower().startswith("doi:"):
                value = value[4:]
            return value.casefold()
        return doi(observed) == doi(requested)
    if kind == "url":
        left, right = urlsplit(observed), urlsplit(requested)
        return (
            left.scheme.casefold(), left.netloc.casefold(), left.path, left.query, left.fragment,
        ) == (
            right.scheme.casefold(), right.netloc.casefold(), right.path, right.query, right.fragment,
        )
    return observed == requested


def _retrieval_source_bindings(
    root: Path, state: Mapping[str, Any], round_id: str, doc_id: object, identity_kind: object,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Bind a retrieved lead to one selected, source-specific screening result."""
    patent_rounds = state.get("rounds")
    paper_rounds = state.get("paper_rounds")
    patent = patent_rounds.get(round_id) if isinstance(patent_rounds, Mapping) else None
    paper = paper_rounds.get(round_id) if isinstance(paper_rounds, Mapping) else None
    if isinstance(patent, Mapping) == isinstance(paper, Mapping):
        raise ValueError("retrieval candidate must name exactly one real patent or paper round")
    round_state = patent if isinstance(patent, Mapping) else paper
    assert isinstance(round_state, Mapping)
    source = round_state.get("source")
    if source not in {"patent", "paper"}:
        raise ValueError("retrieval candidate round source is unsupported")
    role = "screen" if source == "patent" else "pscreen"
    upstream_role = "search" if source == "patent" else "paper"
    upstream_key = round_state.get("search_task_key" if source == "patent" else "paper_task_key")
    if not isinstance(upstream_key, str):
        raise ValueError("retrieval candidate round lacks its authoritative upstream task")
    upstream = _selected_task(root, state, upstream_role, task_key=upstream_key)
    keys = round_state.get("screen_task_keys") if source == "patent" else None
    if not isinstance(keys, list):
        keys = [round_state.get("screen_task_key" if source == "patent" else "pscreen_task_key")]
    found: list[dict[str, Any]] = []
    for key in keys:
        if not isinstance(key, str):
            continue
        task = state.get("tasks", {}).get(key)
        if not isinstance(task, Mapping) or not task.get("selected_attempt"):
            continue
        selected = _selected_task(root, state, role, task_key=key)
        result = json.loads((root / selected["path"]).read_text(encoding="utf-8"))
        if not isinstance(result, Mapping) or result.get("round_id") != round_id:
            raise ValueError("selected retrieval screening result differs from candidate round")
        values: list[object] = []
        if source == "patent":
            ids = result.get("new_candidate_doc_ids")
            if not isinstance(ids, list):
                raise ValueError("selected patent Screen has no authoritative candidate list")
            values.extend(ids)
        else:
            for field in ("high_relevance", "low_relevance", "not_relevant", "need_fulltext", "optional_fulltext"):
                for item in result.get(field, []) if isinstance(result.get(field), list) else []:
                    if isinstance(item, Mapping):
                        values.extend(item.get(name) for name in ("doc_id", "doi", "url", "source_url"))
        if any(_same_retrieval_identity(value, doc_id, identity_kind) for value in values):
            found.append(selected)
    if len(found) != 1:
        raise ValueError("retrieval candidate identity must match exactly one selected Screen/PScreen result in its round")
    return [upstream, found[0]], found[0]


def report_context(state: Mapping[str, Any]) -> dict[str, Any]:
    """Freeze the coordinator's evidence and obligation account for Report."""
    coordination = state.get("coordination")
    if not isinstance(coordination, Mapping):
        raise ValueError("Report coordination state is missing")
    obligations = coordination.get("obligations", {})
    required = required_obligation_ids(state)
    summary = {
        "current_intent": coordination.get("intent", {}).get("current"),
        "materials": coordination.get("materials", {}),
        "candidates": coordination.get("candidates", {}),
        "obligations": obligations,
        "required_obligations": required,
        "maintenance": coordination.get("maintenance", []),
        "evidence_revision": coordination.get("evidence_revision", 0),
    }
    encoded = json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"summary": summary, "sha256": hashlib.sha256(encoded).hexdigest()}


def compare_document_groups(
    root: Path, state: Mapping[str, Any], records: list[tuple[dict, str, str]],
) -> list[dict[str, Any]]:
    """Group verified identities, retaining every immutable source occurrence.

    A group is not a merged matrix. Judge must choose one complete occurrence
    and explain conflicting analyses before using a repeated document.
    """
    info = json.loads((root / "task_info.json").read_text(encoding="utf-8"))
    cutoff = info.get("prior_art_cutoff_date")
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    logical_ids: dict[str, tuple[str, str]] = {}
    tasks = state.get("tasks", {})
    for compare, path, digest in records:
        task = tasks.get(compare.get("task_key")) if isinstance(tasks, Mapping) else None
        fetch_key = task.get("source_fetch_task_key") if isinstance(task, Mapping) else None
        binding = _selected_task(root, state, "fetch", task_key=fetch_key, allow_legacy_unhashed=True)
        fetched = json.loads((root / binding["path"]).read_text(encoding="utf-8"))
        doc_id = compare.get("doc_id")
        if not isinstance(doc_id, str) or fetched.get("doc_id") != doc_id:
            raise ValueError("Compare identity differs from selected Fetch")
        check = fetched.get("identity_check")
        verified = isinstance(check, Mapping) and check.get("status") == "verified"
        normalize_doi = lambda value: re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.IGNORECASE).casefold() if isinstance(value, str) else ""
        if fetched.get("mode") == "paper_doi" and isinstance(check, Mapping) and check.get("status") == "passed":
            verified = bool(normalize_doi(fetched.get("doi"))) and normalize_doi(check.get("observed_doi")) == normalize_doi(fetched.get("doi"))
        if fetched.get("mode") == "comparative_docs" and check is None:
            # The legacy Fetch contract records exact identity in acquisition
            # receipts rather than v7 identity_check. Mirror that contract's
            # Google/fallback/local publication witnesses, not mere success.
            normalize_pn = lambda value: re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""
            google_urls = {f"https://patents.google.com/patent/{doc_id}/en", f"https://patents.google.com/patent/{doc_id}/zh"}
            verified = any(
                isinstance(item, Mapping) and (
                    (item.get("source") == "google_patents" and item.get("identity_match") is True and item.get("source_url") in google_urls)
                    or (item.get("status") == "success" and normalize_pn(item.get("observed_publication_number")) == normalize_pn(doc_id)
                        and (fetched.get("input_origin") == "user_local_pdf" or bool(item.get("source_url"))))
                )
                for item in fetched.get("attempts", [])
            )
        kind = fetched.get("identity_kind")
        if kind is None and fetched.get("mode") == "comparative_docs":
            kind = "publication_number"
        if kind is None and fetched.get("mode") == "paper_doi":
            kind = "doi"
        value = fetched.get("doi") if fetched.get("mode") == "paper_doi" else doc_id
        if verified and kind == "publication_number":
            value = re.sub(r"[^A-Za-z0-9]", "", str(value)).upper()
        elif verified and kind == "doi":
            value = normalize_doi(value)
        else:
            # Titles, related family members and unverified IDs cannot prove
            # that two occurrences are the same publication.
            kind, value = "occurrence", path
        key = (kind, value)
        if doc_id in logical_ids and logical_ids[doc_id] != key:
            raise ValueError("repeated Compare doc_id lacks one verified publication/DOI identity")
        logical_ids[doc_id] = key
        date = fetched.get("publication_date")
        eligible = fetched.get("mode") != "candidate_document" or (
            verified and fetched.get("publication_date_status") == "verified"
            and isinstance(date, str) and bool(re.fullmatch(r"\d{8}", date))
            and isinstance(cutoff, str) and date < cutoff
            and (fetched.get("doc_type") != "external" or isinstance(fetched.get("archive_evidence"), Mapping))
        )
        occurrence = {
            "doc_id": doc_id, "task_key": compare.get("task_key"), "attempt_id": compare.get("attempt_id"),
            "compare_result_file": path, "compare_result_sha256": digest,
            "selected_fulltext_file": compare.get("selected_fulltext_file"),
            "selected_fulltext_sha256": compare.get("selected_fulltext_sha256"),
            "fetch_result_file": binding["path"], "fetch_result_sha256": binding["sha256"],
            "source": compare.get("source"), "purpose": compare.get("purpose"),
            "publication_date": date, "publication_date_status": fetched.get("publication_date_status"),
            "eligible_prior_art": eligible,
        }
        group = groups.setdefault(key, {"doc_id": doc_id, "identity": {"kind": kind, "value": value}, "occurrences": []})
        group["occurrences"].append(occurrence)
    return list(groups.values())


def _failure_disclosure_rules():
    spec = importlib.util.spec_from_file_location("v7_report_failure", Path(__file__).with_name("report_failure_disclosure.py"))
    assert spec and spec.loader
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    return rules


def derive_role_io(root: Path, state: Mapping[str, Any], agent: str, request: Mapping[str, Any]) -> dict[str, Any]:
    """Derive authoritative inputs for every root-review business role.

    Explicit task keys in ``request`` disambiguate selected rounds, but no
    caller-supplied path becomes an input.  The returned paths and hashes are
    frozen on the attempt and rechecked before dispatch and acceptance.
    """
    if agent not in ROLES:
        raise ValueError(f"unsupported root-review agent {agent!r}")
    root = Path(root)
    bindings: list[dict[str, Any]] = []
    extra_io: dict[str, Any] = {}

    def task_info() -> None:
        path, _full, digest = _regular_case_file(root, "task_info.json", "task_info")
        bindings.append({"kind": "task_info", "path": path, "sha256": digest})

    def selected(role: str, key: str | None = None) -> dict[str, Any]:
        binding = _selected_task(root, state, role, task_key=key)
        bindings.append(binding)
        return binding

    if agent == "fetch":
        if request.get("task_key") == "target_patent" or request.get("mode") == "target_patent":
            target = state.get("target_patent")
            if not isinstance(target, Mapping) or not target.get("publication_number"):
                raise ValueError("target Fetch requires target_patent publication identity")
            material_id = request.get("material_id")
            local_pdf_path = request.get("local_pdf_path")
            local_parse_only = request.get("local_parse_only", False)
            if type(local_parse_only) is not bool:
                raise ValueError("local_parse_only must be a boolean")
            if (material_id is None) != (local_pdf_path is None):
                raise ValueError("target local PDF requires paired material_id and local_pdf_path")
            if local_pdf_path is None:
                if local_parse_only:
                    raise ValueError("local_parse_only requires an exact registered target PDF")
                return {
                    "input_files": [], "selected_inputs": [], "mode": "target_patent",
                    "publication_number": target["publication_number"],
                }

            coordination = state.get("coordination")
            materials = coordination.get("materials") if isinstance(coordination, Mapping) else None
            material = materials.get(material_id) if isinstance(materials, Mapping) else None
            if not isinstance(material_id, str) or not isinstance(material, Mapping):
                raise ValueError("target local PDF material_id is not registered")
            if material.get("material_id") != material_id or material.get("sha256") != material_id:
                raise ValueError("target local PDF material identity/hash is inconsistent")
            if material.get("media_type") != "application/pdf":
                raise ValueError("target local source must be a registered PDF material")
            registered_path, full_path, digest = _regular_case_file(root, material.get("path"), "registered target PDF")
            if local_pdf_path != registered_path or material.get("path") != registered_path:
                raise ValueError("local_pdf_path must exactly match the registered target PDF path")
            if digest != material_id or digest != material.get("sha256"):
                raise ValueError("registered target PDF changed bytes")
            try:
                with full_path.open("rb") as handle:
                    if handle.read(5) != b"%PDF-":
                        raise ValueError("registered target material is not a PDF")
            except OSError as exc:
                raise ValueError("registered target PDF cannot be read") from exc
            binding = {
                "kind": "target_local_pdf", "material_id": material_id,
                "path": registered_path, "sha256": digest,
            }
            provenance = material.get("source_type")
            source_round_id = material.get("source_round_id") if provenance == "retrieval" else None
            if provenance not in {"user", "material_citation", "retrieval"}:
                raise ValueError("registered target PDF has invalid source provenance")
            if (provenance == "retrieval") != isinstance(source_round_id, str) or (
                source_round_id is not None and not source_round_id.strip()
            ):
                raise ValueError("registered target PDF has invalid source round binding")
            source = {
                "provenance": provenance, "source_material_id": material_id,
                "source_candidate_id": None, "source_round_id": source_round_id,
            }
            return {
                "input_files": [registered_path], "selected_inputs": [binding],
                "mode": "target_patent", "publication_number": target["publication_number"],
                "local_pdf_path": registered_path,
                "local_pdf_source": {"material_id": material_id, "path": registered_path, "sha256": digest},
                "local_parse_only": local_parse_only,
                "source": source,
            }
        if request.get("mode") == "material_normalization":
            material_id = request.get("material_id")
            coordination = state.get("coordination")
            materials = coordination.get("materials") if isinstance(coordination, Mapping) else None
            material = materials.get(material_id) if isinstance(materials, Mapping) else None
            if not isinstance(material_id, str) or not isinstance(material, Mapping):
                raise ValueError("material normalization requires a registered material_id")
            relative, _full, digest = _regular_case_file(root, material.get("path"), "normalization source material")
            if digest != material.get("sha256"):
                raise ValueError("normalization source material changed bytes")
            binding = {"kind": "material", "material_id": material_id, "path": relative, "sha256": digest}
            return {
                "input_files": [relative], "selected_inputs": [binding],
                "fetch_contract_version": 7, "mode": "material_normalization",
                "source": {
                    "provenance": material.get("source_type"),
                    "source_material_id": material_id,
                    "source_candidate_id": None,
                    "source_round_id": material.get("source_round_id") if material.get("source_type") == "retrieval" else None,
                },
                "purpose": "document_review",
            }
        candidate_id = request.get("candidate_id") or request.get("source_candidate_id")
        coordination = state.get("coordination")
        candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
        materials = coordination.get("materials") if isinstance(coordination, Mapping) else None
        candidate = candidates.get(candidate_id) if isinstance(candidates, Mapping) else None
        if not isinstance(candidate_id, str) or not isinstance(candidate, Mapping):
            raise ValueError("candidate Fetch requires a registered source_candidate_id")
        material_id = candidate.get("material_id")
        material = materials.get(material_id) if isinstance(materials, Mapping) else None
        if not isinstance(material, Mapping):
            raise ValueError("candidate Fetch material is missing")
        source_artifact = candidate.get("source_artifact")
        if source_artifact is not None:
            spec = importlib.util.spec_from_file_location("v7_candidate_material", Path(__file__).with_name("material_intake.py"))
            assert spec and spec.loader
            material_rules = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(material_rules)
            path, expected_sha = material_rules.resolve_candidate_normalization_source(root, state, material, candidate)
        else:
            path = material.get("path") or material.get("staged_path")
            expected_sha = material.get("sha256")
        if path:
            relative, _full, digest = _regular_case_file(root, path, "candidate source material")
            if expected_sha not in {None, digest}:
                raise ValueError("candidate source material hash differs from registration")
            bindings.append({"kind": "material", "material_id": material_id, "path": relative, "sha256": digest})
        source_type = candidate.get("provenance", material.get("source_type"))
        source_round_id = candidate.get("source_round_id", material.get("source_round_id")) if source_type == "retrieval" else None
        if source_type not in SOURCE_TYPES:
            raise ValueError("candidate provenance is invalid")
        if source_type == "retrieval" and not isinstance(source_round_id, str):
            raise ValueError("retrieval candidate requires a real source_round_id")
        source_result: dict[str, Any] | None = None
        if source_type == "retrieval":
            if isinstance(state.get("web_search_rounds"), Mapping) and source_round_id in state["web_search_rounds"]:
                # The Web adapter retains its separate source contract while
                # returning the same selected, hash-bound input shape.
                import workflow_v7_web
                selected_sources = workflow_v7_web.bind_retrieval_candidate(
                    root, state, source_round_id, request.get("doc_id"), request.get("identity_kind"),
                )
                if not isinstance(selected_sources, list) or not selected_sources:
                    raise ValueError("Web retrieval candidate has no selected source binding")
                bindings.extend(selected_sources)
                source_result = selected_sources[-1]
            else:
                selected_sources, source_result = _retrieval_source_bindings(
                    root, state, source_round_id, request.get("doc_id"), request.get("identity_kind"),
                )
                bindings.extend(selected_sources)
        return {
            "input_files": [item["path"] for item in bindings],
            "selected_inputs": bindings,
            "fetch_contract_version": 7,
            "mode": "candidate_document",
            "source": {
                "provenance": source_type,
                "source_material_id": material_id,
                "source_candidate_id": candidate_id,
                "source_round_id": source_round_id,
            },
            "purpose": request.get("purpose"),
            "doc_type": request.get("doc_type"),
            "doc_id": request.get("doc_id"),
            "identity_kind": request.get("identity_kind"),
            **({"source_result_file": source_result["path"], "source_result_sha256": source_result["sha256"]} if source_result else {}),
        }
    task_info()
    if agent in {"feature", "search", "screen", "paper", "pscreen", "compare", "judge", "report"}:
        if agent == "feature":
            selected("fetch", "target_patent")
            target = state.get("target_patent")
            fulltext = target.get("selected_fulltext_file") if isinstance(target, Mapping) else None
            if not fulltext:
                raise ValueError("Feature requires selected target fulltext")
            # The target Fetch/fulltext is checked as the claims source, but
            # Feature only receives task_info's claim extraction and selected
            # Fetch metadata.  The whole specification is not an agent input.
            _regular_case_file(root, fulltext, "selected target fulltext")
            try:
                info = json.loads((root / "task_info.json").read_text(encoding="utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("Feature task_info is invalid") from exc
            claims_source = info.get("claims_source") if isinstance(info, dict) else None
            declared = claims_source.get("fulltext_sha256") if isinstance(claims_source, dict) else None
            if declared != _regular_case_file(root, fulltext, "selected target fulltext")[2]:
                raise ValueError("selected target fulltext differs from task_info claim-source hash")
        else:
            selected("feature", request.get("feature_task_key"))
    if agent in {"screen"}:
        selected("search", request.get("search_task_key"))
    if agent == "compare":
        candidate_id = request.get("candidate_id")
        fetch_key = request.get("fetch_task_key") or (f"fetch_candidate_{candidate_id}" if isinstance(candidate_id, str) else None)
        if not isinstance(fetch_key, str):
            raise ValueError("Compare requires a selected Fetch task key")
        fetch = _selected_task(root, state, "fetch", task_key=fetch_key)
        bindings.append(fetch)
        fetched = json.loads((root / fetch["path"]).read_text(encoding="utf-8"))
        if fetched.get("status") != "success":
            raise ValueError("Compare requires successful selected Fetch")
        fulltext = fetched.get("file_path")
        path, _full, digest = _regular_case_file(root, fulltext, "selected comparative fulltext")
        candidate_id = request.get("candidate_id")
        documents = state.get("documents")
        document = documents.get(candidate_id) if isinstance(documents, Mapping) and isinstance(candidate_id, str) else None
        if not isinstance(document, Mapping):
            document = documents.get(fetched.get("doc_id")) if isinstance(documents, Mapping) else None
        declared = (
            document.get("fulltext_sha256", document.get("selected_fulltext_sha256", document.get("f_fulltext_sha256")))
            if isinstance(document, Mapping) else None
        )
        if declared != digest or document.get("selected_fulltext_file", document.get("fulltext_file")) != path:
            raise ValueError("selected comparative fulltext differs from registered document path/hash")
        bindings.append({"kind": "comparative_fulltext", "path": path, "sha256": digest, "task_key": fetch_key, "attempt_id": fetch["attempt_id"]})
    if agent in {"judge", "report"}:
        tasks = state.get("tasks", {})
        compare_records = []
        for key, task in tasks.items() if isinstance(tasks, Mapping) else []:
            if (isinstance(task, Mapping) and task.get("agent") == "compare" and task.get("selected_attempt")
                    and task.get("reply_round_id") is None and not str(key).startswith("reply-")):
                binding = selected("compare", key)
                compare = json.loads((root / binding["path"]).read_text(encoding="utf-8"))
                compare_records.append((compare, binding["path"], binding["sha256"]))
        extra_io["compare_document_groups"] = compare_document_groups(root, state, compare_records)
        if agent == "report":
            judge_binding = selected("judge", request.get("judge_task_key"))
            judge = json.loads((root / judge_binding["path"]).read_text(encoding="utf-8"))
            feature_binding = selected("feature", request.get("feature_task_key"))
            feature = json.loads((root / feature_binding["path"]).read_text(encoding="utf-8"))
            semantics_spec = importlib.util.spec_from_file_location(
                "v7_report_semantics", Path(__file__).with_name("report_semantics.py")
            )
            assert semantics_spec and semantics_spec.loader
            semantics = importlib.util.module_from_spec(semantics_spec)
            semantics_spec.loader.exec_module(semantics)
            extra_io["report_semantics"] = semantics.build_projection(feature, judge, compare_records)
            extra_io["report_validation_context"] = copy.deepcopy({
                key: state.get(key) for key in (
                    "coverage_gap_exists", "search_gap_exists", "gap_source_routes",
                    "search_source_priority", "rounds", "paper_rounds", "documents",
                    "review_support_documents", "search_loops", "paper_search_loops",
                )
            })
            extra_io["failure_disclosure"] = _failure_disclosure_rules().build_failure_disclosure(root, state, judge)
            for key, task in tasks.items() if isinstance(tasks, Mapping) else []:
                if (
                    isinstance(task, Mapping) and task.get("selected_attempt")
                    and task.get("agent") in {"fetch", "search", "screen", "paper", "pscreen"}
                    and not _legacy_extension(str(key), task)
                ):
                    selected(task["agent"], key)
            target = state.get("target_patent")
            if isinstance(target, Mapping) and target.get("selected_fulltext_file"):
                path, _full, digest = _regular_case_file(root, target["selected_fulltext_file"], "Report selected target fulltext")
                if digest != target.get("selected_fulltext_sha256"):
                    raise ValueError("Report target fulltext differs from registered hash")
                bindings.append({"kind": "target_fulltext", "path": path, "sha256": digest})
            documents = state.get("documents", {})
            for document in documents.values() if isinstance(documents, Mapping) else []:
                if not isinstance(document, Mapping) or not document.get("selected_fulltext_file"):
                    continue
                path, _full, digest = _regular_case_file(root, document["selected_fulltext_file"], "Report selected document fulltext")
                registered = document.get("fulltext_sha256", document.get("selected_fulltext_sha256", document.get("f_fulltext_sha256")))
                if digest != registered:
                    raise ValueError("Report document fulltext differs from registered hash")
                bindings.append({"kind": "comparative_fulltext", "path": path, "sha256": digest})
            coordination = state.get("coordination", {})
            materials = coordination.get("materials", {}) if isinstance(coordination, Mapping) else {}
            for material_id, material in materials.items() if isinstance(materials, Mapping) else []:
                if not isinstance(material, Mapping):
                    continue
                if material.get("path"):
                    path, _full, digest = _regular_case_file(root, material["path"], "Report source material")
                    if digest != material.get("sha256"):
                        raise ValueError("Report source material differs from registered hash")
                    bindings.append({"kind": "material", "material_id": material_id, "path": path, "sha256": digest})
                normalization = material.get("normalization")
                if isinstance(normalization, Mapping) and normalization.get("status") == "completed":
                    path, _full, digest = _regular_case_file(root, normalization.get("normalized_file"), "Report normalized material")
                    if digest != normalization.get("normalized_sha256"):
                        raise ValueError("Report normalized material differs from registered hash")
                    bindings.append({"kind": "normalized_material", "material_id": material_id, "path": path, "sha256": digest})
    if agent == "search":
        current_round = request.get("round_id")
        rounds = state.get("rounds", {})
        current = rounds.get(current_round) if isinstance(rounds, Mapping) else None
        if isinstance(current, Mapping) and current.get("search_goal") == "gap_search":
            tasks = state.get("tasks", {})
            for key, task in tasks.items() if isinstance(tasks, Mapping) else []:
                if (isinstance(task, Mapping) and task.get("agent") == "compare" and task.get("selected_attempt")
                        and not _legacy_extension(str(key), task)):
                    selected("compare", key)
        for other_round, round_state in rounds.items() if isinstance(rounds, Mapping) else []:
            if other_round == current_round or not isinstance(round_state, Mapping):
                continue
            screen_keys = round_state.get("screen_task_keys") or [round_state.get("screen_task_key")]
            for screen_key in screen_keys if isinstance(screen_keys, list) else []:
                if isinstance(screen_key, str) and isinstance(state.get("tasks", {}).get(screen_key), Mapping) and state["tasks"][screen_key].get("selected_attempt"):
                    selected("screen", screen_key)
        if isinstance(current, Mapping) and current.get("search_goal") == "common_knowledge_evidence":
            selected("judge", request.get("judge_task_key"))
    if agent in {"paper", "pscreen"}:
        round_id = request.get("round_id")
        paper_rounds = state.get("paper_rounds")
        round_state = paper_rounds.get(round_id) if isinstance(paper_rounds, Mapping) else None
        if not isinstance(round_id, str) or not isinstance(round_state, Mapping):
            raise ValueError("Paper/PScreen requires an authoritative paper round")
        if round_state.get("source", "paper") != "paper":
            raise ValueError("Paper/PScreen round source is not paper")
        task_field = "paper_task_key" if agent == "paper" else "pscreen_task_key"
        expected_task_key = round_state.get(task_field) or f"{agent}:{round_id}"
        if request.get("task_key") != expected_task_key:
            raise ValueError(f"{agent} task key differs from its authoritative paper round")
        goal = round_state.get("search_goal")
        if goal not in {"novelty_search", "gap_search", "common_knowledge_evidence"}:
            raise ValueError("Paper/PScreen paper round has an invalid search goal")

        def read_selected_paper(binding: Mapping[str, Any], expected_round: str) -> dict[str, Any]:
            try:
                result = json.loads((root / binding["path"]).read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("selected Paper result is not valid JSON") from exc
            if (
                not isinstance(result, dict)
                or result.get("task_key") != binding.get("task_key")
                or result.get("attempt_id") != binding.get("attempt_id")
                or result.get("round_id") != expected_round
            ):
                raise ValueError("selected Paper result identity differs from its registered round")
            return result

        def paper_candidates(
            binding: Mapping[str, Any], result: Mapping[str, Any], expected_round: str, *, required: bool,
        ) -> list[dict[str, Any]]:
            logs = result.get("logs")
            candidate_path = logs.get("enriched_candidates") if isinstance(logs, Mapping) else None
            if not isinstance(candidate_path, str):
                if required:
                    raise ValueError("selected Paper result lacks its enriched-candidates log")
                return []
            manifest = result.get("evidence_manifest")
            entries = [
                item for item in manifest
                if isinstance(item, Mapping) and item.get("path") == candidate_path
            ] if isinstance(manifest, list) else []
            if len(entries) != 1 or not isinstance(entries[0].get("sha256"), str):
                raise ValueError("Paper enriched-candidates log lacks one exact evidence-manifest binding")
            relative, full, digest = _regular_case_file(root, candidate_path, "Paper enriched-candidates log")
            if entries[0]["sha256"] != digest:
                raise ValueError("Paper enriched-candidates log differs from its registered hash")
            try:
                payload = json.loads(full.read_text(encoding="utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError("Paper enriched-candidates log is not valid JSON") from exc
            if not isinstance(payload, Mapping) or payload.get("round_id") != expected_round or not isinstance(payload.get("candidates"), list):
                raise ValueError("Paper enriched-candidates log identity or candidates are invalid")
            candidate_binding = {
                "kind": "paper_candidates", "path": relative, "sha256": digest,
                "task_key": binding.get("task_key"), "attempt_id": binding.get("attempt_id"),
            }
            bindings.append(candidate_binding)
            return [item for item in payload["candidates"] if isinstance(item, dict)]

        def unique_values(candidates: list[dict[str, Any]], field: str, *, casefold: bool = False) -> list[str]:
            found: dict[str, str] = {}
            for candidate in candidates:
                value = candidate.get(field)
                if not isinstance(value, str) or not value.strip():
                    continue
                key = value.strip().casefold() if casefold else value.strip()
                found.setdefault(key, value.strip())
            return sorted(found.values(), key=lambda value: value.casefold() if casefold else value)

        role_rounds = list(paper_rounds.items())
        current_positions = [index for index, (key, _value) in enumerate(role_rounds) if key == round_id]
        if len(current_positions) != 1:
            raise ValueError("Paper round is not uniquely registered")
        earlier = role_rounds[:current_positions[0]]
        previous_round_id = _paper_previous_round(state, earlier, round_state.get("previous_round_id"))

        task_info_path, task_info_full, _task_info_sha = _regular_case_file(root, "task_info.json", "Paper task_info")
        try:
            task_info_value = json.loads(task_info_full.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Paper task_info is not valid JSON") from exc
        if not isinstance(task_info_value, Mapping):
            raise ValueError("Paper task_info must be an object")
        cutoff = task_info_value.get("prior_art_cutoff_date")
        if not isinstance(cutoff, str) or re.fullmatch(r"[0-9]{8}", cutoff) is None:
            raise ValueError("Paper task_info prior_art_cutoff_date must be YYYYMMDD")

        if agent == "paper":
            attempt_id = request.get("attempt_id")
            attempt_dir = request.get("attempt_dir")
            expected_attempt_dir = (
                f"attempts/{expected_task_key.replace(':', '_')}/{attempt_id}"
                if isinstance(attempt_id, str) else None
            )
            if not isinstance(attempt_dir, str) or attempt_dir != expected_attempt_dir:
                raise ValueError("Paper requires its coordinator-assigned attempt directory")
            all_prior_candidates: list[dict[str, Any]] = []
            prior_result_bindings: dict[str, dict[str, Any]] = {}
            for prior_id, prior_state in earlier:
                if not isinstance(prior_state, Mapping):
                    continue
                prior_task_key = prior_state.get("paper_task_key") or f"paper:{prior_id}"
                task = state.get("tasks", {}).get(prior_task_key)
                if not isinstance(task, Mapping) or not task.get("selected_attempt"):
                    if prior_id == previous_round_id:
                        raise ValueError("second or later Paper round requires its previous selected H result")
                    continue
                prior_binding = selected("paper", prior_task_key)
                prior_result = read_selected_paper(prior_binding, prior_id)
                prior_result_bindings[prior_id] = prior_binding
                all_prior_candidates.extend(paper_candidates(prior_binding, prior_result, prior_id, required=False))
            if previous_round_id is not None:
                previous_binding = prior_result_bindings.get(previous_round_id)
                if previous_binding is None:
                    raise ValueError("Paper previous selected H result is missing")
                role_io_previous = previous_binding["path"]
            else:
                role_io_previous = None

            extra_io.update({
                "paper_search_goal": goal,
                "round_id": round_id,
                "log_dir": attempt_dir + "/logs",
                "known_paper_ids": unique_values(all_prior_candidates, "paper_id"),
                "known_dois": unique_values(all_prior_candidates, "doi", casefold=True),
                "prior_art_cutoff_date": cutoff,
                "paper_call_ledger_version": 1,
                "paper_call_capture_version": 1,
            })
            if role_io_previous is not None:
                extra_io["previous_h_result_file"] = role_io_previous

            previous_a_files = round_state.get("previous_a_result_files")
            if previous_a_files is not None:
                if not isinstance(previous_a_files, list) or any(not isinstance(path, str) for path in previous_a_files):
                    raise ValueError("Paper previous_a_result_files must be an array of selected Compare results")
                for path in previous_a_files:
                    matches = [
                        key for key, task in state.get("tasks", {}).items()
                        if isinstance(task, Mapping) and task.get("agent") == "compare" and task.get("selected_attempt")
                        and any(
                            isinstance(attempt, Mapping)
                            and attempt.get("attempt_id") == task.get("selected_attempt")
                            and attempt.get("output_file") == path
                            for attempt in task.get("attempts", [])
                        )
                    ]
                    if len(matches) != 1:
                        raise ValueError("Paper previous_a_result_files must bind exact selected Compare results")
                    selected("compare", matches[0])
                extra_io["previous_a_result_files"] = list(previous_a_files)
            if "previous_a_confirmation" in round_state:
                extra_io["previous_a_confirmation"] = round_state["previous_a_confirmation"]
            if goal == "gap_search":
                for field in ("target_features", "base_docs", "previous_a_result_files", "previous_a_confirmation"):
                    if field not in round_state:
                        raise ValueError(f"Paper gap round requires registered {field}")
                if not isinstance(round_state.get("target_features"), list) or not isinstance(round_state.get("base_docs"), list):
                    raise ValueError("Paper gap target_features and base_docs must be arrays")
                if not isinstance(round_state.get("previous_a_confirmation"), Mapping):
                    raise ValueError("Paper gap previous_a_confirmation must be an object")
                extra_io["target_features"] = round_state["target_features"]
                extra_io["base_docs"] = round_state["base_docs"]
                extra_io["previous_a_confirmation"] = round_state["previous_a_confirmation"]
                extra_io.setdefault("previous_a_result_files", list(round_state["previous_a_result_files"]))
        else:
            paper_task_key = round_state.get("paper_task_key") or f"paper:{round_id}"
            paper_binding = selected("paper", paper_task_key)
            paper_result = read_selected_paper(paper_binding, round_id)
            candidates = paper_candidates(paper_binding, paper_result, round_id, required=True)
            extra_io.update({
                "paper_search_goal": goal,
                "round_id": round_id,
                "g_result_file": paper_binding["path"],
                "paper_result_file": paper_binding["path"],
                "prior_art_cutoff_date": cutoff,
                "known_dois": unique_values(candidates, "doi", casefold=True),
            })
    bindings = _unique_bindings(bindings)
    if agent == "report":
        # A source already authorized as a selected role result retains that
        # binding; its independent disclosure binding still freezes receipt
        # metadata and is excluded from analytical evidence by Report consumers.
        paths = {item["path"] for item in bindings}
        bindings.extend(item for item in extra_io["failure_disclosure"]["inputs"] if item["path"] not in paths)
    return {**extra_io, "input_files": [item["path"] for item in bindings], "selected_inputs": bindings}


def validate_frozen_io(
    root: Path, state: Mapping[str, Any], attempt: Mapping[str, Any],
    *, require_current_selection: bool = True,
) -> None:
    """Reject stale, missing, or byte-changed registered input snapshots."""
    bindings = attempt.get("selected_inputs")
    if not isinstance(bindings, list):
        raise ValueError("v7 attempt selected_inputs must be an array")
    if attempt.get("input_files") != [item.get("path") for item in bindings if isinstance(item, Mapping)]:
        raise ValueError("v7 attempt input_files differ from selected_inputs")
    tasks = state.get("tasks", {})
    for binding in bindings:
        if not isinstance(binding, Mapping):
            raise ValueError("v7 selected input binding is invalid")
        path, _full, digest = _regular_case_file(root, binding.get("path"), "v7 selected input")
        if digest != binding.get("sha256"):
            raise ValueError(f"v7 input {path!r} changed bytes")
        if binding.get("kind") == "failure_disclosure":
            _result, current_binding = _failure_disclosure_rules().registered_terminal_result(root, state, path)
            if binding != current_binding:
                raise ValueError(f"v7 failure disclosure input {path!r} lost its exact terminal binding")
            continue
        source_key = binding.get("task_key")
        if source_key is not None:
            task = tasks.get(source_key) if isinstance(tasks, Mapping) else None
            if require_current_selection:
                if not isinstance(task, Mapping) or task.get("selected_attempt") != binding.get("attempt_id"):
                    raise ValueError(f"v7 input {path!r} is no longer selected")
            else:
                attempts = task.get("attempts") if isinstance(task, Mapping) else None
                matches = [
                    item for item in attempts
                    if isinstance(item, Mapping) and item.get("attempt_id") == binding.get("attempt_id")
                ] if isinstance(attempts, list) else []
                if len(matches) != 1:
                    raise ValueError(f"v7 historical input {path!r} lost its exact attempt")
                historical = matches[0]
                if historical.get("output_file") == path and historical.get("result_sha256") != digest:
                    raise ValueError(f"v7 historical input {path!r} differs from its recorded result")
    io = attempt.get("role_io")
    if isinstance(io, Mapping) and "failure_disclosure" in io:
        rules = _failure_disclosure_rules()
        rules.validate_frozen_disclosure(root, io["failure_disclosure"])
        for binding in io["failure_disclosure"]["inputs"]:
            _result, current_binding = rules.registered_terminal_result(root, state, binding["path"])
            if binding != current_binding:
                raise ValueError("Report failure disclosure lost its original registered source")
        for binding in io["failure_disclosure"]["unavailable_inputs"]:
            if binding != rules.registered_terminal_binding(state, binding["path"], "missing"):
                raise ValueError("Report unavailable failure disclosure lost its original registered source")
        if require_current_selection:
            judges = [item for item in bindings if item.get("kind") == "judge"]
            if len(judges) != 1:
                raise ValueError("Report failure disclosure requires one frozen Judge input")
            judge = json.loads((root / judges[0]["path"]).read_text(encoding="utf-8"))
            observed = rules.build_failure_disclosure(root, state, judge)
            if io["failure_disclosure"] != observed:
                raise ValueError("Report failure disclosure changed after dispatch")
    if require_current_selection and isinstance(io, Mapping) and "compare_document_groups" in io:
        records = [
            (json.loads((root / item["path"]).read_text(encoding="utf-8")), item["path"], item["sha256"])
            for item in bindings if item.get("kind") == "compare"
        ]
        if io["compare_document_groups"] != compare_document_groups(root, state, records):
            raise ValueError("v7 frozen compare_document_groups differs from selected identity provenance")
