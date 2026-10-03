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
import os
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
REPLY_SECURITY = _module("workflow_v7_gap_reply_security", "reply_security.py")


def is_local_retrieval_diagnostic(raw: object) -> bool:
    """Use the existing Search-ledger distinction for non-provider diagnostics."""
    return isinstance(raw, Mapping) and (
        raw.get("upstream_called") is False
        or raw.get("status") in {"local_invalid", "invalid_local_arguments"}
    )


def validate_local_retrieval_diagnostic(raw: Mapping[str, Any]) -> None:
    """A local diagnostic retained beside empty windows cannot carry provider evidence."""
    if (not is_local_retrieval_diagnostic(raw) or raw.get("upstream_called") is True
            or raw.get("provider_calls_used", 0) != 0 or raw.get("results") not in (None, [])
            or raw.get("total_results", 0) != 0):
        raise ValueError("local retrieval diagnostic conflicts with zero provider calls or candidates")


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


def _historical_result(
    root: Path, state: Mapping[str, Any], item: Mapping[str, Any], role: str,
    round_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """Read an accepted old attempt by its immutable receipt, independent of selection."""
    task_key, attempt_id = item.get("task_key"), item.get("attempt_id")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [
        value for value in attempts
        if isinstance(value, Mapping) and value.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    if not isinstance(task, Mapping) or task.get("agent") != role or len(matches) != 1:
        return None
    attempt = dict(matches[0])
    if attempt.get("status") not in {"completed", "late_completed"}:
        return None
    try:
        rel, full, digest = V7._regular_case_file(root, item.get("result_file"), "historical gap result")
        result = json.loads(full.read_text(encoding="utf-8"))
        if attempt.get("contract_version") == 7:
            V7.validate_frozen_io(root, state, attempt, require_current_selection=False)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    if (not isinstance(result, dict) or rel != attempt.get("output_file")
            or digest != item.get("result_sha256") or digest != attempt.get("result_sha256")
            or result.get("task_key") != task_key or result.get("attempt_id") != attempt_id):
        return None
    if role in {"fetch", "compare"}:
        source = result.get("source")
        result_round = source.get("source_round_id") if isinstance(source, Mapping) else result.get("source_round_id")
        legacy_direct_fetch = (
            role == "fetch" and round_id is None
            and result.get("mode") == "comparative_docs"
            and result.get("search_goal") == "user_provided"
            and result_round in {None, "user_provided"}
        )
        if result_round != round_id and not legacy_direct_fetch:
            return None
    elif result.get("round_id") != round_id:
        return None
    return dict(task), attempt, {"result": result, "path": rel, "sha256": digest}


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
        selected = _selected_result(root, state, task_key, "compare", round_id)
        if selected is None:
            continue
        compare_task, compare_attempt, compare_output = selected
        # v7 stores Compare's candidate identity on the attempt, while the
        # task keeps only source_fetch_task_key.  Read the selected attempt
        # first so downstream gap projection uses the same authoritative ID.
        candidate_id = compare_attempt.get("candidate_id")
        candidate = candidates.get(candidate_id) if isinstance(candidates, Mapping) else None
        if not isinstance(candidate_id, str) or not isinstance(candidate, Mapping) or candidate.get("source_round_id") != round_id:
            continue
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
        compare_task = {**compare_task, "candidate_id": candidate_id}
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


def _historical_route_witnesses(
    root: Path, state: Mapping[str, Any], route_id: str,
    route: Mapping[str, Any], errors: list[str],
) -> set[str]:
    """Recheck retired witness bytes without treating retired selection as current."""
    witnesses = route.get("coverage_witnesses")
    targets = route.get("target_feature_ids")
    if not isinstance(witnesses, list) or not isinstance(targets, list):
        errors.append(f"gap route {route_id!r} historical witness/targets are invalid")
        return set()
    covered: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for witness in witnesses:
        if not isinstance(witness, Mapping):
            errors.append(f"gap route {route_id!r} has an invalid historical witness")
            continue
        source, round_id = witness.get("source"), witness.get("round_id")
        identity = (source, round_id)
        round_state = _round_state(state, source, round_id) if isinstance(source, str) and isinstance(round_id, str) else None
        if (identity in seen or source not in {"patent", "paper", "web"}
                or not isinstance(round_state, Mapping)
                or round_state.get("gap_route_id") != route_id or round_state.get("status") != "completed"):
            errors.append(f"gap route {route_id!r} historical witness has no exact completed source round")
            continue
        seen.add(identity)
        refs = witness.get("selected_evidence")
        if not isinstance(refs, list) or not refs or any(not isinstance(item, Mapping) for item in refs):
            errors.append(f"gap route {route_id!r} historical witness evidence is invalid")
            continue
        ref_keys = [item.get("task_key") for item in refs]
        if (any(not isinstance(key, str) for key in ref_keys)
                or len(set(ref_keys)) != len(ref_keys)
                or refs != sorted(refs, key=lambda item: (item.get("task_key"), item.get("attempt_id")))):
            errors.append(f"gap route {route_id!r} historical witness evidence is duplicated or reordered")
            continue
        # _round_task_specs yields role/key, whereas the receipt is keyed by task.
        required_by_key = {key: role for role, key in _round_task_specs(source, round_state)}
        if not set(required_by_key) <= set(ref_keys):
            errors.append(f"gap route {route_id!r} historical witness lost a source task receipt")
            continue
        actual_features: set[str] = set()
        fetch_refs: dict[str, Mapping[str, Any]] = {}
        compare_refs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
        valid = True
        for ref in refs:
            task_key = ref.get("task_key")
            task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), Mapping) else None
            role = task.get("agent") if isinstance(task, Mapping) else None
            if (role != required_by_key.get(task_key, role)
                    or role not in set(required_by_key.values()) | {"fetch", "compare"}
                    or role in set(required_by_key.values()) and task_key not in required_by_key):
                valid = False
                break
            output = _historical_result(root, state, ref, role, round_id)
            if output is None:
                valid = False
                break
            result = output[2]["result"]
            if role == "screen":
                observations = result.get("coverage_observations")
                values = observations.get("covered_feature_ids") if isinstance(observations, Mapping) else None
                if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                    valid = False
                    break
                actual_features.update(values)
            elif role == "fetch":
                fetch_refs[str(task_key)] = ref
            elif role == "compare":
                compare_refs.append((ref, output[1]))
                actual_features.update(_matrix_coverage(result))
        if valid:
            for _ref, compare_attempt in compare_refs:
                fetch_key = compare_attempt.get("source_fetch_task_key")
                bindings = compare_attempt.get("selected_inputs")
                linked = [
                    item for item in bindings
                    if isinstance(item, Mapping) and item.get("kind") == "fetch"
                    and item.get("task_key") == fetch_key
                ] if isinstance(bindings, list) else []
                fetch_ref = fetch_refs.get(fetch_key)
                if (len(linked) != 1 or fetch_ref is None
                        or linked[0].get("attempt_id") != fetch_ref.get("attempt_id")
                        or linked[0].get("path") != fetch_ref.get("result_file")
                        or linked[0].get("sha256") != fetch_ref.get("result_sha256")):
                    valid = False
                    break
        if not valid or (fetch_refs and len(fetch_refs) != len(compare_refs)):
            errors.append(f"gap route {route_id!r} historical witness lost exact task/input receipts")
            continue
        actual_features &= set(targets)
        expected = witness.get("covered_feature_ids")
        if (not isinstance(expected, list) or sorted(actual_features) != expected):
            errors.append(f"gap route {route_id!r} historical witness coverage differs from its exact receipts")
            continue
        covered.update(actual_features)
    return covered


def capture_archived_source_receipts(
    root: Path, state: Mapping[str, Any], route_id: str,
) -> list[dict[str, Any]]:
    """Freeze selected terminal source tasks before a route is retired."""
    rows: list[dict[str, Any]] = []
    tasks = state.get("tasks")
    for source in ("patent", "paper", "web"):
        for round_id, round_state in _round_table(state, source).items():
            if not isinstance(round_state, Mapping) or round_state.get("gap_route_id") != route_id:
                continue
            if round_state.get("status") != "completed":
                continue
            receipts: list[dict[str, str]] = []
            for role, task_key in _round_task_specs(source, round_state):
                task = tasks.get(task_key) if isinstance(tasks, Mapping) else None
                selected_id = task.get("selected_attempt") if isinstance(task, Mapping) else None
                attempts = task.get("attempts") if isinstance(task, Mapping) else None
                attempt = next((item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected_id), None) if isinstance(attempts, list) else None
                if not isinstance(attempt, Mapping):
                    raise ValueError("completed predecessor source lost its selected task receipt")
                ref = {
                    "task_key": task_key, "attempt_id": selected_id,
                    "result_file": attempt.get("output_file"),
                    "result_sha256": attempt.get("result_sha256"),
                }
                if _historical_result(root, state, ref, role, round_id) is None:
                    raise ValueError("completed predecessor source result or frozen input bytes are invalid")
                receipts.append(ref)
            rows.append({
                "source": source, "round_id": round_id,
                "selected_evidence": sorted(receipts, key=lambda item: (item["task_key"], item["attempt_id"])),
            })
    return sorted(rows, key=lambda item: (item["source"], item["round_id"]))


def _validate_archived_source_receipts(
    root: Path, state: Mapping[str, Any], route_id: str,
    route: Mapping[str, Any], errors: list[str],
) -> None:
    rows = route.get("archived_source_receipts")
    if not isinstance(rows, list):
        errors.append(f"gap route {route_id!r} lacks frozen terminal source receipts")
        return
    expected_rounds = {
        (source, round_id)
        for source in ("patent", "paper", "web")
        for round_id, round_state in _round_table(state, source).items()
        if isinstance(round_state, Mapping) and round_state.get("gap_route_id") == route_id
        and round_state.get("status") == "completed"
    }
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            errors.append(f"gap route {route_id!r} has an invalid archived source receipt")
            continue
        source, round_id = row.get("source"), row.get("round_id")
        identity = (source, round_id)
        if identity not in expected_rounds or identity in seen:
            errors.append(f"gap route {route_id!r} archived source round identity is invalid")
            continue
        seen.add(identity)
        round_state = _round_state(state, source, round_id)
        required = {key: role for role, key in _round_task_specs(source, round_state)}
        receipts = row.get("selected_evidence")
        if (not isinstance(receipts, list) or not receipts
                or any(not isinstance(item, Mapping) for item in receipts)
                or [item.get("task_key") for item in receipts] != sorted(required)):
            errors.append(f"gap route {route_id!r} archived source task receipts differ from its round")
            continue
        for receipt in receipts:
            role = required.get(receipt.get("task_key"))
            if role is None or _historical_result(root, state, receipt, role, round_id) is None:
                errors.append(f"gap route {route_id!r} archived source receipt lost its accepted result or input bytes")
    if seen != expected_rounds:
        errors.append(f"gap route {route_id!r} archived source rounds are incomplete")


def _validated_route_coverage(
    root: Path, state: Mapping[str, Any], route_id: str, route: Mapping[str, Any],
    errors: list[str], *, historical: bool,
) -> set[str]:
    """Recheck source bytes and witnesses without judging an in-flight route status."""
    targets = route.get("target_feature_ids")
    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
        return set()
    origin_errors: list[str] = []
    origin_features = (
        _historical_source_gap_features(root, state, route, origin_errors)
        if historical else _source_gap_features(root, state, route, origin_errors)
    )
    if origin_errors:
        errors.extend(f"gap route {route_id!r}: {item}" for item in origin_errors)
    declared_origin = route.get("origin_gap_feature_ids")
    if (not isinstance(declared_origin, list) or not all(isinstance(item, str) for item in declared_origin)
            or set(declared_origin) != origin_features or not set(targets) <= origin_features):
        errors.append(f"gap route {route_id!r} target/origin feature IDs differ from its selected source evidence")
    covered = (
        _historical_route_witnesses(root, state, route_id, route, errors)
        if historical else validate_route_witnesses(root, state, route_id, route, errors)
    )
    revalidation = route.get("source_evidence", [None])
    revalidation = revalidation[0] if isinstance(revalidation, list) and len(revalidation) == 1 else None
    revalidated_ids: set[str] = set()
    if isinstance(revalidation, Mapping) and revalidation.get("evidence_kind") == "compare_route_revalidation":
        frozen = revalidation.get("resolved_feature_ids")
        if not origin_errors and isinstance(frozen, list) and all(isinstance(value, str) for value in frozen):
            revalidated_ids = set(frozen)
        else:
            errors.append(f"gap route {route_id!r} has invalid Compare revalidation coverage")
    covered.update(revalidated_ids)
    return covered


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
    historical = route.get("status") == "superseded"
    if historical:
        _validate_archived_source_receipts(root, state, route_id, route, errors)
    covered = _validated_route_coverage(root, state, route_id, route, errors, historical=historical)
    revalidation = route.get("source_evidence", [None])
    revalidation = revalidation[0] if isinstance(revalidation, list) and len(revalidation) == 1 else None
    revalidated_ids = set(revalidation.get("resolved_feature_ids", [])) if isinstance(revalidation, Mapping) and revalidation.get("evidence_kind") == "compare_route_revalidation" else set()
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
    if historical:
        status = route.get("status_before_superseded")
        if status not in {"running", "completed", "resolved"}:
            errors.append(f"gap route {route_id!r} historical prior status is invalid")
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
    elif status == "completed" and reason == "covered_by_compare_revalidation":
        if (not revalidated_ids or remaining or revalidated_ids != set(targets)
                or route.get("coverage_witnesses") != []
                or any(progress.get(source) != "not_needed" for source in source_order)):
            errors.append(f"gap route {route_id!r} Compare-only completion lacks exact full revalidation coverage")
    return covered


def validate_supersession_links(state: Mapping[str, Any], errors: list[str]) -> None:
    """Require paired, decision-backed links for every retired contract-7 route."""
    routes = state.get("gap_source_routes")
    if not isinstance(routes, Mapping):
        return
    coordination = state.get("coordination")
    decisions = coordination.get("decisions") if isinstance(coordination, Mapping) else None
    decisions = decisions if isinstance(decisions, list) else []
    successors: set[str] = set()
    for route_id, route in routes.items():
        if not isinstance(route_id, str) or not isinstance(route, Mapping):
            continue
        predecessor_id = route.get("supersedes_route_id")
        if predecessor_id is None:
            continue
        predecessor = routes.get(predecessor_id) if isinstance(predecessor_id, str) else None
        if (state.get("contract_version", 0) < 7 or not isinstance(route.get("source_order"), list)
                or not isinstance(predecessor, Mapping) or predecessor_id == route_id
                or not isinstance(predecessor.get("source_order"), list)
                or predecessor.get("status") != "superseded"
                or predecessor.get("superseded_by_route_id") != route_id):
            errors.append(f"gap route {route_id!r} has an invalid supersession predecessor")
            continue
        successors.add(route_id)
        old_targets, new_targets = predecessor.get("target_feature_ids"), route.get("target_feature_ids")
        if (not isinstance(old_targets, list) or not isinstance(new_targets, list)
                or any(not isinstance(value, str) for value in [*old_targets, *new_targets])
                or not set(old_targets) <= set(new_targets)):
            errors.append(f"gap route {route_id!r} dropped predecessor target features")
        reason = predecessor.get("supersession_reason")
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f"gap route {predecessor_id!r} lacks a recorded supersession reason")
        source_evidence = route.get("source_evidence")
        source = source_evidence[0] if isinstance(source_evidence, list) and len(source_evidence) == 1 else None
        matching_decisions = [
            item for item in decisions
            if isinstance(item, Mapping) and item.get("kind") == "register_gap_route"
            and item.get("gap_route_id") == route_id
            and item.get("supersedes_route_id") == predecessor_id
        ]
        if (not isinstance(source, Mapping) or len(matching_decisions) != 1
                or matching_decisions[0].get("reason") != reason
                or matching_decisions[0].get("source_task_key") != source.get("task_key")
                or matching_decisions[0].get("source_attempt_id") != source.get("attempt_id")
                or matching_decisions[0].get("source_result_file") != source.get("result_file")
                or matching_decisions[0].get("source_result_sha256") != source.get("result_sha256")
                or matching_decisions[0].get("target_feature_ids") != new_targets):
            errors.append(f"gap route {route_id!r} lacks its exact paired registration decision")
        elif source.get("evidence_kind") == "compare_route_revalidation":
            if (matching_decisions[0].get("resolved_feature_ids") != source.get("resolved_feature_ids")
                    or matching_decisions[0].get("unresolved_feature_ids") != source.get("unresolved_feature_ids")):
                errors.append(f"gap route {route_id!r} Compare revalidation differs from its paired decision")
        elif "resolved_feature_ids" in matching_decisions[0] or "unresolved_feature_ids" in matching_decisions[0]:
            errors.append(f"gap route {route_id!r} has unverified Compare revalidation decision fields")
    for route_id, route in routes.items():
        if not isinstance(route_id, str) or not isinstance(route, Mapping):
            continue
        if route.get("status") == "superseded":
            successor_id = route.get("superseded_by_route_id")
            if (state.get("contract_version", 0) < 7 or not isinstance(route.get("source_order"), list)
                    or not isinstance(successor_id, str) or successor_id not in successors
                    or not isinstance(routes.get(successor_id), Mapping)
                    or routes[successor_id].get("supersedes_route_id") != route_id):
                errors.append(f"gap route {route_id!r} is not paired with a verified successor")
        elif any(field in route for field in ("superseded_by_route_id", "status_before_superseded", "supersession_reason")):
            errors.append(f"gap route {route_id!r} carries unpaired historical status fields")
        chain: set[str] = set()
        cursor = route_id
        while isinstance(cursor, str) and cursor in routes:
            if cursor in chain:
                errors.append(f"gap route {route_id!r} supersession chain contains a cycle")
                break
            chain.add(cursor)
            item = routes[cursor]
            cursor = item.get("supersedes_route_id") if isinstance(item, Mapping) else None


def _compare_feature_selection_features(
    root: Path,
    state: Mapping[str, Any],
    evidence: Mapping[str, Any],
    route_targets: object,
    errors: list[str],
    *, predecessor_targets: set[str] | None = None,
) -> set[str]:
    """Revalidate an explicit coordinator selection from one selected v7 Compare."""
    if evidence.get("evidence_kind") not in {"compare_feature_selection", "compare_route_revalidation"}:
        errors.append("Compare gap source evidence kind is invalid")
        return set()
    selected_ids = evidence.get("selected_feature_ids")
    if (not isinstance(selected_ids, list) or not selected_ids
            or any(not isinstance(item, str) for item in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)
            or not isinstance(route_targets, list) or selected_ids != route_targets):
        errors.append("Compare gap source must freeze the route's explicit unique target_feature_ids")
        return set()
    source_round_id = evidence.get("source_round_id")
    if source_round_id is not None and not isinstance(source_round_id, str):
        errors.append("Compare gap source_round_id must be a string or null")
        return set()
    task_key, attempt_id = evidence.get("task_key"), evidence.get("attempt_id")
    if not isinstance(task_key, str) or not isinstance(attempt_id, str):
        errors.append("Compare gap source must bind its selected task_key and attempt_id")
        return set()
    selected = _selected_result(root, state, task_key, "compare", source_round_id)
    if selected is None:
        errors.append("Compare gap source is no longer the selected result with valid frozen inputs")
        return set()
    task, attempt, output = selected
    result = output["result"]
    if attempt.get("contract_version") != 7:
        errors.append("Compare gap route requires a selected contract-7 attempt with frozen inputs")
    if (attempt.get("attempt_id") != attempt_id
            or evidence.get("result_file") != output.get("path")
            or evidence.get("result_sha256") != output.get("sha256")):
        errors.append("Compare gap source no longer matches its frozen selected result pointer/hash")

    candidate_id = attempt.get("candidate_id")
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
    materials = coordination.get("materials") if isinstance(coordination, Mapping) else None
    candidate = candidates.get(candidate_id) if isinstance(candidates, Mapping) else None
    compare_source = result.get("source")
    role_io = attempt.get("role_io") if isinstance(attempt.get("role_io"), Mapping) else {}
    if (not isinstance(candidate_id, str) or not isinstance(candidate, Mapping)
            or attempt.get("candidate_id") != candidate_id
            or task.get("source_fetch_task_key") != attempt.get("source_fetch_task_key")
            or candidate.get("source_round_id") != source_round_id
            or not isinstance(compare_source, Mapping)
            or compare_source.get("source_round_id") != source_round_id
            or role_io.get("source") != compare_source):
        errors.append("Compare gap source candidate/provenance/round binding is invalid")

    # Revalidate the exact Fetch and fulltext pointers frozen into this Compare
    # attempt.  A selected legacy direct-user Fetch is normalized by the v7
    # Compare contract to a user/document_review source with a null round; its
    # old Fetch result itself may still say source_round_id=user_provided and
    # does not contain a v7 `source` object.  Preserve that read-only adapter.
    fetch_key = task.get("source_fetch_task_key")
    bindings = attempt.get("selected_inputs")
    fetch_bindings = [
        item for item in bindings
        if isinstance(item, Mapping) and item.get("kind") == "fetch"
        and item.get("task_key") == fetch_key
    ] if isinstance(bindings, list) else []
    fulltext_bindings = [
        item for item in bindings
        if isinstance(item, Mapping) and item.get("kind") == "comparative_fulltext"
        and item.get("task_key") == fetch_key
    ] if isinstance(bindings, list) else []
    if len(fetch_bindings) != 1 or len(fulltext_bindings) != 1:
        errors.append("Compare gap source lacks one exact frozen Fetch and fulltext binding")
    else:
        fetch_binding, fulltext_binding = fetch_bindings[0], fulltext_bindings[0]
        fetch_task = state.get("tasks", {}).get(fetch_key) if isinstance(state.get("tasks"), Mapping) else None
        selected_fetch_id = fetch_binding.get("attempt_id")
        fetch_attempts = fetch_task.get("attempts") if isinstance(fetch_task, Mapping) else None
        fetch_matches = [
            item for item in fetch_attempts
            if isinstance(item, Mapping) and item.get("attempt_id") == selected_fetch_id
        ] if isinstance(fetch_attempts, list) else []
        if (not isinstance(fetch_task, Mapping) or fetch_task.get("agent") != "fetch"
                or fetch_task.get("selected_attempt") != selected_fetch_id
                or fetch_task.get("status") not in {"completed", "late_completed"}
                or len(fetch_matches) != 1):
            errors.append("Compare gap source Fetch is no longer the exact selected successful task")
        else:
            fetch_attempt = fetch_matches[0]
            if (fetch_attempt.get("status") not in {"completed", "late_completed"}
                    or fetch_attempt.get("output_file") != fetch_binding.get("path")
                    or fetch_attempt.get("result_sha256") != fetch_binding.get("sha256")):
                errors.append("Compare gap source Fetch differs from its frozen result pointer/hash")
            try:
                fetch_path, fetch_full, fetch_digest = V7._regular_case_file(
                    root, fetch_binding.get("path"), "Compare gap selected Fetch result",
                )
                fetch_result = json.loads(fetch_full.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                errors.append("Compare gap source selected Fetch result is unreadable")
            else:
                if (fetch_path != fetch_binding.get("path")
                        or fetch_digest != fetch_binding.get("sha256")
                        or not isinstance(fetch_result, Mapping)
                        or fetch_result.get("task_key") != fetch_key
                        or fetch_result.get("attempt_id") != selected_fetch_id
                        or fetch_result.get("status") != "success"):
                    errors.append("Compare gap source selected Fetch result is stale or not successful")
                else:
                    doc_id = fetch_result.get("doc_id")
                    candidate_identity = candidate.get("observed_identity")
                    resolution = candidate.get("identity_resolution")
                    resolved_identity = resolution.get("resolved_identity") if isinstance(resolution, Mapping) and resolution.get("status") == "verified" else None
                    identity = resolved_identity if isinstance(resolved_identity, Mapping) else candidate_identity
                    if (candidate.get("disposition") != "proceed"
                            or not isinstance(identity, Mapping)
                            or not V7._same_retrieval_identity(
                                identity.get("value"), doc_id, identity.get("kind"),
                            )
                            or result.get("doc_id") != doc_id):
                        errors.append("Compare gap source candidate identity is not bound to its selected Fetch")

                    fulltext_path = fetch_result.get("file_path")
                    try:
                        fulltext_rel, _fulltext, fulltext_sha = V7._regular_case_file(
                            root, fulltext_path, "Compare gap selected fulltext",
                        )
                    except (OSError, ValueError):
                        errors.append("Compare gap source selected fulltext is unreadable")
                    else:
                        document_table = state.get("documents")
                        document = document_table.get(candidate_id) if isinstance(document_table, Mapping) else None
                        if not isinstance(document, Mapping) and isinstance(document_table, Mapping):
                            document = document_table.get(doc_id)
                        if (fulltext_binding.get("path") != fulltext_rel
                                or fulltext_binding.get("sha256") != fulltext_sha
                                or fulltext_binding.get("attempt_id") != selected_fetch_id
                                or fulltext_binding.get("task_key") != fetch_key
                                or result.get("selected_fulltext_file") != fulltext_rel
                                or result.get("selected_fulltext_sha256") != fulltext_sha
                                or (fetch_result.get("mode") == "candidate_document"
                                    and fetch_result.get("fulltext_sha256") != fulltext_sha)
                                or not isinstance(document, Mapping)
                                or document.get("selected_f_attempt") != selected_fetch_id
                                or document.get("selected_fulltext_file", document.get("fulltext_file")) != fulltext_rel
                                or document.get("fulltext_sha256", document.get("selected_fulltext_sha256")) != fulltext_sha):
                            errors.append("Compare gap source does not bind the candidate's selected Fetch fulltext")

                    fetched_mode = fetch_result.get("mode")
                    if fetched_mode == "candidate_document":
                        fetch_source = fetch_result.get("source")
                        material_id = candidate.get("material_id")
                        material = materials.get(material_id) if isinstance(materials, Mapping) else None
                        provenance = candidate.get("provenance", material.get("source_type") if isinstance(material, Mapping) else None)
                        expected_source = {
                            "provenance": provenance,
                            "source_material_id": material_id,
                            "source_candidate_id": candidate_id,
                            "source_round_id": source_round_id,
                        }
                        if (not isinstance(fetch_source, Mapping)
                                or dict(fetch_source) != expected_source
                                or dict(compare_source) != expected_source
                                or role_io.get("source") != expected_source
                                or result.get("purpose") != fetch_result.get("purpose")
                                or role_io.get("purpose") != fetch_result.get("purpose")):
                            errors.append("Compare gap source candidate provenance/purpose differs from its selected Fetch")
                    else:
                        legacy_direct = (
                            fetched_mode == "comparative_docs"
                            and fetch_result.get("search_goal") == "user_provided"
                            and fetch_result.get("source_round_id") in {None, "user_provided"}
                            and fetch_result.get("input_origin") in {"user_publication_id", "user_local_pdf"}
                            and fetch_result.get("d_result_file") is None
                        )
                        expected_source = {
                            "provenance": "user", "source_material_id": None,
                            "source_candidate_id": candidate_id, "source_round_id": None,
                        }
                        if (not legacy_direct or source_round_id is not None
                                or dict(compare_source) != expected_source
                                or role_io.get("source") != expected_source
                                or result.get("purpose") != "document_review"
                                or role_io.get("purpose") != "document_review"
                                or result.get("source_round_id") is not None
                                or result.get("search_goal") is not None):
                            errors.append("Compare gap source is not a validator-normalized direct-user or v7 candidate Fetch")

    feature = _selected_result(root, state, "feature", "feature", None)
    if feature is None:
        errors.append("Compare gap source has no current selected claim-only Feature result")
        return set()
    _feature_task, feature_attempt, feature_output = feature
    if (result.get("feature_result_file") != feature_output.get("path")
            or result.get("feature_result_sha256") != feature_output.get("sha256")):
        errors.append("Compare gap source no longer binds the selected Feature path/hash")
    atomic = feature_output["result"].get("atomic_features")
    feature_ids = [item.get("id") for item in atomic if isinstance(item, Mapping)] if isinstance(atomic, list) else []
    if (not all(isinstance(item, str) for item in feature_ids)
            or len(feature_ids) != len(set(feature_ids))):
        errors.append("selected Feature IDs are invalid for Compare gap selection")
        return set()

    matrix = result.get("feature_matrix")
    matrix_rows = [item for item in matrix if isinstance(item, Mapping)] if isinstance(matrix, list) else []
    matrix_ids = [item.get("feature_id") for item in matrix_rows]
    if matrix_ids != feature_ids:
        errors.append("selected Compare feature_matrix no longer exactly covers selected Feature IDs")
        return set()
    rows_by_id = {item.get("feature_id"): item for item in matrix_rows}
    unmatched = result.get("unmatched_features")
    partial = result.get("partially_matched_features")
    if (not isinstance(unmatched, list) or not all(isinstance(item, str) for item in unmatched)
            or len(unmatched) != len(set(unmatched))
            or not isinstance(partial, list) or not all(isinstance(item, str) for item in partial)
            or len(partial) != len(set(partial))):
        errors.append("selected Compare unmatched/partial feature summaries are invalid")
        return set()
    missing_from_matrix = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "missing"}
    partial_from_matrix = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "partial"}
    if set(unmatched) != missing_from_matrix or set(partial) != partial_from_matrix:
        errors.append("selected Compare feature_matrix and unmatched/partial summaries disagree")
        return set()
    return _compare_route_target_classes(
        result, rows_by_id, selected_ids, evidence, predecessor_targets, errors,
    )


def _compare_route_target_classes(
    result: Mapping[str, Any], rows_by_id: Mapping[str, Mapping[str, Any]],
    selected_ids: list[str], evidence: Mapping[str, Any],
    predecessor_targets: set[str] | None, errors: list[str],
) -> set[str]:
    """Derive the complete, disjoint current Compare classification."""
    full = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "full"}
    equivalent = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "equivalent"}
    missing = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "missing"}
    partial = {feature_id for feature_id, row in rows_by_id.items() if row.get("match_status") == "partial"}
    selected = set(selected_ids)
    if evidence.get("evidence_kind") == "compare_feature_selection":
        if ("resolved_feature_ids" in evidence or "unresolved_feature_ids" in evidence
                or not selected <= missing | partial):
            errors.append("Compare gap targets must be explicitly selected missing or partial Feature IDs")
            return set()
        return selected
    matched, equivalent_summary = result.get("matched_features"), result.get("equivalent_features")
    if (not isinstance(matched, list) or not isinstance(equivalent_summary, list)
            or any(not isinstance(item, str) for item in [*matched, *equivalent_summary])
            or len(set(matched)) != len(matched) or len(set(equivalent_summary)) != len(equivalent_summary)
            or set(matched) != full or set(equivalent_summary) != equivalent):
        errors.append("Compare revalidation full/equivalent summaries differ from its accepted matrix")
        return set()
    resolved = selected & (full | equivalent)
    unresolved = selected & (missing | partial)
    if (not resolved or predecessor_targets is None or not resolved <= predecessor_targets
            or resolved & unresolved or resolved | unresolved != selected
            or evidence.get("resolved_feature_ids") != sorted(resolved)
            or evidence.get("unresolved_feature_ids") != sorted(unresolved)):
        errors.append("Compare revalidation classification must exactly partition old resolved and current unresolved targets")
        return set()
    return selected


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
        evidence_kind = item.get("evidence_kind")
        if evidence_kind in {"compare_feature_selection", "compare_route_revalidation"}:
            predecessor = state.get("gap_source_routes", {}).get(route.get("supersedes_route_id")) if isinstance(state.get("gap_source_routes"), Mapping) else None
            predecessor_targets = predecessor.get("target_feature_ids") if isinstance(predecessor, Mapping) else None
            all_features.update(_compare_feature_selection_features(
                root, state, item, route.get("target_feature_ids"), errors,
                predecessor_targets=set(predecessor_targets) if isinstance(predecessor_targets, list) and all(isinstance(value, str) for value in predecessor_targets) else None,
            ))
            continue
        if evidence_kind is not None:
            errors.append("gap route source_evidence has an unsupported evidence_kind")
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


def _historical_compare_features(
    root: Path, state: Mapping[str, Any], evidence: Mapping[str, Any],
    targets: object, errors: list[str], *, predecessor_targets: set[str] | None = None,
) -> set[str]:
    """Check a retired Compare origin against its exact accepted bytes and inputs."""
    selected_ids = evidence.get("selected_feature_ids")
    if (not isinstance(targets, list) or not isinstance(selected_ids, list)
            or selected_ids != targets or not selected_ids
            or any(not isinstance(value, str) for value in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)):
        errors.append("historical Compare target selection differs from frozen route targets")
        return set()
    round_id = evidence.get("source_round_id")
    selected = _historical_result(root, state, evidence, "compare", round_id)
    if selected is None:
        errors.append("historical Compare origin lost its exact accepted result or frozen input bytes")
        return set()
    task, attempt, output = selected
    result = output["result"]
    if attempt.get("contract_version") != 7:
        errors.append("historical Compare origin is not a contract-7 attempt")
        return set()
    bindings = attempt.get("selected_inputs")
    if not isinstance(bindings, list):
        errors.append("historical Compare origin has no frozen inputs")
        return set()
    feature_bindings = [item for item in bindings if isinstance(item, Mapping) and item.get("kind") == "feature"]
    fetch_bindings = [item for item in bindings if isinstance(item, Mapping) and item.get("kind") == "fetch"]
    fulltext_bindings = [item for item in bindings if isinstance(item, Mapping) and item.get("kind") == "comparative_fulltext"]
    if len(feature_bindings) != 1 or len(fetch_bindings) != 1 or len(fulltext_bindings) != 1:
        errors.append("historical Compare origin lacks exact Feature/Fetch/fulltext bindings")
        return set()
    feature = _historical_result(root, state, {
        "task_key": feature_bindings[0].get("task_key"),
        "attempt_id": feature_bindings[0].get("attempt_id"),
        "result_file": feature_bindings[0].get("path"),
        "result_sha256": feature_bindings[0].get("sha256"),
    }, "feature", None)
    fetch_binding = fetch_bindings[0]
    fetch_task_key = fetch_binding.get("task_key")
    fetch = _historical_result(root, state, {
        "task_key": fetch_task_key, "attempt_id": fetch_binding.get("attempt_id"),
        "result_file": fetch_binding.get("path"), "result_sha256": fetch_binding.get("sha256"),
    }, "fetch", round_id)
    if feature is None or fetch is None:
        errors.append("historical Compare origin lost its exact Feature or Fetch result")
        return set()
    feature_output = feature[2]
    fetch_output = fetch[2]
    fulltext_binding = fulltext_bindings[0]
    compare_source = result.get("source")
    if (result.get("feature_result_file") != feature_output["path"]
            or result.get("feature_result_sha256") != feature_output["sha256"]
            or task.get("source_fetch_task_key") != fetch_task_key
            or attempt.get("source_fetch_task_key") != fetch_task_key
            or fulltext_binding.get("task_key") != fetch_task_key
            or fulltext_binding.get("attempt_id") != fetch_binding.get("attempt_id")
            or result.get("selected_fulltext_file") != fulltext_binding.get("path")
            or result.get("selected_fulltext_sha256") != fulltext_binding.get("sha256")
            or fetch_output["result"].get("file_path") != fulltext_binding.get("path")
            or not isinstance(compare_source, Mapping)
            or compare_source.get("source_round_id") != round_id
            or compare_source.get("source_candidate_id") != attempt.get("candidate_id")
            or attempt.get("role_io", {}).get("source") != compare_source):
        errors.append("historical Compare origin no longer binds its frozen source evidence")
    atomic = feature_output["result"].get("atomic_features")
    feature_ids = [item.get("id") for item in atomic if isinstance(item, Mapping)] if isinstance(atomic, list) else []
    matrix = result.get("feature_matrix")
    rows = [item for item in matrix if isinstance(item, Mapping)] if isinstance(matrix, list) else []
    if (not feature_ids or not all(isinstance(value, str) for value in feature_ids)
            or len(feature_ids) != len(set(feature_ids))
            or [item.get("feature_id") for item in rows] != feature_ids):
        errors.append("historical Compare matrix no longer matches its frozen Feature result")
        return set()
    missing = {item["feature_id"] for item in rows if item.get("match_status") == "missing"}
    partial = {item["feature_id"] for item in rows if item.get("match_status") == "partial"}
    unmatched, partially_matched = result.get("unmatched_features"), result.get("partially_matched_features")
    if (not isinstance(unmatched, list) or not isinstance(partially_matched, list)
            or any(not isinstance(value, str) for value in [*unmatched, *partially_matched])
            or set(unmatched) != missing or set(partially_matched) != partial):
        errors.append("historical Compare missing/partial summaries differ from its frozen matrix")
        return set()
    return _compare_route_target_classes(
        result, {item["feature_id"]: item for item in rows}, selected_ids,
        evidence, predecessor_targets, errors,
    )


def _historical_source_gap_features(
    root: Path, state: Mapping[str, Any], route: Mapping[str, Any], errors: list[str],
) -> set[str]:
    entries = route.get("source_evidence")
    if not isinstance(entries, list) or not entries:
        errors.append("historical route lacks exact source_evidence")
        return set()
    features: set[str] = set()
    for item in entries:
        if not isinstance(item, Mapping):
            errors.append("historical route source_evidence entry is invalid")
            continue
        if item.get("evidence_kind") in {"compare_feature_selection", "compare_route_revalidation"}:
            predecessor = state.get("gap_source_routes", {}).get(route.get("supersedes_route_id")) if isinstance(state.get("gap_source_routes"), Mapping) else None
            predecessor_targets = predecessor.get("target_feature_ids") if isinstance(predecessor, Mapping) else None
            features.update(_historical_compare_features(
                root, state, item, route.get("target_feature_ids"), errors,
                predecessor_targets=set(predecessor_targets) if isinstance(predecessor_targets, list) and all(isinstance(value, str) for value in predecessor_targets) else None,
            ))
            continue
        if item.get("evidence_kind") is not None:
            errors.append("historical route source_evidence kind is invalid")
            continue
        task_key = item.get("task_key")
        task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), Mapping) else None
        role = task.get("agent") if isinstance(task, Mapping) else None
        if role not in {"screen", "pscreen"}:
            errors.append("historical route origin has an invalid source role")
            continue
        round_id = task.get("round_id")
        selected = _historical_result(root, state, item, role, round_id)
        if selected is None:
            errors.append("historical route origin lost its exact accepted result or frozen input bytes")
            continue
        result = selected[2]["result"]
        values = result.get("gap_features_for_search")
        if isinstance(values, list):
            features.update(value for value in values if isinstance(value, str))
        observations = result.get("coverage_observations")
        if isinstance(observations, Mapping):
            for field in ("gap_features_for_search", "unsearched_essential_feature_ids"):
                values = observations.get(field)
                if isinstance(values, list):
                    features.update(value for value in values if isinstance(value, str))
    return features


def resolved_gap_source_task_keys(task_dir: Path, state: Mapping[str, Any]) -> set[str]:
    """Find route-chain tasks whose entire explicit Feature residual is covered.

    Route/witness validation is shared by the global workflow projection and
    Judge's effective-gap derivation.  A task is eligible only when the route
    covers every Feature it contributed and its selected result has no
    independent retrieval or evidence blocker.
    """
    root = Path(task_dir)
    routes = state.get("gap_source_routes")
    if not isinstance(routes, Mapping):
        return set()
    link_errors: list[str] = []
    validate_supersession_links(state, link_errors)
    if link_errors:
        return set()
    resolved: set[str] = set()
    for route_id, route in routes.items():
        if (not isinstance(route_id, str) or not isinstance(route, Mapping)
                or route.get("status") != "completed"
                or route.get("completion_reason") not in {"covered_by_ordered_source", "covered_by_compare_revalidation"}
                or route.get("remaining_feature_ids") != []):
            continue
        validation_errors: list[str] = []
        covered = validate_route_state(root, state, route_id, route, validation_errors)
        origin_errors: list[str] = []
        origin = _source_gap_features(root, state, route, origin_errors)
        if validation_errors or origin_errors or not origin or not origin <= covered:
            continue
        resolved.update(_route_residual_task_keys(root, state, route_id, route, covered, origin))
        predecessor_id = route.get("supersedes_route_id")
        while isinstance(predecessor_id, str):
            ancestor = routes.get(predecessor_id)
            if not isinstance(ancestor, Mapping) or ancestor.get("status") != "superseded":
                break
            ancestor_errors: list[str] = []
            validate_route_state(root, state, predecessor_id, ancestor, ancestor_errors)
            ancestor_origin = _historical_source_gap_features(root, state, ancestor, ancestor_errors)
            old_targets = ancestor.get("target_feature_ids")
            if (ancestor_errors or not isinstance(old_targets, list)
                    or not set(old_targets) <= covered or not ancestor_origin):
                break
            resolved.update(_archived_route_residual_task_keys(
                root, state, predecessor_id, ancestor, covered, ancestor_origin,
            ))
            predecessor_id = ancestor.get("supersedes_route_id")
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
            if route.get("status") == "superseded":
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
            query_diagnostics = result.get("query_diagnostics")
            unavailable_positions = (
                query_diagnostics.get("unavailable_positions")
                if isinstance(query_diagnostics, Mapping) else None
            )
            has_gap = (
                result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True
                or result.get("novelty_stop_blocker") is True
                or bool(result.get("gap_features_for_search"))
                or bool(unavailable_positions)
                or result.get("runtime_failure") is True
                or isinstance(coverage, Mapping) and any(bool(coverage.get(name)) for name in (
                    "gap_features_for_search", "unsearched_essential_feature_ids",
                    "ungrounded_covered_feature_ids", "narrowing_terms_required_by_all_accepted_queries",
                ))
            )
            if has_gap and task_key not in resolved_tasks:
                gap = True
    return gap, pending


_ROUTE_RESIDUAL_FIELDS = (
    "gap_features_for_search",
    "unsearched_essential_feature_ids",
    "ungrounded_covered_feature_ids",
)
_UNAVAILABLE_REASONS = {
    "evidence_unavailable", "abstract_unavailable", "publication_date_unavailable",
    "provider_no_record", "unassessed",
}


def _explicit_residual_features(result: Mapping[str, Any]) -> tuple[set[str], bool, bool]:
    """Return (Feature IDs, malformed/opaque, has-gap-signal) for one result."""
    features: set[str] = set()
    malformed = False
    has_gap_signal = any(result.get(field) is True for field in (
        "coverage_gap_exists", "search_gap_exists", "re_search_needed",
    )) or result.get("coverage_complete") is False
    top = result.get("gap_features_for_search")
    if top is not None:
        if not isinstance(top, list) or any(not isinstance(item, str) or not item for item in top):
            malformed = True
        else:
            features.update(top)
    coverage = result.get("coverage_observations")
    if coverage is not None and not isinstance(coverage, Mapping):
        malformed = True
    if isinstance(coverage, Mapping):
        for field in _ROUTE_RESIDUAL_FIELDS:
            values = coverage.get(field)
            if values is not None:
                if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
                    malformed = True
                else:
                    features.update(values)
        narrowing = coverage.get("narrowing_terms_required_by_all_accepted_queries")
        if narrowing:
            malformed = True
        if any(coverage.get(field) is True for field in ("coverage_gap_exists", "search_gap_exists")):
            has_gap_signal = True
    diagnostics = result.get("query_diagnostics")
    if isinstance(diagnostics, Mapping):
        if diagnostics.get("unavailable_positions"):
            malformed = True
        if diagnostics.get("narrowing_terms_required_by_all_accepted_queries"):
            malformed = True
    # Broad gap flags without a source-bound Feature list are opaque and must
    # remain visible to both completion projections.
    opaque = malformed or (has_gap_signal and not features)
    return features, opaque, has_gap_signal


def _result_has_unavailable_evidence(result: Mapping[str, Any]) -> bool:
    unassessed = {
        item.get("doc_id") for item in result.get("unassessed", [])
        if isinstance(item, Mapping) and isinstance(item.get("doc_id"), str)
    }
    required = {
        item.get("doc_id") for item in result.get("need_fulltext", [])
        if isinstance(item, Mapping) and isinstance(item.get("doc_id"), str)
    }
    if unassessed - required:
        return True
    excluded = result.get("excluded_results")
    return isinstance(excluded, list) and any(
        isinstance(item, Mapping) and item.get("reason") in _UNAVAILABLE_REASONS
        for item in excluded
    )


def _search_result_has_blocker(result: Mapping[str, Any]) -> bool:
    diagnostics = result.get("query_diagnostics")
    if result.get("runtime_failure") is True or _result_has_unavailable_evidence(result):
        return True
    if isinstance(diagnostics, Mapping) and diagnostics.get("unavailable_positions"):
        return True
    if isinstance(diagnostics, Mapping) and diagnostics.get("narrowing_terms_required_by_all_accepted_queries"):
        return True
    queries = result.get("search_queries")
    epo = queries.get("epo") if isinstance(queries, Mapping) else None
    if isinstance(epo, list):
        for query in epo:
            if not isinstance(query, Mapping):
                return True
            if (query.get("continuation_error") or query.get("unavailable_positions")
                    or query.get("truncated") is True):
                return True
    if result.get("status") not in {None, "completed", "success"}:
        return True
    if result.get("provider_status") not in {None, "success"}:
        return True
    return False


def _selected_source_evidence(
    root: Path, state: Mapping[str, Any], item: Mapping[str, Any],
) -> tuple[str, str | None, dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """Read one route origin only through its currently selected hashed attempt."""
    task_key = item.get("task_key")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    if not isinstance(task, Mapping):
        return None
    role = task.get("agent")
    if role not in {"search", "screen", "pscreen", "paper", "compare"}:
        return None
    round_id = item.get("source_round_id") if "source_round_id" in item else task.get("round_id")
    if round_id is not None and not isinstance(round_id, str):
        return None
    selected = _selected_result(root, state, task_key, str(role), round_id)
    if selected is None:
        return None
    selected_task, attempt, output = selected
    if (item.get("attempt_id") != attempt.get("attempt_id")
            or item.get("result_file") != output.get("path")
            or item.get("result_sha256") != output.get("sha256")):
        return None
    return task_key, round_id, selected_task, attempt, output


def _round_task_specs(source: str, round_state: Mapping[str, Any]) -> list[tuple[str, str]]:
    if source == "patent":
        specs: list[tuple[str, str]] = []
        search_key = round_state.get("search_task_key")
        if isinstance(search_key, str):
            specs.append(("search", search_key))
        screens = round_state.get("screen_task_keys")
        if isinstance(screens, list):
            specs.extend(("screen", key) for key in screens if isinstance(key, str))
        elif isinstance(round_state.get("screen_task_key"), str):
            specs.append(("screen", round_state["screen_task_key"]))
        return specs
    if source == "paper":
        return [
            (role, round_state[field])
            for role, field in (("paper", "paper_task_key"), ("pscreen", "pscreen_task_key"))
            if isinstance(round_state.get(field), str)
        ]
    if source == "web" and isinstance(round_state.get("web_search_task_key"), str):
        return [("search", round_state["web_search_task_key"])]
    return []


def _round_search_blocked(
    root: Path, state: Mapping[str, Any], source: str, round_id: str,
    round_state: Mapping[str, Any],
) -> bool:
    if source == "paper":
        return False
    task_key = round_state.get("search_task_key") if source == "patent" else round_state.get("web_search_task_key")
    if not isinstance(task_key, str):
        return True
    selected = _selected_result(root, state, task_key, "search", round_id)
    if selected is None:
        return True
    result = selected[2]["result"]
    if source == "web":
        return not (
            result.get("status") == "completed"
            and result.get("provider_status") == "success"
            and result.get("outcome") == "accepted"
        ) or _search_result_has_blocker(result)
    return _search_result_has_blocker(result)


def _round_has_unresolved_queue(
    root: Path, state: Mapping[str, Any], route_id: str, source: str, round_id: str,
    round_state: Mapping[str, Any], selected_results: list[tuple[str, Mapping[str, Any]]],
) -> bool:
    if _pending_route_obligations(state, route_id, source, round_id):
        return True
    # Recheck each fulfilled compare obligation through the same selected
    # candidate -> Fetch -> Compare binding used by route witnesses. This
    # catches stale selected full-text inputs without inventing a second DOI,
    # title, or queue-identity matcher.
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, Mapping) else None
    obligations = coordination.get("obligations") if isinstance(coordination, Mapping) else None
    if isinstance(candidates, Mapping) and isinstance(obligations, Mapping):
        selected_candidate_ids = {
            task.get("candidate_id")
            for task, _attempt, _output, _features in _selected_comparisons(root, state, round_id)
            if isinstance(task.get("candidate_id"), str)
        }
        for obligation in obligations.values():
            if not isinstance(obligation, Mapping) or obligation.get("action") != "compare":
                continue
            if obligation.get("status") != "fulfilled":
                continue
            candidate = candidates.get(obligation.get("candidate_id"))
            if (isinstance(candidate, Mapping) and candidate.get("source_round_id") == round_id
                    and candidate.get("candidate_id") not in selected_candidate_ids):
                return True
    return False


def _result_residual_is_resolvable(
    result: Mapping[str, Any], *, is_origin: bool, is_search: bool = False,
) -> set[str]:
    features, opaque, has_gap_signal = _explicit_residual_features(result)
    if opaque or _result_has_unavailable_evidence(result):
        return set()
    if is_search and _search_result_has_blocker(result):
        return set()
    if result.get("novelty_stop_blocker") is True and not is_origin:
        return set()
    # A completed source may have a stop marker only when it is the exact
    # route-origin coverage gap being advanced; downstream independent stop
    # markers remain blockers even if they repeat a Feature ID.
    if has_gap_signal and not features:
        return set()
    return features


def _route_residual_task_keys(
    root: Path, state: Mapping[str, Any], route_id: str, route: Mapping[str, Any],
    covered: set[str], origin: set[str],
) -> set[str]:
    resolved: set[str] = set()
    origin_items = route.get("source_evidence")
    if not isinstance(origin_items, list):
        return resolved
    for item in origin_items:
        if not isinstance(item, Mapping):
            continue
        selected = _selected_source_evidence(root, state, item)
        if selected is None:
            continue
        task_key, round_id, _task, _attempt, output = selected
        result = output["result"]
        if item.get("evidence_kind") in {"compare_feature_selection", "compare_route_revalidation"}:
            declared = (
                item.get("unresolved_feature_ids")
                if item.get("evidence_kind") == "compare_route_revalidation"
                else item.get("selected_feature_ids")
            )
            residual = set(declared) if isinstance(declared, list) and all(isinstance(value, str) for value in declared) else set()
            expected = (
                set(item.get("unresolved_feature_ids", []))
                if item.get("evidence_kind") == "compare_route_revalidation"
                else set(route.get("target_feature_ids", []))
            )
            if residual != expected:
                continue
        else:
            residual = _result_residual_is_resolvable(result, is_origin=True)
        if not residual or not residual <= origin or not residual <= covered:
            continue
        if round_id is not None and _origin_round_search_blocked(root, state, task_key, round_id):
            continue
        if _result_has_unavailable_evidence(result):
            continue
        resolved.add(task_key)

    source_order = route.get("source_order")
    if not isinstance(source_order, list):
        return resolved
    for source in source_order:
        if route.get("source_progress", {}).get(source) != "completed":
            continue
        for round_id, round_state in _round_table(state, source).items():
            if (not isinstance(round_id, str) or not isinstance(round_state, Mapping)
                    or round_state.get("gap_route_id") != route_id
                    or round_state.get("status") != "completed"
                    or round_state.get("search_goal") != "gap_search"):
                continue
            selected_rows: list[tuple[str, Mapping[str, Any], str]] = []
            for role, task_key in _round_task_specs(source, round_state):
                selected = _selected_result(root, state, task_key, role, round_id)
                if selected is None:
                    continue
                result = selected[2]["result"]
                selected_rows.append((task_key, result, role))
            if not selected_rows:
                continue
            if _round_search_blocked(root, state, source, round_id, round_state):
                continue
            if _round_has_unresolved_queue(
                root, state, route_id, source, round_id, round_state,
                [(role, result) for _key, result, role in selected_rows],
            ):
                continue
            for task_key, result, role in selected_rows:
                residual = _result_residual_is_resolvable(
                    result, is_origin=False, is_search=(role == "search"),
                )
                if residual and residual <= set(route.get("target_feature_ids", [])) and residual <= covered:
                    resolved.add(task_key)
    return resolved


def _archived_route_residual_task_keys(
    root: Path, state: Mapping[str, Any], route_id: str, route: Mapping[str, Any],
    covered: set[str], origin: set[str],
) -> set[str]:
    """Resolve still-selected retired-source residuals through a covered successor.

    The old task's own selected attempt must remain the archived receipt.  A
    changed upstream selection may invalidate current frozen-I/O semantics,
    but the archived attempt and every frozen input byte are rechecked first.
    Independent blockers and required candidate queues remain effective.
    """
    tasks = state.get("tasks")
    resolved: set[str] = set()

    def current_archived(
        ref: Mapping[str, Any], role: str, round_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        task = tasks.get(ref.get("task_key")) if isinstance(tasks, Mapping) else None
        if not isinstance(task, Mapping) or task.get("selected_attempt") != ref.get("attempt_id"):
            return None
        return _historical_result(root, state, ref, role, round_id)

    for item in route.get("source_evidence", []):
        if not isinstance(item, Mapping):
            continue
        task = tasks.get(item.get("task_key")) if isinstance(tasks, Mapping) else None
        role = task.get("agent") if isinstance(task, Mapping) else None
        round_id = item.get("source_round_id") if "source_round_id" in item else task.get("round_id") if isinstance(task, Mapping) else None
        if role not in {"screen", "pscreen", "compare"}:
            continue
        output = current_archived(item, role, round_id)
        if output is None:
            continue
        result = output[2]["result"]
        if item.get("evidence_kind") == "compare_route_revalidation":
            residual = set(item.get("unresolved_feature_ids", []))
        elif item.get("evidence_kind") == "compare_feature_selection":
            residual = set(item.get("selected_feature_ids", []))
        else:
            residual = _result_residual_is_resolvable(result, is_origin=True)
        if (residual and residual <= origin and residual <= covered
                and not _result_has_unavailable_evidence(result)
                and (round_id is None or not _origin_round_search_blocked(
                    root, state, item["task_key"], round_id,
                ))):
            resolved.add(item["task_key"])

    for row in route.get("archived_source_receipts", []):
        if not isinstance(row, Mapping):
            continue
        source, round_id = row.get("source"), row.get("round_id")
        if (source not in {"patent", "paper", "web"}
                or not isinstance(round_id, str)
                or route.get("source_progress", {}).get(source) != "completed"):
            continue
        round_state = _round_state(state, source, round_id)
        if not isinstance(round_state, Mapping) or round_state.get("status") != "completed":
            continue
        if _pending_route_obligations(state, route_id, source, round_id):
            continue
        source_outputs: list[tuple[str, str, Mapping[str, Any]]] = []
        source_search_blocked = False
        for ref in row.get("selected_evidence", []):
            if not isinstance(ref, Mapping):
                continue
            task = tasks.get(ref.get("task_key")) if isinstance(tasks, Mapping) else None
            role = task.get("agent") if isinstance(task, Mapping) else None
            if role not in {"search", "screen", "paper", "pscreen"}:
                continue
            output = current_archived(ref, role, round_id)
            if output is None:
                continue
            result = output[2]["result"]
            source_outputs.append((ref["task_key"], role, result))
            if role == "search" and _search_result_has_blocker(result):
                source_search_blocked = True
        if (len(source_outputs) != len(row.get("selected_evidence", []))
                or source_search_blocked or _round_has_unresolved_queue(
                    root, state, route_id, source, round_id, round_state,
                    [(role, result) for _key, role, result in source_outputs],
                )):
            continue
        for task_key, role, result in source_outputs:
            residual = _result_residual_is_resolvable(
                result, is_origin=False, is_search=(role == "search"),
            )
            if residual and residual <= set(route.get("target_feature_ids", [])) and residual <= covered:
                resolved.add(task_key)
    return resolved


def _origin_round_search_blocked(
    root: Path, state: Mapping[str, Any], task_key: str, round_id: str,
) -> bool:
    for source in ("patent", "paper", "web"):
        for candidate_round_id, round_state in _round_table(state, source).items():
            if candidate_round_id != round_id or not isinstance(round_state, Mapping):
                continue
            if task_key not in {key for _role, key in _round_task_specs(source, round_state)}:
                continue
            return _round_search_blocked(root, state, source, round_id, round_state)
    return False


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
    root: Path, state: Mapping[str, Any], route_id: str | None, source: str, round_id: str,
    receipt: Mapping[str, Any] | None, terminal_status: str,
    *, closed_no_output_round: bool = False,
) -> tuple[str, str, int] | None:
    if not isinstance(receipt, Mapping):
        raise ValueError("failed/blocked gap source requires its exact official failure receipt")
    task_key, attempt_id = receipt.get("task_key"), receipt.get("attempt_id")
    result_file, expected_sha = receipt.get("result_file"), receipt.get("result_sha256")
    no_output_source = source in {"patent", "paper"} and set(receipt) in (
        {"task_key", "attempt_id", "failure_signature"},
        {"task_key", "attempt_id", "runtime_task_id", "runtime_generation"},
    )
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [(index, item) for index, item in enumerate(attempts) if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if len(matches) != 1 or not isinstance(task, Mapping):
        raise ValueError("failed gap source receipt does not match one registered attempt")
    index, attempt = matches[0]
    if (attempt.get("contract_version") != 7 or (not no_output_source and attempt.get("output_file") != result_file)
            or attempt.get("status") not in ({"failed", "interrupted"} if no_output_source else {"running", terminal_status})
            or task.get("status") not in ({"failed", "interrupted"} if no_output_source else {"running", terminal_status})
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
    if no_output_source:
        role = "search" if source == "patent" else "paper"
        label = "Patent Search" if source == "patent" else "Paper"
        actual_status = attempt.get("status")
        if (terminal_status != "failed" or task.get("agent") != role
                or (source == "patent" and task.get("search_source") != "patent")
                or round_state.get("search_task_key" if source == "patent" else "paper_task_key") != task_key
                or round_state.get("status") not in ({"failed"} if closed_no_output_round else {"registered", "running"})
                or actual_status not in {"failed", "interrupted"} or task.get("status") != actual_status
                or not isinstance(attempts, list) or attempts[-1] is not attempt
                or attempt.get("result_sha256") is not None):
            raise ValueError(f"no-output {label} failure receipt requires the latest terminal attempt")
        signature = attempt.get("failure_signature")
        signature_receipt = "failure_signature" in receipt
        if signature_receipt and (not isinstance(signature, str) or len(signature) != 64
                                  or receipt.get("failure_signature") != signature):
            raise ValueError(f"failed {label} failure_signature differs from terminal attempt")
        executor = attempt.get("executor")
        mode = executor.get("mode") if isinstance(executor, Mapping) else None
        ending = attempt.get("execution_ended")
        if attempt.get("prelaunch_failure") is not None:
            if actual_status != "interrupted" or not signature_receipt:
                raise ValueError("prelaunch source closure requires its interrupted attempt signature")
            updater = _module("workflow_v7_gap_prelaunch_state", "update_workflow_state.py")
            try:
                updater.validate_prelaunch_v7_failure(root / "workflow_state.json", state, task_key, task, attempt)
            except (OSError, updater.REPLY_SECURITY.SecurityError) as exc:
                raise ValueError(f"failed {label} prelaunch paths are invalid") from exc
            expected_signature = signature
            no_call_proven = True
        elif mode == "coordinator" and isinstance(ending, Mapping) and ending.get("evidence") == "local coordinator execution ended":
            if (ending.get("status") != ("stopped" if actual_status == "failed" else "cancelled")
                    or not signature_receipt or not isinstance(ending.get("failure_code"), str)
                    or not ending["failure_code"].strip()
                    or type(ending.get("provider_calls_not_started")) is not bool
                    or not isinstance(ending.get("reason"), str)
                    or not ending["reason"].strip()
                    or "runtime_task_id" in attempt or "runtime_generation" in attempt):
                raise ValueError("local Patent Search ending is invalid")
            evidence_digest = None
            if ending.get("evidence_path") is not None or ending.get("evidence_sha256") is not None:
                try:
                    evidence = REPLY_SECURITY.read_relative(
                        root, ending.get("evidence_path"), "local Patent Search failure evidence",
                    )
                except (OSError, REPLY_SECURITY.SecurityError) as exc:
                    raise ValueError("local Patent Search evidence is unreadable") from exc
                evidence_digest = evidence.digest
                if evidence_digest != ending.get("evidence_sha256"):
                    raise ValueError("local Patent Search failure evidence changed bytes")
            expected_signature = hashlib.sha256(json.dumps({
                "failure_code": ending["failure_code"],
                "provider_calls_not_started": ending["provider_calls_not_started"],
                "evidence_sha256": evidence_digest,
                "result_sha256": None,
                "reason": ending["reason"] if evidence_digest is None else None,
            }, sort_keys=True).encode("utf-8")).hexdigest()
            no_call_proven = ending["provider_calls_not_started"]
        elif isinstance(ending, Mapping) and ending.get("evidence") == "explicit_runtime_terminalization":
            marker = attempt.get("recovery_marker")
            runtime_id, generation = attempt.get("runtime_task_id"), attempt.get("runtime_generation")
            if (not isinstance(runtime_id, str) or not runtime_id or type(generation) is not int or generation < 1
                    or not isinstance(marker, Mapping) or marker.get("status") != "running"
                    or marker.get("task_key") != task_key or marker.get("attempt_id") != attempt_id
                    or marker.get("runtime_task_id") != runtime_id or marker.get("runtime_generation") != generation
                    or marker.get("attempt_dir") != attempt.get("attempt_dir")
                    or marker.get("output_file") != attempt.get("output_file")
                    or marker.get("input_files") != attempt.get("input_files")
                    or ending.get("status") != ("stopped" if actual_status == "failed" else "cancelled")
                    or ending.get("runtime_task_id") != runtime_id
                    or ending.get("runtime_generation") != generation):
                raise ValueError("native Patent Search termination does not match its exact runtime binding")
            if actual_status == "failed":
                if not signature_receipt:
                    raise ValueError("native failed source closure requires its failure_signature")
                expected_signature = hashlib.sha256(json.dumps({
                    "status": "failed", "result_sha256": None, "validation_rejection": None,
                }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            else:
                if (signature_receipt or signature is not None
                        or receipt.get("runtime_task_id") != runtime_id
                        or receipt.get("runtime_generation") != generation):
                    raise ValueError("native cancelled source closure requires its exact runtime identity")
                expected_signature = None
            no_call_proven = False
        else:
            raise ValueError("failed Patent Search lacks a validated local ending or native termination")
        if attempt.get("prelaunch_failure") is None:
            # Only the complete checked pre-launch proof permits a missing
            # registration directory. Ordinary endings still require its
            # trusted output parent and cannot hide an existing result.
            try:
                _attempt_dir, _output = REPLY_SECURITY.validate_root_selected_attempt(
                    root, task_key, attempt_id, attempt.get("attempt_dir"), attempt.get("output_file"),
                    label=f"failed {label}",
                )
                with REPLY_SECURITY.open_parent(root, attempt["output_file"], create=False) as (parent_fd, leaf):
                    try:
                        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ValueError(f"no-output {label} failure cannot hide an official {role.title()} result")
            except (OSError, REPLY_SECURITY.SecurityError) as exc:
                raise ValueError(f"failed {label} output or frozen inputs are invalid") from exc
        if signature != expected_signature:
            raise ValueError("failed Patent Search failure_signature is not the recorded termination signature")
        artifacts = attempt.get("retrieval_artifacts", []) if source == "patent" else attempt.get("paper_evidence_artifacts", [])
        if source == "paper" and artifacts:
            raise ValueError("no-output Paper failure cannot discard a registered official call ledger")
        if not isinstance(artifacts, list) or any(not isinstance(item, Mapping) for item in artifacts):
            raise ValueError("failed Patent Search raw receipt registration is inconsistent")
        artifact_paths = [item.get("path") for item in artifacts]
        if (any(not isinstance(path, str) for path in artifact_paths)
                or attempt.get("artifact_files") != artifact_paths or len(artifact_paths) != len(set(artifact_paths))):
            raise ValueError("failed Patent Search raw receipt registration is inconsistent")
        if no_call_proven and artifacts:
            raise ValueError("failed Patent Search zero-call proof conflicts with registered raw receipts")
        calls = 0
        for item in artifacts:
            if not isinstance(item, Mapping) or set(item) != {"path", "sha256"}:
                raise ValueError("failed Patent Search raw receipt is invalid")
            path = item["path"]
            if not isinstance(path, str) or not path.startswith(attempt["attempt_dir"] + "/evidence/") or not path.endswith(".json"):
                raise ValueError("failed Patent Search raw receipt path is invalid")
            try:
                snapshot = REPLY_SECURITY.read_relative(root, path, "failed Patent Search raw receipt")
                raw = json.loads(snapshot.data.decode("utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError, REPLY_SECURITY.SecurityError) as exc:
                raise ValueError("failed Patent Search raw receipt is unreadable") from exc
            if snapshot.digest != item["sha256"] or not isinstance(raw, Mapping):
                raise ValueError("failed Patent Search raw receipt changed bytes")
            if is_local_retrieval_diagnostic(raw):
                continue
            request = raw.get("request")
            if (raw.get("evidence_schema_version") != 3 or raw.get("provider") != "epo"
                    or raw.get("tool") != "search_patents" or not isinstance(request, Mapping)
                    or request.get("output_path") != str(snapshot.path) or not isinstance(raw.get("query_id"), str)
                    or not isinstance(raw.get("results"), list)):
                raise ValueError("failed Patent Search raw receipt provider identity is invalid")
            count = raw.get("provider_calls_used", 1)
            if type(count) is not int or count < 0:
                raise ValueError("failed Patent Search raw receipt call count is invalid")
            calls += count
        accounted = attempt.get("provider_calls_accounted", attempt.get("provider_calls_used", 0))
        if (type(accounted) is not int or accounted != calls or attempt.get("provider_calls_used", 0) != calls
                or no_call_proven and calls != 0):
            raise ValueError("failed Patent Search provider-call ledger differs from registered receipts")
        allowance = attempt.get("provider_calls_remaining")
        if type(allowance) is int:
            unresolved = 0 if no_call_proven else allowance - accounted
            if unresolved < 0 or attempt.get("provider_calls_unresolved", 0) != unresolved:
                raise ValueError("failed Patent Search unresolved authorization differs from terminal accounting")
        # A no-output Search may be formally terminated after its upstream
        # Compare has been reselected. Only after the exact terminal receipt,
        # signature, output absence, and call ledger are validated may its
        # frozen inputs be checked as historical (bytes and attempt identity
        # remain mandatory; current selection is no longer required).
        try:
            V7.validate_frozen_io(root, state, attempt, require_current_selection=False)
        except (OSError, ValueError, REPLY_SECURITY.SecurityError) as exc:
            raise ValueError("failed Patent Search historical frozen inputs are invalid") from exc
        return None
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


def validate_no_output_source_terminal(
    root: Path, state: Mapping[str, Any], source: str, round_id: str,
    receipt: Mapping[str, Any] | None,
    *, closed_round: bool = False,
) -> None:
    """Recheck a failed/cancelled Search or Paper without altering its ledger."""
    if source not in {"patent", "paper"} or not isinstance(receipt, Mapping) or set(receipt) not in (
        {"task_key", "attempt_id", "failure_signature"},
        {"task_key", "attempt_id", "runtime_task_id", "runtime_generation"},
    ):
        raise ValueError("no-output source closure requires its exact terminal receipt")
    round_state = _round_state(state, source, round_id)
    route_id = round_state.get("gap_route_id") if isinstance(round_state, Mapping) else None
    if closed_round:
        kind = "close_round" if source == "patent" else "close_paper_round"
        decisions = state.get("coordination", {}).get("decisions", [])
        matches = [item for item in decisions if isinstance(item, Mapping)
                   and item.get("kind") == kind and item.get("round_id") == round_id] if isinstance(decisions, list) else []
        if (not isinstance(round_state, Mapping) or round_state.get("source") != source
                or round_state.get("status") != "failed" or len(matches) != 1
                or matches[0].get("source_status") != "failed"
                or matches[0].get("terminal_receipt") != dict(receipt)
                or not isinstance(matches[0].get("reason"), str) or not matches[0]["reason"].strip()):
            raise ValueError("closed no-output source requires its unique recorded failed closure and exact receipt")
        if route_id is not None:
            route = state.get("gap_source_routes", {}).get(route_id)
            if (not isinstance(route, Mapping)
                    or route.get("source_progress", {}).get(source) != "failed"):
                raise ValueError("closed no-output gap source differs from its failed route progress")
        role = "search" if source == "patent" else "paper"
        downstream = "screen" if source == "patent" else "pscreen"
        tasks = state.get("tasks", {})
        keys = {key for key, task in tasks.items() if isinstance(task, Mapping)
                and task.get("agent") in {role, downstream}
                and task.get("paper_round_id", task.get("round_id")) == round_id}
        if (any(tasks[key].get("agent") == downstream or tasks[key].get("status") == "running"
                or any(isinstance(item, Mapping) and item.get("status") == "running"
                       for item in tasks[key].get("attempts", [])) for key in keys)
                or any(isinstance(marker, Mapping) and marker.get("task_key") in keys
                       for marker in state.get("running_tasks", []))
                or any(isinstance(candidate, Mapping) and candidate.get("source_round_id") == round_id
                       for candidate in state.get("coordination", {}).get("candidates", {}).values())):
            raise ValueError("closed no-output source has active or downstream round work")
    _terminal_failure_receipt(
        root, state, route_id, source, round_id, receipt, "failed",
        closed_no_output_round=closed_round,
    )


def prepare_source_transition(
    state_path: Path,
    current: Mapping[str, Any],
    route_id: str,
    source: str,
    round_id: str,
    source_status: str,
    reason: str,
    terminal_receipt: Mapping[str, Any] | None = None,
    downstream_failure_receipts: list[dict] | None = None,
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
    exhausted_candidates: set[str] = set()
    if downstream_failure_receipts:
        if source_status != "failed" or source != "patent" or terminal_receipt is not None:
            raise ValueError("downstream Fetch exhaustion requires the failed Patent source path")
        # Revalidate the exact ended failure under this same transition lock.
        # These candidate obligations remain in state; only this source may
        # finish processing and hand its uncovered features to the next source.
        validator = _module("gap_downstream_failure_validator", "validate_workflow_contract.py")
        for receipt in downstream_failure_receipts:
            key, aid = receipt.get("task_key"), receipt.get("attempt_id")
            task = current.get("tasks", {}).get(key)
            attempts = task.get("attempts", []) if isinstance(task, Mapping) else []
            matches = [item for item in attempts if item.get("attempt_id") == aid]
            if len(matches) != 1 or task.get("agent") != "fetch" or task.get("status") != "failed" or task.get("selected_attempt") is not None:
                raise ValueError("downstream Fetch exhaustion lost its terminal task")
            attempt = matches[0]
            source_binding = attempt.get("source", {})
            candidate_id = receipt.get("candidate_id")
            candidate = current.get("coordination", {}).get("candidates", {}).get(candidate_id)
            if (attempt.get("status") != "failed" or attempt.get("contract_version") != 7
                    or source_binding.get("source_round_id") != round_id or source_binding.get("source_candidate_id") != candidate_id
                    or not isinstance(candidate, Mapping) or candidate.get("source_round_id") != round_id
                    or any(item.get("task_key") == key for item in current.get("running_tasks", []))
                    or any(item.get("status") == "running" for item in attempts)):
                raise ValueError("downstream Fetch exhaustion differs from its candidate round or remains active")
            binding = receipt.get("screen_binding")
            if not isinstance(binding, Mapping) or binding not in attempt.get("selected_inputs", []) or binding.get("kind") != "screen":
                raise ValueError("downstream Fetch exhaustion lacks its exact Screen binding")
            if V7._selected_task(Path(state_path).parent, current, "screen", task_key=binding.get("task_key")) != binding:
                raise ValueError("downstream Fetch exhaustion Screen selection changed")
            relative, full, digest = V7._regular_case_file(Path(state_path).parent, receipt.get("result_file"), "failed downstream Fetch")
            if relative != attempt.get("output_file") or digest != receipt.get("result_sha256") or digest != attempt.get("result_sha256"):
                raise ValueError("downstream Fetch exhaustion hash changed")
            result = json.loads(full.read_text())
            if result.get("status") != "failed" or result.get("error_code") != receipt.get("failure_code"):
                raise ValueError("downstream Fetch exhaustion typed failure changed")
            errors: list[str] = []
            validator.validate_fetch_attempt(Path(state_path).parent, Path(state_path).parent / attempt["attempt_dir"], full, key, aid, attempt, result, errors, dict(current))
            if errors:
                raise ValueError("downstream Fetch exhaustion rejected: " + "; ".join(errors[:4]))
            V7.validate_frozen_io(Path(state_path).parent, current, attempt)
            exhausted_candidates.add(candidate_id)
    elif source_status in {"failed", "blocked"}:
        failure_attempt = _terminal_failure_receipt(
            Path(state_path).parent, current, route_id, source, round_id, terminal_receipt, source_status,
        )
    pending = [key for key in _pending_route_obligations(current, route_id, source, round_id)
        if current.get("coordination", {}).get("obligations", {}).get(key, {}).get("candidate_id") not in exhausted_candidates]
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
    historical_ending = source_status == "failed" and failure_attempt is None
    already_covered = _validated_route_coverage(
        Path(state_path).parent, projected, route_id, old_route,
        route_errors, historical=historical_ending,
    )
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
