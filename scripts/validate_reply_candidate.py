#!/usr/bin/env python3
"""Validate and atomically select one Reply V1 candidate attempt.

Without ``--apply`` this is a read-only candidate gate.  With ``--apply`` it
revalidates the *locked* live state and makes the completion/selection/status
transition in one ``update_workflow_state`` transaction.  A coordinator must
not assemble that transition with generic JSON Patch calls.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, NamedTuple


ROOT = Path(__file__).resolve().parents[1]

_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_security_candidate", Path(__file__).with_name("reply_security.py")
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_module("reply_validator", ROOT / "scripts" / "validate_reply_round.py")
UPDATER = _load_module("reply_candidate_updater", ROOT / "scripts" / "update_workflow_state.py")
WORKFLOW = _load_module("reply_workflow_contract", ROOT / "scripts" / "validate_workflow_contract.py")

AMENDMENT_RE = re.compile(r"^amendment-review:oa_(\d{2})$")
PRECHECK_RE = re.compile(r"^reply-review-precheck:oa_(\d{2})$")
REVIEW_RE = re.compile(r"^reply-review:oa_(\d{2})$")
REPLY_RE = re.compile(r"^reply:oa_(\d{2})$")
CASE_DOCUMENT_RE = re.compile(r"^case-document:oa_(\d{2}):([a-z][a-z0-9_]*)$")
RECHECK_TASK_RE = re.compile(r"^reply-(feature|compare|judge):oa_(\d{2})(?::([A-Za-z0-9._:-]+))?$")

RECHECK_COMMON_FIELDS = {
    "task_key", "attempt_id", "task_info_file", "task_info_sha256", "claims_sha256",
}
RECHECK_FEATURE_FIELDS = RECHECK_COMMON_FIELDS | {
    "retrieval_contract_version", "task_id", "publication_number", "applicant_type",
    "independent_claim_scope", "formula_detected", "formula_count", "paper_search_recommended",
    "paper_search_reason", "paper_search_diagnostic", "suggested_paper_queries", "atomic_features",
    "claim_relations", "technical_problem", "technical_problem_en", "technical_problem_detailed",
    "technical_problem_detailed_en", "ipc_classification_suggestion",
}
RECHECK_COMPARE_FIELDS = RECHECK_COMMON_FIELDS | {
    "task_id", "doc_id", "a_result_file", "source_round_id", "search_goal", "d_result_file", "h_result_file",
    "doc_type", "external_doc_id", "feature_result_file", "feature_result_sha256", "selected_fulltext_file",
    "selected_fulltext_sha256", "feature_found", "confidence", "quote_from_text", "reasoning",
    "matched_features", "unmatched_features", "equivalent_features", "partially_matched_features",
    "feature_matrix", "matched_claim_elements", "technical_problem_match", "d1_candidate_strength",
    "distinguishing_features_if_d1", "novelty_destroyed", "inventive_step_concern", "inventive_step_reason",
    "basis_id", "basis_ids", "evidence_by_basis", "evidence_files_by_basis",
}
RECHECK_JUDGE_FIELDS = RECHECK_COMMON_FIELDS | {
    "oa_citations_file", "oa_citations_sha256",
    "task_id", "external_prior_art_sources", "claims_allowable", "rejection_type", "closest_prior_art_id",
    "secondary_prior_art_ids", "missing_features", "missing_features_evidence", "common_knowledge_evidence",
    "evidence_search_request", "not_citable_documents", "inventive_step_analysis", "technical_problem_solved",
    "office_action_reasoning", "feature_result_file", "feature_result_sha256", "compare_result_files",
    "compare_result_sha256s", "claim_projection", "precheck_file", "precheck_sha256", "basis_ids",
    "common_knowledge_basis_results",
    "claim_results", "novelty_conclusion", "inventive_step_conclusion",
}



class CandidateError(ValueError):
    """A deliberately content-free candidate eligibility failure."""


class _FileRead(NamedTuple):
    path: Path
    identity: tuple[int, int, int, int, int]
    digest: str
    data: bytes = b""


def _fail(message: str) -> int:
    print(f"CANDIDATE GATE: {message}")
    return 1


def _deep_copy(value: Any) -> Any:
    return json.loads(json.dumps(value))


def _read_file(
    path: Path,
    label: str,
    *,
    parse_json: bool = False,
    reads: list[_FileRead] | None = None,
) -> tuple[_FileRead, dict[str, Any] | None]:
    if reads is not None:
        for read in reads:
            if read.path != path:
                continue
            if not parse_json:
                return read, None
            try:
                value = json.loads(read.data.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise CandidateError(f"{label} is unreadable") from exc
            if not isinstance(value, dict):
                raise CandidateError(f"{label} is not an object")
            return read, value
    try:
        snapshot = SECURITY.read_path(path, label)
    except SECURITY.SecurityError as exc:
        raise CandidateError(f"{label} is unreadable") from exc
    payload = snapshot.data
    read = _FileRead(path, snapshot.identity, snapshot.digest, payload)
    if reads is not None:
        reads.append(read)
    if not parse_json:
        return read, None
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(f"{label} is unreadable") from exc
    if not isinstance(value, dict):
        raise CandidateError(f"{label} is not an object")
    return read, value


def _verify_file_reads(
    *read_groups: list[_FileRead] | tuple[_FileRead, ...],
) -> None:
    seen: set[Path] = set()
    for reads in read_groups:
        for read in reads:
            if read.path in seen:
                continue
            seen.add(read.path)
            try:
                SECURITY.verify(
                    SECURITY.Snapshot(read.path, read.identity, read.digest, read.data),
                    "selection dependency",
                )
            except SECURITY.SecurityError as exc:
                raise CandidateError(str(exc)) from exc


def _resolve(root: Path, relative: object, label: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise CandidateError(f"{label} is missing")
    try:
        return SECURITY.lexical_path(root, relative)
    except SECURITY.SecurityError as exc:
        raise CandidateError(f"{label} is not task-relative") from exc


def _absolute_lexical_path(root: Path, path: Path) -> Path:
    """Make a path absolute without following its final symlink."""
    candidate = path if path.is_absolute() else root / path
    return candidate.parent.resolve() / candidate.name


def _load_json(
    path: Path,
    label: str,
    *,
    reads: list[_FileRead] | None = None,
) -> dict[str, Any]:
    _read, value = _read_file(path, label, parse_json=True, reads=reads)
    assert value is not None
    return value


def _json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _context(candidate_key: str) -> dict[str, str]:
    match = CASE_DOCUMENT_RE.fullmatch(candidate_key)
    if match:
        number, role = match.groups()
        return {
            "kind": "case_document",
            "number": number,
            "role": role,
            "stage": f"case_document_oa_{number}_{role}",
            "agent": "fetch",
            "pointer_field": "selected_case_documents",
            "round_id": f"oa_{number}_reply",
        }
    match = RECHECK_TASK_RE.fullmatch(candidate_key)
    if match:
        kind, number, doc_id = match.groups()
        if (kind == "compare") != bool(doc_id):
            raise CandidateError("recheck task namespace is invalid")
        doc_id_fs = ""
        if doc_id:
            try:
                doc_id_fs = VALIDATOR.recheck_task_key_fs(doc_id)
            except ValueError as exc:
                raise CandidateError("recheck document id is invalid") from exc
        return {
            "kind": "recheck",
            "number": number,
            "stage": f"reply-{kind}",
            "recheck_kind": kind,
            "doc_id": doc_id or "",
            "doc_id_fs": doc_id_fs,
            "agent": kind,
            "pointer_field": "selected_evidence_recheck",
            "round_id": f"oa_{number}_reply",
        }
    for expression, stage, agent, pointer_field in (
        (AMENDMENT_RE, "amendment-review", "amendment-review", "selected_amendment_review"),
        (PRECHECK_RE, "reply-review-precheck", "reply-review", "selected_reply_precheck"),
        (REVIEW_RE, "reply-review", "reply-review", "selected_reply_review"),
        (REPLY_RE, "reply", "reply", "selected_reply"),
    ):
        match = expression.fullmatch(candidate_key)
        if match:
            number = match.group(1)
            return {
                "kind": "stage",
                "number": number,
                "stage": stage,
                "agent": agent,
                "pointer_field": pointer_field,
                "round_id": f"oa_{number}_reply",
            }
    raise CandidateError("unsupported task key")


def _unique_attempt(
    attempts: object, attempt_id: object, label: str
) -> tuple[int, dict[str, Any]]:
    matches = [
        (index, item)
        for index, item in enumerate(attempts if isinstance(attempts, list) else [])
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ]
    if not matches:
        raise CandidateError(f"{label} is not registered")
    if len(matches) != 1:
        raise CandidateError(f"{label} attempt identity is duplicated")
    return matches[0]


def _registered_attempt(
    state: dict[str, Any], candidate_key: str, attempt_id: str, context: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any], int]:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        raise CandidateError("tasks is invalid")
    task = tasks.get(candidate_key)
    if not isinstance(task, dict) or task.get("agent") != context["agent"]:
        raise CandidateError("candidate task is not registered")
    if task.get("reply_round_id") != context["round_id"]:
        raise CandidateError("candidate task has another reply round")
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise CandidateError("candidate task attempts are invalid")
    index, attempt = _unique_attempt(attempts, attempt_id, "candidate attempt")
    return task, attempt, index


def _round_state(state: dict[str, Any], round_id: str) -> dict[str, Any]:
    rounds = state.get("reply_rounds")
    if not isinstance(rounds, dict) or not isinstance(rounds.get(round_id), dict):
        raise CandidateError("reply round is not registered")
    return rounds[round_id]


def _exact_attempt_paths(
    task_dir: Path,
    attempt: dict[str, Any],
    context: dict[str, str],
    attempt_id: str,
    *,
    outcome: str | None,
    strict_reply: bool,
) -> tuple[Path, Path | None]:
    if context["kind"] == "case_document":
        attempt_dir = f"attempts/{context['stage']}/{attempt_id}"
    elif context["kind"] == "recheck" and context["recheck_kind"] == "compare":
        attempt_dir = (
            f"attempts/reply_compare_oa_{context['number']}_{context['doc_id_fs']}/{attempt_id}"
        )
    else:
        attempt_dir = f"attempts/{context['stage'].replace('-', '_')}_oa_{context['number']}/{attempt_id}"
    if attempt.get("attempt_dir") != attempt_dir:
        raise CandidateError("candidate attempt_dir is not exact")
    if context["agent"] == "reply":
        if outcome not in VALIDATOR.OUTPUT_NAMES:
            raise CandidateError("reply-review outcome has no delivery Markdown")
        delivery_file = VALIDATOR.expected_output(context["round_id"], outcome)
        expected_output = f"{attempt_dir}/{Path(delivery_file).name}"
        if strict_reply:
            if attempt.get("output_file") != expected_output:
                raise CandidateError("reply attempt output_file is not exact")
            if attempt.get("delivery_file") != delivery_file:
                raise CandidateError("reply delivery_file is not canonical")
        else:
            expected_output = attempt.get("output_file")
            delivery_file = attempt.get("delivery_file")
        return (
            _resolve(task_dir, expected_output, "attempt-local output_file"),
            _resolve(task_dir, delivery_file, "delivery_file"),
        )
    expected_output = f"{attempt_dir}/result.json"
    if attempt.get("output_file") != expected_output:
        raise CandidateError("candidate output_file is not exact")
    return _resolve(task_dir, expected_output, "candidate result_file"), None


def _require_stored_hash(attempt: dict[str, Any], actual: str) -> str:
    stored = attempt.get("result_sha256")
    if not VALIDATOR.valid_hash(stored):
        raise CandidateError("candidate result_sha256 is invalid")
    if stored != actual:
        raise CandidateError("candidate result_sha256 mismatch")
    return actual


def _reply_outcome(
    task_dir: Path,
    round_state: dict[str, Any],
    *,
    reads: list[_FileRead] | None = None,
) -> str:
    pointer = round_state.get("selected_reply_review")
    if not isinstance(pointer, dict):
        raise CandidateError("selected reply-review pointer is missing")
    result_path = _resolve(task_dir, pointer.get("result_file"), "selected reply-review result_file")
    result = _load_json(result_path, "selected reply-review result", reads=reads)
    outcome = result.get("outcome")
    if outcome not in VALIDATOR.OUTPUT_NAMES:
        raise CandidateError("selected reply-review outcome has no delivery Markdown")
    return outcome


def _validate_anchor(
    task_dir: Path,
    attempt: dict[str, Any],
    candidate_result: dict[str, Any],
    context: dict[str, str],
    attempt_id: str,
    reads: list[_FileRead],
) -> None:
    attempt_dir = f"attempts/amendment_review_oa_{context['number']}/{attempt_id}"
    expected_anchor = f"{attempt_dir}/claim_anchors.json"
    if attempt.get("claim_anchor_file") != expected_anchor:
        raise CandidateError("state claim_anchor_file is not exact")
    input_files = attempt.get("input_files")
    artifact_files = attempt.get("artifact_files")
    if not isinstance(input_files, list) or input_files.count(expected_anchor) != 1:
        raise CandidateError("state input_files missing exact claim_anchors.json")
    if not isinstance(artifact_files, list) or artifact_files.count(expected_anchor) != 1:
        raise CandidateError("state artifact_files missing exact claim_anchors.json")
    registered_sha = attempt.get("claim_anchor_sha256")
    if not VALIDATOR.valid_hash(registered_sha):
        raise CandidateError("state claim_anchor_sha256 is invalid")
    if candidate_result.get("claim_anchor_file") != expected_anchor:
        raise CandidateError("candidate claim_anchor_file does not match state")
    if candidate_result.get("claim_anchor_sha256") != registered_sha:
        raise CandidateError("candidate claim_anchor_sha256 does not match state")
    anchor_path = _resolve(task_dir, expected_anchor, "claim_anchors.json")
    anchor_read, _anchor = _read_file(anchor_path, "claim_anchors.json", parse_json=True, reads=reads)
    if anchor_read.digest != registered_sha:
        raise CandidateError("claim_anchor_sha256 mismatch")


def _track_round_dependency(
    task_dir: Path,
    relative: object,
    label: str,
    reads: list[_FileRead],
    seen: set[Path],
    *,
    parse_json: bool = False,
) -> dict[str, Any] | None:
    path = _resolve(task_dir, relative, label)
    if path in seen:
        if parse_json:
            _read, value = _read_file(path, label, parse_json=True, reads=reads)
            return value
        return None
    read, value = _read_file(path, label, parse_json=parse_json, reads=reads)
    seen.add(read.path)
    return value


def _track_selected_round_dependencies(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    reads: list[_FileRead],
) -> None:
    """Snapshot every selected result/artifact before the final projection."""
    seen = {read.path for read in reads}
    manifest: dict[str, Any] | None = None
    if round_state.get("input_manifest_file") is not None:
        manifest = _track_round_dependency(
            task_dir,
            round_state.get("input_manifest_file"),
            "input manifest",
            reads,
            seen,
            parse_json=True,
        )
    if isinstance(manifest, dict):
        for entry in manifest.get("inputs", ()):
            if isinstance(entry, dict) and entry.get("copy_path") is not None:
                _track_round_dependency(
                    task_dir,
                    entry.get("copy_path"),
                    "immutable input copy",
                    reads,
                    seen,
                )
    _track_round_dependency(task_dir, round_state.get("oa_task_info_file"), "OA task info", reads, seen, parse_json=True) if round_state.get("oa_task_info_file") is not None else None
    _track_round_dependency(task_dir, round_state.get("oa_citations_file"), "OA citations", reads, seen, parse_json=True) if round_state.get("oa_citations_file") is not None else None

    pointers: list[dict[str, Any]] = []
    selected_docs = round_state.get("selected_case_documents")
    if isinstance(selected_docs, dict):
        pointers.extend(pointer for pointer in selected_docs.values() if isinstance(pointer, dict))
    for field in (
        "selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply",
    ):
        pointer = round_state.get(field)
        if isinstance(pointer, dict):
            pointers.append(pointer)
    evidence = round_state.get("selected_evidence_recheck")
    if isinstance(evidence, dict):
        pointers.extend(
            pointer for pointer in [evidence.get("feature"), evidence.get("judge"), *(evidence.get("compares") or [])]
            if isinstance(pointer, dict)
        )
    for pointer in pointers:
        result = _track_round_dependency(
            task_dir, pointer.get("result_file", pointer.get("attempt_output_file")),
            "selected result", reads, seen, parse_json=True,
        ) if pointer.get("result_file", pointer.get("attempt_output_file")) is not None else None
        for field, suffix in (("file_path", "selected artifact"), ("claim_anchor_file", "claim_anchors.json")):
            relative = pointer.get(field)
            if relative is None and isinstance(result, dict):
                relative = result.get(field)
            if relative is not None:
                _track_round_dependency(task_dir, relative, suffix, reads, seen)
        for field in ("output_file", "attempt_output_file"):
            relative = pointer.get(field)
            if relative is not None:
                _track_round_dependency(task_dir, relative, "selected Markdown", reads, seen)


_ROUND_SNAPSHOT_FIELDS = (
    ("input_manifest_file", "input_manifest_snapshot_file", "input_manifest_sha256"),
    ("oa_task_info_file", "oa_task_info_snapshot_file", "oa_task_info_sha256"),
    ("oa_citations_file", "oa_citations_snapshot_file", "oa_citations_sha256"),
)
_POINTER_SNAPSHOT_FIELDS = (
    ("result_file", "result_snapshot_file", "result_sha256"),
    ("output_file", "output_snapshot_file", "result_sha256"),
    ("attempt_output_file", "attempt_output_snapshot_file", "result_sha256"),
    ("file_path", "file_snapshot_file", "file_sha256"),
    ("claim_anchor_file", "claim_anchor_snapshot_file", "claim_anchor_sha256"),
)


def _selected_pointers(round_state: dict[str, Any]) -> list[dict[str, Any]]:
    pointers: list[dict[str, Any]] = []
    selected_docs = round_state.get("selected_case_documents")
    if isinstance(selected_docs, dict):
        pointers.extend(value for value in selected_docs.values() if isinstance(value, dict))
    for field in (
        "selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply",
    ):
        pointer = round_state.get(field)
        if isinstance(pointer, dict):
            pointers.append(pointer)
    evidence = round_state.get("selected_evidence_recheck")
    if isinstance(evidence, dict):
        pointers.extend(
            value for value in (evidence.get("feature"), evidence.get("judge"), *(evidence.get("compares") or []))
            if isinstance(value, dict)
        )
    return pointers


def _read_guarded_snapshot(
    task_dir: Path,
    pointer: dict[str, Any],
    source_field: str,
    snapshot_field: str,
    hash_field: str,
    label: str,
    reads: list[_FileRead],
    guard_reads: list[_FileRead],
) -> None:
    source = pointer.get(source_field)
    if not isinstance(source, str):
        return
    expected = pointer.get(hash_field)
    if not VALIDATOR.valid_hash(expected):
        raise CandidateError(f"{label}: {hash_field} is invalid")
    snapshot = pointer.get(snapshot_field)
    if not isinstance(snapshot, str):
        raise CandidateError(f"{label}: {snapshot_field} is required")
    parts = Path(snapshot).parts
    if len(parts) != 2 or parts[0] != ".reply-snapshots" or parts[1] not in {
        f"{expected}{suffix}" for suffix in (".json", ".md", ".txt", ".pdf", ".bin")
    }:
        raise CandidateError(f"{label}: {snapshot_field} is not content-addressed")
    source_path = _resolve(task_dir, source, f"{label} source")
    source_read = next((read for read in reads if read.path == source_path), None)
    if source_read is None:
        source_read, _ = _read_file(source_path, f"{label} source", reads=reads)
    snapshot_path = _resolve(task_dir, snapshot, f"{label} snapshot")
    snapshot_read = next(
        (read for read in (*reads, *guard_reads) if read.path == snapshot_path),
        None,
    )
    if snapshot_read is None:
        snapshot_read, _ = _read_file(snapshot_path, f"{label} snapshot", reads=guard_reads)
    elif not any(read.path == snapshot_path for read in guard_reads):
        guard_reads.append(snapshot_read)
    if source_read.digest != expected or snapshot_read.digest != expected or source_read.data != snapshot_read.data:
        raise CandidateError(f"{label}: existing snapshot binding changed")


def _guard_existing_round_snapshots(
    task_dir: Path,
    round_state: dict[str, Any],
    reads: list[_FileRead],
) -> list[_FileRead]:
    """Reject old selected bindings instead of silently healing their fields."""
    guard_reads: list[_FileRead] = []
    has_selection = bool(_selected_pointers(round_state))
    for source_field, snapshot_field, hash_field in _ROUND_SNAPSHOT_FIELDS:
        source = round_state.get(source_field)
        if not isinstance(source, str):
            continue
        snapshot = round_state.get(snapshot_field)
        if snapshot is None and not has_selection:
            continue
        _read_guarded_snapshot(
            task_dir, round_state, source_field, snapshot_field, hash_field,
            f"selected round {source_field}", reads, guard_reads,
        )
    for index, pointer in enumerate(_selected_pointers(round_state)):
        for source_field, snapshot_field, hash_field in _POINTER_SNAPSHOT_FIELDS:
            _read_guarded_snapshot(
                task_dir, pointer, source_field, snapshot_field,
                hash_field, f"selected pointer {index} {source_field}", reads, guard_reads,
            )
    return guard_reads


def _bind_snapshot_fields(
    task_dir: Path, selection: dict[str, Any], *, materialize: bool = True
) -> None:
    snapshots = [
        SECURITY.Snapshot(read.path, read.identity, read.digest, read.data)
        for read in selection.get("file_reads", ())
    ]
    if materialize:
        bindings, created = SECURITY.materialize(task_dir, snapshots)
    else:
        bindings = {}
        created = ()
        for snapshot in snapshots:
            bindings.setdefault(snapshot.path, SECURITY.snapshot_path(task_dir, snapshot))
    selection["snapshot_bindings"] = bindings
    selection["created_snapshots"] = created
    if materialize:
        selection["snapshot_reads"] = [
            _FileRead(
                destination,
                snapshot.identity,
                snapshot.digest,
                snapshot.data,
            )
            for destination in bindings.values()
            for snapshot in [SECURITY.read_path(destination, "selection snapshot")]
        ]
    else:
        selection["snapshot_reads"] = [
            _FileRead(destination, read.identity, read.digest, read.data)
            for read in selection.get("file_reads", ())
            for destination in [bindings[read.path]]
        ]

    def bind(value: object) -> None:
        if isinstance(value, dict):
            for source_field, snapshot_field in (
                ("result_file", "result_snapshot_file"),
                ("output_file", "output_snapshot_file"),
                ("attempt_output_file", "attempt_output_snapshot_file"),
                ("file_path", "file_snapshot_file"),
                ("claim_anchor_file", "claim_anchor_snapshot_file"),
            ):
                relative = value.get(source_field)
                if isinstance(relative, str):
                    destination = bindings.get(task_dir / relative)
                    if destination is not None:
                        value[snapshot_field] = str(destination.relative_to(task_dir))
            for child in value.values():
                bind(child)
        elif isinstance(value, list):
            for child in value:
                bind(child)

    bind(selection.get("pointer"))


def _bind_round_snapshot_fields(selection: dict[str, Any]) -> None:
    """Bind already-selected round pointers to the snapshots just materialized."""
    synthetic = selection.get("synthetic_state")
    context = selection.get("context")
    bindings = selection.get("snapshot_bindings")
    if not isinstance(synthetic, dict) or not isinstance(context, dict) or not isinstance(bindings, dict):
        raise CandidateError("selection snapshot binding is incomplete")
    round_id = context.get("round_id")
    rounds = synthetic.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    if not isinstance(round_state, dict):
        raise CandidateError("selection reply round is missing")
    operations: list[dict[str, Any]] = []
    source_fields = (
        ("input_manifest_file", "input_manifest_snapshot_file"),
        ("oa_task_info_file", "oa_task_info_snapshot_file"),
        ("oa_citations_file", "oa_citations_snapshot_file"),
        ("result_file", "result_snapshot_file"),
        ("output_file", "output_snapshot_file"),
        ("attempt_output_file", "attempt_output_snapshot_file"),
        ("file_path", "file_snapshot_file"),
        ("claim_anchor_file", "claim_anchor_snapshot_file"),
    )

    def bind(value: object, path: list[str]) -> None:
        if isinstance(value, dict):
            for source_field, snapshot_field in source_fields:
                relative = value.get(source_field)
                if not isinstance(relative, str):
                    continue
                destination = bindings.get(selection["task_dir"] / relative)
                if destination is None:
                    continue
                expected = str(destination.relative_to(selection["task_dir"]))
                existing = value.get(snapshot_field)
                if existing is not None and existing != expected:
                    raise CandidateError(f"{snapshot_field} is not bound to the selected snapshot")
                if existing is None:
                    value[snapshot_field] = expected
                    operations.append({
                        "op": "add",
                        "path": "/reply_rounds/" + "/".join(_json_pointer_token(part) for part in [str(round_id), *path, snapshot_field]),
                        "value": expected,
                    })
            for key, child in list(value.items()):
                bind(child, [*path, str(key)])
        elif isinstance(value, list):
            for index, child in enumerate(value):
                bind(child, [*path, str(index)])

    bind(round_state, [])
    selection["snapshot_operations"] = operations


@contextmanager
def _validator_read_overrides(selection: dict[str, Any]):
    overrides: dict[Path, _FileRead] = {}
    for read in (
        *selection.get("file_reads", ()),
        *selection.get("snapshot_guard_reads", ()),
        *selection.get("snapshot_reads", ()),
    ):
        overrides[read.path] = read
    with VALIDATOR.read_overrides(overrides):
        with VALIDATOR.CLAIM_ANCHOR.read_overrides(overrides):
            yield


def _pending_marker_index(
    state: dict[str, Any],
    task: dict[str, Any],
    attempt: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    context: dict[str, str],
) -> int:
    if task.get("status") != "running" or task.get("selected_attempt") is not None:
        raise CandidateError("candidate task is not pending selection")
    if attempt.get("status") != "running":
        raise CandidateError("candidate attempt is not pending selection")
    running = state.get("running_tasks")
    if not isinstance(running, list):
        raise CandidateError("running_tasks is invalid")
    indexes = [
        index for index, item in enumerate(running)
        if isinstance(item, dict)
        and item.get("task_key") == candidate_key
        and item.get("attempt_id") == attempt_id
    ]
    if len(indexes) != 1:
        raise CandidateError("candidate running marker is missing or duplicated")
    marker = running[indexes[0]]
    expected = {
        "task_key": candidate_key,
        "agent": context["agent"],
        "attempt_id": attempt_id,
        "attempt_dir": attempt.get("attempt_dir"),
        "output_file": attempt.get("output_file"),
        "input_files": attempt.get("input_files"),
        "status": "running",
    }
    if any(marker.get(key) != value for key, value in expected.items()):
        raise CandidateError("candidate running marker does not match attempt")
    return indexes[0]


def _require_pending_round(round_state: dict[str, Any], context: dict[str, str]) -> None:
    if context["kind"] == "case_document":
        if round_state.get("status") != "input_ready":
            raise CandidateError("case-document selection requires input_ready round")
        selected = round_state.get("selected_case_documents")
        if selected is not None and not isinstance(selected, dict):
            raise CandidateError("selected case-document pointers are invalid")
        if isinstance(selected, dict) and context["role"] in selected:
            raise CandidateError("case-document role is already selected")
        return
    if context["kind"] == "recheck":
        if (
            round_state.get("status") != "reply_prechecked"
            or not isinstance(round_state.get("selected_reply_precheck"), dict)
            or round_state.get("selected_evidence_recheck") is not None
        ):
            raise CandidateError("evidence recheck is not pending selection")
        return
    pointer = context["pointer_field"]
    if pointer == "selected_reply_review" and not isinstance(
        round_state.get("selected_reply_precheck"), dict
    ):
        raise CandidateError("final reply-review requires selected precheck")
    expected_status = {
        "selected_amendment_review": "input_ready",
        "selected_reply_precheck": "amendment_reviewed",
        "selected_reply_review": "reply_prechecked",
        "selected_reply": "reply_reviewed",
    }[pointer]
    if round_state.get("status") != expected_status or round_state.get(pointer) is not None:
        raise CandidateError("reply round is not pending this candidate")
    if pointer == "selected_amendment_review" and (
        round_state.get("selected_reply_precheck") is not None
        or round_state.get("selected_reply_review") is not None
        or round_state.get("selected_reply") is not None
    ):
        raise CandidateError("input-ready round has downstream selected pointers")
    if pointer in {"selected_reply_precheck", "selected_reply_review"} and round_state.get("selected_reply") is not None:
        raise CandidateError("amendment-review checkpoint has reply pointer")


def _validate_round_candidate(
    task_dir: Path, state: dict[str, Any], selection: dict[str, Any] | None = None
) -> None:
    errors: list[str] = []
    if selection is None:
        VALIDATOR.validate_reply_rounds(task_dir, state, errors)
    else:
        with _validator_read_overrides(selection):
            VALIDATOR.validate_reply_rounds(task_dir, state, errors)
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))


def _recheck_route(
    task_dir: Path,
    round_state: dict[str, Any],
    *,
    reads: list[_FileRead] | None = None,
) -> str:
    if round_state.get("status") != "reply_prechecked":
        raise CandidateError("evidence recheck requires reply_prechecked round")
    precheck_pointer = round_state.get("selected_reply_precheck")
    if not isinstance(precheck_pointer, dict):
        raise CandidateError("evidence recheck requires selected precheck")
    precheck_path = _resolve(task_dir, precheck_pointer.get("result_file"), "selected precheck result_file")
    route = _load_json(precheck_path, "selected precheck result", reads=reads).get("route")
    if route not in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}:
        raise CandidateError("evidence recheck route is invalid")
    return route


def _recheck_doc_ids(
    task_dir: Path, state: dict[str, Any], *, reads: list[_FileRead] | None = None
) -> list[str]:
    rounds = state.get("reply_rounds")
    citation_rounds = [
        (round_id, round_state)
        for round_id, round_state in (rounds.items() if isinstance(rounds, dict) else [])
        if isinstance(round_id, str)
        and isinstance(round_state, dict)
        and any(round_state.get(field) is not None for field in (
            "oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file"
        ))
    ]
    if len(citation_rounds) == 1:
        round_id, round_state = citation_rounds[0]
        if reads is None:
            errors: list[str] = []
            doc_ids = VALIDATOR.selected_reply_prior_art_doc_ids(
                task_dir, state, round_id, round_state, errors
            )
            if errors:
                raise CandidateError(_sanitize_error(errors[0]))
            if not doc_ids:
                raise CandidateError("evidence recheck requires selected OA citations")
            return sorted(doc_ids)
        with _validator_read_overrides({"file_reads": reads}):
            errors = []
            doc_ids = VALIDATOR.selected_reply_prior_art_doc_ids(
                task_dir, state, round_id, round_state, errors
            )
        if errors:
            raise CandidateError(_sanitize_error(errors[0]))
        if not doc_ids:
            raise CandidateError("evidence recheck requires selected OA citations")
        return sorted(doc_ids)
    if reads is not None:
        result, _path, _result_sha256 = _track_selected_root_result(
            task_dir, state, "judge", "judge", reads, require_snapshot=True
        )
        return _root_judge_doc_ids(result)
    errors: list[str] = []
    doc_ids = VALIDATOR.selected_root_judge_doc_ids(task_dir, state, errors)
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))
    if doc_ids is None:
        raise CandidateError("evidence recheck requires a selected root judge")
    if not isinstance(doc_ids, list) or not doc_ids:
        raise CandidateError("evidence recheck requires selected root judge literature")
    return doc_ids


def _expected_reply_judge_input_files(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    reads: list[_FileRead],
) -> list[str]:
    """Recompute the exact input registration required by the start helper."""
    route = _recheck_route(task_dir, round_state, reads=reads)
    precheck_pointer = round_state.get("selected_reply_precheck")
    if not isinstance(precheck_pointer, dict):
        raise CandidateError("reply-judge requires selected precheck input")
    precheck_file = precheck_pointer.get("result_file")
    precheck_path = _resolve(task_dir, precheck_file, "selected precheck result_file")
    precheck_read, _ = _read_file(precheck_path, "selected precheck result", reads=reads)
    if not VALIDATOR.valid_hash(precheck_pointer.get("result_sha256")):
        raise CandidateError("selected precheck result_sha256 is invalid")
    if precheck_read.digest != precheck_pointer.get("result_sha256"):
        raise CandidateError("selected precheck result hash changed")

    _amendment, task_info_path, _task_info_hash, _claims_hash = _recheck_metadata_inputs(
        task_dir, state, round_state, reads=reads
    )
    doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
    feature_path: Path
    compare_paths: list[Path]
    inputs: list[str] = [str(task_info_path.relative_to(task_dir))]
    if route == "reuse_feature_compare_rerun_judge":
        amendment_pointer = round_state.get("selected_amendment_review")
        amendment_path = _resolve(
            task_dir,
            amendment_pointer.get("result_file") if isinstance(amendment_pointer, dict) else None,
            "selected amendment review result_file",
        )
        inputs.append(str(amendment_path.relative_to(task_dir)))
        _feature, feature_path, _feature_hash = _track_selected_root_result(
            task_dir, state, "feature", "feature", reads, require_snapshot=True
        )
        root_compares = _track_selected_root_compares(
            task_dir, state, doc_ids, reads, require_snapshot=True
        )
        compare_paths = [path for _compare, path, _result_hash in root_compares]
    else:
        feature_pointer = _selected_recheck_pointer(
            task_dir, state, f"reply-feature:oa_{round_state['notice_round']:02d}", reads=reads
        )
        feature_path = _resolve(task_dir, feature_pointer.get("result_file"), "selected reply-feature result_file")
        compare_paths = [
            _resolve(
                task_dir,
                _selected_recheck_pointer(
                    task_dir,
                    state,
                    f"reply-compare:oa_{round_state['notice_round']:02d}:{doc_id}",
                    reads=reads,
                ).get("result_file"),
                "selected reply-compare result_file",
            )
            for doc_id in doc_ids
        ]
    inputs.extend([
        str(precheck_path.relative_to(task_dir)),
        str(feature_path.relative_to(task_dir)),
        *(str(path.relative_to(task_dir)) for path in compare_paths),
    ])
    return list(dict.fromkeys(inputs))


def _validate_reply_judge_registration(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    task: dict[str, Any],
    attempt: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    context: dict[str, str],
    reads: list[_FileRead],
) -> None:
    expected = _expected_reply_judge_input_files(task_dir, state, round_state, reads)
    if attempt.get("input_files") != expected:
        raise CandidateError("reply-judge attempt input_files are not the selected precheck registration")
    running = state.get("running_tasks")
    markers = [
        item for item in running if isinstance(item, dict)
        and item.get("task_key") == candidate_key and item.get("attempt_id") == attempt_id
    ] if isinstance(running, list) else []
    if len(markers) != 1 or markers[0].get("input_files") != expected:
        raise CandidateError("reply-judge running marker input_files are not the selected precheck registration")


def _track_selected_root_result(
    task_dir: Path,
    state: dict[str, Any],
    task_key: str,
    agent: str,
    reads: list[_FileRead],
    *,
    require_snapshot: bool = False,
) -> tuple[dict[str, Any], Path, str]:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if (
        not isinstance(task, dict)
        or task.get("agent") != agent
        or task.get("reply_round_id") is not None
    ):
        raise CandidateError(f"selected root {task_key} is unavailable")
    attempt_id = task.get("selected_attempt")
    _attempt_index, attempt = _unique_attempt(
        task.get("attempts"), attempt_id, f"selected root {task_key}"
    )
    if attempt.get("status") not in {"completed", "late_completed"}:
        raise CandidateError(f"selected root {task_key} is incomplete")
    try:
        _attempt_dir, path = SECURITY.validate_root_selected_attempt(
            task_dir,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            attempt.get("output_file"),
            label=f"selected root {task_key}",
        )
    except SECURITY.SecurityError as exc:
        raise CandidateError(str(exc)) from exc
    read, result = _read_file(
        path, f"selected root {task_key}", parse_json=True, reads=reads
    )
    result_sha256 = _require_stored_hash(attempt, read.digest)
    try:
        SECURITY.validate_root_selected_attempt(
            task_dir,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            attempt.get("output_file"),
            payload=result,
            label=f"selected root {task_key}",
        )
    except SECURITY.SecurityError as exc:
        raise CandidateError(str(exc)) from exc
    if require_snapshot:
        snapshot_relative = attempt.get("result_snapshot_file")
        if not isinstance(snapshot_relative, str):
            raise CandidateError(f"selected root {task_key} result_snapshot_file is required")
        parts = Path(snapshot_relative).parts
        if len(parts) != 2 or parts[0] != ".reply-snapshots" or parts[1] != f"{result_sha256}.json":
            raise CandidateError(f"selected root {task_key} result snapshot is not content-addressed")
        snapshot_path = _resolve(task_dir, snapshot_relative, f"selected root {task_key} snapshot")
        snapshot_read, snapshot_result = _read_file(
            snapshot_path,
            f"selected root {task_key} snapshot",
            parse_json=True,
            reads=reads,
        )
        if snapshot_read.digest != result_sha256 or snapshot_read.data != read.data:
            raise CandidateError(f"selected root {task_key} existing snapshot binding changed")
        result = snapshot_result
    return result, path, result_sha256


def _track_selected_root_compares(
    task_dir: Path,
    state: dict[str, Any],
    doc_ids: list[str],
    reads: list[_FileRead],
    *,
    require_snapshot: bool = False,
) -> list[tuple[dict[str, Any], Path, str]]:
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    by_doc: dict[str, tuple[dict[str, Any], Path, str]] = {}
    for task_key, task in tasks.items():
        if (
            not isinstance(task_key, str)
            or not isinstance(task, dict)
            or task.get("agent") != "compare"
            or task.get("reply_round_id") is not None
            or not isinstance(task.get("selected_attempt"), str)
        ):
            continue
        result, path, result_sha256 = _track_selected_root_result(
            task_dir,
            state,
            task_key,
            "compare",
            reads,
            require_snapshot=require_snapshot,
        )
        doc_id = result.get("doc_id")
        if isinstance(doc_id, str) and doc_id:
            by_doc[doc_id] = (result, path, result_sha256)
    missing = [doc_id for doc_id in doc_ids if doc_id not in by_doc]
    if missing:
        raise CandidateError("selected root compares do not cover every requested document")
    return [by_doc[doc_id] for doc_id in doc_ids]


def _track_selected_fetch_fulltexts(
    task_dir: Path, state: dict[str, Any], doc_ids: list[str], reads: list[_FileRead]
) -> dict[str, dict[str, str]]:
    selected: dict[str, dict[str, str]] = {}
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    for task_key, task in tasks.items():
        if (
            not isinstance(task_key, str)
            or not isinstance(task, dict)
            or task.get("agent") != "fetch"
            or not isinstance(task.get("selected_attempt"), str)
        ):
            continue
        _attempt_index, attempt = _unique_attempt(
            task.get("attempts"), task.get("selected_attempt"), f"selected fetch {task_key}"
        )
        if attempt.get("status") not in {"completed", "late_completed"}:
            continue
        result_path = _resolve(task_dir, attempt.get("output_file"), f"selected fetch {task_key}")
        result_read, result = _read_file(
            result_path, f"selected fetch {task_key}", parse_json=True, reads=reads
        )
        _require_stored_hash(attempt, result_read.digest)
        if result.get("mode") not in {"comparative_docs", "external_document"} or result.get("status") != "success":
            continue
        doc_id = result.get("doc_id")
        if not isinstance(doc_id, str) and isinstance(result.get("external_doc_id"), str):
            doc_id = f"NPL:{result['external_doc_id']}"
        if not isinstance(doc_id, str) or doc_id not in doc_ids:
            continue
        artifact = _resolve(task_dir, result.get("file_path"), f"selected fetch {task_key} fulltext")
        artifact_read, _ = _read_file(
            artifact, f"selected fetch {task_key} fulltext", reads=reads
        )
        selected[doc_id] = {
            "file": str(artifact.relative_to(task_dir)),
            "sha256": artifact_read.digest,
            "result_file": str(result_path.relative_to(task_dir)),
            "task_key": task_key,
        }
    missing = [doc_id for doc_id in doc_ids if doc_id not in selected]
    if missing:
        raise CandidateError("selected fetch fulltexts do not cover every requested document")
    return selected


def _root_judge_doc_ids(result: dict[str, Any]) -> list[str]:
    closest = result.get("closest_prior_art_id")
    secondary = result.get("secondary_prior_art_ids", [])
    if not isinstance(closest, str) or not closest or closest in {"公知常识", "common_knowledge"}:
        raise CandidateError("selected root judge literature is invalid")
    if not isinstance(secondary, list) or any(
        not isinstance(item, str) or not item or item in {"公知常识", "common_knowledge"}
        for item in secondary
    ):
        raise CandidateError("selected root judge literature is invalid")
    doc_ids = [closest, *secondary]
    if len(doc_ids) != len(set(doc_ids)):
        raise CandidateError("selected root judge literature is duplicated")
    return doc_ids


def _track_recheck_dependencies(
    task_dir: Path, state: dict[str, Any], doc_ids: list[str], reads: list[_FileRead]
) -> None:
    rounds = state.get("reply_rounds")
    citation_bound = any(
        isinstance(round_state, dict)
        and any(round_state.get(field) is not None for field in (
            "oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file"
        ))
        for round_state in (rounds.values() if isinstance(rounds, dict) else [])
    )
    if not citation_bound:
        if isinstance(state.get("tasks"), dict) and "feature" in state["tasks"]:
            _track_selected_root_result(
                task_dir, state, "feature", "feature", reads, require_snapshot=True
            )
        _track_selected_root_result(
            task_dir, state, "judge", "judge", reads, require_snapshot=True
        )
        _track_selected_root_compares(
            task_dir, state, doc_ids, reads, require_snapshot=True
        )
        _track_selected_fetch_fulltexts(task_dir, state, doc_ids, reads)
        return
    # Citation-bound rounds do not depend on the ordinary root Judge.  A
    # judge-only route still reuses the selected root Feature/Compare chain;
    # a full route consumes the selected reply Feature/Compare inputs and
    # exact-publication Fetch artifacts.
    round_id, round_state = next(
        (item for item in (rounds.items() if isinstance(rounds, dict) else [])
         if isinstance(item[1], dict) and any(item[1].get(field) is not None for field in (
             "oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file"
         ))),
        (None, None),
    )
    route = _recheck_route(task_dir, round_state, reads=reads) if isinstance(round_state, dict) else None
    if route == "reuse_feature_compare_rerun_judge":
        _track_selected_root_result(task_dir, state, "feature", "feature", reads, require_snapshot=True)
        _track_selected_root_compares(task_dir, state, doc_ids, reads, require_snapshot=True)
    else:
        if isinstance(round_id, str):
            _selected_recheck_pointer(
                task_dir, state, f"reply-feature:oa_{round_id[3:5]}", reads=reads
            )
        _track_selected_fetch_fulltexts(task_dir, state, doc_ids, reads)


def _recheck_metadata_inputs(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    *,
    reads: list[_FileRead] | None = None,
    guard_reads: list[_FileRead] | None = None,
) -> tuple[dict[str, Any], Path, str, object]:
    def validate() -> tuple[dict[str, Any], Path, str, object]:
        errors: list[str] = []
        notice_round = round_state.get("notice_round")
        if type(notice_round) is not int:
            raise CandidateError("evidence recheck notice round is invalid")
        amendment, _amendment_path = VALIDATOR.selected_json(
            task_dir, state, round_state, "selected_amendment_review", "amendment-review", notice_round, errors
        )
        task_info, task_info_path = VALIDATOR.validate_material_task_info(
            task_dir, f"oa_{notice_round:02d}_reply", round_state,
            amendment if isinstance(amendment, dict) else {}, errors, required=True,
        )
        if errors or not isinstance(amendment, dict) or task_info is None or task_info_path is None:
            raise CandidateError(_sanitize_error(errors[0] if errors else "evidence recheck metadata is unavailable"))
        basis = amendment.get("claims_basis")
        claims_sha256 = basis.get("claims_sha256") if isinstance(basis, dict) else None
        task_info_sha256 = round_state.get("oa_task_info_sha256")
        return amendment, task_info_path, task_info_sha256, claims_sha256

    if reads is None:
        return validate()
    with _validator_read_overrides({
        "file_reads": [*reads, *(guard_reads or ())],
    }):
        return validate()


def _validate_payload_shape(
    result_path: Path,
    result: dict[str, Any],
    required: set[str],
    allowed: set[str],
) -> None:
    unknown = sorted(set(result) - allowed)
    missing = sorted(required - set(result))
    if missing:
        raise CandidateError(f"{result_path}: payload missing {', '.join(missing)}")
    if unknown:
        raise CandidateError(f"{result_path}: unknown payload fields: {', '.join(unknown)}")


def _validate_reply_feature_payload(result_path: Path, result: dict[str, Any], task_info: dict[str, Any] | None = None) -> None:
    _validate_payload_shape(
        result_path,
        result,
        RECHECK_COMMON_FIELDS | {"retrieval_contract_version", "atomic_features"},
        RECHECK_FEATURE_FIELDS,
    )
    errors: list[str] = []
    VALIDATOR.require(
        result.get("retrieval_contract_version") == 2,
        f"{result_path}: retrieval_contract_version 2 required",
        errors,
    )
    WORKFLOW.validate_feature_result(result_path, result, errors)
    WORKFLOW.validate_claim_feature_semantics(result_path, result, task_info, errors)
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))


def _validate_reply_judge_contract(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    result: dict[str, Any],
    result_path: Path,
    *,
    reads: list[_FileRead] | None = None,
    guard_reads: list[_FileRead] | None = None,
    dependency_overrides: dict[str, Any] | None = None,
) -> None:
    """Open the exception only after the selected precheck is fully validated."""
    overrides = {
        "file_reads": [*reads, *(guard_reads or ())]
    } if reads is not None else None

    def validate() -> None:
        errors: list[str] = []
        notice_round = round_state.get("notice_round")
        if type(notice_round) is not int:
            raise CandidateError("reply-judge notice round is invalid")
        amendment, amendment_path = VALIDATOR.selected_json(
            task_dir,
            state,
            round_state,
            "selected_amendment_review",
            "amendment-review",
            notice_round,
            errors,
        )
        precheck, precheck_path = VALIDATOR.selected_named_json(
            task_dir,
            state,
            round_state,
            "selected_reply_precheck",
            "reply-review",
            f"reply-review-precheck:oa_{notice_round:02d}",
            f"oa_{notice_round:02d}_reply",
            errors,
        )
        _manifest, hashes = VALIDATOR.validate_manifest(
            task_dir, f"oa_{notice_round:02d}_reply", round_state, errors
        )
        if (
            isinstance(amendment, dict)
            and amendment_path is not None
            and isinstance(precheck, dict)
            and precheck_path is not None
        ):
            route = VALIDATOR.validate_reply_precheck(
                task_dir,
                precheck,
                precheck_path,
                amendment_path,
                amendment,
                f"oa_{notice_round:02d}_reply",
                round_state,
                hashes,
                errors,
            )
            expected_route = _recheck_route(task_dir, round_state, reads=reads)
            VALIDATOR.require(
                route == expected_route,
                f"{result_path}: reply-judge route does not match selected precheck",
                errors,
            )
            if route is not None:
                evidence_entries: dict[str, str] = {}
                evidence_payloads: dict[str, dict[str, Any]] = {}
                trusted_owner_paths: set[str] = set()
                read_list = reads or []
                if route == "reuse_feature_compare_rerun_judge":
                    doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
                    root_compares = _track_selected_root_compares(
                        task_dir,
                        state,
                        doc_ids,
                        read_list,
                        require_snapshot=True,
                    )
                    for compare, compare_path, compare_hash in root_compares:
                        relative = str(compare_path.relative_to(task_dir))
                        evidence_entries[relative] = compare_hash
                        evidence_payloads[relative] = compare
                        trusted_owner_paths.add(relative)
                else:
                    if isinstance(dependency_overrides, dict):
                        compare_pointers = dependency_overrides.get("compares")
                        for pointer in compare_pointers if isinstance(compare_pointers, list) else []:
                            relative = pointer.get("result_file") if isinstance(pointer, dict) else None
                            expected = pointer.get("result_sha256") if isinstance(pointer, dict) else None
                            compare = pointer.get("result") if isinstance(pointer, dict) else None
                            if not isinstance(relative, str) or not VALIDATOR.valid_hash(expected) or not isinstance(compare, dict):
                                errors.append("running reply-compare draft dependency is incomplete")
                                continue
                            evidence_entries[relative] = expected
                            evidence_payloads[relative] = compare
                            trusted_owner_paths.add(relative)
                    else:
                        recheck = round_state.get("selected_evidence_recheck")
                        compare_pointers = recheck.get("compares") if isinstance(recheck, dict) else None
                        if not isinstance(compare_pointers, list):
                            compare_pointers = [_selected_recheck_pointer(
                                task_dir, state, f"reply-compare:oa_{notice_round:02d}:{doc_id}", reads=reads
                            ) for doc_id in _recheck_doc_ids(task_dir, state, reads=reads)]
                        for pointer in compare_pointers if isinstance(compare_pointers, list) else []:
                            relative = pointer.get("result_file") if isinstance(pointer, dict) else None
                            expected = pointer.get("result_sha256") if isinstance(pointer, dict) else None
                            if not isinstance(relative, str) or not VALIDATOR.valid_hash(expected):
                                continue
                            compare_path = _resolve(task_dir, relative, "selected reply-compare result_file")
                            compare_read, compare = _read_file(
                                compare_path,
                                "selected reply-compare result",
                                parse_json=True,
                                reads=read_list,
                            )
                            if compare_read.digest != expected:
                                errors.append("selected reply-compare result hash changed")
                                continue
                            evidence_entries[relative] = expected
                            evidence_payloads[relative] = compare
                            trusted_owner_paths.add(relative)
                evidence_registry = VALIDATOR.build_evidence_registry(
                    task_dir,
                    evidence_entries,
                    [
                        item.get("basis_id")
                        for item in precheck.get("points", [])
                        if isinstance(item, dict) and VALIDATOR.valid_basis_id(item.get("basis_id"))
                    ],
                    errors,
                    payloads=evidence_payloads,
                    trusted_owner_paths=trusted_owner_paths,
                )
                VALIDATOR.validate_reply_judge_result(
                    task_dir,
                    result,
                    result_path,
                    round_state,
                    precheck,
                    precheck_path,
                    errors,
                    allowed_evidence=evidence_registry,
                )
        if errors:
            raise CandidateError(_sanitize_error(errors[0]))

    if overrides is None:
        validate()
    else:
        with _validator_read_overrides(overrides):
            validate()


def _validate_reply_recheck_payload(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    context: dict[str, str],
    result: dict[str, Any],
    result_path: Path,
    *,
    reads: list[_FileRead] | None = None,
    guard_reads: list[_FileRead] | None = None,
    dependency_overrides: dict[str, Any] | None = None,
) -> None:
    amendment, task_info_path, task_info_sha256, claims_sha256 = _recheck_metadata_inputs(
        task_dir, state, round_state, reads=reads, guard_reads=guard_reads
    )
    metadata_errors: list[str] = []
    VALIDATOR.validate_recheck_metadata(
        task_dir, result, result_path, task_info_path, task_info_sha256, claims_sha256, metadata_errors
    )
    if metadata_errors:
        raise CandidateError(_sanitize_error(metadata_errors[0]))
    kind = context["recheck_kind"]
    if kind == "feature":
        task_info = _load_json(task_info_path, "reply claims task info", reads=reads)
        _validate_reply_feature_payload(result_path, result, task_info)
        return

    if kind == "compare":
        _validate_payload_shape(
            result_path,
            result,
            RECHECK_COMMON_FIELDS | {
                "doc_id", "feature_result_file", "feature_result_sha256", "selected_fulltext_file",
                "selected_fulltext_sha256", "feature_matrix",
            },
            RECHECK_COMPARE_FIELDS,
        )
        errors: list[str] = []
        VALIDATOR.require(result.get("doc_id") == context["doc_id"], f"{result_path}: recheck compare doc_id mismatch", errors)
        feature = (
            dependency_overrides.get("feature")
            if isinstance(dependency_overrides, dict) and isinstance(dependency_overrides.get("feature"), dict)
            else _selected_recheck_pointer(
                task_dir, state, f"reply-feature:oa_{context['number']}", reads=reads
            )
        )
        VALIDATOR.require(result.get("feature_result_file") == feature["result_file"], f"{result_path}: feature_result_file mismatch", errors)
        VALIDATOR.require(result.get("feature_result_sha256") == feature["result_sha256"], f"{result_path}: feature_result_sha256 mismatch", errors)
        if not VALIDATOR.valid_hash(result.get("selected_fulltext_sha256")):
            errors.append(f"{result_path}: selected_fulltext_sha256 must be SHA-256")
        if reads is None:
            selected_fetches = VALIDATOR.selected_fetch_fulltexts(task_dir, state, errors)
        else:
            selected_fetches = _track_selected_fetch_fulltexts(
                task_dir,
                state,
                _recheck_doc_ids(task_dir, state, reads=reads),
                reads,
            )
        fetched = selected_fetches.get(context["doc_id"])
        VALIDATOR.require(fetched is not None, f"{result_path}: selected fetch fulltext is missing", errors)
        if isinstance(fetched, dict):
            VALIDATOR.require(result.get("selected_fulltext_file") == fetched.get("file"), f"{result_path}: selected_fulltext_file must use selected fetch artifact", errors)
            VALIDATOR.require(result.get("selected_fulltext_sha256") == fetched.get("sha256"), f"{result_path}: selected_fulltext_sha256 mismatch", errors)
        feature_path = _resolve(task_dir, feature.get("result_file"), "selected recheck feature result_file")
        feature_result = feature.get("result") if isinstance(feature, dict) else None
        if not isinstance(feature_result, dict):
            feature_result = _load_json(feature_path, "selected recheck feature result", reads=reads)
        fulltext_text = None
        if isinstance(fetched, dict):
            fulltext_path = _resolve(task_dir, fetched.get("file"), "selected Fetch fulltext")
            fulltext_read, _ = _read_file(fulltext_path, "selected Fetch fulltext", reads=reads)
            VALIDATOR.require(fulltext_read.digest == fetched.get("sha256"), f"{result_path}: selected Fetch fulltext changed bytes", errors)
            try:
                fulltext_text = fulltext_read.data.decode("utf-8")
            except UnicodeError:
                errors.append(f"{result_path}: selected Fetch fulltext must be UTF-8")
        WORKFLOW.validate_compare_feature_evidence(result_path, feature_result, result.get("feature_matrix"), fulltext_text, errors)
        if errors:
            raise CandidateError(_sanitize_error(errors[0]))
        return

    route = _recheck_route(task_dir, round_state, reads=reads)
    required = RECHECK_COMMON_FIELDS | {
        "feature_result_file", "feature_result_sha256", "compare_result_files", "compare_result_sha256s",
    }
    if route == "reuse_feature_compare_rerun_judge":
        required.add("claim_projection")
    required |= {"precheck_file", "precheck_sha256", "basis_ids", "common_knowledge_basis_results"}
    required |= VALIDATOR.REPLY_LEGAL_FIELDS
    _validate_payload_shape(result_path, result, required, RECHECK_JUDGE_FIELDS)
    errors: list[str] = []
    VALIDATOR.require(isinstance(result.get("compare_result_files"), list) and bool(result["compare_result_files"]), f"{result_path}: compare_result_files must be a non-empty array", errors)
    hashes = result.get("compare_result_sha256s")
    VALIDATOR.require(isinstance(hashes, list) and len(hashes) == len(result.get("compare_result_files", [])), f"{result_path}: compare_result_sha256s must match compare_result_files", errors)
    if isinstance(hashes, list):
        for value in hashes:
            VALIDATOR.require(VALIDATOR.valid_hash(value), f"{result_path}: compare_result_sha256s must contain SHA-256 values", errors)
    if not VALIDATOR.valid_hash(result.get("feature_result_sha256")):
        errors.append(f"{result_path}: feature_result_sha256 must be SHA-256")
    if route == "rerun_feature_compare_judge":
        feature = (
            dependency_overrides.get("feature")
            if isinstance(dependency_overrides, dict) and isinstance(dependency_overrides.get("feature"), dict)
            else _selected_recheck_pointer(
                task_dir, state, f"reply-feature:oa_{context['number']}", reads=reads
            )
        )
        if isinstance(dependency_overrides, dict) and isinstance(dependency_overrides.get("compares"), list):
            compare_pointers = dependency_overrides["compares"]
        else:
            compare_pointers = [
                _selected_recheck_pointer(
                    task_dir, state, f"reply-compare:oa_{context['number']}:{doc_id}", reads=reads
                )
                for doc_id in _recheck_doc_ids(task_dir, state, reads=reads)
            ]
    else:
        doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
        if reads is None:
            root_errors: list[str] = []
            _feature_result, feature_path, feature_hash = VALIDATOR.selected_root_result(
                task_dir,
                state,
                "feature",
                "feature",
                root_errors,
                require_snapshot=True,
            )
            root_compares = VALIDATOR.selected_root_compares(
                task_dir,
                state,
                doc_ids,
                root_errors,
                require_snapshot=True,
            )
            errors.extend(root_errors)
        else:
            _feature_result, feature_path, feature_hash = _track_selected_root_result(
                task_dir,
                state,
                "feature",
                "feature",
                reads,
                require_snapshot=True,
            )
            root_compares = _track_selected_root_compares(
                task_dir, state, doc_ids, reads, require_snapshot=True
            )
        feature = {
            "result_file": str(feature_path.relative_to(task_dir)) if feature_path is not None else None,
            "result_sha256": feature_hash,
        }
        compare_pointers = [
            {"result_file": str(path.relative_to(task_dir)), "result_sha256": result_hash}
            for _compare, path, result_hash in root_compares
        ]
        if feature_path is not None:
            root_feature = _load_json(feature_path, "judge-only selected root Feature", reads=reads)
            with _validator_read_overrides({"file_reads": reads} if reads is not None else {}):
                VALIDATOR.validate_judge_only_reused_semantics(task_dir, state, root_feature, feature_path, root_compares, errors)
    VALIDATOR.require(result.get("feature_result_file") == feature.get("result_file"), f"{result_path}: feature_result_file mismatch", errors)
    VALIDATOR.require(result.get("feature_result_sha256") == feature.get("result_sha256"), f"{result_path}: feature_result_sha256 mismatch", errors)
    expected_files = [item.get("result_file") for item in compare_pointers]
    expected_hashes = [item.get("result_sha256") for item in compare_pointers]
    actual_files = result.get("compare_result_files")
    actual_hashes = result.get("compare_result_sha256s")
    VALIDATOR.require(
        isinstance(actual_files, list) and isinstance(actual_hashes, list)
        and len(actual_files) == len(actual_hashes)
        and set(expected_files) <= set(actual_files),
        f"{result_path}: compare_result_files must cover all registered inputs",
        errors,
    )
    # Preserve the complete trace while ensuring every referenced file is a
    # selected, hash-bound Compare result.  In the full route this includes
    # any additional validated inputs beyond the documents actually adopted
    # by the Judge.
    if route == "rerun_feature_compare_judge":
        citation_bound = any(
            round_state.get(field) is not None
            for field in ("oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file")
        )
        available = (
            VALIDATOR.selected_reply_round_compares(
                task_dir, state, f"oa_{context['number']}_reply", errors
            )
            if citation_bound else dict(zip(expected_files, expected_hashes))
        )
    else:
        all_root = VALIDATOR.selected_root_all_compares(task_dir, state, errors, require_snapshot=True)
        available = {
            str(path.relative_to(task_dir)): digest
            for _compare, path, digest in all_root
        }
    if isinstance(actual_files, list) and isinstance(actual_hashes, list):
        for relative, digest in zip(actual_files, actual_hashes):
            VALIDATOR.require(
                isinstance(relative, str) and relative in available and digest == available.get(relative),
                f"{result_path}: compare trace contains an unselected or changed result",
                errors,
            )
    if route == "reuse_feature_compare_rerun_judge":
        VALIDATOR.require(result.get("claim_projection") == amendment.get("claim_projection"), f"{result_path}: claim_projection mismatch", errors)
    _validate_reply_judge_contract(
        task_dir,
        state,
        round_state,
        result,
        result_path,
        reads=reads,
        guard_reads=guard_reads,
        dependency_overrides=dependency_overrides,
    )
    if errors:
        raise CandidateError(_sanitize_error(errors[0]))


def _recheck_attempt_dir(context: dict[str, str], attempt_id: str) -> str:
    if context["recheck_kind"] == "compare":
        return f"attempts/reply_compare_oa_{context['number']}_{context['doc_id_fs']}/{attempt_id}"
    return f"attempts/{context['stage'].replace('-', '_')}_oa_{context['number']}/{attempt_id}"


def _draft_recheck_attempt_context(
    task_dir: Path,
    state: dict[str, Any],
    result_path: Path,
    candidate_key: str,
    attempt_id: str,
    result: dict[str, Any],
    context: dict[str, str],
    reads: list[_FileRead],
) -> dict[str, Any]:
    """Bind a recheck draft to its helper-registered running attempt."""
    context["attempt_id"] = attempt_id
    if result.get("task_key") != candidate_key or result.get("attempt_id") != attempt_id:
        raise CandidateError("recheck draft identity mismatch")
    task, attempt, attempt_index = _registered_attempt(
        state, candidate_key, attempt_id, context
    )
    if task.get("status") != "running" or task.get("selected_attempt") is not None:
        raise CandidateError("recheck draft task is not pending selection")
    if attempt.get("status") != "running":
        raise CandidateError("recheck draft attempt is not pending selection")

    expected_dir = _recheck_attempt_dir(context, attempt_id)
    expected_output = f"{expected_dir}/result.json"
    if attempt.get("attempt_dir") != expected_dir:
        raise CandidateError("recheck draft attempt_dir is not exact")
    if attempt.get("output_file") != expected_output:
        raise CandidateError("recheck draft output_file is not exact")
    attempt_dir = _resolve(task_dir, expected_dir, "recheck draft attempt_dir")
    output_path = _resolve(task_dir, expected_output, "recheck draft output_file")
    draft_path = attempt_dir / "result.preflight.json"
    if result_path != draft_path or result_path.is_symlink() or result_path == output_path:
        raise CandidateError("recheck draft must be the attempt-local result.preflight.json, not output_file")
    if not attempt_dir.is_dir() or attempt_dir.is_symlink():
        raise CandidateError("recheck draft attempt_dir is not a trusted directory")
    if output_path.exists():
        raise CandidateError("recheck draft output_file already exists")

    running = state.get("running_tasks")
    marker_indexes = [
        index for index, item in enumerate(running if isinstance(running, list) else [])
        if isinstance(item, dict)
        and item.get("task_key") == candidate_key
        and item.get("attempt_id") == attempt_id
    ]
    if len(marker_indexes) != 1:
        raise CandidateError("recheck draft running marker is missing or duplicated")
    marker = running[marker_indexes[0]]
    expected_marker = {
        "task_key": candidate_key,
        "agent": context["agent"],
        "attempt_id": attempt_id,
        "attempt_dir": expected_dir,
        "output_file": expected_output,
        "input_files": attempt.get("input_files"),
        "status": "running",
    }
    if any(marker.get(field) != value for field, value in expected_marker.items()):
        raise CandidateError("recheck draft running marker does not match attempt")

    input_files = attempt.get("input_files")
    if not isinstance(input_files, list) or not input_files or len(input_files) != len(set(input_files)) or any(
        not isinstance(relative, str) or not relative for relative in input_files
    ):
        raise CandidateError("recheck draft input_files must be a unique non-empty string array")
    for relative in input_files:
        path = _resolve(task_dir, relative, "recheck draft input_file")
        if path == output_path or path == draft_path:
            raise CandidateError("recheck draft input_files cannot contain its output")
        _read_file(path, "recheck draft input_file", reads=reads)
    return {
        "task": task,
        "attempt": attempt,
        "attempt_index": attempt_index,
        "attempt_dir": attempt_dir,
        "output_path": output_path,
        "input_files": list(input_files),
    }


def _draft_dependency_pointer(
    task_dir: Path,
    state: dict[str, Any],
    task_key: str,
    reads: list[_FileRead],
    *,
    current_key: str | None = None,
    current_context: dict[str, Any] | None = None,
    current_result: dict[str, Any] | None = None,
    current_path: Path | None = None,
) -> dict[str, Any]:
    """Return a selected formal recheck pointer; only the current draft is readable."""
    if task_key == current_key:
        if current_context is None or current_result is None or current_path is None:
            raise CandidateError("running recheck dependency is incomplete")
        return {
            "task_key": task_key,
            "attempt_id": current_context["attempt_id"],
            "result_file": str(current_path.relative_to(task_dir)),
            "result_sha256": next(
                read.digest for read in reads if read.path == current_path
            ),
            "result": current_result,
        }
    context = _context(task_key)
    if context.get("kind") != "recheck":
        raise CandidateError("recheck dependency task key is invalid")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict):
        raise CandidateError(f"recheck dependency {task_key} is not registered")
    selected = task.get("selected_attempt")
    if isinstance(selected, str) and task.get("status") == "completed":
        pointer = _selected_recheck_pointer(task_dir, state, task_key, reads=reads)
        path = _resolve(task_dir, pointer.get("result_file"), "selected recheck dependency result_file")
        result = _load_json(path, "selected recheck dependency result", reads=reads)
        pointer["result"] = result
        return pointer
    raise CandidateError(
        f"recheck dependency {task_key} must be completed with a selected attempt"
    )


def _recheck_draft_input_files(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    context: dict[str, str],
    reads: list[_FileRead],
    *,
    current_key: str,
    current_result: dict[str, Any],
    current_path: Path,
) -> list[str]:
    """Recompute the exact selected-input registration used by the start helper."""
    _amendment, task_info_path, _task_info_hash, _claims_hash = _recheck_metadata_inputs(
        task_dir, state, round_state, reads=reads
    )
    precheck_pointer = round_state.get("selected_reply_precheck")
    precheck_path = _resolve(
        task_dir,
        precheck_pointer.get("result_file") if isinstance(precheck_pointer, dict) else None,
        "selected precheck result_file",
    )
    kind = context["recheck_kind"]
    if kind == "feature":
        return [str(task_info_path.relative_to(task_dir))]

    if kind == "compare":
        feature = _draft_dependency_pointer(
            task_dir,
            state,
            f"reply-feature:oa_{context['number']}",
            reads,
            current_key=current_key,
            current_context=context,
            current_result=current_result,
            current_path=current_path,
        )
        fetches = _track_selected_fetch_fulltexts(
            task_dir, state, [context["doc_id"]], reads
        )
        fetched = fetches.get(context["doc_id"])
        if not isinstance(fetched, dict):
            raise CandidateError("reply-compare selected fetch fulltext is unavailable")
        return list(dict.fromkeys([
            str(task_info_path.relative_to(task_dir)),
            feature["result_file"],
            fetched["result_file"],
            fetched["file"],
        ]))

    route = _recheck_route(task_dir, round_state, reads=reads)
    doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
    feature_key = f"reply-feature:oa_{context['number']}"
    if route == "reuse_feature_compare_rerun_judge":
        amendment_pointer = round_state.get("selected_amendment_review")
        amendment_path = _resolve(
            task_dir,
            amendment_pointer.get("result_file") if isinstance(amendment_pointer, dict) else None,
            "selected amendment review result_file",
        )
        _feature, feature_path, _feature_hash = _track_selected_root_result(
            task_dir, state, "feature", "feature", reads, require_snapshot=True
        )
        root_compares = _track_selected_root_compares(
            task_dir, state, doc_ids, reads, require_snapshot=True
        )
        return list(dict.fromkeys([
            str(task_info_path.relative_to(task_dir)),
            str(amendment_path.relative_to(task_dir)),
            str(precheck_path.relative_to(task_dir)),
            str(feature_path.relative_to(task_dir)),
            *(str(path.relative_to(task_dir)) for _compare, path, _hash in root_compares),
        ]))

    feature = _draft_dependency_pointer(
        task_dir,
        state,
        feature_key,
        reads,
        current_key=current_key,
        current_context=context,
        current_result=current_result,
        current_path=current_path,
    )
    compares = [
        _draft_dependency_pointer(
            task_dir,
            state,
            f"reply-compare:oa_{context['number']}:{doc_id}",
            reads,
            current_key=current_key,
            current_context=context,
            current_result=current_result,
            current_path=current_path,
        )
        for doc_id in doc_ids
    ]
    return list(dict.fromkeys([
        str(task_info_path.relative_to(task_dir)),
        str(precheck_path.relative_to(task_dir)),
        feature["result_file"],
        *(pointer["result_file"] for pointer in compares),
    ]))


def _validate_reply_recheck_draft(
    task_dir: Path,
    state: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    result_path: Path,
    result: dict[str, Any],
) -> None:
    context = _context(candidate_key)
    if context.get("kind") != "recheck":
        raise CandidateError("recheck draft requires a reply-feature, reply-compare, or reply-judge task")
    reads: list[_FileRead] = []
    draft_read, _ = _read_file(result_path, "recheck attempt draft", reads=reads)
    _draft_context = _draft_recheck_attempt_context(
        task_dir, state, result_path, candidate_key, attempt_id, result, context, reads
    )
    round_state = _round_state(state, context["round_id"])
    route = _recheck_route(task_dir, round_state, reads=reads)
    if context["recheck_kind"] in {"feature", "compare"} and route != "rerun_feature_compare_judge":
        raise CandidateError("feature/compare draft requires rerun_feature_compare_judge route")

    dependency_overrides: dict[str, Any] | None = None
    if context["recheck_kind"] == "compare":
        feature = _draft_dependency_pointer(
            task_dir,
            state,
            f"reply-feature:oa_{context['number']}",
            reads,
            current_key=candidate_key,
            current_context=context,
            current_result=result,
            current_path=result_path,
        )
        dependency_overrides = {"feature": feature}
    elif context["recheck_kind"] == "judge" and route == "rerun_feature_compare_judge":
        doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
        feature = _draft_dependency_pointer(
            task_dir,
            state,
            f"reply-feature:oa_{context['number']}",
            reads,
            current_key=candidate_key,
            current_context=context,
            current_result=result,
            current_path=result_path,
        )
        compares = [
            _draft_dependency_pointer(
                task_dir,
                state,
                f"reply-compare:oa_{context['number']}:{doc_id}",
                reads,
                current_key=candidate_key,
                current_context=context,
                current_result=result,
                current_path=result_path,
            )
            for doc_id in doc_ids
        ]
        dependency_overrides = {"feature": feature, "compares": compares}

    expected_inputs = _recheck_draft_input_files(
        task_dir,
        state,
        round_state,
        context,
        reads,
        current_key=candidate_key,
        current_result=result,
        current_path=result_path,
    )
    if _draft_context["input_files"] != expected_inputs:
        raise CandidateError("recheck draft input_files are not the selected authoritative registration")
    _validate_reply_recheck_payload(
        task_dir,
        state,
        round_state,
        context,
        result,
        result_path,
        reads=reads,
        dependency_overrides=dependency_overrides,
    )


def validate_reply_recheck_attempt_draft(
    task_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
) -> list[str]:
    """Read-only validation of one running Reply Feature/Compare/Judge draft."""
    task_dir = Path(task_dir).resolve()
    result_path = _absolute_lexical_path(task_dir, Path(result_path))
    errors: list[str] = []
    try:
        if not result_path.is_relative_to(task_dir):
            raise CandidateError("recheck draft must stay inside the task workspace")
        _context(task_key)
        state_path, state = _read_state(task_dir, recover=False)
        del state_path
        result = _load_json(result_path, "recheck attempt draft")
        _validate_reply_recheck_draft(
            task_dir, state, task_key, attempt_id, result_path, result
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError, CandidateError) as exc:
        errors.append(f"{result_path}: {exc}")
    return errors


def _selected_recheck_pointer(
    task_dir: Path,
    state: dict[str, Any],
    task_key: str,
    *,
    reads: list[_FileRead] | None = None,
) -> dict[str, Any]:
    context = _context(task_key)
    if context["kind"] != "recheck":
        raise CandidateError("selected recheck task key is invalid")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != context["agent"]:
        raise CandidateError("selected recheck task is not registered")
    if task.get("reply_round_id") != context["round_id"]:
        raise CandidateError("selected recheck task has another reply round")
    attempt_id = task.get("selected_attempt")
    attempts = task.get("attempts")
    _attempt_index, attempt = _unique_attempt(attempts, attempt_id, f"selected recheck task {task_key}")
    if (
        not isinstance(attempt_id, str)
        or not isinstance(attempt, dict)
        or task.get("status") != "completed"
        or attempt.get("status") not in {"completed", "late_completed"}
    ):
        raise CandidateError("selected recheck task is not completed")
    output_path, _ = _exact_attempt_paths(
        task_dir, attempt, context, attempt_id, outcome=None, strict_reply=True
    )
    result_read, _ = _read_file(
        output_path, "selected recheck result", parse_json=True, reads=reads
    )
    result_sha256 = _require_stored_hash(attempt, result_read.digest)
    return {
        "task_key": task_key,
        "attempt_id": attempt_id,
        "result_file": attempt["output_file"],
        "result_sha256": result_sha256,
        "result_snapshot_file": attempt.get("result_snapshot_file"),
    }


def _full_recheck_pointer(
    task_dir: Path,
    state: dict[str, Any],
    candidate_key: str,
    candidate_pointer: dict[str, Any],
    *,
    reads: list[_FileRead] | None = None,
) -> dict[str, Any]:
    context = _context(candidate_key)
    if context.get("recheck_kind") != "judge":
        raise CandidateError("full evidence recheck selection requires judge candidate")
    doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
    notice_round = context["number"]
    feature_key = f"reply-feature:oa_{notice_round}"
    feature = (
        candidate_pointer
        if candidate_key == feature_key
        else _selected_recheck_pointer(task_dir, state, feature_key, reads=reads)
    )
    compares = []
    for doc_id in doc_ids:
        compare_key = f"reply-compare:oa_{notice_round}:{doc_id}"
        compares.append(
            candidate_pointer if candidate_key == compare_key
            else _selected_recheck_pointer(task_dir, state, compare_key, reads=reads)
        )
    return {
        "mode": "full",
        "existing_doc_ids": doc_ids,
        "feature": feature,
        "compares": compares,
        "judge": candidate_pointer,
    }


def _judge_recheck_pointer(
    task_dir: Path,
    state: dict[str, Any],
    round_state: dict[str, Any],
    candidate_key: str,
    judge_pointer: dict[str, Any],
    *,
    reads: list[_FileRead] | None = None,
) -> dict[str, Any]:
    """Build the first selected pointer for either recheck route."""
    if round_state.get("selected_evidence_recheck") is not None:
        raise CandidateError("evidence recheck is already selected")
    route = _recheck_route(task_dir, round_state, reads=reads)
    if route == "reuse_feature_compare_rerun_judge":
        doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
        return {
            "mode": "judge_only",
            "existing_doc_ids": doc_ids,
            "judge": judge_pointer,
        }
    return _full_recheck_pointer(task_dir, state, candidate_key, judge_pointer, reads=reads)


def _copy_precheck_binding(pointer: dict[str, Any], result: dict[str, Any], *, include_path: bool) -> None:
    fields = ("basis_ids", "precheck_file", "precheck_sha256") if include_path else ("basis_ids",)
    for field in fields:
        value = result.get(field)
        if field == "basis_ids":
            if not isinstance(value, list):
                raise CandidateError("candidate basis_ids are missing")
        elif not isinstance(value, str) or not value:
            raise CandidateError(f"candidate {field} is missing")
        pointer[field] = value


def _sanitize_error(value: str) -> str:
    value = re.sub(r'(argument_summary|text|full_text)\s*[:：]\s*"[^"]{20,}"', r'\1: "[REDACTED]"', value)
    return re.sub(r'(argument_summary|text|full_text)\s*[:：]\s*.{20,}', r'\1: [REDACTED]', value)


def _contains_state_value(value: object, target: str) -> bool:
    if isinstance(value, dict):
        return any(_contains_state_value(child, target) for child in value.values())
    if isinstance(value, list):
        return any(_contains_state_value(child, target) for child in value)
    return value == target


def _cleanup_created_snapshots(
    selection: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    task_dir: Path | None = None,
) -> list[str]:
    snapshots = selection.get("created_snapshots", ())
    if not snapshots:
        return []
    task_dir = task_dir or selection.get("task_dir")
    if not isinstance(task_dir, Path):
        return ["selection snapshot cleanup could not identify task workspace"]

    def cleanup_with_state(current_state: object) -> list[str]:
        if not isinstance(current_state, dict):
            return ["selection snapshot cleanup deferred because workflow state is not an object"]
        errors: list[str] = []
        for snapshot in selection.get("created_snapshots", ()):
            try:
                relative = str(snapshot.relative_to(task_dir))
            except ValueError:
                errors.append("selection snapshot cleanup refused an out-of-workspace path")
                continue
            if _contains_state_value(current_state, relative):
                errors.append("selection snapshot cleanup retained an authoritative reference")
                continue
            try:
                SECURITY.unlink_path(snapshot, "selection snapshot")
            except (OSError, SECURITY.SecurityError) as exc:
                errors.append(f"selection snapshot cleanup failed: {exc}")
        return errors

    if state is None:
        try:
            def cleanup_payload(payload: bytes, _mode: int) -> list[str]:
                try:
                    current_state = json.loads(payload.decode("utf-8"))
                except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
                    return [f"selection snapshot cleanup deferred until workflow state recovery: {exc}"]
                return cleanup_with_state(current_state)

            return UPDATER.with_recovered_state(
                task_dir / "workflow_state.json", cleanup_payload
            )
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            return [f"selection snapshot cleanup deferred until workflow state recovery: {exc}"]
    return cleanup_with_state(state)


def evaluate_candidate(
    task_dir: Path,
    state: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
    *,
    materialize_snapshots: bool = True,
) -> dict[str, Any]:
    """Return a validated selected-state projection without mutating ``state``."""
    context = _context(candidate_key)
    task, attempt, attempt_index = _registered_attempt(state, candidate_key, attempt_id, context)
    round_state = _round_state(state, context["round_id"])
    if attempt.get("status") not in {"running", "completed", "late_completed"}:
        raise CandidateError("candidate attempt is not completed or pending")

    reads: list[_FileRead] = []
    _track_selected_round_dependencies(task_dir, state, round_state, reads)
    if context["kind"] == "recheck" and context["recheck_kind"] == "judge":
        _validate_reply_judge_registration(
            task_dir,
            state,
            round_state,
            task,
            attempt,
            candidate_key,
            attempt_id,
            context,
            reads,
        )
    snapshot_guard_reads = _guard_existing_round_snapshots(task_dir, round_state, reads)
    reply_outcome = (
        _reply_outcome(task_dir, round_state, reads=reads)
        if context["agent"] == "reply" else None
    )
    output_path, delivery_path = _exact_attempt_paths(
        task_dir,
        attempt,
        context,
        attempt_id,
        outcome=reply_outcome,
        strict_reply=True,
    )
    output_read, output_value = _read_file(
        output_path,
        "candidate output" if context["agent"] == "reply" else "candidate result",
        parse_json=context["agent"] != "reply",
        reads=reads,
    )
    artifact_read: _FileRead | None = None
    result_sha256 = _require_stored_hash(attempt, output_read.digest)
    if delivery_path is not None:
        delivery_read, _ = _read_file(delivery_path, "delivery file", reads=reads)
        if delivery_read.digest != result_sha256:
            raise CandidateError("attempt-local and delivery hash mismatch")

    candidate_result: dict[str, Any] | None = None
    if context["agent"] != "reply":
        assert output_value is not None
        candidate_result = output_value
        if candidate_result.get("task_key") != candidate_key or candidate_result.get("attempt_id") != attempt_id:
            raise CandidateError("candidate result identity mismatch")
        if context["kind"] == "recheck" and context["recheck_kind"] == "judge":
            doc_ids = _recheck_doc_ids(task_dir, state, reads=reads)
            _track_recheck_dependencies(task_dir, state, doc_ids, reads)
        if context["kind"] == "case_document":
            manifest_errors: list[str] = []
            with _validator_read_overrides({"file_reads": reads}):
                manifest, _hashes = VALIDATOR.validate_manifest(
                    task_dir, context["round_id"], round_state, manifest_errors
                )
            roles = {
                entry.get("role")
                for entry in (manifest.get("inputs", []) if isinstance(manifest, dict) else [])
                if isinstance(entry, dict)
            }
            if manifest_errors or context["role"] not in roles:
                raise CandidateError("case-document role is not in the input manifest")
            fetch_errors = VALIDATOR.FETCH_VALIDATOR.validate_result(
                candidate_result,
                "case_document",
                candidate_key,
                attempt_id,
                candidate_result.get("file_path") if isinstance(candidate_result.get("file_path"), str) else None,
                task_dir,
                output_path,
                registered_attempt=attempt,
            )
            if fetch_errors:
                raise CandidateError(_sanitize_error(fetch_errors[0]))
            if candidate_result.get("status") != "success" or candidate_result.get("case_document_role") != context["role"]:
                raise CandidateError("case-document candidate is not a successful role-bound result")
            artifact_path = _resolve(task_dir, candidate_result.get("file_path"), "case-document artifact")
            artifact_read, _ = _read_file(artifact_path, "case-document artifact", reads=reads)
        elif context["kind"] == "recheck" and context["recheck_kind"] in {"feature", "compare"}:
            route = _recheck_route(task_dir, round_state, reads=reads)
            if route != "rerun_feature_compare_judge":
                raise CandidateError("feature/compare selection requires rerun_feature_compare_judge route")
            if context["recheck_kind"] == "compare":
                _selected_recheck_pointer(
                    task_dir, state, f"reply-feature:oa_{context['number']}", reads=reads
                )
            _validate_reply_recheck_payload(
                task_dir, state, round_state, context, candidate_result, output_path,
                reads=reads, guard_reads=snapshot_guard_reads,
            )
        elif context["kind"] == "recheck" and context["recheck_kind"] == "judge":
            _validate_reply_recheck_payload(
                task_dir, state, round_state, context, candidate_result, output_path,
                reads=reads, guard_reads=snapshot_guard_reads,
            )

    pointer: dict[str, Any] = {
        "task_key": candidate_key,
        "attempt_id": attempt_id,
        "result_sha256": result_sha256,
    }
    if context["agent"] == "reply":
        assert delivery_path is not None
        pointer["output_file"] = attempt["delivery_file"]
        pointer["attempt_output_file"] = attempt["output_file"]
    else:
        pointer["result_file"] = attempt["output_file"]
    if context["kind"] == "case_document":
        assert candidate_result is not None and artifact_read is not None
        pointer["file_path"] = candidate_result["file_path"]
        pointer["file_sha256"] = artifact_read.digest

    if context["kind"] == "recheck" and context["recheck_kind"] == "judge":
        assert candidate_result is not None
        _copy_precheck_binding(pointer, candidate_result, include_path=True)
        pointer = _judge_recheck_pointer(
            task_dir, state, round_state, candidate_key, pointer, reads=reads
        )

    if context["kind"] == "case_document":
        round_status = round_state.get("status")
        if round_status != "input_ready":
            raise CandidateError("case-document selection requires input_ready round")
    elif context["agent"] == "amendment-review":
        assert candidate_result is not None
        _validate_anchor(task_dir, attempt, candidate_result, context, attempt_id, reads)
        pointer["claim_anchor_file"] = candidate_result["claim_anchor_file"]
        pointer["claim_anchor_sha256"] = candidate_result["claim_anchor_sha256"]
        gate = candidate_result.get("gate")
        gate_status = gate.get("status") if isinstance(gate, dict) else None
        status_by_gate = {
            "proceed": "amendment_reviewed",
            "draft_only": "amendment_reviewed",
            "rerun_existing_evidence": "amendment_reviewed",
            "blocked_input": "blocked",
            "blocked_full_review": "awaiting_full_review",
        }
        if gate_status not in status_by_gate:
            raise CandidateError("amendment gate.status is invalid")
        round_status = status_by_gate[gate_status]
    elif context["pointer_field"] == "selected_reply_precheck":
        assert candidate_result is not None
        route = candidate_result.get("route")
        if route not in VALIDATOR.PRECHECK_ROUTES:
            raise CandidateError("reply-review precheck route is invalid")
        _copy_precheck_binding(pointer, candidate_result, include_path=False)
        round_status = "awaiting_full_review" if route == "full_review_required" else "reply_prechecked"
    elif context["agent"] == "reply-review":
        assert candidate_result is not None
        review_outcome = candidate_result.get("outcome")
        if review_outcome not in VALIDATOR.OUTCOMES:
            raise CandidateError("reply-review outcome is invalid")
        if round_state.get("selected_reply_precheck") is not None:
            _copy_precheck_binding(pointer, candidate_result, include_path=True)
        round_status = "awaiting_full_review" if review_outcome == "unassessable" else "reply_reviewed"
    elif context["kind"] == "recheck":
        round_status = round_state.get("status")
    else:
        if reply_outcome not in {"negative", "mixed", "overcome"}:
            raise CandidateError("reply candidate has invalid outcome")
        round_status = "drafted" if reply_outcome == "mixed" else "completed"

    synthetic = _deep_copy(state)
    synthetic_task = synthetic["tasks"][candidate_key]
    synthetic_attempt = synthetic_task["attempts"][attempt_index]
    synthetic_task["selected_attempt"] = attempt_id
    synthetic_task["status"] = "completed"
    synthetic_attempt["status"] = "completed"
    synthetic["running_tasks"] = [
        item for item in synthetic.get("running_tasks", [])
        if not (
            isinstance(item, dict)
            and item.get("task_key") == candidate_key
            and item.get("attempt_id") == attempt_id
        )
    ]
    synthetic_round = synthetic["reply_rounds"][context["round_id"]]
    if context["kind"] == "case_document":
        selected = synthetic_round.get("selected_case_documents")
        if selected is None:
            selected = {}
        if not isinstance(selected, dict):
            raise CandidateError("selected case-document pointers are invalid")
        selected[context["role"]] = pointer
        synthetic_round["selected_case_documents"] = selected
    elif context["kind"] == "recheck" and context["recheck_kind"] == "judge":
        synthetic_round["selected_evidence_recheck"] = pointer
    elif context["kind"] != "recheck":
        synthetic_round[context["pointer_field"]] = pointer
    if context["pointer_field"] == "selected_amendment_review":
        synthetic_round.pop("selected_reply_precheck", None)
        synthetic_round.pop("selected_reply_review", None)
        synthetic_round.pop("selected_reply", None)
    elif context["pointer_field"] == "selected_reply_precheck":
        synthetic_round.pop("selected_reply_review", None)
        synthetic_round.pop("selected_reply", None)
    elif context["pointer_field"] == "selected_reply_review":
        synthetic_round.pop("selected_reply", None)
    if context["kind"] != "recheck":
        synthetic_round["status"] = round_status
    selection = {
        "task_dir": task_dir,
        "context": context,
        "task": task,
        "attempt": attempt,
        "attempt_index": attempt_index,
        "round_state": round_state,
        "pointer": pointer,
        "round_status": round_status,
        "synthetic_state": synthetic,
        "file_reads": reads,
        "snapshot_guard_reads": snapshot_guard_reads,
    }
    try:
        _bind_snapshot_fields(task_dir, selection, materialize=materialize_snapshots)
        _bind_round_snapshot_fields(selection)
        _validate_round_candidate(task_dir, selection["synthetic_state"], selection)
    except Exception as exc:
        cleanup_errors = _cleanup_created_snapshots(selection, state=state)
        if cleanup_errors:
            raise CandidateError(f"{exc}; {'; '.join(cleanup_errors)}") from exc
        raise
    return selection


def _selection_operations(
    state: dict[str, Any],
    selection: dict[str, Any],
    candidate_key: str,
    attempt_id: str,
) -> list[dict[str, Any]]:
    _verify_file_reads(
        selection.get("file_reads", ()),
        selection.get("snapshot_guard_reads", ()),
        selection.get("snapshot_reads", ()),
    )
    task_dir = selection.get("task_dir")
    if not isinstance(task_dir, Path):
        raise CandidateError("selection task directory is missing")
    if "snapshot_bindings" not in selection:
        try:
            _bind_snapshot_fields(task_dir, selection)
            _bind_round_snapshot_fields(selection)
        except SECURITY.SecurityError as exc:
            raise CandidateError(str(exc)) from exc
    context = selection["context"]
    task, attempt, attempt_index = _registered_attempt(state, candidate_key, attempt_id, context)
    round_state = _round_state(state, context["round_id"])
    if context["kind"] == "recheck" and context["recheck_kind"] == "judge":
        _validate_reply_judge_registration(
            task_dir,
            state,
            round_state,
            task,
            attempt,
            candidate_key,
            attempt_id,
            context,
            selection.get("file_reads", []),
        )
    marker_index = _pending_marker_index(state, task, attempt, candidate_key, attempt_id, context)
    _require_pending_round(round_state, context)
    token = _json_pointer_token(candidate_key)
    round_token = _json_pointer_token(context["round_id"])
    pointer_field = context["pointer_field"]
    operations = [
        {"op": "replace", "path": f"/tasks/{token}/attempts/{attempt_index}/status", "value": "completed"},
        {"op": "add", "path": f"/tasks/{token}/selected_attempt", "value": attempt_id},
        {"op": "replace", "path": f"/tasks/{token}/status", "value": "completed"},
        {"op": "remove", "path": f"/running_tasks/{marker_index}"},
    ]
    if context["kind"] == "recheck" and context["recheck_kind"] in {"feature", "compare"}:
        bindings = selection.get("snapshot_bindings")
        output_file = attempt.get("output_file")
        snapshot = bindings.get(task_dir / output_file) if isinstance(bindings, dict) and isinstance(output_file, str) else None
        if not isinstance(snapshot, Path):
            raise CandidateError("selected reply recheck result snapshot is missing")
        synthetic = selection.get("synthetic_state")
        if isinstance(synthetic, dict):
            synthetic_task = synthetic.get("tasks", {}).get(candidate_key)
            synthetic_attempts = synthetic_task.get("attempts") if isinstance(synthetic_task, dict) else None
            if isinstance(synthetic_attempts, list) and 0 <= attempt_index < len(synthetic_attempts):
                synthetic_attempts[attempt_index]["result_snapshot_file"] = str(snapshot.relative_to(task_dir))
        operations.append({
            "op": "add",
            "path": f"/tasks/{token}/attempts/{attempt_index}/result_snapshot_file",
            "value": str(snapshot.relative_to(task_dir)),
        })
    operations.extend(selection.get("snapshot_operations", ()))
    if context["kind"] == "case_document":
        if round_state.get("selected_case_documents") is None:
            operations.append({
                "op": "add",
                "path": f"/reply_rounds/{round_token}/selected_case_documents",
                "value": {context["role"]: selection["pointer"]},
            })
        else:
            operations.append({
                "op": "add",
                "path": f"/reply_rounds/{round_token}/selected_case_documents/{_json_pointer_token(context['role'])}",
                "value": selection["pointer"],
            })
    elif context["kind"] == "recheck" and context["recheck_kind"] == "judge":
        operations.append({
            "op": "add",
            "path": f"/reply_rounds/{round_token}/selected_evidence_recheck",
            "value": selection["pointer"],
        })
    elif context["kind"] != "recheck":
        operations.extend([
            {"op": "add", "path": f"/reply_rounds/{round_token}/{pointer_field}", "value": selection["pointer"]},
            {"op": "replace", "path": f"/reply_rounds/{round_token}/status", "value": selection["round_status"]},
        ])
    trial = _deep_copy(state)
    UPDATER.apply_operations(trial, operations)
    if trial != selection["synthetic_state"]:
        raise CandidateError("atomic selection projection mismatch")
    return operations


def _read_state(task_dir: Path, *, recover: bool) -> tuple[Path, dict[str, Any]]:
    state_path = task_dir / "workflow_state.json"
    try:
        payload, _mode = (
            UPDATER.read_recovered_state(state_path)
            if recover else UPDATER.read_state_readonly(state_path)
        )
        state = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise CandidateError(f"cannot read workflow_state.json: {exc}") from exc
    if not isinstance(state, dict):
        raise CandidateError("workflow_state.json root is not an object")
    return state_path, state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, type=Path, help="absolute workspace root")
    parser.add_argument("--candidate-task-key")
    parser.add_argument("--candidate-attempt-id")
    parser.add_argument(
        "--recheck-attempt-draft",
        "--recheck-draft",
        "--reply-recheck-attempt-draft",
        type=Path,
        dest="recheck_attempt_draft",
        help="read-only preflight of a running Reply Feature/Compare/Judge draft",
    )
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--apply", "--select", dest="apply", action="store_true")
    args = parser.parse_args()
    task_dir = args.task.resolve()
    selected: dict[str, Any] = {}
    try:
        if args.recheck_attempt_draft is not None:
            if args.apply:
                raise CandidateError("recheck attempt draft cannot be used with --apply")
            if not args.candidate_task_key or not args.candidate_attempt_id:
                raise CandidateError("recheck attempt draft requires --candidate-task-key and --candidate-attempt-id")
            errors = validate_reply_recheck_attempt_draft(
                task_dir,
                args.recheck_attempt_draft,
                args.candidate_task_key,
                args.candidate_attempt_id,
            )
            if errors:
                for error in errors:
                    print(f"CANDIDATE GATE: {error}")
                return 1
            print("recheck attempt draft: OK")
            return 0
        if not args.candidate_task_key or not args.candidate_attempt_id:
            raise CandidateError("--candidate-task-key and --candidate-attempt-id are required")
        state_path, state = _read_state(task_dir, recover=args.apply)
        if not args.apply:
            selection = evaluate_candidate(
                task_dir,
                state,
                args.candidate_task_key,
                args.candidate_attempt_id,
                materialize_snapshots=False,
            )
            try:
                print("candidate gate: OK")
                return 0
            finally:
                _cleanup_created_snapshots(selection, state=state)
        if args.expected_revision is None:
            raise CandidateError("--apply requires --expected-revision")

        def build_operations(locked_state: dict[str, Any]) -> object:
            selection = evaluate_candidate(
                task_dir,
                locked_state,
                args.candidate_task_key,
                args.candidate_attempt_id,
            )
            selected.update(selection)
            selected["_selection"] = selection
            try:
                return _selection_operations(
                    locked_state, selection, args.candidate_task_key, args.candidate_attempt_id
                )
            finally:
                selected.update(selection)

        def verify_before_replace() -> None:
            _verify_file_reads(
                selected.get("file_reads", ()),
                selected.get("snapshot_guard_reads", ()),
                selected.get("snapshot_reads", ()),
            )

        revision = UPDATER.update_state_checked(
            state_path,
            args.expected_revision,
            build_operations,
            before_replace=verify_before_replace,
            after_replace=verify_before_replace,
        )
    except (OSError, ValueError, json.JSONDecodeError, CandidateError) as exc:
        cleanup_errors = _cleanup_created_snapshots(selected, task_dir=task_dir)
        message = _sanitize_error(str(exc))
        if cleanup_errors:
            message += "; " + "; ".join(cleanup_errors)
        return _fail(message)
    context = selected["context"]
    print(
        "candidate selection: OK "
        f"stage={context['agent']} round_status={selected['round_status']} revision={revision}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
