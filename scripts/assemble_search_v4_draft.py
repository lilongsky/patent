#!/usr/bin/env python3
"""Assemble an EPO-only Search v4 draft from semantic queries and raw evidence.

Search v4 is the direct patent-gap route.  The semantic handoff chooses the
query meaning; this assembler binds each query to exactly one immutable EPO
SearchOutput, derives acceptance/outcome fields, and writes only the current
attempt-local preflight draft.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path


VALIDATOR_PATH = Path(__file__).with_name("validate_workflow_contract.py")
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract_v4_assembler", VALIDATOR_PATH)
if SPEC is None or SPEC.loader is None:  # pragma: no cover
    raise RuntimeError("cannot load workflow validator")
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)


class AssemblyError(ValueError):
    pass


SEMANTIC_KEYS = {"gap_route_id", "target_feature_ids", "retrieval_target_feature_ids", "search_queries"}
SEMANTIC_QUERY_KEYS = {
    "purpose", "basis_feature_ids", "term_groups", "mandatory_terms_not_in_feature", "cql",
    "start_position",
}
SEMANTIC_QUERY_REQUIRED_KEYS = SEMANTIC_QUERY_KEYS - {"start_position"}


def _runtime_failure_receipt(attempt: dict) -> dict | None:
    """Return a local receipt for the coordinator-recorded EPO runtime stop."""
    failure = attempt.get("failure") if isinstance(attempt, dict) else None
    if not isinstance(failure, dict) or failure.get("error_code") != VALIDATOR.V4_RUNTIME_FAILURE_CODE:
        return None
    if failure.get("preserved_valid_evidence") is not True:
        raise AssemblyError("EPO_EMPTY_ARGUMENT_EOF requires preserved_valid_evidence=true")
    provider_calls_used = failure.get("provider_calls_used")
    if type(provider_calls_used) is not int or provider_calls_used < 0:
        raise AssemblyError("EPO_EMPTY_ARGUMENT_EOF requires a non-negative provider_calls_used count")
    if "failure_origin" in failure and failure.get("failure_origin") != "runtime":
        raise AssemblyError("EPO_EMPTY_ARGUMENT_EOF failure_origin must be runtime")
    return {
        "error_code": VALIDATOR.V4_RUNTIME_FAILURE_CODE,
        "failure_origin": "runtime",
        "preserved_valid_evidence": True,
        "provider_calls_used": provider_calls_used,
    }


def _absolute(path: Path) -> Path:
    # Resolve only parent components.  This removes macOS's /var and /tmp
    # aliases while preserving the final directory/file entry so callers can
    # still reject a final symlink explicitly.
    absolute = path.expanduser().absolute()
    return absolute.parent.resolve() / absolute.name


def read_json(path: Path) -> dict:
    errors: list[str] = []
    loaded = VALIDATOR._v3_read_json(path, str(path), errors)
    if errors or loaded is None or not isinstance(loaded[1], dict):
        raise AssemblyError(f"invalid JSON object {path}: {'; '.join(errors)}")
    return loaded[1]


def relative_to(root: Path, path: Path) -> str:
    root, path = _absolute(root), _absolute(path)
    try:
        return str(path.relative_to(root))
    except ValueError as exc:
        raise AssemblyError(f"path is outside task workspace: {path}") from exc


def local_path(root: Path, path: Path, label: str, *, directory: bool = False) -> Path:
    root, path = _absolute(root), _absolute(path)
    relative = relative_to(root, path)
    errors: list[str] = []
    checked = VALIDATOR.resolve_under(root.resolve(), relative, label, errors)
    if errors or checked != root.resolve() / relative or path.is_symlink():
        raise AssemblyError(f"{label} is not a safe task-local path")
    if directory and not path.is_dir() or not directory and not path.is_file():
        raise AssemblyError(f"{label} has the wrong filesystem type")
    return path


def attempt_artifact_files(task_root: Path, attempt_dir: Path) -> list[str]:
    return [
        relative_to(task_root, path)
        for path in sorted(attempt_dir.rglob("*"))
        if path.is_file() and not path.is_symlink()
    ]


def feature_reference(task_root: Path, state: dict, feature_path: Path) -> dict:
    relative = relative_to(task_root, feature_path)
    matches: list[tuple[str, dict]] = []
    tasks = state.get("tasks")
    for task_key, task in tasks.items() if isinstance(tasks, dict) else []:
        if not isinstance(task, dict) or task.get("agent") != "feature":
            continue
        for attempt in task.get("attempts", []):
            if isinstance(attempt, dict) and attempt.get("output_file") == relative:
                matches.append((task_key, attempt))
    if len(matches) != 1:
        raise AssemblyError("feature result must bind to exactly one registered Feature attempt")
    task_key, attempt = matches[0]
    return {
        "task_key": task_key,
        "attempt_id": attempt.get("attempt_id"),
        "result_file": relative,
        "sha256": hashlib.sha256(feature_path.read_bytes()).hexdigest(),
    }


def authoritative_context(task_root: Path, state: dict, task_key: str, attempt_id: str, semantic: dict) -> tuple[str, str, str, dict]:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != "search":
        raise AssemblyError("search task is not registered")
    attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None)
    if not isinstance(attempt, dict):
        raise AssemblyError("search attempt is not registered")
    markers = [
        item for item in state.get("running_tasks", [])
        if isinstance(item, dict) and item.get("task_key") == task_key and item.get("attempt_id") == attempt_id
    ]
    if (
        task.get("status") != "running" or task.get("selected_attempt") is not None
        or attempt.get("status") != "running" or len(markers) != 1
        or markers[0].get("status") != "running" or markers[0].get("agent") != "search"
        or any(markers[0].get(field) != attempt.get(field) for field in ("attempt_dir", "output_file", "input_files"))
    ):
        raise AssemblyError("Search v4 assembly requires one exact running attempt and marker")
    registered_attempt_dir = _absolute(task_root / attempt.get("attempt_dir", ""))
    if not attempt.get("attempt_dir") or not registered_attempt_dir.is_dir():
        raise AssemblyError("registered search attempt directory is missing")
    rounds = state.get("rounds")
    matches = [
        (round_id, round_state)
        for round_id, round_state in rounds.items()
        if isinstance(round_state, dict) and round_state.get("search_task_key") == task_key
    ] if isinstance(rounds, dict) else []
    if len(matches) != 1:
        raise AssemblyError("search task must bind to exactly one authoritative round")
    round_id, round_state = matches[0]
    if round_state.get("retrieval_contract_version") != 4:
        raise AssemblyError("Search v4 assembly requires round migration marker 4")
    attempt_policy = attempt.get("epo_candidate_policy")
    round_policy = round_state.get("epo_candidate_policy")
    if attempt_policy is None and round_policy is None:
        candidate_policy = None
    elif (
        attempt_policy in VALIDATOR.EPO_CANDIDATE_POLICIES
        and round_policy == attempt_policy
    ):
        candidate_policy = attempt_policy
    else:
        raise AssemblyError("epo_candidate_policy must match a recognized policy on the authoritative attempt and round")
    route_id = round_state.get("gap_route_id")
    if semantic.get("gap_route_id") != route_id:
        raise AssemblyError("semantic gap route does not match the authoritative round")
    route = state.get("gap_source_routes", {}).get(route_id) if isinstance(state.get("gap_source_routes"), dict) else None
    targets = route.get("target_feature_ids") if isinstance(route, dict) else None
    if not isinstance(route, dict) or not VALIDATOR.is_unique_string_list(targets):
        raise AssemblyError("gap route targets are required")
    semantic_targets = semantic.get("target_feature_ids")
    if semantic_targets is not None and (not VALIDATOR.is_unique_string_list(semantic_targets) or set(semantic_targets) != set(targets)):
        raise AssemblyError("semantic gap targets do not match the authoritative route")
    retrieval_targets = semantic.get("retrieval_target_feature_ids")
    if not VALIDATOR.is_unique_string_list(retrieval_targets) or not set(retrieval_targets) <= set(targets):
        raise AssemblyError("semantic retrieval targets must be a non-empty route subset")
    cutoff = state.get("prior_art_cutoff_date")
    task_info = read_json(task_root / "task_info.json")
    if not isinstance(cutoff, str) or task_info.get("prior_art_cutoff_date") != cutoff:
        raise AssemblyError("prior-art cutoff is not state/task-info consistent")
    return round_id, route_id, cutoff, {
        "task": task,
        "attempt": attempt,
        "attempt_dir": registered_attempt_dir,
        "round": round_state,
        "targets": sorted(targets),
        "retrieval_targets": sorted(retrieval_targets),
        "epo_candidate_policy": candidate_policy,
    }


def _raw_outputs(attempt_dir: Path) -> list[tuple[Path, dict]]:
    outputs: list[tuple[Path, dict]] = []
    for path in sorted((attempt_dir / "evidence").glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            value = read_json(path)
        except AssemblyError:
            continue
        request = value.get("request")
        if value.get("evidence_schema_version") == VALIDATOR.M4_EPO_SCHEMA_VERSION and isinstance(request, dict):
            outputs.append((path, value))
    return outputs


def _canonical_query(task_root: Path, semantic: dict, raw_path: Path, raw: dict, candidate_policy: str | None = None) -> dict:
    if set(semantic) - SEMANTIC_QUERY_KEYS:
        raise AssemblyError("semantic EPO query contains mechanical fields")
    required = SEMANTIC_QUERY_REQUIRED_KEYS
    if set(semantic) - SEMANTIC_QUERY_KEYS or not required <= set(semantic):
        raise AssemblyError("semantic EPO query is missing a required field")
    request = raw.get("request")
    if not isinstance(request, dict):
        raise AssemblyError("EPO SearchOutput request is missing")
    normalized = request.get("normalized_cql")
    if not isinstance(normalized, str) or semantic.get("cql") != normalized:
        raise AssemblyError("semantic EPO cql must equal the tool-owned normalized_cql")
    query_id = raw.get("query_id")
    if not isinstance(query_id, str) or not query_id:
        raise AssemblyError("EPO SearchOutput query_id is missing")
    start_position = request.get("start_position", 1)
    if not isinstance(start_position, int) or start_position < 1:
        raise AssemblyError("EPO SearchOutput start_position must be a positive integer")
    if "start_position" in semantic and candidate_policy != VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        raise AssemblyError("semantic start_position is supported only by screen_batches_320_v1")
    semantic_start = semantic.get("start_position", 1)
    if not isinstance(semantic_start, int) or semantic_start < 1 or semantic_start != start_position:
        raise AssemblyError("semantic EPO start_position must equal the tool-owned request start_position")
    output = dict(semantic)
    output.update({
        "query_id": query_id,
        "original_keywords": request.get("original_keywords"),
        "cutoff": request.get("cutoff"),
        "max_results": request.get("max_results"),
        "total_results": raw.get("total_results", 0),
        "evidence_file": relative_to(task_root, raw_path),
    })
    if candidate_policy != VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        output["raw_sha256"] = hashlib.sha256(raw_path.read_bytes()).hexdigest()
    else:
        output["start_position"] = start_position
        output["provider_calls_used"] = raw.get("provider_calls_used", 1)
        raw_results = raw.get("results")
        raw_total = raw.get("total_results")
        retrieved_through = raw.get("retrieved_through")
        if not isinstance(retrieved_through, int):
            if start_position > 1 and isinstance(raw_results, list):
                retrieved_through = min(
                    raw_total if isinstance(raw_total, int) and raw_total >= 0 else 0,
                    start_position - 1 + (request.get("max_results", 0) if isinstance(request.get("max_results"), int) else len(raw_results)),
                )
            else:
                retrieved_through = min(
                    request.get("max_results", 0) if isinstance(request.get("max_results"), int) else 0,
                    raw_total if isinstance(raw_total, int) and raw_total >= 0 else 0,
                )
        output["retrieved_through"] = retrieved_through
        if isinstance(raw.get("continuation_error"), str) and raw["continuation_error"].strip():
            output["continuation_error"] = raw["continuation_error"]
    if "unavailable_positions" in raw:
        # Keep the provider's absolute position evidence query-local.  A
        # missing publication number is never projected into a candidate ID.
        output["unavailable_positions"] = raw.get("unavailable_positions")
    failure_class = VALIDATOR._v4_epo_failure_class(raw)
    total = raw.get("total_results")
    results = raw.get("results")
    unavailable_positions = raw.get("unavailable_positions")
    has_unavailable_positions = isinstance(unavailable_positions, list) and bool(unavailable_positions)
    if candidate_policy in {
        VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }:
        output.update({
            "returned_results": len(results) if isinstance(results, list) else 0,
            "truncated": (
                isinstance(total, int)
                and (
                    total > output.get("retrieved_through", len(results) if isinstance(results, list) else 0)
                    if candidate_policy == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES
                    else isinstance(results, list) and total > len(results)
                )
            ),
        })
    continuation_error = output.get("continuation_error")
    if failure_class is not None:
        outcome, status, accepted = failure_class, "failed", False
    else:
        if isinstance(total, int) and total == 0 and isinstance(results, list) and not results:
            outcome, status, accepted = "zero_results", "completed", False
        elif (
            has_unavailable_positions
            and isinstance(total, int)
            and total > 0
            and isinstance(results, list)
            and not results
        ):
            outcome, status, accepted = "unavailable_results", ("partial" if continuation_error else "completed"), False
        elif (
            candidate_policy in {
                VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
                VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
            }
            and isinstance(total, int)
            and isinstance(results, list)
            and 1 <= len(results) <= request.get("max_results", 0) <= (
                VALIDATOR.M4_SCREEN_QUERY_MAX if candidate_policy == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES else 80
            )
            and total >= len(results)
        ) or (
            candidate_policy not in {
                VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
                VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
            }
            and isinstance(total, int)
            and 1 <= total <= 80
            and isinstance(results, list)
            and results
        ):
            outcome, status, accepted = "accepted", ("partial" if continuation_error or has_unavailable_positions else "completed"), True
        else:
            outcome, status, accepted = "over_limit", "completed", False
    output.update({"status": status, "outcome": outcome, "accepted": accepted})
    return output


def _write_atomic(path: Path, payload: bytes) -> None:
    if path.exists() or path.is_symlink():
        raise AssemblyError("output already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    if temporary.exists() or temporary.is_symlink():
        raise AssemblyError("temporary output already exists")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def assemble(
    task_root: Path,
    attempt_dir: Path,
    feature_path: Path,
    semantic_path: Path,
    query_dir: Path | None = None,
    task_key: str | None = None,
    attempt_id: str | None = None,
) -> dict:
    task_root = _absolute(task_root)
    attempt_dir = local_path(task_root, _absolute(attempt_dir), "--attempt-dir", directory=True)
    feature_path = local_path(task_root, _absolute(feature_path), "--feature")
    semantic_path = local_path(task_root, _absolute(semantic_path), "--semantic")
    semantic = read_json(semantic_path)
    if set(semantic) - SEMANTIC_KEYS:
        raise AssemblyError("semantic handoff contains mechanical result fields")
    if task_key is None or attempt_id is None:
        raise AssemblyError("task_key and attempt_id are required")
    state = read_json(task_root / "workflow_state.json")
    round_id, route_id, cutoff, context = authoritative_context(task_root, state, task_key, attempt_id, semantic)
    if attempt_dir != context["attempt_dir"]:
        raise AssemblyError("--attempt-dir does not match the registered Search attempt")
    runtime_failure = _runtime_failure_receipt(context["attempt"])
    feature = feature_reference(task_root, state, feature_path)
    feature_result = read_json(feature_path)
    if feature_result.get("retrieval_contract_version") != 3 or feature_result.get("feature_scope") != "claim_only":
        raise AssemblyError("v4 Search requires a selected claim-only Feature v3 result")

    semantic_queries = semantic.get("search_queries", {}).get("epo") if isinstance(semantic.get("search_queries"), dict) else None
    if not isinstance(semantic_queries, list) or not semantic_queries:
        raise AssemblyError("semantic handoff must provide search_queries.epo")
    if len(semantic_queries) > VALIDATOR.V4_MAX_EPO_CALLS:
        raise AssemblyError("EPO call budget cannot exceed six calls")
    raws = _raw_outputs(attempt_dir)
    used_paths: set[Path] = set()
    queries: list[dict] = []
    calls: list[dict] = []
    for semantic_query in semantic_queries:
        if not isinstance(semantic_query, dict):
            raise AssemblyError("semantic EPO query must be an object")
        cql = semantic_query.get("cql")
        semantic_start = semantic_query.get("start_position", 1)
        matches = [
            (path, raw)
            for path, raw in raws
            if raw.get("request", {}).get("normalized_cql") == cql
            and raw.get("request", {}).get("start_position", 1) == semantic_start
        ]
        if len(matches) != 1:
            raise AssemblyError("each semantic EPO query must bind exactly one raw SearchOutput at its start_position")
        raw_path, raw = matches[0]
        if raw_path in used_paths:
            raise AssemblyError("one EPO SearchOutput cannot serve two canonical queries")
        used_paths.add(raw_path)
        query = _canonical_query(task_root, semantic_query, raw_path, raw, context["epo_candidate_policy"])
        queries.append(query)
        calls.append({"query_id": query["query_id"], "role": "search", "evidence_file": query["evidence_file"]})
    if len(calls) == 0 or len(calls) > VALIDATOR.V4_MAX_EPO_CALLS:
        raise AssemblyError("EPO call count must be between one and six")
    if context["epo_candidate_policy"] in {
        VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }:
        accepted_candidate_ids = {
            item.get("id").strip()
            for query in queries
            if query.get("accepted") is True
            for item in read_json(task_root / query["evidence_file"]).get("results", [])
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id").strip()
        }
        limit = VALIDATOR.M4_SCREEN_BATCH_MAX if context["epo_candidate_policy"] == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES else 80
        if len(accepted_candidate_ids) > limit:
            raise AssemblyError(f"{context['epo_candidate_policy']} accepted EPO candidate union exceeds the {limit}-document round budget")
    accepted = [query for query in queries if query["accepted"]]
    failures = [query for query in queries if query["status"] == "failed"]
    partial_queries = [query for query in queries if query.get("status") == "partial" or query.get("continuation_error")]
    availability_queries = [query for query in queries if query.get("unavailable_positions")]
    provider_calls_used = (
        sum(
            query.get("provider_calls_used")
            if type(query.get("provider_calls_used")) is int
            else 1
            for query in queries
        )
        if context["epo_candidate_policy"] == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES
        else len(calls)
    )
    if runtime_failure is not None and runtime_failure["provider_calls_used"] != provider_calls_used:
        raise AssemblyError("registered EPO_EMPTY_ARGUMENT_EOF provider_calls_used does not match assembled raw evidence")
    if accepted and (failures or partial_queries or availability_queries or runtime_failure is not None):
        status, outcome = "partial", "accepted"
    elif accepted:
        status, outcome = "completed", "accepted"
    elif failures or partial_queries:
        if partial_queries:
            status, outcome = "partial", "partial_failure"

        else:
            classes = {query["outcome"] for query in failures}
            status, outcome = "failed", next(iter(classes)) if len(classes) == 1 else "partial_failure"
    elif runtime_failure is not None:
        status, outcome = "failed", "provider_failure"
    elif availability_queries and all(
        query["outcome"] in {"unavailable_results", "zero_results"}
        for query in queries
    ):
        status, outcome = "completed", "unavailable_results"
    elif all(query["outcome"] == "zero_results" for query in queries):
        status, outcome = "completed", "zero_results"
    else:
        status, outcome = "completed", "over_limit"
    diagnostics = VALIDATOR._m4_query_diagnostics(
        {query["query_id"]: query for query in queries},
        {query["query_id"]: {"last_accepted": query if query["accepted"] else None} for query in queries},
        {
            "search_queries": {"epo": queries},
            **({"epo_candidate_policy": context["epo_candidate_policy"]} if context["epo_candidate_policy"] else {}),
        },
    )
    result = {
        "retrieval_contract_version": 4,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "round_id": round_id,
        "search_goal": "gap_search",
        "input_feature": feature,
        "gap_route_id": route_id,
        "retrieval_target_feature_ids": context["retrieval_targets"],
        "prior_art_cutoff_date": cutoff,
        "search_queries": {"epo": queries},
        "epo_calls": calls,
        "query_diagnostics": diagnostics,
        "status": status,
        "outcome": outcome,
        "accepted": bool(accepted),
        "provider_calls_used": provider_calls_used,
        "business_round_completed": bool(accepted),
        "substantive_round_completed": bool(accepted),
    }
    if context["epo_candidate_policy"]:
        result["epo_candidate_policy"] = context["epo_candidate_policy"]
    if runtime_failure is not None:
        result["failure_reason"] = VALIDATOR.V4_RUNTIME_FAILURE_CODE
        result["runtime_failure"] = runtime_failure
    checked_attempt = dict(context["attempt"], artifact_files=attempt_artifact_files(task_root, attempt_dir))
    validation_errors: list[str] = []
    VALIDATOR.validate_search_v4_attempt(
        task_root, attempt_dir, attempt_dir / "result.preflight.json", task_key, attempt_id,
        context["task"], checked_attempt, state, result, validation_errors,
    )
    blocking_errors = (
        VALIDATOR._hard_validation_errors(validation_errors)
        if context["epo_candidate_policy"] in {
            VALIDATOR.EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
            VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
        }
        else validation_errors
    )
    if blocking_errors:
        raise AssemblyError("assembled EPO Search v4 provenance failed validation: " + "; ".join(validation_errors))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--attempt-dir", type=Path, required=True)
    parser.add_argument("--feature", type=Path, required=True)
    parser.add_argument("--semantic", type=Path, required=True)
    parser.add_argument("--query-dir", type=Path, help="accepted for CLI symmetry; v4 uses tool-owned EPO evidence")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        task_root = _absolute(args.task)
        attempt_dir = _absolute(args.attempt_dir)
        output = _absolute(args.output)
        expected = attempt_dir / "result.preflight.json"
        if output != expected:
            raise AssemblyError("--output must be the registered attempt result.preflight.json")
        result = assemble(task_root, attempt_dir, args.feature, args.semantic, args.query_dir, args.task_key, args.attempt_id)
        _write_atomic(output, (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print("search v4 draft assembled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
