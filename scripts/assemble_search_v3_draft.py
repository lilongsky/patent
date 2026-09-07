#!/usr/bin/env python3
"""Assemble a Search v3 draft from canonical queries and immutable evidence.

The semantic handoff may choose the route and EPO query meaning.  Provider
call order, paths, hashes, fallback reason, and diagnostics are derived here.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import uuid
from pathlib import Path


VALIDATOR_PATH = Path(__file__).with_name("validate_workflow_contract.py")
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract", VALIDATOR_PATH)
if SPEC is None or SPEC.loader is None:  # pragma: no cover - import failure is fatal
    raise RuntimeError("cannot load workflow validator")
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)
CONVERTER_PATH = Path(__file__).with_name("patsnap_results_to_publication_numbers.py")
CONVERTER_SPEC = importlib.util.spec_from_file_location("patsnap_results_to_publication_numbers", CONVERTER_PATH)
if CONVERTER_SPEC is None or CONVERTER_SPEC.loader is None:  # pragma: no cover - import failure is fatal
    raise RuntimeError("cannot load publication-number converter")
CONVERTER = importlib.util.module_from_spec(CONVERTER_SPEC)
CONVERTER_SPEC.loader.exec_module(CONVERTER)


class AssemblyError(ValueError):
    pass


SEMANTIC_KEYS = {"gap_route_id", "target_feature_ids", "retrieval_target_feature_ids", "search_queries"}
EPO_SEMANTIC_KEYS = {"purpose", "basis_feature_ids", "term_groups", "mandatory_terms_not_in_feature", "cql", "accepted"}


def canonical_epo_status(status: object) -> object:
    """Keep legacy EPO no-record artifacts readable under the v2 canonical name."""
    return "provider_no_record" if status == "publication_not_found" else status


def normalized_epo_projection(items: object) -> object:
    if not isinstance(items, list):
        return items
    return [
        {**item, "status": canonical_epo_status(item.get("status"))}
        if isinstance(item, dict) and "status" in item else item
        for item in items
    ]


def read_json(path: Path) -> dict:
    errors: list[str] = []
    loaded = VALIDATOR._v3_read_json(path, str(path), errors)
    if errors or loaded is None:
        raise AssemblyError(f"invalid JSON: {path}: {'; '.join(errors)}")
    _, value = loaded
    if not isinstance(value, dict):
        raise AssemblyError(f"JSON object required: {path}")
    return value


def relative_to(root: Path, path: Path) -> str:
    root = CONVERTER._absolute_path(root)
    path = CONVERTER._absolute_path(path)
    try:
        return str(path.relative_to(root))
    except ValueError as exc:
        raise AssemblyError(f"path is outside task workspace: {path}") from exc


def attempt_artifact_files(task_root: Path, attempt_dir: Path) -> list[str]:
    files = []
    for path in sorted(attempt_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        files.append(relative_to(task_root, path))
    return files


def local_path(task_root: Path, path: Path, label: str, *, directory: bool = False) -> Path:
    absolute = CONVERTER._absolute_path(path)
    relative = relative_to(task_root, absolute)
    errors: list[str] = []
    canonical_root = CONVERTER._canonical_root_path(task_root)
    checked = VALIDATOR.resolve_under(canonical_root, relative, label, errors)
    if errors or checked != canonical_root / relative or absolute.is_symlink():
        raise AssemblyError(f"{label} is not a safe task-local path")
    if directory and not absolute.is_dir() or not directory and not absolute.is_file():
        raise AssemblyError(f"{label} has the wrong filesystem type")
    return absolute


def feature_reference(task_root: Path, state: dict, feature_path: Path) -> dict:
    feature_path = feature_path.absolute()
    relative = relative_to(task_root, feature_path)
    matches = []
    tasks = state.get("tasks")
    for task_key, task in tasks.items() if isinstance(tasks, dict) else []:
        if not isinstance(task, dict) or task.get("agent") != "feature":
            continue
        for attempt in task.get("attempts", []):
            if not isinstance(attempt, dict) or attempt.get("output_file") != relative:
                continue
            matches.append((task_key, attempt))
    if len(matches) != 1:
        raise AssemblyError("feature result must bind to exactly one registered Feature attempt")
    task_key, attempt = matches[0]
    return {
        "task_key": task_key,
        "attempt_id": attempt["attempt_id"],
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
        if isinstance(item, dict)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
    ]
    if (
        task.get("status") != "running"
        or task.get("selected_attempt") is not None
        or attempt.get("status") != "running"
        or len(markers) != 1
        or markers[0].get("status") != "running"
        or markers[0].get("agent") != "search"
        or any(
            markers[0].get(field) != attempt.get(field)
            for field in ("attempt_dir", "output_file", "input_files")
        )
    ):
        raise AssemblyError("Search assembly requires one exact running attempt and marker")
    registered_attempt_dir = CONVERTER._absolute_path(task_root / attempt.get("attempt_dir", ""))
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
    route_id = round_state.get("gap_route_id")
    if semantic.get("gap_route_id") is not None and semantic.get("gap_route_id") != route_id:
        raise AssemblyError("semantic gap route does not match the authoritative round")
    if not isinstance(route_id, str) or not route_id:
        raise AssemblyError("gap route is required")
    route = state.get("gap_source_routes", {}).get(route_id)
    if not isinstance(route, dict):
        raise AssemblyError("gap route is not registered")
    targets = route.get("target_feature_ids")
    if not VALIDATOR.is_unique_string_list(targets):
        raise AssemblyError("gap route targets are required")
    semantic_targets = semantic.get("target_feature_ids")
    if semantic_targets is not None and (not VALIDATOR.is_unique_string_list(semantic_targets) or set(semantic_targets) != set(targets)):
        raise AssemblyError("semantic gap targets do not match the authoritative route")
    if "retrieval_target_feature_ids" not in semantic:
        raise AssemblyError("semantic retrieval targets are required")
    retrieval_targets = semantic.get("retrieval_target_feature_ids")
    if not VALIDATOR.is_unique_string_list(retrieval_targets) or not set(retrieval_targets) <= set(targets):
        raise AssemblyError("semantic retrieval targets must be a non-empty route subset")
    retrieval_targets = sorted(retrieval_targets)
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
        "retrieval_targets": retrieval_targets,
    }


def load_query_suite(query_dir: Path, feature_path: Path, route_id: str, route_targets: list[str], retrieval_targets: list[str] | None = None) -> dict[str, dict]:
    queries: dict[str, dict] = {}
    seen_query_text: set[str] = set()
    bundle_parts: dict[str, dict[str, dict[int, frozenset[str]]]] = {}
    selected_targets = sorted(retrieval_targets if retrieval_targets is not None else route_targets)
    for path in sorted(query_dir.rglob("*.json")):
        query_errors: list[str] = []
        loaded = VALIDATOR._v3_read_json(path, str(path), query_errors)
        if query_errors or loaded is None or not isinstance(loaded[1], dict):
            raise AssemblyError("canonical query file is not a safe JSON artifact")
        _, query = loaded
        scope = query.get("scope")
        if not isinstance(scope, dict) or scope.get("gap_route_id") != route_id:
            continue
        query_targets = scope.get("target_feature_ids")
        language = scope.get("language")
        expression_fields = set(str(query.get("expression_source", "")).split("+"))
        expansion = str(query.get("query_id", "")).startswith("patsnap_expansion_")
        prefix = f"patsnap_expansion_{VALIDATOR._v3_safe_target_suffix(query_targets[0])}_" if expansion and isinstance(query_targets, list) and len(query_targets) == 1 and isinstance(query_targets[0], str) else "patsnap_"
        expected_name = None
        if language == "zh" and expression_fields <= {"feature_cn", "synonyms_cn", "key_terms_cn"}:
            expected_name = f"{prefix}zh_feature_cn.json"
        elif language == "en" and expression_fields == {"translation_variants_en"}:
            expected_name = f"{prefix}en_machine.json"
        elif language == "en" and expression_fields <= {"feature_native_en", "synonyms_en"}:
            expected_name = f"{prefix}en_native.json"
        if expected_name is not None and not expansion and "_part_" not in str(query.get("query_id", "")) and scope.get("purpose") == "gap_technical_relation" and len(selected_targets) > VALIDATOR.V3_RELATION_BATCH_SIZE:
            relation_batches = VALIDATOR._v3_relation_target_batches(selected_targets)
            batch = tuple(query_targets) if isinstance(query_targets, list) else ()
            try:
                batch_index = [tuple(item) for item in relation_batches].index(batch) + 1
            except ValueError as exc:
                raise AssemblyError("canonical relation query target batch is not deterministic") from exc
            expected_name = expected_name.replace(".json", f"_{batch_index:03d}.json")
        query_id = query.get("query_id")
        part_match = re.match(r"^(?P<base>patsnap(?:_expansion_[^_]+)?_(?:zh_feature_cn|en_machine|en_native))_part_(?P<part>\d{3})$", str(query_id))
        if part_match is not None:
            expected_name = f"{query_id}.json"
        if expected_name is None or path.name != expected_name or query_id != Path(expected_name).stem:
            raise AssemblyError("canonical query file identity is invalid")
        if not isinstance(query_targets, list) or not set(query_targets) <= set(route_targets):
            if expansion:
                raise AssemblyError("canonical expansion target is outside the authoritative route")
            continue
        if not set(query_targets) <= set(selected_targets):
            raise AssemblyError("canonical query target is outside the selected retrieval subset")
        query_text = query.get("query_text")
        if not isinstance(query_text, str) or query_text in seen_query_text:
            raise AssemblyError("canonical query text is duplicated")
        seen_query_text.add(query_text)
        query_errors = []
        VALIDATOR._v3_validate_query(path, query, _feature_map(feature_path), route_id, set(query_targets), query_errors)
        hard_query_errors = [item for item in query_errors if VALIDATOR._receipt_severity(item) == "hard"]
        if hard_query_errors:
            raise AssemblyError("canonical query suite contains an invalid query")
        track_match = re.match(r"^(?P<bundle>.+)_(?P<track>zh_feature_cn|en_machine|en_native)(?:(?:_part)?_(?P<part>\d{3}))?$", str(query_id))
        if track_match is None:
            raise AssemblyError("canonical query suite track identity is invalid")
        bundle = track_match.group("bundle")
        track = track_match.group("track")
        part = int(track_match.group("part") or "001")
        track_parts = bundle_parts.setdefault(bundle, {}).setdefault(track, {})
        if part in track_parts:
            raise AssemblyError(f"canonical query suite bundle {bundle} track {track} part {part:03d} is duplicated")
        track_parts[part] = frozenset(query_targets)
        key = json.dumps(
            [query.get("query_text"), scope.get("language"), scope.get("purpose"), query.get("expression_source")],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        queries[key] = query
    for bundle, tracks in bundle_parts.items():
        if set(tracks) != {"zh_feature_cn", "en_machine", "en_native"}:
            raise AssemblyError(f"canonical query suite bundle {bundle} must contain zh/machine/native tracks")
        part_sets = {track: set(parts) for track, parts in tracks.items()}
        expected_parts = set(range(1, max(max(parts) for parts in part_sets.values()) + 1))
        if any(parts != expected_parts for parts in part_sets.values()):
            raise AssemblyError(f"canonical query suite bundle {bundle} parts must be contiguous and aligned")
        for part in sorted(expected_parts):
            chunks = {tracks[track][part] for track in tracks}
            if len(chunks) != 1:
                raise AssemblyError(f"canonical query suite bundle {bundle} part {part:03d} tracks target different chunks")
    if not queries:
        raise AssemblyError("canonical query suite is empty")
    return queries


def _feature_map(feature_path: Path) -> dict[str, dict]:
    feature = read_json(feature_path)
    values = feature.get("atomic_features")
    if not isinstance(values, list):
        return {}
    return {
        item["id"]: item
        for item in values
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    }


def _query_id(query: dict) -> str:
    scope = query["scope"]
    targets = "_".join(scope["target_feature_ids"])
    return f"{query['query_id']}__{scope['language']}__{targets}"


def _query_order(query: dict) -> tuple[int, int, str]:
    scope = query.get("scope", {})
    language = scope.get("language")
    expression = query.get("expression_source")
    return (
        0 if language == "zh" else 1,
        0 if expression == "translation_variants_en" else 1,
        str(query.get("query_id", "")),
    )


def _patsnap_fact(evidence: dict) -> tuple[str | None, int | None]:
    response = evidence.get("response")
    if not isinstance(response, dict):
        return "provider", None
    status = response.get("http_status", 0)
    if status == 0:
        return ("transport", None) if response.get("error") else ("provider", None)
    if not isinstance(status, int) or status < 200 or status >= 300:
        return "http", None
    try:
        envelope = json.loads(response.get("body", ""))
    except (TypeError, json.JSONDecodeError):
        return "provider", None
    data = VALIDATOR._v3_normalize_patsnap_search_data(envelope.get("data") if isinstance(envelope, dict) else None)
    if not (
        isinstance(envelope, dict)
        and envelope.get("status") is True
        and envelope.get("error_code") == 0
        and data is not None
    ):
        return "provider", None
    return None, data["total_search_result_count"]


def _query_for_evidence(evidence: dict, queries: dict[str, dict], cutoff: str) -> dict:
    request = evidence.get("request")
    try:
        body = json.loads(request.get("body", "")) if isinstance(request, dict) else None
    except (TypeError, json.JSONDecodeError):
        body = None
    normalized = body.get("query_text") if isinstance(body, dict) else None
    upper_bound = VALIDATOR._v3_pbdt_upper_bound(cutoff)
    query = next(
        (
            value for value in queries.values()
            if normalized == value.get("query_text", "").strip() + f" AND PBDT:[* TO {upper_bound}]"
        ),
        None,
    )
    if query is None:
        raise AssemblyError("P002 evidence is not bound to the canonical query suite")
    return query


def _patsnap_calls(
    task_root: Path,
    attempt_dir: Path,
    queries: dict[str, dict],
    cutoff: str,
    inherited: dict[str, tuple[Path, dict, dict]],
) -> tuple[list[dict], dict[str, dict], list[tuple[str, dict, dict]], set[tuple[str, str]]]:
    evidence_items = []
    evidence_dir = attempt_dir / "evidence"
    pbdt_upper_bound = VALIDATOR._v3_pbdt_upper_bound(cutoff)
    if pbdt_upper_bound is None:
        raise AssemblyError("prior_art_cutoff_date cannot produce a valid PBDT upper bound")
    artifact_files = attempt_artifact_files(task_root, attempt_dir)
    checked_attempt = {"artifact_files": artifact_files}
    identities: set[tuple[str, str]] = set()
    sources = [
        (path, attempt_dir, checked_attempt, None)
        for path in sorted(evidence_dir.rglob("*.json"))
    ]
    for relative, (source_attempt_dir, source_attempt, entry) in inherited.items():
        sources.append((task_root / relative, source_attempt_dir, source_attempt, entry))
    seen_paths: set[str] = set()
    for path, evidence_attempt_dir, evidence_attempt, inherited_entry in sources:
        relative = relative_to(task_root, path)
        if relative in seen_paths:
            raise AssemblyError("P002 evidence path is duplicated")
        seen_paths.add(relative)
        evidence = read_json(path)
        if evidence.get("provider") != "patsnap" or evidence.get("tool") != "search_patents":
            continue
        query = _query_for_evidence(evidence, queries, cutoff)
        role = evidence.get("call_role")
        if role not in {"probe", "materialize"}:
            raise AssemblyError("P002 evidence has an invalid call role")
        recorded_at = evidence.get("recorded_at")
        evidence_items.append((
            recorded_at if isinstance(recorded_at, str) else "",
            relative,
            path,
            evidence,
            query,
            evidence_attempt_dir,
            evidence_attempt,
            inherited_entry,
        ))
    evidence_items.sort(key=lambda item: (item[0], _query_order(item[4]), item[1]))
    if not evidence_items:
        raise AssemblyError("no P002 evidence found")

    query_by_id: dict[str, dict] = {}
    calls = []
    facts = []
    for _, relative, _, evidence, query, evidence_attempt_dir, evidence_attempt, inherited_entry in evidence_items:
        qid = _query_id(query)
        if qid not in query_by_id:
            query_copy = json.loads(json.dumps(query, ensure_ascii=False))
            query_copy["query_id"] = qid
            query_by_id[qid] = query_copy
        call = {"query_id": qid, "role": evidence["call_role"], "evidence_file": relative}
        if inherited_entry is not None and (
            inherited_entry.get("query_id") != qid
            or inherited_entry.get("role") != call["role"]
        ):
            raise AssemblyError("inherited evidence does not match its manifest query/role")
        validation_errors: list[str] = []
        record = VALIDATOR._v3_evidence(
            task_root,
            evidence_attempt_dir,
            evidence_attempt,
            call,
            query_by_id[qid],
            cutoff,
            attempt_dir / "result.preflight.json",
            validation_errors,
            identities,
        )
        if validation_errors or record is None:
            raise AssemblyError("P002 evidence identity or integrity validation failed")
        calls.append(call)
        facts.append((qid, evidence, record))
    languages = {query_by_id[qid]["scope"]["language"] for qid, _, _ in facts}
    if languages != {"zh", "en"}:
        raise AssemblyError("P002 evidence must attempt both zh and en queries")
    if VALIDATOR._v3_validate_patsnap_call_order(query_by_id, calls):
        raise AssemblyError("P002 calls must be ordered zh, machine, native within each phase")
    if any(not any(qid == item[0] and item[2].get("role") == "probe" for item in facts) for qid in query_by_id):
        raise AssemblyError("every attempted P002 query must have a probe")
    return calls, query_by_id, facts, identities




def _provider_envelope(evidence: dict, label: str) -> dict:
    response = evidence.get("response")
    body = response.get("body") if isinstance(response, dict) else None
    try:
        envelope = VALIDATOR._strict_json_loads(body) if isinstance(body, str) else None
    except (TypeError, ValueError) as exc:
        raise AssemblyError(f"{label} response body is invalid") from exc
    if not isinstance(envelope, dict):
        raise AssemblyError(f"{label} response envelope is invalid")
    return envelope


def _materialize_occurrences(
    task_root: Path,
    attempt_dir: Path,
    queries: dict[str, dict],
    calls: list[dict],
    facts: list[tuple[str, dict, dict]],
    accepted_query_ids: set[str],
    result_path: Path,
) -> list[dict]:
    # The call/evidence lists are parallel and evidence_file is unique; use a
    # direct lookup below so repeated query IDs cannot silently cross-bind.
    by_call = {
        call["evidence_file"]: (qid, evidence, record)
        for call, (qid, evidence, record) in zip(calls, facts)
    }
    occurrences: list[dict] = []
    for call in calls:
        if call["role"] != "materialize":
            continue
        qid = call["query_id"]
        if qid not in accepted_query_ids:
            raise AssemblyError("unaccepted P002 query cannot have materialize evidence")
        _, evidence, record = by_call[call["evidence_file"]]
        if record.get("error"):
            raise AssemblyError("accepted P002 materialize evidence must be successful")
        envelope = _provider_envelope(evidence, f"P002 materialize {call['evidence_file']!r}")
        data = VALIDATOR._v3_normalize_patsnap_search_data(envelope.get("data"))
        results = data.get("results") if data is not None else None
        if not isinstance(results, list):
            raise AssemblyError("P002 materialize results are invalid")
        language = queries[qid]["scope"]["language"]
        for index, item in enumerate(results):
            identity_errors: list[str] = []
            identity = VALIDATOR._m4_identity(item, f"{result_path}: P002 {call['evidence_file']!r} results[{index}]", identity_errors)
            publication_number = CONVERTER.publication_number_from_result(item, f"{result_path}: P002 {call['evidence_file']!r} results[{index}]")
            if identity_errors or identity is None:
                raise AssemblyError("P002 materialize result identity is invalid")
            occurrences.append({
                "language": language,
                "query_id": qid,
                "evidence_file": call["evidence_file"],
                "result_index": index,
                "identity": identity,
                "publication_number": publication_number,
                "item": item,
            })
    return occurrences


def _open_attempt_handles(task_root: Path, attempt_dir: Path) -> tuple[int, int]:
    task_root = CONVERTER._absolute_path(task_root)
    canonical_root = CONVERTER._canonical_root_path(task_root)
    attempt_dir = CONVERTER._absolute_path(attempt_dir)
    try:
        relative_attempt = attempt_dir.relative_to(task_root)
        workspace_fd = CONVERTER._open_directory(canonical_root)
        try:
            attempt_fd = CONVERTER._open_relative_directory(workspace_fd, relative_attempt)
        except BaseException:
            os.close(workspace_fd)
            raise
        try:
            CONVERTER._verify_directory(canonical_root, workspace_fd)
            CONVERTER._verify_directory(attempt_dir, attempt_fd)
        except BaseException:
            os.close(attempt_fd)
            os.close(workspace_fd)
            raise
        return workspace_fd, attempt_fd
    except (OSError, ValueError) as exc:
        raise AssemblyError("registered attempt path is not safely openable") from exc


def _verify_write_guards(parent: Path, parent_fd: int, guards: tuple[tuple[Path, int], ...]) -> None:
    try:
        CONVERTER._verify_directory(parent, parent_fd)
        for path, fd in guards:
            CONVERTER._verify_directory(path, fd)
    except OSError as exc:
        raise AssemblyError("published directory identity changed during assembly") from exc


def _write_immutable(
    path: Path,
    payload: bytes,
    *,
    parent_fd: int | None = None,
    guard_paths: tuple[tuple[Path, int], ...] = (),
) -> tuple[int, int]:
    path = CONVERTER._absolute_path(path)
    owned_parent_fd = parent_fd is None
    if owned_parent_fd:
        try:
            parent_fd = CONVERTER._open_directory(path.parent)
        except OSError as exc:
            raise AssemblyError("cannot safely open enriched-log parent") from exc
    assert parent_fd is not None
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    identity: tuple[int, int] | None = None
    try:
        _verify_write_guards(path.parent, parent_fd, guard_paths)
        if CONVERTER._entry_identity(parent_fd, path.name) is not None:
            raise AssemblyError("enriched candidate log must be new for this assembly")
        fd = os.open(path.name, flags, 0o600, dir_fd=parent_fd)
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _verify_write_guards(path.parent, parent_fd, guard_paths)
        if CONVERTER._entry_identity(parent_fd, path.name) != identity:
            raise AssemblyError("enriched candidate log was replaced during assembly")
        return identity
    except AssemblyError:
        if fd >= 0:
            os.close(fd)
        if identity is not None:
            CONVERTER._remove_owned_file_fd(parent_fd, path.name, identity)
        raise
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        if identity is not None:
            CONVERTER._remove_owned_file_fd(parent_fd, path.name, identity)
        raise AssemblyError("cannot create enriched candidate log immutably") from exc
    finally:
        if owned_parent_fd:
            os.close(parent_fd)


def _write_atomic(
    path: Path,
    payload: bytes,
    *,
    parent_fd: int | None = None,
    guard_paths: tuple[tuple[Path, int], ...] = (),
) -> None:
    path = CONVERTER._absolute_path(path)
    owned_parent_fd = parent_fd is None
    if owned_parent_fd:
        try:
            parent_fd = CONVERTER._open_directory(path.parent)
        except OSError as exc:
            raise AssemblyError("cannot safely open output parent") from exc
    assert parent_fd is not None
    fd = -1
    temporary_name: str | None = None
    temporary_identity: tuple[int, int] | None = None
    published_identity: tuple[int, int] | None = None
    try:
        _verify_write_guards(path.parent, parent_fd, guard_paths)
        temporary_name = f".{path.name}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temporary_name, flags, 0o600, dir_fd=parent_fd)
        info = os.fstat(fd)
        temporary_identity = info.st_dev, info.st_ino
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _verify_write_guards(path.parent, parent_fd, guard_paths)
        try:
            os.link(temporary_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        except FileExistsError as exc:
            raise AssemblyError("output_collision: output already exists") from exc
        final_identity = CONVERTER._entry_identity(parent_fd, path.name)
        if final_identity != temporary_identity:
            raise AssemblyError("published output identity changed during link")
        published_identity = final_identity
        _verify_write_guards(path.parent, parent_fd, guard_paths)
        os.unlink(temporary_name, dir_fd=parent_fd)
        temporary_name = None
        os.fsync(parent_fd)
        if CONVERTER._entry_identity(parent_fd, path.name) != temporary_identity:
            raise AssemblyError("published output identity changed before completion")
    except AssemblyError:
        if fd >= 0:
            os.close(fd)
        if published_identity is not None and temporary_name is not None and temporary_identity is not None:
            CONVERTER._remove_owned_entry_fd(parent_fd, temporary_name, temporary_identity)
            temporary_name = None
        if published_identity is not None:
            CONVERTER._remove_owned_file_fd(parent_fd, path.name, published_identity)
        raise
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        if published_identity is not None and temporary_name is not None and temporary_identity is not None:
            CONVERTER._remove_owned_entry_fd(parent_fd, temporary_name, temporary_identity)
            temporary_name = None
        if published_identity is not None:
            CONVERTER._remove_owned_file_fd(parent_fd, path.name, published_identity)
        raise AssemblyError("cannot publish output atomically") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if temporary_name is not None and temporary_identity is not None:
            CONVERTER._remove_owned_entry_fd(parent_fd, temporary_name, temporary_identity)
        if owned_parent_fd:
            os.close(parent_fd)


def _current_artifact(task_root: Path, attempt_dir: Path, provider: str, tool: str) -> tuple[Path, dict]:
    matches = []
    for path in sorted(attempt_dir.rglob("*.json")):
        if path.is_symlink():
            continue
        try:
            value = read_json(path)
        except AssemblyError:
            continue
        if value.get("provider") == provider and value.get("tool") == tool:
            matches.append((path, value))
    if len(matches) != 1:
        raise AssemblyError(f"expected exactly one {provider}/{tool} artifact in current attempt")
    path, value = matches[0]
    relative = relative_to(task_root, path)
    if not VALIDATOR.is_under(path, attempt_dir / "evidence"):
        raise AssemblyError("current provider artifact escaped the attempt")
    return path, value


def _build_enrichment(
    task_root: Path,
    attempt_dir: Path,
    attempt: dict,
    result_path: Path,
    cutoff: str,
    queries: dict[str, dict],
    accepted_query_ids: set[str],
    calls: list[dict],
    facts: list[tuple[str, dict, dict]],
    p002_identities: set[tuple[str, str]],
) -> tuple[dict, Path, bytes]:
    raw_occurrences = _materialize_occurrences(
        task_root,
        attempt_dir,
        queries,
        calls,
        facts,
        accepted_query_ids,
        result_path,
    )
    try:
        expected = CONVERTER.expected_candidates(raw_occurrences)
    except CONVERTER.ConversionError as exc:
        raise AssemblyError(f"publication-number handoff derivation failed: {exc}") from exc

    handoff_matches = []
    for path in sorted(attempt_dir.rglob("*.json")):
        if path.is_symlink():
            continue
        try:
            value = read_json(path)
        except AssemblyError:
            continue
        if value.get("schema_version") == CONVERTER.SCHEMA_VERSION:
            handoff_matches.append((path, value))
    if len(handoff_matches) != 1:
        raise AssemblyError("expected exactly one publication-number handoff in current attempt")
    handoff_path, handoff = handoff_matches[0]
    if VALIDATOR.is_under(handoff_path, attempt_dir / "evidence"):
        raise AssemblyError("publication-number handoff must be outside evidence")
    try:
        CONVERTER.validate_handoff(handoff, expected)
    except CONVERTER.ConversionError as exc:
        raise AssemblyError(f"publication-number handoff is not P002-derived: {exc}") from exc

    epo_path, epo = _current_artifact(task_root, attempt_dir, "epo", "get_patent_abstracts")
    epo_relative = relative_to(task_root, epo_path)
    if set(epo) != VALIDATOR.M4_V2_EPO_KEYS:
        raise AssemblyError("EPO abstract evidence schema is invalid")
    if (
        epo.get("schema_version") != "epo-patent-abstracts-evidence-v1"
        or epo.get("evidence_schema_version") != 1
        or not isinstance(epo.get("recorded_at"), str)
        or not isinstance(epo.get("call_receipt"), str)
        or VALIDATOR._m4_v2_receipt(epo) != epo.get("call_receipt")
    ):
        raise AssemblyError("EPO abstract evidence receipt or schema is invalid")
    expected_numbers = [candidate["publication_number"] for candidate in expected]
    request = epo.get("request") if isinstance(epo, dict) else None
    if (
        not isinstance(request, dict)
        or set(request) != VALIDATOR.M4_V2_EPO_REQUEST_KEYS
        or request.get("method") != "POST"
        or request.get("path") != "/published-data/publication/docdb/biblio"
        or request.get("content_type") != "text/plain"
        or request.get("accept") != "application/exchange+xml"
        or request.get("output_file") != str(epo_path)
        or request.get("publication_numbers") != expected_numbers
    ):
        raise AssemblyError("EPO abstract evidence is not bound to the handoff order")
    batches = epo.get("batches")
    if not isinstance(batches, list) or any(
        not isinstance(batch, dict)
        or set(batch) != VALIDATOR.M4_V2_EPO_BATCH_KEYS
        or not isinstance(batch.get("publication_numbers"), list)
        or not 1 <= len(batch["publication_numbers"]) <= 100
        or not isinstance(batch.get("docdb_numbers"), list)
        or len(batch["docdb_numbers"]) != len(batch["publication_numbers"])
        or batch.get("request_body") != "\n".join(batch["docdb_numbers"])
        or not isinstance(batch.get("response"), dict)
        or set(batch["response"]) != {"http_status", "body"}
        or not isinstance(batch["response"].get("http_status"), int)
        or not 200 <= batch["response"]["http_status"] < 300
        or not isinstance(batch["response"].get("body"), str)
        for batch in batches
    ):
        raise AssemblyError("EPO abstract batches are invalid or exceed 100")
    if [number for batch in batches for number in batch["publication_numbers"]] != expected_numbers:
        raise AssemblyError("EPO abstract batches do not cover the handoff order")
    results = epo.get("results") if isinstance(epo, dict) else None
    if not isinstance(results, list) or len(results) != len(expected_numbers):
        raise AssemblyError("EPO abstract evidence does not cover the handoff")
    try:
        raw_projection = VALIDATOR._m4_v2_project_epo_batches(batches, expected_numbers, cutoff)
    except (TypeError, ValueError) as exc:
        raise AssemblyError(f"EPO abstract raw batch evidence is not bound: {exc}") from exc
    if normalized_epo_projection(results) != normalized_epo_projection(raw_projection):
        raise AssemblyError("EPO abstract results are not the exact raw XML input-order projection")
    if [item.get("requested_publication_number") if isinstance(item, dict) else None for item in results] != expected_numbers:
        raise AssemblyError("EPO abstract results must follow the caller input order")
    by_number: dict[str, tuple[int, dict]] = {}
    for index, item in enumerate(results):
        if not isinstance(item, dict):
            raise AssemblyError("EPO abstract result is not an object")
        try:
            number = CONVERTER.normalize_publication_number(item.get("requested_publication_number"))
        except CONVERTER.ConversionError as exc:
            raise AssemblyError(f"EPO abstract result identity is invalid: {exc}") from exc
        if number not in expected_numbers or number in by_number:
            raise AssemblyError("EPO abstract results contain duplicate or extra identities")
        if item.get("status") not in {"found", "abstract_unavailable", "publication_date_unavailable", "provider_no_record", "publication_not_found"}:
            raise AssemblyError("EPO abstract result status is invalid")
        status = item["status"]
        if status in {"found", "abstract_unavailable"}:
            try:
                actual = CONVERTER.normalize_publication_number(item.get("publication_number"))
            except CONVERTER.ConversionError as exc:
                raise AssemblyError(f"EPO abstract result publication is invalid: {exc}") from exc
            if actual != number:
                raise AssemblyError("EPO abstract result publication does not match the request")
            if not VALIDATOR._v3_date(item.get("publication_date")) or item["publication_date"] >= cutoff:
                raise AssemblyError("EPO abstract publication_date must be real and strictly before the cutoff")
        if status == "found" and (not isinstance(item.get("abstract"), str) or not item["abstract"].strip()):
            raise AssemblyError("EPO found result must contain a non-empty abstract")
        if status == "publication_date_unavailable" and any(item.get(field) for field in ("abstract", "abstract_language", "title", "publication_date")):
            raise AssemblyError("EPO date-unavailable result must not contain abstract/title/date")
        if status != "found" and isinstance(item.get("abstract"), str) and item["abstract"].strip():
            raise AssemblyError("EPO unavailable result must not contain an abstract")
        by_number[number] = (index, item)
    if set(by_number) != set(expected_numbers):
        raise AssemblyError("EPO abstract results omit a handoff publication")

    occurrence_by_provenance = {
        (occurrence["language"], occurrence["query_id"], occurrence["evidence_file"], occurrence["result_index"]): occurrence
        for occurrence in raw_occurrences
    }
    occurrences_by_key: dict[str, list[dict]] = {}
    for candidate in expected:
        references = [candidate["primary_provenance"], *candidate["supplemental_provenance"]]
        grouped = []
        for reference in references:
            key = (reference["language"], reference["query_id"], reference["evidence_file"], reference["result_index"])
            occurrence = occurrence_by_provenance.get(key)
            if occurrence is None:
                raise AssemblyError("handoff candidate provenance is not bound to P002 evidence")
            grouped.append(occurrence)
        occurrences_by_key[candidate["candidate_key"]] = grouped

    candidates = []
    unavailable_keys = set()
    for candidate in expected:
        key = candidate["candidate_key"]
        grouped = occurrences_by_key.get(key, [])
        if not grouped:
            raise AssemblyError("handoff candidate has no P002 provenance")
        try:
            identity = CONVERTER.identity_for_candidate(candidate, grouped)
        except CONVERTER.ConversionError as exc:
            raise AssemblyError(f"handoff candidate identity is not bound to P002: {exc}") from exc
        result_index, epo_result = by_number[candidate["publication_number"]]
        status = canonical_epo_status(epo_result["status"])
        if status in {"abstract_unavailable", "publication_date_unavailable", "provider_no_record", "publication_not_found"}:
            unavailable_keys.add(key)
        candidates.append({
            "candidate_key": key,
            "identity": identity,
            "publication_number": candidate["publication_number"],
            "primary_provenance": candidate["primary_provenance"],
            "supplemental_provenance": candidate["supplemental_provenance"],
            "epo_abstract": {
                "evidence_file": epo_relative,
                "response_index": result_index,
                "status": status,
            },
        })

    log_relative = relative_to(task_root, attempt_dir / "enriched_candidates.json")
    log = {"schema_version": "patsnap-enriched-candidate-log-v2", "candidates": candidates}
    payload = (json.dumps(log, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return (
        {
            "enriched_candidate_log": log_relative,
            "publication_number_handoff": relative_to(task_root, handoff_path),
            "epo_abstract_evidence_file": epo_relative,
        },
        attempt_dir / "enriched_candidates.json",
        payload,
    )


def _epo_raws(attempt_dir: Path) -> list[tuple[Path, dict]]:
    raws: list[tuple[Path, dict]] = []
    for path in sorted(attempt_dir.rglob("*.json")):
        try:
            value = read_json(path)
        except AssemblyError:
            continue
        request = value.get("request")
        if value.get("evidence_schema_version") != 3 or not isinstance(request, dict) or not isinstance(value.get("results"), list):
            continue
        if request.get("output_path") != str(path.resolve()):
            continue
        raws.append((path, value))
    return raws


def _epo_queries(task_root: Path, attempt_dir: Path, semantic: dict, retrieval_targets: set[str]) -> list[dict]:
    semantic_queries = semantic.get("search_queries", {}).get("epo") if isinstance(semantic.get("search_queries"), dict) else None
    if not isinstance(semantic_queries, list) or not semantic_queries:
        raise AssemblyError("semantic handoff must provide EPO query choices for fallback")
    raws = _epo_raws(attempt_dir)
    output = []
    for semantic_query in semantic_queries:
        if not isinstance(semantic_query, dict):
            raise AssemblyError("EPO semantic query must be an object")
        if set(semantic_query) - EPO_SEMANTIC_KEYS:
            raise AssemblyError("EPO semantic handoff contains mechanical fields")
        if semantic_query.get("accepted") is not True:
            continue
        semantic_cql = semantic_query.get("cql")
        matches = [
            item for item in raws
            if semantic_cql and item[1].get("request", {}).get("normalized_cql") == semantic_cql
        ]
        if len(matches) != 1:
            raise AssemblyError("accepted EPO semantic query must bind exactly one typed raw SearchOutput by CQL")
        raw_path, raw = matches[0]
        request = raw["request"]
        groups = semantic_query.get("term_groups")
        if not isinstance(groups, list) or not groups:
            raise AssemblyError("EPO semantic query must retain term groups")
        basis_ids = semantic_query.get("basis_feature_ids")
        if not isinstance(basis_ids, list) or not basis_ids or not set(basis_ids) <= retrieval_targets:
            raise AssemblyError("EPO semantic query basis must stay inside the selected retrieval subset")
        sources = {group.get("source", "") for group in groups if isinstance(group, dict)}
        if all(source.endswith(".translation_variants_en") for source in sources):
            expression_source = "translation_variants_en"
        elif all(source.endswith((".feature_native_en", ".synonyms_en")) for source in sources):
            expression_source = "feature_native_en+synonyms_en"
        else:
            raise AssemblyError("EPO semantic term sources are not a supported English track")
        output.append({
            "purpose": semantic_query.get("purpose"),
            "expression_source": expression_source,
            "basis_feature_ids": basis_ids,
            "term_groups": groups,
            "mandatory_terms_not_in_feature": semantic_query.get("mandatory_terms_not_in_feature", []),
            "cql": request.get("normalized_cql"),
            "accepted": True,
            "query_id": raw["query_id"],
            "original_keywords": request.get("original_keywords"),
            "cutoff": request.get("cutoff"),
            "max_results": request.get("max_results"),
            "total_results": raw.get("total_results"),
            "evidence_file": relative_to(task_root, raw_path),
            "raw_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
        })
    output.sort(key=lambda item: (str(item.get("purpose")), str(item.get("query_id"))))
    if not output:
        raise AssemblyError("no accepted EPO semantic query")
    return output


def _inherited_evidence(
    task_root: Path,
    state: dict,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    evidence_files: list[str],
    queries: dict[str, dict],
    cutoff: str,
) -> tuple[dict | None, dict[str, tuple[Path, dict, dict]]]:
    if not evidence_files:
        return None, {}
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    attempts = task.get("attempts") if isinstance(task, dict) else None
    current_index = next(
        (index for index, item in enumerate(attempts or []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id),
        None,
    )
    if current_index is None or not isinstance(attempts, list):
        raise AssemblyError("current Search attempt is not registered")
    if len(evidence_files) != len(set(evidence_files)):
        raise AssemblyError("--inherit-evidence-file must not be duplicated")
    entries = []
    terminal = {"failed", "interrupted", "completed", "late_completed", "superseded"}
    current_inputs = attempt.get("input_files")
    if not isinstance(current_inputs, list):
        raise AssemblyError("current Search attempt input_files must be an array")
    for relative in sorted(evidence_files):
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise AssemblyError("--inherit-evidence-file must be task-relative")
        sources = [
            item for item in attempts[:current_index]
            if isinstance(item, dict)
            and isinstance(item.get("artifact_files"), list)
            and relative in item["artifact_files"]
        ]
        if len(sources) != 1:
            raise AssemblyError("inherited evidence must belong to exactly one earlier Search attempt")
        source = sources[0]
        if source.get("status") not in terminal or relative not in current_inputs:
            raise AssemblyError("inherited evidence must be terminal and selected in current input_files")
        path_errors: list[str] = []
        source_dir = VALIDATOR.resolve_under(
            task_root, source.get("attempt_dir"), "inherited source attempt", path_errors,
        )
        evidence_path = VALIDATOR.resolve_under(
            task_root, relative, "inherited evidence", path_errors,
        )
        if (
            path_errors
            or source_dir is None
            or evidence_path is None
            or not source_dir.is_dir()
            or not VALIDATOR.is_under(evidence_path, source_dir / "evidence")
        ):
            raise AssemblyError("inherited evidence path is not safely bound to its source attempt")
        read_errors: list[str] = []
        loaded = VALIDATOR._v3_read_json(evidence_path, "inherited evidence", read_errors)
        if read_errors or loaded is None or not isinstance(loaded[1], dict):
            raise AssemblyError("inherited evidence is not a safe JSON object")
        raw, evidence = loaded
        if evidence.get("call_role") != "probe":
            raise AssemblyError("only P002 probe evidence may be inherited")
        query = _query_for_evidence(evidence, queries, cutoff)
        entries.append({
            "source_task_key": task_key,
            "source_attempt_id": source["attempt_id"],
            "evidence_file": relative,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "query_id": _query_id(query),
            "role": "probe",
        })
    manifest = {
        "schema_version": "patsnap-inherited-evidence-v1",
        "task_key": task_key,
        "attempt_id": attempt_id,
        "entries": entries,
    }
    errors: list[str] = []
    bindings = VALIDATOR._v3_inherited_evidence_bindings(
        task_root,
        state,
        task_key,
        attempt_id,
        attempt,
        Path("result.preflight.json"),
        {"inherited_evidence": manifest},
        errors,
    )
    if errors:
        raise AssemblyError("; ".join(errors))
    return manifest, bindings


def _assemble_with_handles(
    task_root: Path,
    attempt_dir: Path,
    feature_path: Path,
    semantic_path: Path,
    query_dir: Path,
    task_key: str,
    attempt_id: str,
    workspace_fd: int,
    attempt_fd: int,
    inherited_evidence_files: list[str],
) -> dict:
    task_root = CONVERTER._absolute_path(task_root)
    canonical_root = CONVERTER._canonical_root_path(task_root)
    attempt_dir = local_path(task_root, CONVERTER._absolute_path(attempt_dir), "--attempt-dir", directory=True)
    try:
        CONVERTER._verify_directory(canonical_root, workspace_fd)
        CONVERTER._verify_directory(attempt_dir, attempt_fd)
    except OSError as exc:
        raise AssemblyError("registered attempt path changed during assembly") from exc
    canonical_log = attempt_dir / "enriched_candidates.json"
    if canonical_log.is_symlink() or canonical_log.exists():
        raise AssemblyError("enriched candidate log must be new for this assembly")
    feature_path = local_path(task_root, feature_path, "--feature")
    semantic_path = local_path(task_root, semantic_path, "--semantic")
    query_dir = local_path(task_root, query_dir, "--query-dir", directory=True)
    semantic = read_json(semantic_path)
    if set(semantic) - SEMANTIC_KEYS:
        raise AssemblyError("semantic handoff contains mechanical result fields")
    state = read_json(task_root / "workflow_state.json")
    round_id, route_id, cutoff, context = authoritative_context(task_root, state, task_key, attempt_id, semantic)
    if attempt_dir != context["attempt_dir"]:
        raise AssemblyError("--attempt-dir does not match the registered Search attempt")
    feature = feature_reference(task_root, state, feature_path)
    queries = load_query_suite(query_dir, feature_path, route_id, context["targets"], context["retrieval_targets"])
    inherited_manifest, inherited_bindings = _inherited_evidence(
        task_root,
        state,
        task_key,
        attempt_id,
        context["attempt"],
        inherited_evidence_files,
        queries,
        cutoff,
    )
    relation_errors = VALIDATOR._v3_validate_relation_suite(
        {query["query_id"]: query for query in queries.values()},
        set(context["retrieval_targets"]),
    )
    if relation_errors:
        raise AssemblyError("; ".join(relation_errors))
    retired_errors: list[str] = []
    VALIDATOR._m4_reject_current_retired_bibliography(attempt_dir, attempt_dir / "result.preflight.json", retired_errors)
    if retired_errors:
        raise AssemblyError("current attempt contains retired bibliography evidence")
    calls, query_by_id, facts, identities = _patsnap_calls(
        task_root, attempt_dir, queries, cutoff, inherited_bindings,
    )

    states = {query_id: {"cap": 100, "over": 0, "last_accepted": None} for query_id in query_by_id}
    materialize_counts = {query_id: 0 for query_id in query_by_id}
    errors = []
    materialized = set()
    for query_id, evidence, record in facts:
        if evidence.get("call_role") == "materialize":
            materialize_counts[query_id] += 1
            if states[query_id]["last_accepted"] is None:
                raise AssemblyError("materialize evidence has no accepted probe")
            if query_id in materialized:
                raise AssemblyError("each accepted P002 query may have only one materialize")
            error, total = _patsnap_fact(evidence)
            if error:
                raise AssemblyError("accepted P002 materialize evidence must be successful")
            accepted_probe = states[query_id]["last_accepted"]
            if (
                record.get("total") != accepted_probe.get("total")
                or record.get("normalized_query") != accepted_probe.get("normalized_query")
                or record.get("query_sha256") != accepted_probe.get("query_sha256")
                or record.get("pub_date_before") != accepted_probe.get("pub_date_before")
                or record.get("limit", 0) > states[query_id]["cap"]
            ):
                raise AssemblyError("P002 materialize does not match its accepted probe")
            materialized.add(query_id)
            continue
        if query_id in materialized:
            raise AssemblyError("P002 calls cannot continue after materialize")
        error, total = _patsnap_fact(evidence)
        if error:
            errors.append((query_id, error))
            continue
        probe_record = dict(record)
        probe_record["query_id"] = query_id
        probe_record["total"] = total
        VALIDATOR._v3_probe_state(states[query_id], probe_record)

    expansion_errors = VALIDATOR._v3_validate_expansion_prerequisite(
        query_by_id,
        calls,
        [record for _, _, record in facts],
        states,
        set().union(*(set(query["scope"]["target_feature_ids"]) for query in query_by_id.values())),
    )
    if expansion_errors:
        raise AssemblyError("P002 expansion prerequisite failed")

    accepted_query_ids = {query_id for query_id, state in states.items() if state["last_accepted"] is not None}
    for query_id, query_state in states.items():
        expected = 1 if query_state["last_accepted"] is not None else 0
        if materialize_counts[query_id] != expected:
            raise AssemblyError("accepted P002 queries require exactly one materialize and unaccepted queries require none")

    accepted = bool(accepted_query_ids)
    guards = ((canonical_root, workspace_fd), (attempt_dir, attempt_fd))
    created_log: tuple[str, tuple[int, int]] | None = None
    if accepted:
        if errors:
            raise AssemblyError("accepted PatSnap evidence cannot contain P002 errors")
        if any(record.get("evidence_schema_version") != 3 for _, _, record in facts):
            raise AssemblyError("accepted PatSnap enrichment requires schema3 P002 evidence")
        enrichment_manifest, log_path, log_payload = _build_enrichment(
            task_root,
            attempt_dir,
            context["attempt"],
            attempt_dir / "result.preflight.json",
            cutoff,
            query_by_id,
            accepted_query_ids,
            calls,
            facts,
            identities,
        )
        created_log = (
            log_path.name,
            _write_immutable(log_path, log_payload, parent_fd=attempt_fd, guard_paths=guards),
        )
        epo_queries = []
    else:
        epo_queries = _epo_queries(task_root, attempt_dir, semantic, set(context["retrieval_targets"]))
    error_kinds = {kind for _, kind in errors}
    if not accepted and errors:
        if len(error_kinds) != 1:
            raise AssemblyError("P002 evidence has mixed failure classes")
        fallback_reason = {"http": "patsnap_http_error", "transport": "patsnap_transport_error", "provider": "patsnap_provider_error"}[next(iter(error_kinds))]
        # Keep source derivation explicit and independent of call ordering.
        error_ids = {query_id for query_id, _ in errors}
        fallback_sources = [call["evidence_file"] for call in calls if call["query_id"] in error_ids]
    elif not accepted:
        fallback_reason = "patsnap_bilingual_no_accepted"
        fallback_sources = [call["evidence_file"] for call in calls if call["role"] == "probe"]

    try:
        result = {
            "retrieval_contract_version": 3,
            "task_key": task_key,
            "attempt_id": attempt_id,
            "round_id": round_id,
            "search_goal": "gap_search",
            "input_feature": feature,
            "gap_route_id": route_id,
            "retrieval_target_feature_ids": context["retrieval_targets"],
            "prior_art_cutoff_date": cutoff,
            "patsnap_queries": [query_by_id[key] for key in sorted(query_by_id, key=lambda key: _query_order(query_by_id[key]))],
            "patsnap_calls": calls,
        }
        if inherited_manifest is not None:
            result["inherited_evidence"] = inherited_manifest
        if accepted:
            result["enrichment_manifest"] = enrichment_manifest
        else:
            result.update({
                "fallback_reason": fallback_reason,
                "fallback_source_files": fallback_sources,
                "search_queries": {"epo": epo_queries},
            })
        diagnostics = VALIDATOR._m4_query_diagnostics(
            query_by_id,
            states,
            {"search_queries": {"epo": epo_queries}},
        )
        if not accepted:
            result["query_diversity"] = {
                "machine_translation_track_attempted": any(item.get("purpose") == "machine_translation_proximity" for item in epo_queries),
                "native_expression_track_attempted": any(item.get("purpose") == "native_expression_proximity" for item in epo_queries),
                "functional_chain_track_attempted": any(item.get("purpose") == "functional_chain" for item in epo_queries),
                "claim_scope_recall_query_present": diagnostics["claim_scope_recall_query_present"],
                "narrowing_terms_required_by_all_accepted_queries": diagnostics["narrowing_terms_required_by_all_accepted_queries"],
            }
        result["query_diagnostics"] = diagnostics
        checked_attempt = dict(
            context["attempt"],
            artifact_files=attempt_artifact_files(task_root, attempt_dir),
        )
        validation_errors: list[str] = []
        if accepted:
            validation = VALIDATOR.validate_search_v3_attempt(
                task_root,
                attempt_dir,
                attempt_dir / "result.preflight.json",
                task_key,
                attempt_id,
                context["task"],
                checked_attempt,
                state,
                result,
                validation_errors,
                require_enrichment=True,
            )
            if validation_errors or validation is None:
                raise AssemblyError("assembled accepted P002→handoff→EPO provenance failed validation")
        else:
            epo_expected = VALIDATOR._m4_validate_epo_fallback(
                task_root,
                attempt_dir,
                checked_attempt,
                attempt_dir / "result.preflight.json",
                result,
                identities,
                validation_errors,
            )
            VALIDATOR.validate_search_result(attempt_dir / "result.preflight.json", result, validation_errors)
            if validation_errors:
                print("VALIDATION_ERRORS:", validation_errors, flush=True)
            if validation_errors or epo_expected is None:
                raise AssemblyError("assembled EPO/result provenance failed validation")
        if accepted:
            created_log = None
        return result
    finally:
        if created_log is not None:
            CONVERTER._remove_owned_file_fd(attempt_fd, *created_log)


def assemble(
    task_root: Path,
    attempt_dir: Path,
    feature_path: Path,
    semantic_path: Path,
    query_dir: Path,
    task_key: str,
    attempt_id: str,
    *,
    inherited_evidence_files: list[str] | None = None,
    workspace_fd: int | None = None,
    attempt_fd: int | None = None,
) -> dict:
    if (workspace_fd is None) != (attempt_fd is None):
        raise AssemblyError("workspace and attempt handles must be supplied together")
    owned_handles = workspace_fd is None
    if owned_handles:
        workspace_fd, attempt_fd = _open_attempt_handles(task_root, attempt_dir)
    assert workspace_fd is not None and attempt_fd is not None
    try:
        return _assemble_with_handles(
            task_root,
            attempt_dir,
            feature_path,
            semantic_path,
            query_dir,
            task_key,
            attempt_id,
            workspace_fd,
            attempt_fd,
            inherited_evidence_files or [],
        )
    finally:
        if owned_handles:
            os.close(attempt_fd)
            os.close(workspace_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True, help="task workspace")
    parser.add_argument("--attempt-dir", type=Path, required=True, help="registered Search attempt directory")
    parser.add_argument("--feature", type=Path, required=True, help="selected Feature result")
    parser.add_argument("--semantic", type=Path, required=True, help="agent semantic handoff")
    parser.add_argument("--query-dir", type=Path, required=True, help="canonical compiler output, recursively")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument(
        "--inherit-evidence-file",
        action="append",
        default=[],
        help="task-relative P002 probe artifact selected from an earlier attempt; repeat as needed",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    workspace_fd = attempt_fd = -1
    result = None
    log_was_absent = False
    log_identity: tuple[int, int] | None = None
    try:
        task_root = CONVERTER._absolute_path(args.task)
        output = CONVERTER._absolute_path(args.output)
        expected_attempt_dir = CONVERTER._absolute_path(args.attempt_dir)
        log_path = expected_attempt_dir / "enriched_candidates.json"
        if output.parent != expected_attempt_dir or output.name != "result.preflight.json":
            raise AssemblyError("--output must be the registered attempt result.preflight.json")
        workspace_fd, attempt_fd = _open_attempt_handles(task_root, expected_attempt_dir)
        log_was_absent = CONVERTER._entry_identity(attempt_fd, log_path.name) is None
        result = assemble(
            task_root,
            expected_attempt_dir,
            args.feature,
            args.semantic,
            args.query_dir,
            args.task_key,
            args.attempt_id,
            inherited_evidence_files=args.inherit_evidence_file,
            workspace_fd=workspace_fd,
            attempt_fd=attempt_fd,
        )
        # Only require enriched log when Patsnap enrichment is present (accepted case)
        if log_was_absent and result is not None and isinstance(result, dict) and "enrichment_manifest" in result:
            log_identity = CONVERTER._entry_identity(attempt_fd, log_path.name)
            if log_identity is None:
                raise AssemblyError("enriched candidate log was not published")
        payload = (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _write_atomic(
            output,
            payload,
            parent_fd=attempt_fd,
            guard_paths=((CONVERTER._canonical_root_path(task_root), workspace_fd), (expected_attempt_dir, attempt_fd)),
        )
    except Exception as exc:
        if result is not None and log_was_absent and log_identity is not None and attempt_fd >= 0:
            CONVERTER._remove_owned_file_fd(attempt_fd, "enriched_candidates.json", log_identity)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if attempt_fd >= 0:
            os.close(attempt_fd)
        if workspace_fd >= 0:
            os.close(workspace_fd)
    print("search v3 draft assembled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
