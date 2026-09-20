#!/usr/bin/env python3
"""Mechanically assemble a modern EPO Search v2 result.

The Search model supplies a small semantic plan.  This helper binds that plan
to the raw EPO SearchOutput files already registered on one running attempt,
derives the v2 bookkeeping fields, and writes an attempt-local recoverable
``result.preflight.json``.  It never calls a provider, changes a raw receipt,
or changes workflow state.  The existing workflow validator remains the
publisher for the optional ``--mode publish`` operation.

Draft mode::

    python3 scripts/assemble_search_v2_result.py \
      --mode draft --task CASE --task-key search:round_001 \
      --attempt-id attempt_001 --plan ATTEMPT/semantic-search.json \
      --output ATTEMPT/result.preflight.json

Publish mode consumes that exact draft and delegates to
``validate_workflow_contract.publish_search_attempt_draft``.  It requires no
plan and does not regenerate the draft, so a model can repair or resume a
draft without repeating EPO calls.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR_PATH = ROOT / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("assemble_search_v2_validator", VALIDATOR_PATH)
if SPEC is None or SPEC.loader is None:  # pragma: no cover
    raise RuntimeError("cannot load workflow validator")
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)


class AssemblyError(ValueError):
    """Raised when the registered attempt or evidence cannot be bound safely."""


POLICY = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES
MAX_EPO_CALLS = VALIDATOR.V4_MAX_EPO_CALLS
QUERY_PURPOSES = VALIDATOR.V4_QUERY_PURPOSES
PLAN_KEYS = {
    "task_id",
    "round_id",
    "search_goal",
    "gap_route_id",
    "feedback_basis",
    "target_features",
    "base_docs",
    "search_queries",
    "excluded_doc_ids",
}
PLAN_REQUIRED_KEYS = {
    "search_goal",
    "feedback_basis",
    "target_features",
    "base_docs",
    "search_queries",
    "excluded_doc_ids",
}
QUERY_KEYS = {
    "purpose",
    "expression_source",
    "basis_feature_ids",
    "term_groups",
    "mandatory_terms_not_in_feature",
    "cql",
    "start_position",
    "covered_feature_ids",
    "reason",
}
QUERY_REQUIRED_KEYS = {
    "purpose",
    "expression_source",
    "basis_feature_ids",
    "term_groups",
    "mandatory_terms_not_in_feature",
    "cql",
}


def _absolute(path: Path) -> Path:
    """Make a lexical absolute path while retaining the final directory entry."""
    absolute = path.expanduser().absolute()
    return absolute.parent.resolve() / absolute.name


def _read_json(path: Path, label: str, *, object_required: bool = True) -> Any:
    errors: list[str] = []
    loaded = VALIDATOR._v3_read_json(path, label, errors)
    if errors or loaded is None:
        raise AssemblyError("; ".join(errors) or f"cannot read {label}")
    value = loaded[1]
    if object_required and not isinstance(value, dict):
        raise AssemblyError(f"{label} must be a JSON object")
    return value


def _safe_relative_file(root: Path, relative: object, label: str) -> Path:
    errors: list[str] = []
    path = VALIDATOR.resolve_under(root, relative, label, errors)
    if errors or path is None:
        raise AssemblyError("; ".join(errors) or f"{label} is invalid")
    if path.is_symlink() or not path.is_file():
        raise AssemblyError(f"{label} must be a regular non-symlink file")
    return path


def _safe_directory(root: Path, relative: object, label: str) -> Path:
    errors: list[str] = []
    path = VALIDATOR.resolve_under(root, relative, label, errors)
    if errors or path is None:
        raise AssemblyError("; ".join(errors) or f"{label} is invalid")
    if path.is_symlink() or not path.is_dir():
        raise AssemblyError(f"{label} must be a regular non-symlink directory")
    return path


def _unique_strings(value: object, label: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise AssemblyError(f"{label} must be an array of strings")
    if not allow_empty and not value:
        raise AssemblyError(f"{label} must not be empty")
    if len(set(value)) != len(value):
        raise AssemblyError(f"{label} must not contain duplicates")
    if any(not item.strip() for item in value):
        raise AssemblyError(f"{label} must not contain empty strings")
    return value


def _runtime_binding(value: object, label: str) -> tuple[str, int] | None:
    """Read an optional runtime tuple without inventing one for legacy state."""
    if not isinstance(value, dict):
        return None
    present = [field in value for field in ("runtime_task_id", "runtime_generation")]
    if not any(present):
        return None
    if not all(present):
        raise AssemblyError(f"{label} runtime_task_id and runtime_generation must be recorded together")
    runtime_task_id = value.get("runtime_task_id")
    runtime_generation = value.get("runtime_generation")
    if not isinstance(runtime_task_id, str) or not runtime_task_id.strip():
        raise AssemblyError(f"{label} runtime_task_id must be a non-empty string")
    if type(runtime_generation) is not int or runtime_generation < 1:
        raise AssemblyError(f"{label} runtime_generation must be a positive integer")
    return runtime_task_id, runtime_generation


def _load_context(task_root: Path, task_key: str, attempt_id: str, output: Path) -> dict[str, Any]:
    state = _read_json(task_root / "workflow_state.json", "workflow_state.json")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != "search":
        raise AssemblyError("search task is not registered")
    attempts = task.get("attempts")
    matches = [
        item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    if len(matches) != 1:
        raise AssemblyError("search attempt is not uniquely registered")
    attempt = matches[0]
    if task.get("status") != "running" or task.get("selected_attempt") is not None:
        raise AssemblyError("Search v2 assembly requires one running unselected task")
    if attempt.get("status") != "running":
        raise AssemblyError("Search v2 assembly requires one running attempt")
    running_attempts = [
        item for item in attempts
        if isinstance(item, dict) and item.get("status") == "running"
    ] if isinstance(attempts, list) else []
    if len(running_attempts) != 1 or running_attempts[0] is not attempt:
        raise AssemblyError("Search v2 assembly requires one exact running attempt")

    attempt_dir_rel = attempt.get("attempt_dir")
    output_rel = attempt.get("output_file")
    attempt_dir = _safe_directory(task_root, attempt_dir_rel, "registered attempt_dir")
    if not isinstance(output_rel, str) or not output_rel:
        raise AssemblyError("registered output_file is required")
    # The official result is intentionally absent while the attempt is running.
    # Validate the registered pointer lexically instead of requiring that future
    # file to exist (or following a symlink to it).
    output_errors: list[str] = []
    registered_output = VALIDATOR.resolve_under(task_root, output_rel, "registered output_file", output_errors)
    if output_errors or registered_output is None:
        raise AssemblyError("; ".join(output_errors) or "registered output_file is invalid")
    expected_output = attempt_dir / "result.json"
    if registered_output != expected_output or registered_output.is_symlink():
        raise AssemblyError("registered output_file must be attempt-local result.json")
    if output != attempt_dir / "result.preflight.json":
        raise AssemblyError("--output must be attempt-local result.preflight.json")
    if output.exists() or output.is_symlink():
        raise AssemblyError("result.preflight.json already exists")
    if expected_output.exists() or expected_output.is_symlink():
        raise AssemblyError("result.json already exists")

    running = state.get("running_tasks")
    markers = [
        item for item in running
        if isinstance(item, dict)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
    ] if isinstance(running, list) else []
    if len(markers) != 1:
        raise AssemblyError("Search running marker is missing or duplicated")
    marker = markers[0]
    for field in ("task_key", "agent", "attempt_id", "attempt_dir", "output_file", "status"):
        expected = "search" if field == "agent" else "running" if field == "status" else task_key if field == "task_key" else attempt_id if field == "attempt_id" else attempt.get(field)
        if marker.get(field) != expected:
            raise AssemblyError(f"running marker does not match attempt at {field}")
    attempt_runtime = _runtime_binding(attempt, "registered Search attempt")
    marker_runtime = _runtime_binding(marker, "Search running marker")
    if attempt_runtime != marker_runtime:
        raise AssemblyError("Search runtime_task_id/runtime_generation does not match its running marker")
    if "input_files" in attempt or "input_files" in marker:
        if attempt.get("input_files") != marker.get("input_files"):
            raise AssemblyError("running marker input_files does not match attempt")
    input_files = attempt.get("input_files")
    if not isinstance(input_files, list) or not _unique_strings(input_files, "attempt.input_files"):
        raise AssemblyError("attempt.input_files must be a registered non-empty list")

    rounds = state.get("rounds")
    round_matches = [
        (round_id, round_state)
        for round_id, round_state in rounds.items()
        if isinstance(round_state, dict) and round_state.get("search_task_key") == task_key
    ] if isinstance(rounds, dict) else []
    if len(round_matches) != 1:
        raise AssemblyError("search task must bind to exactly one authoritative round")
    round_id, round_state = round_matches[0]
    if task.get("round_id") is not None and task.get("round_id") != round_id:
        raise AssemblyError("task.round_id does not match authoritative round")
    if round_state.get("retrieval_contract_version") != 2:
        raise AssemblyError("Search v2 assembly requires round marker 2")
    if round_state.get("epo_candidate_policy") != POLICY or attempt.get("epo_candidate_policy") != POLICY:
        raise AssemblyError("Search v2 assembly requires matching screen_batches_320_v1 markers")
    if round_state.get("search_goal") != task.get("search_goal"):
        raise AssemblyError("round search_goal does not match search task")

    cutoff = state.get("prior_art_cutoff_date")
    task_info = _safe_relative_file(task_root, "task_info.json", "task_info.json")
    task_info_data = _read_json(task_info, "task_info.json")
    if not isinstance(cutoff, str) or task_info_data.get("prior_art_cutoff_date") != cutoff:
        raise AssemblyError("prior-art cutoff is not state/task_info consistent")
    if "task_info.json" not in input_files:
        raise AssemblyError("task_info.json is not a registered Search input")

    feature_files: list[tuple[str, Path, dict[str, Any]]] = []
    for relative in input_files:
        if not isinstance(relative, str) or not relative.endswith("result.json"):
            continue
        path = _safe_relative_file(task_root, relative, f"registered input {relative}")
        value = _read_json(path, f"registered input {relative}")
        if isinstance(value, dict) and isinstance(value.get("atomic_features"), list):
            feature_files.append((relative, path, value))
    if len(feature_files) != 1:
        raise AssemblyError("Search attempt must bind exactly one selected Feature result")
    feature_relative, feature_path, feature_value = feature_files[0]
    feature_matches: list[tuple[str, dict[str, Any]]] = []
    if isinstance(tasks, dict):
        for feature_key, feature_task in tasks.items():
            if not isinstance(feature_task, dict) or feature_task.get("agent") != "feature":
                continue
            feature_attempts = feature_task.get("attempts")
            if not isinstance(feature_attempts, list):
                continue
            for feature_attempt in feature_attempts:
                if not isinstance(feature_attempt, dict):
                    continue
                if feature_attempt.get("output_file") == feature_relative:
                    feature_matches.append((feature_key, feature_attempt))
    if len(feature_matches) != 1:
        raise AssemblyError("selected Feature result is not uniquely registered")
    feature_task_key, feature_attempt = feature_matches[0]
    feature_task = tasks[feature_task_key] if isinstance(tasks, dict) else None
    if not isinstance(feature_task, dict) or feature_task.get("selected_attempt") != feature_attempt.get("attempt_id"):
        raise AssemblyError("registered Search input is not the selected Feature attempt")
    if feature_attempt.get("status") not in {"completed", "late_completed", "superseded"}:
        raise AssemblyError("selected Feature result must come from a completed attempt")
    if feature_value.get("retrieval_contract_version") != 3 or feature_value.get("feature_scope") != "claim_only":
        raise AssemblyError("selected Feature result must be a claim-only Feature v3 result")
    feature_ids = {
        item.get("id") for item in feature_value.get("atomic_features", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id")
    }

    artifacts = attempt.get("artifact_files")
    if not isinstance(artifacts, list) or len(set(artifacts)) != len(artifacts) or any(not isinstance(item, str) for item in artifacts):
        raise AssemblyError("attempt.artifact_files must be a unique string list")

    return {
        "state": state,
        "task_key": task_key,
        "task": task,
        "attempt": attempt,
        "round": round_state,
        "round_id": round_id,
        "attempt_dir": attempt_dir,
        "input_files": input_files,
        "feature_ids": feature_ids,
        "feature_task_key": feature_task_key,
        "feature_attempt": feature_attempt,
        "feature_path": feature_path,
        "cutoff": cutoff,
        "task_id": state.get("task_id"),
        "artifacts": artifacts,
    }


def _load_plan(path: Path, context: dict[str, Any]) -> dict[str, Any]:
    plan = _read_json(path, "semantic Search v2 plan")
    unknown = set(plan) - PLAN_KEYS
    if unknown:
        raise AssemblyError(f"semantic plan contains mechanical/unknown fields: {sorted(unknown)}")
    missing = PLAN_REQUIRED_KEYS - set(plan)
    if missing:
        raise AssemblyError(f"semantic plan is missing fields: {sorted(missing)}")
    if plan.get("task_id") is not None and plan.get("task_id") != context["task_id"]:
        raise AssemblyError("semantic plan task_id does not match workflow state")
    if plan.get("round_id") is not None and plan.get("round_id") != context["round_id"]:
        raise AssemblyError("semantic plan round_id does not match authoritative round")
    if plan.get("search_goal") != context["task"].get("search_goal"):
        raise AssemblyError("semantic plan search_goal does not match registered task")
    if not isinstance(plan.get("feedback_basis"), dict):
        raise AssemblyError("semantic plan feedback_basis must be an object")
    _unique_strings(plan.get("target_features"), "semantic plan target_features")
    if not set(plan["target_features"]) <= context["feature_ids"]:
        raise AssemblyError("semantic plan target_features are not present in selected Feature")
    if not isinstance(plan.get("base_docs"), list):
        raise AssemblyError("semantic plan base_docs must be an array")
    _unique_strings(plan.get("excluded_doc_ids"), "semantic plan excluded_doc_ids", allow_empty=True)
    queries = plan.get("search_queries")
    if not isinstance(queries, dict) or set(queries) - {"epo", "non_patent"}:
        raise AssemblyError("semantic plan search_queries must contain only epo/non_patent")
    if queries.get("non_patent") not in (None, "disabled"):
        raise AssemblyError("Search v2 EPO plan cannot enable non-patent search")
    epo = queries.get("epo")
    if not isinstance(epo, list) or not epo or len(epo) > MAX_EPO_CALLS:
        raise AssemblyError("semantic plan must contain one to six EPO queries")
    for index, query in enumerate(epo):
        if not isinstance(query, dict):
            raise AssemblyError(f"semantic EPO query[{index}] must be an object")
        unknown_query = set(query) - QUERY_KEYS
        if unknown_query:
            raise AssemblyError(f"semantic EPO query[{index}] contains mechanical/unknown fields: {sorted(unknown_query)}")
        missing_query = QUERY_REQUIRED_KEYS - set(query)
        if missing_query:
            raise AssemblyError(f"semantic EPO query[{index}] is missing fields: {sorted(missing_query)}")
        if query.get("purpose") not in QUERY_PURPOSES:
            raise AssemblyError(f"semantic EPO query[{index}] has an unsupported purpose")
        if not isinstance(query.get("expression_source"), str) or not query["expression_source"].strip():
            raise AssemblyError(f"semantic EPO query[{index}] expression_source is required")
        _unique_strings(query.get("basis_feature_ids"), f"semantic EPO query[{index}].basis_feature_ids")
        if not set(query["basis_feature_ids"]) <= set(plan["target_features"]):
            raise AssemblyError(f"semantic EPO query[{index}] basis feature is outside target_features")
        groups = query.get("term_groups")
        if not isinstance(groups, list) or not groups:
            raise AssemblyError(f"semantic EPO query[{index}].term_groups must be non-empty")
        for group in groups:
            if not isinstance(group, dict) or set(group) - {"terms", "source", "target_feature_id"}:
                raise AssemblyError(f"semantic EPO query[{index}] term_group is invalid")
            _unique_strings(group.get("terms"), f"semantic EPO query[{index}] term_group.terms")
            if not isinstance(group.get("source"), str) or not group["source"].strip():
                raise AssemblyError(f"semantic EPO query[{index}] term_group.source is required")
            source_feature, separator, source_field = group["source"].rpartition(".")
            if (
                not separator
                or source_feature not in context["feature_ids"]
                or source_field not in {
                    "translation_variants_en",
                    "feature_native_en",
                    "synonyms_en",
                    "retrieval_expansion",
                }
            ):
                raise AssemblyError(
                    f"semantic EPO query[{index}] term_group.source must reference a selected Feature retrieval field"
                )
            target_feature_id = group.get("target_feature_id")
            if target_feature_id is not None and (
                not isinstance(target_feature_id, str)
                or target_feature_id != source_feature
                or target_feature_id not in query.get("basis_feature_ids", [])
            ):
                raise AssemblyError(
                    f"semantic EPO query[{index}] term_group.target_feature_id is not bound to its source/basis feature"
                )
        _unique_strings(query.get("mandatory_terms_not_in_feature"), f"semantic EPO query[{index}].mandatory_terms_not_in_feature", allow_empty=True)
        if not isinstance(query.get("cql"), str) or not query["cql"].strip():
            raise AssemblyError(f"semantic EPO query[{index}].cql is required")
        if "start_position" in query and (type(query["start_position"]) is not int or query["start_position"] < 1):
            raise AssemblyError(f"semantic EPO query[{index}].start_position must be positive")
        if "covered_feature_ids" in query:
            _unique_strings(query["covered_feature_ids"], f"semantic EPO query[{index}].covered_feature_ids", allow_empty=True)
            if not set(query["covered_feature_ids"]) <= set(plan["target_features"]):
                raise AssemblyError(f"semantic EPO query[{index}] covered feature is outside target_features")
        if "reason" in query and not isinstance(query["reason"], str):
            raise AssemblyError(f"semantic EPO query[{index}].reason must be a string")
    return plan


def _registered_raws(task_root: Path, context: dict[str, Any]) -> list[tuple[str, Path, dict[str, Any]]]:
    """Read only registered current-attempt evidence; do not scan old artifacts."""
    raws: list[tuple[str, Path, dict[str, Any]]] = []
    attempt_dir = context["attempt_dir"]
    for relative in context["artifacts"]:
        path = _safe_relative_file(task_root, relative, f"registered artifact {relative}")
        if not VALIDATOR.is_under(path, attempt_dir / "evidence") or path.suffix != ".json":
            continue
        value = _read_json(path, f"registered artifact {relative}")
        if value.get("upstream_called") is False or value.get("status") in {"local_invalid", "invalid_local_arguments"}:
            # Local validation diagnostics are audit artifacts, not EPO
            # SearchOutputs.  They never contribute a provider call or a
            # synthetic query/result.
            continue
        if value.get("evidence_schema_version") != VALIDATOR.M4_EPO_SCHEMA_VERSION or not isinstance(value.get("request"), dict):
            continue
        raws.append((relative, path, value))
    return raws


def _runtime_failure(attempt: dict[str, Any]) -> dict[str, Any] | None:
    failure = attempt.get("failure")
    if failure is None:
        return None
    if not isinstance(failure, dict) or failure.get("error_code") != VALIDATOR.V4_RUNTIME_FAILURE_CODE:
        raise AssemblyError("unsupported Search runtime failure registration")
    if failure.get("preserved_valid_evidence") is not True or type(failure.get("provider_calls_used")) is not int or failure["provider_calls_used"] < 0:
        raise AssemblyError("EPO_EMPTY_ARGUMENT_EOF failure registration is invalid")
    if failure.get("failure_origin") not in (None, "runtime"):
        raise AssemblyError("EPO_EMPTY_ARGUMENT_EOF failure_origin must be runtime")
    return {
        "error_code": VALIDATOR.V4_RUNTIME_FAILURE_CODE,
        "failure_origin": "runtime",
        "preserved_valid_evidence": True,
        "provider_calls_used": failure["provider_calls_used"],
    }


def _canonical_query(task_root: Path, semantic: dict[str, Any], relative: str, raw: dict[str, Any], cutoff: str) -> dict[str, Any]:
    request = raw.get("request")
    if not isinstance(request, dict):
        raise AssemblyError(f"raw EPO evidence {relative} has no request")
    if not all(isinstance(request.get(field), str) for field in ("original_keywords", "normalized_cql", "cutoff", "output_path")) or type(request.get("max_results")) is not int:
        raise AssemblyError(f"raw EPO evidence {relative} request metadata is invalid")
    normalized = request.get("normalized_cql")
    if semantic.get("cql") != normalized:
        raise AssemblyError(f"semantic cql does not equal tool-owned normalized_cql for {relative}")
    raw_query_id = raw.get("query_id")
    if not isinstance(raw_query_id, str) or not raw_query_id:
        raise AssemblyError(f"raw EPO evidence {relative} has no query_id")
    start = request.get("start_position", 1)
    semantic_start = semantic.get("start_position", 1)
    if type(start) is not int or start < 1 or semantic_start != start:
        raise AssemblyError(f"semantic/raw start_position mismatch for {relative}")
    results = raw.get("results")
    total = raw.get("total_results")
    if not isinstance(results, list) or type(total) is not int or total < 0:
        raise AssemblyError(f"raw EPO evidence {relative} result shape is invalid")
    query = dict(semantic)
    query.update({
        "query_id": raw_query_id,
        "original_keywords": request.get("original_keywords"),
        "cql": normalized,
        "query_sha256": VALIDATOR._m4_framed_sha256("epo-search-query-v1", normalized),
        "request_sha256": VALIDATOR._m4_framed_sha256(
            "epo-search-request-v1",
            request.get("original_keywords"),
            normalized,
            request.get("cutoff"),
            str(request.get("max_results")),
            request.get("output_path"),
        ),
        "cutoff": request.get("cutoff"),
        "max_results": request.get("max_results"),
        "total_results": total,
        "start_position": start,
        "evidence_file": relative,
        "provider_calls_used": raw.get("provider_calls_used", 1),
    })
    retrieved = raw.get("retrieved_through")
    if not isinstance(retrieved, int):
        maximum = request.get("max_results") if type(request.get("max_results")) is int else len(results)
        retrieved = min(total, start - 1 + maximum if start > 1 else maximum)
    query["retrieved_through"] = retrieved
    if isinstance(raw.get("continuation_error"), str) and raw["continuation_error"].strip():
        query["continuation_error"] = raw["continuation_error"]
    if "unavailable_positions" in raw:
        # Provider-declared unavailable slots are positional evidence.  Copy
        # the raw value verbatim so the shared v4 validator can type-check and
        # bind it; no synthetic publication identity is created for a slot.
        query["unavailable_positions"] = raw.get("unavailable_positions")
    query["returned_results"] = len(results)
    query["truncated"] = total > retrieved
    failure_class = VALIDATOR._v4_epo_failure_class(raw)
    if failure_class is not None:
        query.update({"status": "failed", "outcome": failure_class, "accepted": False})
    elif total == 0 and not results:
        query.update({"status": "completed", "outcome": "zero_results", "accepted": False})
    elif query.get("unavailable_positions") and total > 0 and not results:
        query.update({
            "status": "partial" if query.get("continuation_error") else "completed",
            "outcome": "unavailable_results",
            "accepted": False,
        })
    elif 1 <= len(results) <= (VALIDATOR.M4_SCREEN_QUERY_MAX) and total >= len(results):
        query.update({
            "status": "partial" if query.get("continuation_error") or query.get("unavailable_positions") else "completed",
            "outcome": "accepted",
            "accepted": True,
        })
    else:
        query.update({"status": "completed", "outcome": "over_limit", "accepted": False})
    if request.get("cutoff") != cutoff:
        raise AssemblyError(f"raw EPO evidence {relative} cutoff does not match task cutoff")
    return query


def _build_result(task_root: Path, context: dict[str, Any], plan: dict[str, Any], draft_path: Path) -> dict[str, Any]:
    raws = _registered_raws(task_root, context)
    by_binding: dict[tuple[str, int], tuple[str, Path, dict[str, Any]]] = {}
    for relative, path, raw in raws:
        request = raw["request"]
        key = (request.get("normalized_cql"), request.get("start_position", 1))
        if key in by_binding:
            raise AssemblyError("multiple registered raw EPO files share one CQL/start_position")
        by_binding[key] = (relative, path, raw)

    plan_queries = plan["search_queries"]["epo"]
    queries: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    identities: set = set()
    query_ids: set[str] = set()
    bound_raws: set[str] = set()
    for semantic in plan_queries:
        start = semantic.get("start_position", 1)
        raw_item = by_binding.get((semantic.get("cql"), start))
        if raw_item is None:
            raise AssemblyError("each semantic EPO query must bind one registered current-attempt raw output")
        relative, raw_path, raw = raw_item
        bound_raws.add(relative)
        query = _canonical_query(task_root, semantic, relative, raw, context["cutoff"])
        # Keep provenance mechanical: the digest is over the registered raw
        # bytes that supplied this query, never over model-authored fields.
        query["raw_sha256"] = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        if query["query_id"] in query_ids:
            raise AssemblyError("semantic EPO queries must bind unique provider query_id values")
        query_ids.add(query["query_id"])
        errors: list[str] = []
        record = VALIDATOR._v4_epo_raw_call(
            task_root,
            context["attempt_dir"],
            context["attempt"],
            draft_path,
            {"evidence_file": relative},
            query,
            context["cutoff"],
            identities,
            errors,
            POLICY,
        )
        if errors or record is None:
            raise AssemblyError("; ".join(errors) or f"raw EPO evidence {relative} failed validation")
        queries.append(query)
        records.append(record)

    unbound_raws = sorted(relative for relative, _path, _raw in raws if relative not in bound_raws)
    if unbound_raws:
        raise AssemblyError(
            "registered raw EPO evidence is not bound by the semantic plan: "
            + ", ".join(unbound_raws)
        )

    provider_calls = sum(record["provider_calls_used"] for record in records)
    runtime_failure = _runtime_failure(context["attempt"])
    if runtime_failure is not None and runtime_failure["provider_calls_used"] != provider_calls:
        raise AssemblyError("registered runtime failure provider_calls_used does not match raw evidence")
    for owner_name, owner in (("attempt", context["attempt"]), ("round", context["round"])):
        if "provider_calls_used" in owner and owner.get("provider_calls_used") != provider_calls:
            raise AssemblyError(f"{owner_name}.provider_calls_used does not match raw evidence")

    accepted_records = [record for record in records if record["accepted"]]
    substantive_completed = bool(accepted_records)
    for owner_name, owner in (("attempt", context["attempt"]), ("round", context["round"])):
        if "completed_substantive_rounds" in owner:
            expected = 1 if substantive_completed else 0
            if owner.get("completed_substantive_rounds") != expected:
                raise AssemblyError(
                    f"{owner_name}.completed_substantive_rounds does not match assembled evidence ({expected})"
                )
    accepted_ids: list[str] = []
    preview: list[dict[str, str]] = []
    raw_by_relative = {relative: raw for relative, _path, raw in raws}
    seen_ids: set[str] = set()
    for query, record in zip(queries, records):
        if not record["accepted"]:
            continue
        raw = raw_by_relative[query["evidence_file"]]
        items_by_id = {
            item.get("id").strip(): item
            for item in raw.get("results", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
        }
        for candidate_id in record["candidate_ids"]:
            if candidate_id in seen_ids:
                continue
            seen_ids.add(candidate_id)
            accepted_ids.append(candidate_id)
            item = items_by_id.get(candidate_id, {})
            preview.append({"id": candidate_id, "title": item.get("title", "")})

    accepted = bool(accepted_records)
    failures = [record for record in records if record["status"] == "failed"]
    partial = [record for record in records if record["status"] == "partial" or record.get("continuation_error")]
    availability_queries = [record for record in records if record.get("unavailable_positions")]
    if accepted and (failures or partial or runtime_failure is not None):
        status, outcome = "partial", "accepted"
    elif accepted:
        status, outcome = "completed", "accepted"
    elif failures or partial:
        classes = {record["outcome"] for record in failures if record.get("outcome")}
        status, outcome = ("partial", "partial_failure") if partial else ("failed", next(iter(classes)) if len(classes) == 1 else "partial_failure")
    elif runtime_failure is not None:
        status, outcome = "failed", "provider_failure"
    elif availability_queries and all(
        record["outcome"] in {"unavailable_results", "zero_results"}
        for record in records
    ):
        # A provider page made entirely of unavailable positions is neither a
        # zero-result search nor a substantive completed round.  Preserve the
        # typed availability outcome for the coordinator/Screen handoff.
        status, outcome = "completed", "unavailable_results"
    elif all(record["outcome"] == "zero_results" for record in records):
        status, outcome = "completed", "zero_results"
    else:
        status, outcome = "completed", "over_limit"

    by_query = {query["query_id"]: query for query in queries}
    states = {query["query_id"]: {"last_accepted": query if query["accepted"] else None} for query in queries}
    diagnostic_input = {"search_queries": {"epo": queries}, "epo_candidate_policy": POLICY}
    diagnostics = VALIDATOR._m4_query_diagnostics(by_query, states, diagnostic_input)
    diversity = {
        "machine_translation_track_attempted": any(query.get("purpose") == "machine_translation_proximity" for query in queries),
        "native_expression_track_attempted": any(query.get("purpose") == "native_expression_proximity" for query in queries),
        "functional_chain_track_attempted": any(query.get("purpose") == "functional_chain" for query in queries),
        "claim_scope_recall_query_present": diagnostics["claim_scope_recall_query_present"],
        "narrowing_terms_required_by_all_accepted_queries": diagnostics["narrowing_terms_required_by_all_accepted_queries"],
    }
    result: dict[str, Any] = {
        "retrieval_contract_version": 2,
        "task_id": context["task_id"],
        "task_key": context["task_key"],
        "attempt_id": context["attempt"].get("attempt_id"),
        "round_id": context["round_id"],
        "gap_route_id": plan.get("gap_route_id"),
        "status": status,
        "epo_candidate_policy": POLICY,
        "search_goal": plan["search_goal"],
        "prior_art_cutoff_date": context["cutoff"],
        "feedback_basis": plan["feedback_basis"],
        "target_features": plan["target_features"],
        "base_docs": plan["base_docs"],
        "search_queries": {"epo": queries, "non_patent": "disabled"},
        "epo_results": {
            "count": len(accepted_ids),
            "log_files": [query["evidence_file"] for query in queries],
            "preview": preview,
        },
        "query_diversity": diversity,
        "query_diagnostics": diagnostics,
        "excluded_doc_ids": plan["excluded_doc_ids"],
        "non_patent_search": {"status": "disabled"},
        "api_calls": {"epo_search": provider_calls},
        "provider_calls_used": provider_calls,
    }
    if runtime_failure is not None:
        result["runtime_failure"] = runtime_failure
    return result


def _validate_result(task_root: Path, draft_path: Path, context: dict[str, Any], result: dict[str, Any]) -> None:
    errors: list[str] = []
    errors.extend(VALIDATOR._validate_search_attempt_draft_loaded(task_root, draft_path, context["state"], result))
    # Apply the public result contract as a second explicit guard.  The loader
    # returns path/state diagnostics, while this validator checks result shape
    # and semantic fields.
    VALIDATOR.validate_search_result(draft_path, result, errors)
    if errors:
        hard = VALIDATOR._hard_validation_errors(errors)
        if hard:
            raise AssemblyError("Search v2 result validation failed: " + "; ".join(hard))


def _install_draft(path: Path, result: dict[str, Any]) -> None:
    payload = (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        VALIDATOR.SECURITY.install_bytes(path, payload, allow_existing_same=False, label="Search v2 draft")
    except Exception as exc:
        raise AssemblyError(f"cannot install Search v2 draft: {exc}") from exc


def assemble(task_root: Path, task_key: str, attempt_id: str, plan_path: Path, output: Path) -> dict[str, Any]:
    task_root = _absolute(task_root)
    output = _absolute(output)
    context = _load_context(task_root, task_key, attempt_id, output)
    plan_path = _absolute(plan_path)
    if not VALIDATOR.is_under(plan_path, context["attempt_dir"]):
        raise AssemblyError("semantic plan must stay inside the registered attempt_dir")
    if plan_path.is_symlink() or not plan_path.is_file():
        raise AssemblyError("semantic plan must be a regular non-symlink file")
    plan = _load_plan(plan_path, context)
    result = _build_result(task_root, context, plan, output)
    _validate_result(task_root, output, context, result)
    return result


def publish(task_root: Path, output: Path, task_key: str, attempt_id: str) -> None:
    output = _absolute(output)
    if not isinstance(task_key, str) or not task_key or not isinstance(attempt_id, str) or not attempt_id:
        raise AssemblyError("publish requires a non-empty task-key and attempt-id")
    if output.is_symlink() or not output.is_file():
        raise AssemblyError("Search draft must be a regular non-symlink file")
    draft = _read_json(output, "Search draft")
    if draft.get("task_key") != task_key or draft.get("attempt_id") != attempt_id:
        raise AssemblyError("publish identity does not match the requested task-key/attempt-id")
    errors = VALIDATOR.publish_search_attempt_draft(_absolute(task_root), output)
    if errors:
        raise AssemblyError("Search v2 publish failed: " + "; ".join(errors))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("draft", "publish"), required=True)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == "draft":
            if args.plan is None:
                raise AssemblyError("--mode draft requires --plan")
            result = assemble(args.task, args.task_key, args.attempt_id, args.plan, args.output)
            _install_draft(_absolute(args.output), result)
            print(json.dumps({"status": "draft_assembled", "output": str(_absolute(args.output))}, ensure_ascii=False))
        else:
            if args.plan is not None:
                raise AssemblyError("--mode publish does not accept --plan; it consumes the existing draft")
            publish(args.task, args.output, args.task_key, args.attempt_id)
            print(json.dumps({"status": "published", "output": str(_absolute(args.output))}, ensure_ascii=False))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
