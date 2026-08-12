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
import stat
import sys
import tempfile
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


SEMANTIC_KEYS = {"gap_route_id", "target_feature_ids", "search_queries"}
EPO_SEMANTIC_KEYS = {"purpose", "basis_feature_ids", "term_groups", "mandatory_terms_not_in_feature", "cql", "accepted"}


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
    root = root.resolve()
    path = path.absolute()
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
    absolute = path.absolute()
    relative = relative_to(task_root, absolute)
    errors: list[str] = []
    checked = VALIDATOR.resolve_under(task_root, relative, label, errors)
    if errors or checked != absolute or absolute.is_symlink():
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
    registered_attempt_dir = (task_root / attempt.get("attempt_dir", "")).resolve()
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
    semantic_targets = semantic.get("target_feature_ids")
    if semantic_targets is not None and (not isinstance(semantic_targets, list) or sorted(semantic_targets) != sorted(targets or [])):
        raise AssemblyError("semantic gap targets do not match the authoritative route")
    if not isinstance(targets, list) or not targets or len(set(targets)) != len(targets):
        raise AssemblyError("gap route targets are required")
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
    }


def load_query_suite(query_dir: Path, feature_path: Path, route_id: str, route_targets: list[str]) -> dict[str, dict]:
    queries: dict[str, dict] = {}
    seen_query_text: set[str] = set()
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
        if expected_name is None or path.name != expected_name or query.get("query_id") != Path(expected_name).stem:
            raise AssemblyError("canonical query file identity is invalid")
        if not isinstance(query_targets, list) or not set(query_targets) <= set(route_targets):
            if expansion:
                raise AssemblyError("canonical expansion target is outside the authoritative route")
            continue
        query_text = query.get("query_text")
        if not isinstance(query_text, str) or query_text in seen_query_text:
            raise AssemblyError("canonical query text is duplicated")
        seen_query_text.add(query_text)
        query_errors = []
        VALIDATOR._v3_validate_query(path, query, _feature_map(feature_path), route_id, set(query_targets), query_errors)
        if query_errors:
            raise AssemblyError("canonical query suite contains an invalid query")
        key = json.dumps(
            [query.get("query_text"), scope.get("language"), scope.get("purpose"), query.get("expression_source")],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        queries[key] = query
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


def _patsnap_calls(task_root: Path, attempt_dir: Path, queries: dict[str, dict], cutoff: str) -> tuple[list[dict], dict[str, dict], list[tuple[str, dict, dict]], set[tuple[str, str]]]:
    evidence_items = []
    evidence_dir = attempt_dir / "evidence"
    artifact_files = attempt_artifact_files(task_root, attempt_dir)
    checked_attempt = {"artifact_files": artifact_files}
    identities: set[tuple[str, str]] = set()
    for path in sorted(evidence_dir.rglob("*.json")):
        evidence = read_json(path)
        if evidence.get("provider") != "patsnap" or evidence.get("tool") != "search_patents":
            continue
        request = evidence.get("request")
        body = None
        if isinstance(request, dict):
            try:
                body = json.loads(request.get("body", ""))
            except (TypeError, json.JSONDecodeError):
                body = None
        normalized = body.get("query_text") if isinstance(body, dict) else None
        query = next(
            (
                value for value in queries.values()
                if normalized == value.get("query_text", "").strip() + f" AND PBDT:[* TO {cutoff}]"
            ),
            None,
        )
        if query is None:
            raise AssemblyError("P002 evidence is not bound to the canonical query suite")
        role = evidence.get("call_role")
        if role not in {"probe", "materialize"}:
            raise AssemblyError("P002 evidence has an invalid call role")
        recorded_at = evidence.get("recorded_at")
        evidence_items.append((recorded_at if isinstance(recorded_at, str) else "", relative_to(task_root, path), path, evidence, query))
    evidence_items.sort(key=lambda item: (item[0], _query_order(item[4]), item[1]))
    if not evidence_items:
        raise AssemblyError("no P002 evidence found")

    query_by_id: dict[str, dict] = {}
    calls = []
    facts = []
    for _, relative, _, evidence, query in evidence_items:
        qid = _query_id(query)
        if qid not in query_by_id:
            query_copy = json.loads(json.dumps(query, ensure_ascii=False))
            query_copy["query_id"] = qid
            query_by_id[qid] = query_copy
        call = {"query_id": qid, "role": evidence["call_role"], "evidence_file": relative}
        validation_errors: list[str] = []
        record = VALIDATOR._v3_evidence(
            task_root,
            attempt_dir,
            checked_attempt,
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


def _file_identity(path: Path) -> tuple[int, int]:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise AssemblyError(f"artifact is not readable: {path}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AssemblyError(f"artifact is not a private regular file: {path}")
    return info.st_dev, info.st_ino


def _remove_owned_file(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        return
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (info.st_dev, info.st_ino) != identity
    ):
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _write_immutable(path: Path, payload: bytes) -> tuple[int, int]:
    if path.is_symlink() or path.exists():
        raise AssemblyError("enriched candidate log must be new for this assembly")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    identity: tuple[int, int] | None = None
    try:
        fd = os.open(path, flags, 0o600)
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if _file_identity(path) != identity:
            raise AssemblyError("enriched candidate log was replaced during assembly")
        return identity
    except AssemblyError:
        if fd >= 0:
            os.close(fd)
        if identity is not None:
            _remove_owned_file(path, identity)
        raise
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        if identity is not None:
            _remove_owned_file(path, identity)
        raise AssemblyError("cannot create enriched candidate log immutably") from exc


def _write_atomic(path: Path, payload: bytes) -> None:
    if path.is_symlink() or path.exists():
        raise AssemblyError("output must be new for this assembly")
    fd = -1
    temporary: Path | None = None
    try:
        fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
        temporary = Path(name)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except AssemblyError:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise AssemblyError("cannot publish output atomically") from exc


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
        raw_projection = VALIDATOR._m4_v2_project_epo_batches(batches, expected_numbers)
    except (TypeError, ValueError) as exc:
        raise AssemblyError(f"EPO abstract raw batch evidence is not bound: {exc}") from exc
    if results != raw_projection:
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
        if item.get("status") not in {"found", "abstract_unavailable", "publication_not_found"}:
            raise AssemblyError("EPO abstract result status is invalid")
        status = item["status"]
        if status in {"found", "abstract_unavailable"}:
            try:
                actual = CONVERTER.normalize_publication_number(item.get("publication_number"))
            except CONVERTER.ConversionError as exc:
                raise AssemblyError(f"EPO abstract result publication is invalid: {exc}") from exc
            if actual != number:
                raise AssemblyError("EPO abstract result publication does not match the request")
        if status == "found" and (not isinstance(item.get("abstract"), str) or not item["abstract"].strip()):
            raise AssemblyError("EPO found result must contain a non-empty abstract")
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
        status = epo_result["status"]
        if status in {"abstract_unavailable", "publication_not_found"}:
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


def _epo_queries(task_root: Path, attempt_dir: Path, semantic: dict) -> list[dict]:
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
            "basis_feature_ids": semantic_query.get("basis_feature_ids"),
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


def assemble(task_root: Path, attempt_dir: Path, feature_path: Path, semantic_path: Path, query_dir: Path, task_key: str, attempt_id: str) -> dict:
    task_root = task_root.resolve()
    attempt_dir = local_path(task_root, attempt_dir, "--attempt-dir", directory=True)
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
    queries = load_query_suite(query_dir, feature_path, route_id, context["targets"])
    retired_errors: list[str] = []
    VALIDATOR._m4_reject_current_retired_bibliography(attempt_dir, attempt_dir / "result.preflight.json", retired_errors)
    if retired_errors:
        raise AssemblyError("current attempt contains retired bibliography evidence")
    calls, query_by_id, facts, identities = _patsnap_calls(task_root, attempt_dir, queries, cutoff)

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
        set(context["targets"]),
    )
    if expansion_errors:
        raise AssemblyError("P002 expansion prerequisite failed")

    accepted_query_ids = {query_id for query_id, state in states.items() if state["last_accepted"] is not None}
    for query_id, query_state in states.items():
        expected = 1 if query_state["last_accepted"] is not None else 0
        if materialize_counts[query_id] != expected:
            raise AssemblyError("accepted P002 queries require exactly one materialize and unaccepted queries require none")

    accepted = bool(accepted_query_ids)
    created_log: tuple[Path, tuple[int, int]] | None = None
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
            query_by_id,
            accepted_query_ids,
            calls,
            facts,
            identities,
        )
        created_log = (log_path, _write_immutable(log_path, log_payload))
        epo_queries = []
    else:
        epo_queries = _epo_queries(task_root, attempt_dir, semantic)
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
            "prior_art_cutoff_date": cutoff,
            "patsnap_queries": [query_by_id[key] for key in sorted(query_by_id, key=lambda key: _query_order(query_by_id[key]))],
            "patsnap_calls": calls,
        }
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
        checked_attempt = {"artifact_files": attempt_artifact_files(task_root, attempt_dir)}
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
            if validation_errors or epo_expected is None:
                raise AssemblyError("assembled EPO/result provenance failed validation")
        if accepted:
            created_log = None
        return result
    finally:
        if created_log is not None:
            _remove_owned_file(*created_log)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True, help="task workspace")
    parser.add_argument("--attempt-dir", type=Path, required=True, help="registered Search attempt directory")
    parser.add_argument("--feature", type=Path, required=True, help="selected Feature result")
    parser.add_argument("--semantic", type=Path, required=True, help="agent semantic handoff")
    parser.add_argument("--query-dir", type=Path, required=True, help="canonical compiler output, recursively")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        output = args.output.absolute()
        expected_attempt_dir = args.attempt_dir.absolute()
        log_path = expected_attempt_dir / "enriched_candidates.json"
        log_was_absent = not log_path.exists() and not log_path.is_symlink()
        result = None
        log_identity: tuple[int, int] | None = None
        if output.parent != expected_attempt_dir or output.name != "result.preflight.json":
            raise AssemblyError("--output must be the registered attempt result.preflight.json")
        result = assemble(
            args.task,
            args.attempt_dir,
            args.feature,
            args.semantic,
            args.query_dir,
            args.task_key,
            args.attempt_id,
        )
        if log_was_absent and log_path.exists():
            log_identity = _file_identity(log_path)
        payload = (json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _write_atomic(output, payload)
    except Exception as exc:
        if result is not None and log_was_absent and log_identity is not None:
            _remove_owned_file(log_path, log_identity)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print("search v3 draft assembled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
