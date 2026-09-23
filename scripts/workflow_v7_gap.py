#!/usr/bin/env python3
"""Evidence-bound contract-7 gap-source progression.

This module derives route state from registered rounds, selected results and
their immutable hashes.  Callers use :func:`prepare_source_transition` inside
the state writer's locked callback and install the returned route/projection
in the same transaction as closing the source round.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]


def _module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V7 = _module("workflow_v7_gap_contract", "workflow_v7.py")
BUDGET = _module("workflow_v7_gap_budget", "workflow_v7_budget.py")


def _round_table(state: Mapping[str, Any], source: str) -> Mapping[str, Any]:
    field = {"patent": "rounds", "paper": "paper_rounds", "web": "web_search_rounds"}.get(source)
    value = state.get(field) if field else None
    return value if isinstance(value, Mapping) else {}


def _round_state(state: Mapping[str, Any], source: str, round_id: str) -> Mapping[str, Any] | None:
    value = _round_table(state, source).get(round_id)
    return value if isinstance(value, Mapping) else None


def _selected_result(
    root: Path, state: Mapping[str, Any], task_key: object, role: str,
    round_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    if (not isinstance(task, Mapping) or task.get("agent") != role
            or task.get("status") not in {"completed", "late_completed"}):
        return None
    selected = task.get("selected_attempt")
    attempts = task.get("attempts")
    matches = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected] if isinstance(attempts, list) else []
    if len(matches) != 1:
        return None
    attempt = dict(matches[0])
    if attempt.get("status") not in {"completed", "late_completed"}:
        return None
    try:
        rel, full, digest = V7._regular_case_file(root, attempt.get("output_file"), f"selected gap {role} result")
        raw = full.read_bytes()
        result = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    if (not isinstance(result, dict) or digest != attempt.get("result_sha256")
            or result.get("task_key") != task_key
            or result.get("attempt_id") != selected):
        return None
    if role in {"fetch", "compare"}:
        source = result.get("source") if role == "fetch" else result.get("source")
        source_round_id = source.get("source_round_id") if isinstance(source, Mapping) else result.get("source_round_id")
        if source_round_id != round_id:
            return None
    elif result.get("round_id") != round_id:
        return None
    if attempt.get("contract_version") == 7:
        try:
            V7.validate_frozen_io(root, state, attempt)
        except (OSError, ValueError):
            return None
    return {"task_key": str(task_key), "status": str(task.get("status")), **dict(task)}, attempt, {
        "result": result, "path": rel, "sha256": digest,
    }


def _witness_ref(task_key: str, attempt: Mapping[str, Any], output: Mapping[str, Any]) -> dict[str, str]:
    return {
        "task_key": task_key,
        "attempt_id": str(attempt["attempt_id"]),
        "result_file": str(output["path"]),
        "result_sha256": str(output["sha256"]),
    }


def _matrix_coverage(result: Mapping[str, Any]) -> set[str]:
    matrix = result.get("feature_matrix")
    if not isinstance(matrix, list):
        return set()
    return {
        row["feature_id"]
        for row in matrix
        if isinstance(row, Mapping)
        and isinstance(row.get("feature_id"), str)
        and row.get("match_status") in {"full", "equivalent"}
    }


def _selected_comparisons(
    root: Path, state: Mapping[str, Any], round_id: str,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], set[str]]]:
    tasks = state.get("tasks")
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
    found: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], set[str]]] = []
    if not isinstance(tasks, Mapping):
        return found
    for task_key, task in tasks.items():
        if not isinstance(task, Mapping) or task.get("agent") != "compare":
            continue
        candidate_id = task.get("candidate_id")
        candidate = candidates.get(candidate_id) if isinstance(candidates, Mapping) else None
        if not isinstance(candidate, Mapping) or candidate.get("source_round_id") != round_id:
            continue
        selected = _selected_result(root, state, task_key, "compare", round_id)
        if selected is None:
            continue
        compare_task, compare_attempt, compare_output = selected
        result = compare_output["result"]
        compare_source = result.get("source")
        compare_round_id = compare_source.get("source_round_id") if isinstance(compare_source, Mapping) else result.get("source_round_id")
        if compare_round_id != round_id or compare_attempt.get("candidate_id") != candidate_id:
            continue
        fetch_key = task.get("source_fetch_task_key")
        fetch = _selected_result(root, state, fetch_key, "fetch", round_id)
        if fetch is None:
            continue
        fetch_task, fetch_attempt, fetch_output = fetch
        source = fetch_attempt.get("source")
        result_source = fetch_output["result"].get("source")
        result_round = result_source.get("source_round_id") if isinstance(result_source, Mapping) else None
        if (not isinstance(source, Mapping) or source.get("source_candidate_id") != candidate_id
                or source.get("source_round_id") != round_id
                or not isinstance(result_source, Mapping)
                or result_source.get("source_candidate_id") != candidate_id
                or result_round != round_id):
            continue
        fetch_ref = _witness_ref(str(fetch_key), fetch_attempt, fetch_output)
        compare_ref = _witness_ref(str(task_key), compare_attempt, compare_output)
        evidence = {"fetch": fetch_ref, "compare": compare_ref}
        found.append((compare_task, compare_attempt, {"evidence": evidence, "result": result}, _matrix_coverage(result)))
    return found


def collect_source_coverage(
    root: Path, state: Mapping[str, Any], route_id: str, source: str, round_id: str,
) -> tuple[set[str], list[dict[str, str]]]:
    """Re-derive covered feature IDs and exact selected evidence for a route source."""
    route_table = state.get("gap_source_routes")
    route = route_table.get(route_id) if isinstance(route_table, Mapping) else None
    round_state = _round_state(state, source, round_id)
    if not isinstance(route, Mapping) or not isinstance(round_state, Mapping):
        return set(), []
    if round_state.get("gap_route_id") != route_id or round_state.get("status") != "completed":
        return set(), []

    evidence: list[dict[str, str]] = []
    covered: set[str] = set()
    if source == "patent":
        task_keys = [round_state.get("search_task_key")]
        screen_keys = round_state.get("screen_task_keys")
        if isinstance(screen_keys, list):
            task_keys.extend(screen_keys)
        elif isinstance(round_state.get("screen_task_key"), str):
            task_keys.append(round_state.get("screen_task_key"))
        for task_key in task_keys:
            role = "screen" if task_key in (screen_keys if isinstance(screen_keys, list) else [round_state.get("screen_task_key")]) else "search"
            selected = _selected_result(root, state, task_key, role, round_id)
            if selected is None:
                continue
            key, attempt, output = selected
            evidence.append(_witness_ref(str(task_key), attempt, output))
            if role == "screen":
                coverage = output["result"].get("coverage_observations")
                values = coverage.get("covered_feature_ids") if isinstance(coverage, Mapping) else None
                if isinstance(values, list) and all(isinstance(item, str) for item in values):
                    covered.update(values)
    elif source == "paper":
        for role, task_key_field in (("paper", "paper_task_key"), ("pscreen", "pscreen_task_key")):
            task_key = round_state.get(task_key_field)
            selected = _selected_result(root, state, task_key, role, round_id)
            if selected is None:
                continue
            _task, attempt, output = selected
            evidence.append(_witness_ref(str(task_key), attempt, output))
            # PScreen's covered_feature_ids is not independently derived by the
            # current business validator. Paper coverage therefore requires a
            # selected, source-bound Compare feature matrix below.
    elif source == "web":
        task_key = round_state.get("web_search_task_key")
        selected = _selected_result(root, state, task_key, "search", round_id)
        if selected is not None:
            _task, attempt, output = selected
            result = output["result"]
            if result.get("status") == "completed" and result.get("provider_status") == "success" and result.get("outcome") == "accepted":
                evidence.append(_witness_ref(str(task_key), attempt, output))
    else:
        return set(), []

    for _task, _attempt, output, values in _selected_comparisons(root, state, round_id):
        covered.update(values)
        evidence.extend(output["evidence"].values())
    targets = route.get("target_feature_ids")
    target_set = set(targets) if isinstance(targets, list) and all(isinstance(item, str) for item in targets) else set()
    covered &= target_set
    unique: dict[tuple[str, str], dict[str, str]] = {}
    for item in evidence:
        unique[(item["task_key"], item["attempt_id"])] = item
    return covered, sorted(unique.values(), key=lambda item: (item["task_key"], item["attempt_id"]))


def validate_route_witnesses(
    root: Path, state: Mapping[str, Any], route_id: str, route: Mapping[str, Any], errors: list[str] | None = None,
) -> set[str]:
    """Return only revalidated route coverage; stale selected pointers fail closed."""
    findings = errors if errors is not None else []
    witnesses = route.get("coverage_witnesses", [])
    if not isinstance(witnesses, list):
        findings.append(f"gap route {route_id!r} coverage_witnesses must be an array")
        return set()
    covered: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for witness in witnesses:
        if not isinstance(witness, Mapping):
            findings.append(f"gap route {route_id!r} has an invalid coverage witness")
            continue
        source, round_id = witness.get("source"), witness.get("round_id")
        identity = (source, round_id) if isinstance(source, str) and isinstance(round_id, str) else None
        if identity is None or identity in seen or source not in {"patent", "paper", "web"}:
            findings.append(f"gap route {route_id!r} has a duplicate or invalid coverage witness identity")
            continue
        seen.add(identity)
        expected_features = witness.get("covered_feature_ids")
        expected_evidence = witness.get("selected_evidence")
        actual_features, actual_evidence = collect_source_coverage(root, state, route_id, source, round_id)
        if (not isinstance(expected_features, list) or not all(isinstance(item, str) for item in expected_features)
                or set(expected_features) != actual_features or expected_evidence != actual_evidence):
            findings.append(f"gap route {route_id!r} coverage witness for {source}/{round_id} no longer matches selected hashed evidence")
            continue
        covered.update(actual_features)
    targets = route.get("target_feature_ids")
    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
        return set()
    return covered & set(targets)


def validate_route_state(
    root: Path, state: Mapping[str, Any], route_id: str, route: Mapping[str, Any], errors: list[str],
) -> set[str]:
    """Validate contract-7 route projections and return rechecked covered IDs."""
    source_order = route.get("source_order")
    targets = route.get("target_feature_ids")
    progress = route.get("source_progress")
    if (not isinstance(source_order, list) or len(source_order) != 3
            or set(source_order) != {"patent", "paper", "web"}):
        errors.append(f"gap route {route_id!r} source_order must be one patent/paper/web permutation")
        return set()
    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
        return set()
    if not isinstance(progress, Mapping):
        return set()
    ranked = [name for name in source_order if name in {"patent", "paper"}]
    if route.get("preferred") != ranked[0] or route.get("fallback") != ranked[1]:
        errors.append(f"gap route {route_id!r} preferred/fallback differ from frozen source_order")
    origin_errors: list[str] = []
    origin_features = _source_gap_features(root, state, route, origin_errors)
    if origin_errors:
        errors.extend(f"gap route {route_id!r}: {item}" for item in origin_errors)
    declared_origin = route.get("origin_gap_feature_ids")
    if (not isinstance(declared_origin, list) or not all(isinstance(item, str) for item in declared_origin)
            or set(declared_origin) != origin_features or not set(targets) <= origin_features):
        errors.append(f"gap route {route_id!r} target/origin feature IDs differ from its selected source evidence")
    covered = validate_route_witnesses(root, state, route_id, route, errors)
    expected_remaining = sorted(set(targets) - covered)
    remaining = route.get("remaining_feature_ids")
    if remaining != expected_remaining:
        errors.append(f"gap route {route_id!r} remaining_feature_ids differ from its revalidated coverage witnesses")

    terminal = {"completed", "failed", "blocked", "not_needed"}
    for index, source in enumerate(source_order):
        value = progress.get(source)
        if value != "not_started" and any(progress.get(prior) not in terminal for prior in source_order[:index]):
            errors.append(f"gap route {route_id!r} advanced {source} before the prior source_order entries terminated")
    status, reason = route.get("status"), route.get("completion_reason")
    if status == "running":
        policy_block = route.get("policy_block")
        if isinstance(policy_block, Mapping):
            blocked_source = policy_block.get("source")
            if (blocked_source not in source_order or progress.get(blocked_source) != "blocked"
                    or any(progress.get(prior) not in terminal for prior in source_order[:source_order.index(blocked_source)])):
                errors.append(f"gap route {route_id!r} policy_block does not identify the next blocked source")
        elif sum(1 for source in source_order if progress.get(source) == "running") != 1:
            errors.append(f"gap route {route_id!r} requires one currently authorized source")
    elif status == "completed" and reason == "covered_by_ordered_source":
        completion_source = route.get("completion_source")
        if (completion_source not in source_order or remaining
                or progress.get(completion_source) != "completed"):
            errors.append(f"gap route {route_id!r} ordered-source completion lacks complete selected coverage")
        elif not any(
            isinstance(witness, Mapping) and witness.get("source") == completion_source
            for witness in route.get("coverage_witnesses", [])
        ):
            errors.append(f"gap route {route_id!r} completion source has no selected feature witness")
        elif any(progress.get(later) != "not_needed" for later in source_order[source_order.index(completion_source) + 1:]):
            errors.append(f"gap route {route_id!r} later source was not marked not_needed after coverage")
    elif status == "completed" and reason == "all_sources_terminated":
        if not remaining or any(progress.get(source) not in terminal for source in source_order):
            errors.append(f"gap route {route_id!r} all_sources_terminated requires terminal sources and residual features")
    return covered


def _source_gap_features(root: Path, state: Mapping[str, Any], route: Mapping[str, Any], errors: list[str]) -> set[str]:
    source_evidence = route.get("source_evidence")
    if not isinstance(source_evidence, list) or not source_evidence:
        errors.append("contract-7 gap route requires exact source_evidence")
        return set()
    all_features: set[str] = set()
    for item in source_evidence:
        if not isinstance(item, Mapping):
            errors.append("gap route source_evidence entry is invalid")
            continue
        task_key, attempt_id, result_file, digest = (
            item.get("task_key"), item.get("attempt_id"), item.get("result_file"), item.get("result_sha256"),
        )
        task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), Mapping) else None
        attempts = task.get("attempts") if isinstance(task, Mapping) else None
        attempt = next((value for value in attempts if isinstance(value, Mapping) and value.get("attempt_id") == attempt_id), None) if isinstance(attempts, list) else None
        if (not isinstance(task, Mapping) or task.get("selected_attempt") != attempt_id or not isinstance(attempt, Mapping)
                or attempt.get("output_file") != result_file or attempt.get("result_sha256") != digest):
            errors.append("gap route origin no longer points to the exact selected result")
            continue
        try:
            relative, full, actual_digest = V7._regular_case_file(root, result_file, "gap route origin result")
            result = json.loads(full.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            errors.append("gap route origin result is unreadable")
            continue
        if relative != result_file or actual_digest != digest or not isinstance(result, dict):
            errors.append("gap route origin result hash changed")
            continue
        feature_ids = set(result.get("gap_features_for_search", [])) if isinstance(result.get("gap_features_for_search"), list) else set()
        coverage = result.get("coverage_observations")
        if isinstance(coverage, Mapping):
            for field in ("gap_features_for_search", "unsearched_essential_feature_ids"):
                values = coverage.get(field)
                if isinstance(values, list):
                    feature_ids.update(item for item in values if isinstance(item, str))
        if not feature_ids:
            errors.append(f"gap route origin {result_file!r} has no explicit feature IDs to resolve")
        all_features.update(item for item in feature_ids if isinstance(item, str))
    return all_features


def resolved_gap_source_task_keys(task_dir: Path, state: Mapping[str, Any]) -> set[str]:
    """Find selected gap-origin tasks whose entire explicit gap is now covered."""
    root = Path(task_dir)
    routes = state.get("gap_source_routes")
    if not isinstance(routes, Mapping):
        return set()
    resolved: set[str] = set()
    for route_id, route in routes.items():
        if (not isinstance(route_id, str) or not isinstance(route, Mapping)
                or route.get("status") != "completed"
                or route.get("completion_reason") != "covered_by_ordered_source"
                or route.get("remaining_feature_ids") != []):
            continue
        validation_errors: list[str] = []
        covered = validate_route_state(root, state, route_id, route, validation_errors)
        origin_errors: list[str] = []
        origin = _source_gap_features(root, state, route, origin_errors)
        if validation_errors or origin_errors or not origin or not origin <= covered:
            continue
        for item in route.get("source_evidence", []):
            if isinstance(item, Mapping) and isinstance(item.get("task_key"), str):
                resolved.add(item["task_key"])
    return resolved


def _pending_route_obligations(state: Mapping[str, Any], route_id: str, source: str, round_id: str) -> list[str]:
    round_state = _round_state(state, source, round_id)
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
    obligations = coordination.get("obligations") if isinstance(coordination, Mapping) else None
    if (not isinstance(round_state, Mapping) or round_state.get("gap_route_id") != route_id
            or not isinstance(candidates, Mapping) or not isinstance(obligations, Mapping)):
        return []
    pending: list[str] = []
    for obligation_id, obligation in obligations.items():
        if not isinstance(obligation, Mapping) or obligation.get("action") not in {"fetch", "compare"}:
            continue
        if obligation.get("status") not in {"required", "in_progress", "blocked"}:
            continue
        candidate_id = obligation.get("candidate_id")
        candidate = candidates.get(candidate_id) if isinstance(candidates, Mapping) else None
        if isinstance(candidate, Mapping) and candidate.get("source_round_id") == round_id:
            pending.append(str(obligation_id))
    return sorted(pending)


def _all_route_flags(state: Mapping[str, Any], root: Path) -> tuple[bool, bool]:
    routes = state.get("gap_source_routes")
    pending = False
    gap = False
    if isinstance(routes, Mapping):
        for route in routes.values():
            if not isinstance(route, Mapping):
                continue
            progress = route.get("source_progress")
            pending = pending or route.get("status") in {"running", "resolved"} or (
                isinstance(progress, Mapping) and any(value == "running" for value in progress.values())
            )
            remaining = route.get("remaining_feature_ids", route.get("target_feature_ids", []))
            if isinstance(remaining, list) and remaining:
                gap = True
    for source, field in (("patent", "rounds"), ("paper", "paper_rounds"), ("web", "web_search_rounds")):
        rounds = state.get(field)
        if isinstance(rounds, Mapping):
            pending = pending or any(
                isinstance(value, Mapping) and value.get("search_goal") == "gap_search"
                and value.get("status") in {"registered", "running"}
                for value in rounds.values()
            )
    for field in ("search_loops", "paper_search_loops", "web_search_loops"):
        loops = state.get(field)
        if isinstance(loops, Mapping):
            pending = pending or any(
                isinstance(value, Mapping) and value.get("status") in {"registered", "running"}
                for value in loops.values()
            )
    resolved_tasks = resolved_gap_source_task_keys(root, state)
    tasks = state.get("tasks")
    if isinstance(tasks, Mapping):
        coordination = state.get("coordination")
        candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
        for task_key, task in tasks.items():
            if not isinstance(task, Mapping) or task.get("agent") not in {"search", "screen", "pscreen", "compare"}:
                continue
            round_id = task.get("round_id")
            if task.get("agent") == "compare" and not isinstance(round_id, str):
                candidate = candidates.get(task.get("candidate_id")) if isinstance(candidates, Mapping) else None
                source = task.get("source")
                round_id = (
                    task.get("source_round_id")
                    or (candidate.get("source_round_id") if isinstance(candidate, Mapping) else None)
                    or (source.get("source_round_id") if isinstance(source, Mapping) else None)
                )
            selected = _selected_result(
                root, state, task_key, str(task.get("agent")),
                round_id if isinstance(round_id, str) else None,
            )
            if selected is None:
                continue
            result = selected[2]["result"]
            coverage = result.get("coverage_observations")
            has_gap = (
                result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True
                or bool(result.get("gap_features_for_search"))
                or isinstance(coverage, Mapping) and any(bool(coverage.get(name)) for name in (
                    "gap_features_for_search", "unsearched_essential_feature_ids",
                    "ungrounded_covered_feature_ids", "narrowing_terms_required_by_all_accepted_queries",
                ))
            )
            if has_gap and task_key not in resolved_tasks:
                gap = True
    return gap, pending


def _project_source_loop_terminal(
    state: dict[str, Any], source: str, round_id: str, source_status: str,
    route: Mapping[str, Any],
) -> None:
    """Project this source's loop terminal before deriving global pending flags."""
    round_state = _round_state(state, source, round_id)
    goal = round_state.get("search_goal") if isinstance(round_state, Mapping) else None
    field = {
        "patent": "search_loops",
        "paper": "paper_search_loops",
        "web": "web_search_loops",
    }.get(source)
    loops = state.get(field) if field else None
    loop = loops.get(goal) if isinstance(loops, dict) and isinstance(goal, str) else None
    if not isinstance(loop, dict):
        return
    if loop.get("round_id") not in {None, round_id}:
        return
    projected_loop = dict(loop)
    projected_loop["round_id"] = round_id
    if source_status == "completed":
        complete = not route.get("remaining_feature_ids")
        projected_loop.update({
            "status": "completed",
            "termination_reason": "coverage_confirmed" if complete else "stagnation_with_incomplete_coverage",
            "coverage_complete": complete,
        })
    else:
        projected_loop["status"] = source_status
        projected_loop.setdefault("termination_reason", f"{source_status}_source_terminal")
        projected_loop["coverage_complete"] = False
    loops[goal] = projected_loop


def _next_source_block(state: Mapping[str, Any], source: str) -> str | None:
    coordination = state.get("coordination")
    policy = coordination.get("policy") if isinstance(coordination, Mapping) else None
    hard = policy.get("hard") if isinstance(policy, Mapping) else None
    if isinstance(hard, Mapping):
        if hard.get("stop") is True:
            return "user hard stop blocks further gap retrieval"
        forbidden = hard.get("forbidden_sources", [])
        if isinstance(forbidden, list) and source in forbidden:
            return f"user hard policy forbids {source}"
        attempt_budget = hard.get("attempt_budget")
        if type(attempt_budget) is int and state.get("attempts_used", 0) >= attempt_budget:
            return "user attempt budget is exhausted"
        call_budget = hard.get("provider_call_budget")
        used = state.get("provider_calls_used", 0)
        if type(used) is not int or used < 0:
            return "verified provider-call count is invalid"
        try:
            unresolved = BUDGET.unresolved_reservations(state)
        except ValueError as exc:
            return str(exc)
        if type(call_budget) is int and used + unresolved >= call_budget:
            return "user provider-call budget is exhausted"
    return None


def _terminal_failure_receipt(
    root: Path, state: Mapping[str, Any], route_id: str, source: str, round_id: str,
    receipt: Mapping[str, Any] | None, terminal_status: str,
) -> tuple[str, str, int] | None:
    if not isinstance(receipt, Mapping):
        raise ValueError("failed/blocked gap source requires its exact official failure receipt")
    task_key, attempt_id = receipt.get("task_key"), receipt.get("attempt_id")
    result_file, expected_sha = receipt.get("result_file"), receipt.get("result_sha256")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [(index, item) for index, item in enumerate(attempts) if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if len(matches) != 1 or not isinstance(task, Mapping):
        raise ValueError("failed gap source receipt does not match one registered attempt")
    index, attempt = matches[0]
    if (attempt.get("contract_version") != 7 or attempt.get("output_file") != result_file
            or attempt.get("status") not in {"running", terminal_status}
            or task.get("status") not in {"running", terminal_status}
            or task.get("selected_attempt") is not None):
        raise ValueError("failed gap source receipt is not the exact unselected v7 terminal attempt")
    round_state = _round_state(state, source, round_id)
    if not isinstance(round_state, Mapping) or round_state.get("gap_route_id") != route_id:
        raise ValueError("failed gap source receipt round differs from the registered route")
    expected_keys: set[str] = set()
    if source == "patent":
        if isinstance(round_state.get("search_task_key"), str):
            expected_keys.add(round_state["search_task_key"])
        screens = round_state.get("screen_task_keys")
        if isinstance(screens, list):
            expected_keys.update(item for item in screens if isinstance(item, str))
    elif source == "paper":
        for field in ("paper_task_key", "pscreen_task_key"):
            if isinstance(round_state.get(field), str):
                expected_keys.add(round_state[field])
    else:
        if isinstance(round_state.get("web_search_task_key"), str):
            expected_keys.add(round_state["web_search_task_key"])
    if task_key not in expected_keys:
        raise ValueError("failed gap source receipt task is not registered to its route round")
    attempt_round = attempt.get("paper_round_id", attempt.get("round_id"))
    if attempt_round != round_id:
        raise ValueError("failed gap source receipt attempt belongs to another round")
    try:
        relative, full, digest = V7._regular_case_file(root, result_file, "failed gap source result")
        result = json.loads(full.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("failed gap source result is unreadable") from exc
    if (relative != result_file or digest != expected_sha or digest != receipt.get("result_sha256")
            or attempt.get("result_sha256") not in {None, digest}
            or not isinstance(result, dict) or result.get("task_key") != task_key
            or result.get("attempt_id") != attempt_id or result.get("round_id") != round_id):
        raise ValueError("failed gap source result identity/hash differs from its official receipt")
    expected_result_status = "failed_mcp_unavailable" if source == "paper" and task.get("agent") == "paper" else terminal_status
    if result.get("status") != expected_result_status:
        raise ValueError("failed gap source result has the wrong typed terminal status")
    if attempt.get("status") == "running":
        projected_task = dict(task)
        projected_attempts = list(attempts)
        projected_attempts[index] = {**dict(attempt), "status": terminal_status, "result_sha256": digest}
        projected_task["attempts"] = projected_attempts
        projected_task["status"] = terminal_status
        projected_tasks = dict(tasks)
        projected_tasks[str(task_key)] = projected_task
        # The returned indexes let the caller's locked state transition keep
        # the attempt identity explicit while the route projection is derived.
        return str(task_key), str(attempt_id), index
    return str(task_key), str(attempt_id), index


def prepare_source_transition(
    state_path: Path,
    current: Mapping[str, Any],
    route_id: str,
    source: str,
    round_id: str,
    source_status: str,
    reason: str,
    terminal_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the next route state from a source closed within the caller's lock."""
    if source not in {"patent", "paper", "web"} or source_status not in {"completed", "failed", "blocked"}:
        raise ValueError("gap route transition source/status is invalid")
    route_table = current.get("gap_source_routes")
    old_route = route_table.get(route_id) if isinstance(route_table, Mapping) else None
    if not isinstance(old_route, Mapping) or old_route.get("status") not in {"running", "resolved"}:
        raise ValueError("gap route transition requires an active registered route")
    progress = old_route.get("source_progress")
    order = old_route.get("source_order")
    targets = old_route.get("target_feature_ids")
    if (not isinstance(progress, Mapping) or not isinstance(order, list) or len(order) != 3
            or set(order) != {"patent", "paper", "web"} or not isinstance(targets, list)):
        raise ValueError("gap route transition metadata is invalid")
    preterminal_failure = source_status in {"failed", "blocked"} and progress.get(source) == source_status
    if progress.get(source) != "running" and not preterminal_failure:
        raise ValueError(f"gap route has not authorized {source}")
    failure_attempt: tuple[str, str, int] | None = None
    if source_status in {"failed", "blocked"}:
        failure_attempt = _terminal_failure_receipt(
            Path(state_path).parent, current, route_id, source, round_id, terminal_receipt, source_status,
        )
    pending = _pending_route_obligations(current, route_id, source, round_id)
    if pending:
        raise ValueError("gap route source still has required Fetch/Compare obligations: " + ", ".join(pending[:5]))

    projected = copy.deepcopy(dict(current))
    projected_route = copy.deepcopy(dict(old_route))
    projected_round = _round_state(projected, source, round_id)
    if not isinstance(projected_round, dict) or projected_round.get("gap_route_id") != route_id:
        raise ValueError("gap route source round is not registered to this route")
    if projected_round.get("status") not in {"registered", "running", "completed", "failed", "blocked"}:
        raise ValueError("gap route source round status is not terminalizable")
    projected_round["status"] = source_status
    projected_route["source_progress"] = dict(progress)
    projected_route["source_progress"][source] = source_status
    if failure_attempt is not None:
        task_key, attempt_id, attempt_index = failure_attempt
        task = projected["tasks"][task_key]
        attempts = list(task.get("attempts", []))
        attempts[attempt_index] = {**attempts[attempt_index], "status": source_status, "result_sha256": terminal_receipt.get("result_sha256")}
        task["attempts"] = attempts
        task["status"] = source_status

    route_errors: list[str] = []
    already_covered = validate_route_witnesses(Path(state_path).parent, projected, route_id, projected_route, route_errors)
    if route_errors:
        raise ValueError("gap route has stale prior coverage witness: " + "; ".join(route_errors[:4]))
    witness_list = list(projected_route.get("coverage_witnesses", []))
    if source_status == "completed":
        features, evidence = collect_source_coverage(Path(state_path).parent, projected, route_id, source, round_id)
        if features:
            witness = {
                "source": source,
                "round_id": round_id,
                "covered_feature_ids": sorted(features),
                "selected_evidence": evidence,
            }
            identity = (source, round_id)
            if any(isinstance(item, Mapping) and (item.get("source"), item.get("round_id")) == identity for item in witness_list):
                raise ValueError("gap route already has a witness for this source round")
            witness_list.append(witness)
            projected_route["coverage_witnesses"] = witness_list
            already_covered.update(features)

    remaining = sorted(set(targets) - already_covered)
    projected_route["remaining_feature_ids"] = remaining
    if not remaining:
        projected_route["status"] = "completed"
        projected_route["completion_reason"] = "covered_by_ordered_source"
        projected_route["completion_source"] = source
        index = order.index(source)
        for later in order[index + 1:]:
            if projected_route["source_progress"].get(later) in {"not_started", "not_needed"}:
                projected_route["source_progress"][later] = "not_needed"
        outcome = "covered"
    else:
        next_source = None
        projected_route.pop("policy_block", None)
        for candidate_source in order:
            source_progress = projected_route["source_progress"].get(candidate_source)
            if source_progress != "not_started":
                continue
            block_reason = _next_source_block(projected, candidate_source)
            if block_reason is None:
                next_source = candidate_source
                projected_route["source_progress"][candidate_source] = "running"
                break
            if block_reason == f"user hard policy forbids {candidate_source}":
                skipped = projected_route.setdefault("source_skip_reasons", {})
                skipped[candidate_source] = block_reason
                projected_route["source_progress"][candidate_source] = "blocked"
                continue
            projected_route["source_progress"][candidate_source] = "blocked"
            projected_route["policy_block"] = {"source": candidate_source, "reason": block_reason}
            break
        if next_source is not None:
            projected_route["status"] = "running"
            projected_route["completion_reason"] = None
            projected_route.pop("completion_source", None)
            outcome = "advanced"
        elif isinstance(projected_route.get("policy_block"), Mapping):
            # Keep remaining evidence visible as pending instead of declaring
            # a budget- or stop-blocked route exhausted.
            projected_route["status"] = "running"
            projected_route["completion_reason"] = None
            projected_route.pop("completion_source", None)
            outcome = "policy_blocked"
        elif all(projected_route["source_progress"].get(name) in {"completed", "failed", "blocked", "not_needed"} for name in order):
            projected_route["status"] = "completed"
            projected_route["completion_reason"] = "all_sources_terminated"
            projected_route.pop("completion_source", None)
            outcome = "exhausted_with_gap"
        else:
            raise ValueError("gap route has no authorized next source and is not terminal")
    projected["gap_source_routes"][route_id] = projected_route
    _project_source_loop_terminal(projected, source, round_id, source_status, projected_route)
    coverage_gap, search_pending = _all_route_flags(projected, Path(state_path).parent)
    projected["coverage_gap_exists"] = coverage_gap
    projected["search_work_pending"] = search_pending
    return {
        "route": projected_route,
        "coverage_gap_exists": coverage_gap,
        "search_work_pending": search_pending,
        "outcome": outcome,
        "next_source": next((name for name, value in projected_route["source_progress"].items() if value == "running"), None),
        "reason": reason.strip(),
    }
