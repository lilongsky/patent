#!/usr/bin/env python3
"""Register one immutable single-document Fetch attempt before dispatch.

The coordinator supplies the document classification and its exact source
pointer.  This helper derives the Fetch namespace and attempt-local paths,
creates the attempt directory, and commits the task, attempt, and running
marker in one state transaction.  It never scans a directory, resolves a
publication from a filename, calls a provider, or reads a substitute source.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = (ROOT / "workspace").resolve()
UPDATER_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_attempt_workflow_state", ROOT / "scripts" / "update_workflow_state.py"
)
assert UPDATER_SPEC and UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(UPDATER_SPEC)
UPDATER_SPEC.loader.exec_module(UPDATER)
SECURITY_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_attempt_security", ROOT / "scripts" / "reply_security.py"
)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)
_REPLY_SPEC = importlib.util.spec_from_file_location(
    "start_fetch_reply_context", ROOT / "scripts" / "reply_fetch_context.py"
)
assert _REPLY_SPEC and _REPLY_SPEC.loader
REPLY_CONTEXT = importlib.util.module_from_spec(_REPLY_SPEC)
_REPLY_SPEC.loader.exec_module(REPLY_CONTEXT)


ATTEMPT_RE = re.compile(r"^attempt_(\d{3})$")
PUBLICATION_RE = re.compile(r"^[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?$")
SUPPORT_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
STAGED_PATENT_PDF_RE = re.compile(r"^manual_inputs/patent_pdf/([0-9a-f]{64})\.pdf$")
STAGED_SUPPORT_RE = re.compile(
    r"^manual_inputs/review_support_document/([0-9a-f]{64})\.[a-z0-9]{1,10}$"
)
FETCH_MODES = frozenset({
    "target_patent", "comparative_docs", "review_support_document",
    "candidate_document", "material_normalization",
})
FETCH_INPUT_ORIGINS = frozenset({"screen_selected", "user_publication_id", "user_local_pdf"})
TERMINAL_ATTEMPT_STATUSES = frozenset({"failed", "interrupted", "completed", "late_completed", "superseded"})
STABLE_TASK_FIELDS = frozenset({
    "mode", "publication_number", "doc_id", "doc_type", "support_doc_id",
    "fetch_contract_version", "identity_kind", "candidate_id", "source_candidate_id",
    "source_material_id", "source", "purpose",
    "reply_round_id",
})
V7_PURPOSES = frozenset({"document_review", "novelty_search", "gap_search", "common_knowledge_evidence"})
V7_PROVENANCE = frozenset({"user", "material_citation", "retrieval"})
V7_DOC_TYPES = frozenset({"patent", "paper", "external"})
V7_IDENTITY_KINDS = frozenset({
    "publication_number", "doi", "url", "title", "identifier",
    "citation_text", "repository_slug", "url_resolution",
})
V7_EXECUTOR_MODES = frozenset({"specialist", "coordinator"})
EXECUTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
V7_DOI_RE = re.compile(r"^10\.\d{4,9}/[^\s<>\"'{}|\\^`]+$", re.IGNORECASE)
V7_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)


class FetchStartError(ValueError):
    """The requested Fetch registration is invalid or conflicts with state."""


def _clean(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FetchStartError(f"{label} must be a non-empty string")
    if "\x00" in value or any(ord(char) < 32 for char in value):
        raise FetchStartError(f"{label} contains a control character")
    return value.strip()


def _normalise_publication(value: object, label: str = "publication_number") -> str:
    raw = _clean(value, label)
    normalized = re.sub(r"[\s.\-]+", "", raw.upper())
    if PUBLICATION_RE.fullmatch(normalized) is None:
        raise FetchStartError(f"{label} is not a canonical publication number")
    return normalized


def _normalise_attempt_id(value: object) -> str:
    attempt_id = _clean(value, "attempt_id")
    if ATTEMPT_RE.fullmatch(attempt_id) is None:
        raise FetchStartError("attempt_id must match attempt_NNN")
    return attempt_id


def _token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _state_path(value: Path) -> Path:
    path = Path(value)
    if (
        not path.is_absolute()
        or path.name != "workflow_state.json"
        or path.is_symlink()
        or any(part in {".", ".."} for part in path.parts)
    ):
        raise FetchStartError("state must be an absolute non-symlink workflow_state.json")
    # Case roots are checkout-local.  The caller may supply external files as
    # explicit imported inputs, but a state path outside this checkout's
    # ``workspace/<case>`` would recreate the directory-mixing bug this
    # bootstrap is meant to prevent.  Do this before recovery reads, since a
    # recovery read can create a journal or repair an interrupted replacement.
    if WORKSPACE.is_symlink() or not WORKSPACE.is_dir():
        raise FetchStartError("checkout workspace directory is missing or unsafe")
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise FetchStartError("state parent must be a regular case directory")
    try:
        workspace = WORKSPACE.resolve(strict=True)
        case_root = path.parent.resolve(strict=True)
    except OSError as exc:
        raise FetchStartError("state parent is unreadable") from exc
    if case_root.parent != workspace:
        raise FetchStartError("state must be below this checkout workspace/<case>")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise FetchStartError("workflow state is unreadable") from exc
    if resolved.parent != path.parent.resolve(strict=True):
        raise FetchStartError("state must resolve inside its case directory")
    try:
        payload, _mode = UPDATER.read_recovered_state(resolved)
        state = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise FetchStartError(f"state is unreadable: {exc}") from exc
    if not isinstance(state, dict):
        raise FetchStartError("workflow state must be an object")
    return resolved


def _relative_path(root: Path, value: object, label: str) -> tuple[str, Path]:
    relative = _clean(value, label)
    path = Path(relative)
    if path.is_absolute() or "\\" in relative or any(part in {"", ".", ".."} for part in path.parts):
        raise FetchStartError(f"{label} must be a safe case-relative path")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise FetchStartError(f"{label} contains an untrusted symlink")
    resolved = (root / path).resolve(strict=False)
    try:
        resolved.relative_to(root.resolve(strict=True))
    except ValueError as exc:
        raise FetchStartError(f"{label} escapes workspace_root") from exc
    return relative, resolved


def _regular_file(root: Path, relative: str, label: str) -> Path:
    _relative, path = _relative_path(root, relative, label)
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise FetchStartError(f"{label} does not exist") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise FetchStartError(f"{label} must be a unique regular file")
    return path


def _sha256(path: Path, label: str) -> str:
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise FetchStartError(f"{label} must be a unique regular file")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        after = path.stat()
    except OSError as exc:
        raise FetchStartError(f"{label} is unreadable") from exc
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_nlink) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink
    ):
        raise FetchStartError(f"{label} changed while reading")
    return digest


def _staged_source(root: Path, relative: object, *, kind: str, expected_sha: str | None = None) -> tuple[str, Path, str]:
    path_relative, path = _relative_path(root, relative, "source_path")
    pattern = STAGED_PATENT_PDF_RE if kind == "patent_pdf" else STAGED_SUPPORT_RE
    match = pattern.fullmatch(path_relative)
    if match is None:
        raise FetchStartError(
            "source_path must be the exact content-addressed staged path returned by prepare_manual_input"
        )
    _regular_file(root, path_relative, "source_path")
    actual = _sha256(path, "source_path")
    declared = expected_sha if expected_sha is not None else match.group(1)
    if SHA256_RE.fullmatch(declared) is None:
        raise FetchStartError("source_sha256 must be a SHA-256")
    if actual != declared or actual != match.group(1):
        raise FetchStartError("source_path SHA-256 does not match its content-addressed name")
    if kind == "patent_pdf":
        try:
            if path.read_bytes()[:5] != b"%PDF-":
                raise FetchStartError("local_pdf_path must contain a real PDF")
        except OSError as exc:
            raise FetchStartError("local_pdf_path is unreadable") from exc
    return path_relative, path, actual


def _task_info_identity(root: Path) -> str:
    path = _regular_file(root, "task_info.json", "task_info.json")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FetchStartError("comparative Fetch requires readable task_info.json") from exc
    if not isinstance(payload, dict):
        raise FetchStartError("task_info.json must be a JSON object")
    return _normalise_publication(payload.get("publication_number"), "task_info.json publication_number")


def _next_attempt_id(task: object) -> str:
    if task is None:
        return "attempt_001"
    if not isinstance(task, dict):
        raise FetchStartError("existing Fetch task is invalid")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise FetchStartError("existing Fetch task has no attempts array")
    numbers: list[int] = []
    for item in attempts:
        value = item.get("attempt_id") if isinstance(item, dict) else None
        match = ATTEMPT_RE.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise FetchStartError("existing Fetch task has an invalid attempt_id")
        numbers.append(int(match.group(1)))
    next_number = max(numbers) + 1
    if next_number > 999:
        raise FetchStartError("Fetch task has no safe next attempt_id")
    return f"attempt_{next_number:03d}"


def _validate_existing_task(task: object, metadata: dict[str, Any], attempt_id: str) -> None:
    if not isinstance(task, dict):
        raise FetchStartError("existing Fetch task is invalid")
    if task.get("agent") != "fetch":
        raise FetchStartError("task key is already owned by another agent")
    if task.get("selected_attempt") is not None or task.get("status") not in {"failed", "interrupted"}:
        raise FetchStartError("Fetch task is already running, selected, or not restartable")
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts or any(
        not isinstance(item, dict) or item.get("status") not in TERMINAL_ATTEMPT_STATUSES for item in attempts
    ):
        raise FetchStartError("existing Fetch task has an unreconciled attempt")
    if _next_attempt_id(task) != attempt_id:
        raise FetchStartError(f"attempt_id must be next safe id {_next_attempt_id(task)}")
    for field, value in metadata.items():
        if field not in STABLE_TASK_FIELDS:
            continue
        if field in task and task.get(field) != value:
            raise FetchStartError(f"Fetch task {field} is immutable")
    if any(field in metadata and field in STABLE_TASK_FIELDS and field not in task for field in metadata):
        raise FetchStartError("existing Fetch task lacks immutable source registration")


def _stable_task_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Keep only identity fields on the logical task.

    Source origin and source pointers belong to each immutable attempt.  This
    lets an explicitly registered retry move from a failed local PDF to a new
    online publication attempt without making historical task-level metadata
    disagree with the new attempt.
    """
    return {field: metadata[field] for field in STABLE_TASK_FIELDS if field in metadata}


def _validate_target_pointer(state: dict[str, Any], publication: str) -> None:
    pointer = state.get("target_patent")
    if not isinstance(pointer, dict):
        raise FetchStartError("target_patent pointer is missing")
    declared = pointer.get("publication_number")
    if declared is None:
        raise FetchStartError("target_patent publication_number is missing")
    if _normalise_publication(declared, "state target_patent publication_number") != publication:
        raise FetchStartError("target publication_number does not match state target_patent")
    if any(pointer.get(field) is not None for field in ("selected_f_attempt", "selected_result_file", "selected_fulltext_file")):
        raise FetchStartError("target_patent already has a selected Fetch attempt")
    tasks = state.get("tasks")
    target_task = tasks.get("target_patent") if isinstance(tasks, dict) else None
    if isinstance(target_task, dict) and target_task.get("selected_attempt") is not None:
        raise FetchStartError("target_patent task already has a selected Fetch attempt")


def _candidate_document_metadata(
    root: Path,
    state: dict[str, Any],
    *,
    fetch_contract_version: int | None,
    executor: dict[str, Any] | None,
    provenance: str | None,
    source_material_id: str | None,
    source_candidate_id: str | None,
    source_round_id: str | None,
    purpose: str | None,
    doc_type: str | None,
    doc_id: str | None,
    identity_kind: str | None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Validate and freeze one v7 candidate Fetch dispatch envelope."""
    if fetch_contract_version != 7:
        raise FetchStartError("candidate_document requires fetch_contract_version=7")
    if not isinstance(executor, dict) or executor.get("mode") not in V7_EXECUTOR_MODES:
        raise FetchStartError("v7 Fetch requires executor.mode specialist or coordinator")
    execution_id = executor.get("execution_id")
    if not isinstance(execution_id, str) or EXECUTION_ID_RE.fullmatch(execution_id) is None:
        raise FetchStartError("v7 Fetch requires a safe executor.execution_id")
    if set(executor) != {"mode", "execution_id"}:
        raise FetchStartError("v7 executor accepts only mode and execution_id")
    if provenance not in V7_PROVENANCE:
        raise FetchStartError("v7 Fetch source provenance is invalid")
    if not isinstance(source_material_id, str) or SHA256_RE.fullmatch(source_material_id) is None:
        raise FetchStartError("v7 Fetch requires source_material_id SHA-256")
    if not isinstance(source_candidate_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", source_candidate_id) is None:
        raise FetchStartError("v7 Fetch requires a safe source_candidate_id")
    if provenance == "retrieval":
        if not isinstance(source_round_id, str) or not source_round_id.strip():
            raise FetchStartError("retrieval Fetch requires its source_round_id")
        source_round_id = _clean(source_round_id, "source_round_id")
    elif source_round_id is not None:
        raise FetchStartError("direct v7 Fetch source_round_id must be null")
    if purpose not in V7_PURPOSES:
        raise FetchStartError("v7 Fetch purpose is invalid")
    if doc_type not in V7_DOC_TYPES:
        raise FetchStartError("v7 Fetch doc_type must be patent, paper, or external")
    if identity_kind not in V7_IDENTITY_KINDS:
        raise FetchStartError("v7 Fetch identity_kind is invalid")
    # An ambiguous observed value such as ``CN...A/B`` should be rejected as
    # unresolved before applying the stricter syntax rule for one resolved
    # publication number.  Check that the candidate is actually registered
    # to this material before returning the more specific explanation.
    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, dict) else None
    early_candidate = candidates.get(source_candidate_id) if isinstance(candidates, dict) else None
    if (
        isinstance(early_candidate, dict)
        and early_candidate.get("material_id") == source_material_id
        and early_candidate.get("candidate_kind") in {"ambiguous_publication", "unresolved_source_mention"}
    ):
        raise FetchStartError("ambiguous source candidate must be resolved before Fetch")
    identity = _clean(doc_id, "doc_id") if doc_id is not None else None
    if identity is None:
        raise FetchStartError("v7 Fetch requires doc_id")
    if identity_kind == "publication_number":
        identity = _normalise_publication(identity, "doc_id")
        if doc_type != "patent":
            raise FetchStartError("publication_number identity requires doc_type patent")
    elif identity_kind == "doi" and V7_DOI_RE.fullmatch(identity) is None:
        raise FetchStartError("doi identity is not an exact DOI")
    elif identity_kind in {"url", "url_resolution"} and V7_URL_RE.fullmatch(identity) is None:
        raise FetchStartError("URL identity must be an exact HTTP(S) URL")

    coordination = state.get("coordination")
    candidates = coordination.get("candidates") if isinstance(coordination, dict) else None
    materials = coordination.get("materials") if isinstance(coordination, dict) else None
    candidate = candidates.get(source_candidate_id) if isinstance(candidates, dict) else None
    material = materials.get(source_material_id) if isinstance(materials, dict) else None
    if not isinstance(candidate, dict) or not isinstance(material, dict):
        raise FetchStartError("v7 Fetch source candidate/material is not registered")
    if candidate.get("material_id") != source_material_id:
        raise FetchStartError("v7 source_candidate_id does not belong to source_material_id")
    if candidate.get("provenance", material.get("source_type")) != provenance:
        raise FetchStartError("v7 Fetch provenance does not match registered candidate")
    expected_round = candidate.get("source_round_id")
    if provenance == "retrieval" and expected_round != source_round_id:
        raise FetchStartError("v7 retrieval source_round_id does not match candidate")
    if provenance != "retrieval" and expected_round is not None:
        raise FetchStartError("direct v7 candidate must have null source_round_id")
    candidate_kind = candidate.get("candidate_kind")
    if candidate_kind in {"ambiguous_publication", "unresolved_source_mention"}:
        raise FetchStartError("ambiguous source candidate must be resolved before Fetch")
    if candidate.get("disposition") in {"irrelevant", "out_of_scope", "duplicate"}:
        raise FetchStartError("candidate disposition does not permit a new Fetch")
    observed = candidate.get("observed_identity")
    if not isinstance(observed, dict):
        raise FetchStartError("registered candidate lacks observed identity")
    observed_kind, observed_value = observed.get("kind"), observed.get("value")
    direct_kinds = {"publication_number", "doi", "url"}
    if identity_kind in direct_kinds:
        matches_observed = observed_kind == identity_kind and observed_value == identity
        if identity_kind == "publication_number" and isinstance(observed_value, str):
            try:
                matches_observed = _normalise_publication(observed_value) == identity
            except FetchStartError:
                matches_observed = False
        resolution = candidate.get("identity_resolution")
        resolved = resolution.get("resolved_identity") if isinstance(resolution, dict) else None
        resolved_value = resolved.get("value") if isinstance(resolved, dict) else resolved
        if not matches_observed and resolved_value != identity:
            raise FetchStartError("v7 Fetch identity must match its observed or resolved candidate identity")
    elif identity_kind in {"title", "citation_text"}:
        if doc_type != "paper" or candidate_kind not in {"title", "citation_text"}:
            raise FetchStartError("title-based metadata resolution is only valid for paper candidates")
        if observed_value != identity:
            resolution = candidate.get("identity_resolution")
            resolved = resolution.get("resolved_identity") if isinstance(resolution, dict) else None
            resolved_value = resolved.get("value") if isinstance(resolved, dict) else resolved
            if resolved_value != identity:
                raise FetchStartError("paper title/citation text must match the registered observation")
    elif identity_kind == "repository_slug":
        if doc_type != "external" or candidate_kind != "url_resolution" or observed_value != identity:
            raise FetchStartError("repository slug resolution must match the registered external lead")
    elif identity_kind == "identifier":
        if observed_kind != "identifier" or observed_value != identity:
            resolution = candidate.get("identity_resolution")
            resolved = resolution.get("resolved_identity") if isinstance(resolution, dict) else None
            resolved_value = resolved.get("value") if isinstance(resolved, dict) else resolved
            if resolved_value != identity:
                raise FetchStartError("opaque identifier must match its observation or resolved identity")
    else:
        raise FetchStartError("this candidate has no dispatchable identity kind")
    resolution_attempt = (
        (doc_type == "paper" and identity_kind in {"title", "citation_text", "identifier"})
        or (doc_type == "external" and identity_kind == "repository_slug")
    )
    if provenance == "material_citation" and candidate.get("disposition") != "proceed" and not resolution_attempt:
        raise FetchStartError("material citation must be explicitly marked proceed before Fetch")

    source = {
        "provenance": provenance,
        "source_material_id": source_material_id,
        "source_candidate_id": source_candidate_id,
        "source_round_id": source_round_id,
    }
    request = {
        "task_key": f"fetch_candidate_{source_candidate_id}",
        "mode": "candidate_document",
        "candidate_id": source_candidate_id,
        "source_candidate_id": source_candidate_id,
        "purpose": purpose,
        "doc_type": doc_type,
        "doc_id": identity,
        "identity_kind": identity_kind,
    }
    try:
        role_io = UPDATER.WORKFLOW_V7.derive_role_io(root, state, "fetch", request)
    except (ValueError, OSError, KeyError) as exc:
        raise FetchStartError(f"v7 Fetch role inputs are invalid: {exc}") from exc
    # Provenance belongs to the candidate's route.  The material record's
    # source_type describes how the material entered the case.
    role_io["source"] = source
    metadata = {
        "mode": "candidate_document",
        "contract_version": 7,
        "fetch_contract_version": 7,
        "executor": dict(executor),
        "source": source,
        "source_candidate_id": source_candidate_id,
        "source_material_id": source_material_id,
        "candidate_id": source_candidate_id,
        "purpose": purpose,
        "doc_type": doc_type,
        "doc_id": identity,
        "identity_kind": identity_kind,
        "role_io": role_io,
        "selected_inputs": role_io["selected_inputs"],
    }
    return metadata, role_io, list(role_io["input_files"])


def _material_normalization_metadata(
    root: Path,
    state: dict[str, Any],
    *,
    fetch_contract_version: int | None,
    executor: dict[str, Any] | None,
    source_material_id: str | None,
    purpose: str | None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Prepare a Fetch/OCR normalization task without publication identity."""
    if fetch_contract_version != 7:
        raise FetchStartError("material_normalization requires fetch_contract_version=7")
    if not isinstance(executor, dict) or executor.get("mode") not in V7_EXECUTOR_MODES:
        raise FetchStartError("v7 normalization requires executor.mode specialist or coordinator")
    execution_id = executor.get("execution_id")
    if not isinstance(execution_id, str) or EXECUTION_ID_RE.fullmatch(execution_id) is None:
        raise FetchStartError("v7 normalization requires a safe executor.execution_id")
    if set(executor) != {"mode", "execution_id"}:
        raise FetchStartError("v7 executor accepts only mode and execution_id")
    if purpose != "document_review":
        raise FetchStartError("material normalization purpose must be document_review")
    if not isinstance(source_material_id, str) or SHA256_RE.fullmatch(source_material_id) is None:
        raise FetchStartError("material_normalization requires source_material_id SHA-256")
    coordination = state.get("coordination")
    materials = coordination.get("materials") if isinstance(coordination, dict) else None
    material = materials.get(source_material_id) if isinstance(materials, dict) else None
    if not isinstance(material, dict):
        raise FetchStartError("material_normalization source material is not registered")
    relative, full = _relative_path(
        root, material.get("path") or material.get("staged_path"), "source material path"
    )
    path = _regular_file(root, relative, "source material")
    digest = _sha256(path, "source material")
    if material.get("sha256") != digest or digest != source_material_id:
        raise FetchStartError("material_normalization source hash does not match registered material")
    provenance = material.get("source_type")
    if provenance not in V7_PROVENANCE:
        raise FetchStartError("material source provenance is invalid")
    source_round_id = material.get("source_round_id") if provenance == "retrieval" else None
    if provenance == "retrieval" and (not isinstance(source_round_id, str) or not source_round_id.strip()):
        raise FetchStartError("retrieval normalization requires its source_round_id")
    if provenance != "retrieval" and material.get("source_round_id") is not None:
        raise FetchStartError("direct material normalization source_round_id must be null")
    source = {
        "provenance": provenance,
        "source_material_id": source_material_id,
        "source_candidate_id": None,
        "source_round_id": source_round_id,
    }
    input_binding = {
        "kind": "material",
        "material_id": source_material_id,
        "path": relative,
        "sha256": digest,
    }
    task_key = f"normalize_material_{source_material_id[:16]}"
    role_io = {
        "input_files": [relative],
        "selected_inputs": [input_binding],
        "fetch_contract_version": 7,
        "mode": "material_normalization",
        "source": source,
        "purpose": purpose,
        "doc_type_hint": material.get("doc_type_hint"),
    }
    metadata = {
        "mode": "material_normalization",
        "contract_version": 7,
        "fetch_contract_version": 7,
        "executor": dict(executor),
        "source": source,
        "source_material_id": source_material_id,
        "source_candidate_id": None,
        "purpose": purpose,
        "doc_type_hint": material.get("doc_type_hint"),
        "role_io": role_io,
        "selected_inputs": role_io["selected_inputs"],
    }
    return metadata, role_io, [relative]


def _context(
    root: Path,
    state: dict[str, Any],
    *,
    mode: str,
    attempt_id: str,
    metadata: dict[str, Any],
    input_files: list[str],
) -> dict[str, Any]:
    if mode == "target_patent":
        family = "target_patent"
        task_key = "target_patent"
    elif mode == "comparative_docs":
        doc_id = metadata["doc_id"]
        family = f"fetch_{doc_id}"
        task_key = family
    elif mode == "candidate_document":
        candidate_id = metadata["source_candidate_id"]
        family = f"fetch_candidate_{candidate_id}"
        task_key = family
    elif mode == "material_normalization":
        task_key = f"normalize_material_{metadata['source_material_id'][:16]}"
        family = task_key
    else:
        support_doc_id = metadata["support_doc_id"]
        family = f"fetch_support_{support_doc_id}"
        task_key = family
    attempt_dir = f"attempts/{family}/{attempt_id}"
    return {
        "task_id": state.get("task_id"),
        "mode": mode,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "attempt_dir": attempt_dir,
        "attempt_dir_path": str((root / attempt_dir).resolve()),
        "output_file": f"{attempt_dir}/result.json",
        "output_file_path": str((root / attempt_dir / "result.json").resolve()),
        "input_files": list(input_files),
        "input_file_paths": [str((root / item).resolve()) for item in input_files],
        "artifact_files": [],
        "artifact_file_paths": [],
        # Runtime binding and capability gates are intentionally completed by
        # the coordinator after this registration.  Returning the same keys
        # as prepare_agent_dispatch keeps this handoff envelope stable while
        # making those pre-dispatch values explicit.
        "runtime_task_id": None,
        "runtime_generation": None,
        "required_tools": [],
        "available_tools": None,
        "missing_tools": [],
        "candidate_file": f"{attempt_dir}/candidate.md",
        "candidate_file_path": str((root / attempt_dir / "candidate.md").resolve()),
        "fulltext_output_file": f"{attempt_dir}/fulltext.md",
        "fulltext_output_file_path": str((root / attempt_dir / "fulltext.md").resolve()),
        **metadata,
    }


def _build_registration(
    state_path: Path,
    state: dict[str, Any],
    *,
    expected_revision: int,
    attempt_id: str,
    mode: str,
    publication_number: str | None,
    doc_id: str | None,
    input_origin: str | None,
    local_pdf_path: str | None,
    batch_id: str | None,
    d_result_file: str | None,
    source_round_id: str | None,
    search_goal: str | None,
    support_doc_id: str | None,
    title: str | None,
    source_path: str | None,
    source_sha256: str | None,
    fetch_contract_version: int | None,
    executor: dict[str, Any] | None,
    provenance: str | None,
    source_material_id: str | None,
    source_candidate_id: str | None,
    purpose: str | None,
    doc_type: str | None,
    identity_kind: str | None,
    reply_round_id: str | None,
) -> tuple[dict[str, Any], list[Path]]:
    if type(expected_revision) is not int or expected_revision < 0:
        raise FetchStartError("expected_revision must be a non-negative integer")
    if state.get("revision") != expected_revision:
        raise FetchStartError(f"expected revision {expected_revision}, found {state.get('revision')!r}")
    if mode not in FETCH_MODES:
        raise FetchStartError(f"unsupported Fetch mode: {mode}")
    if reply_round_id is not None and mode != "comparative_docs":
        raise FetchStartError("--reply-round-id is only valid for comparative_docs")

    root = state_path.parent
    input_files: list[str] = []
    metadata: dict[str, Any]
    if mode == "target_patent":
        if publication_number is None:
            raise FetchStartError("target_patent requires explicit publication_number")
        publication = _normalise_publication(publication_number)
        _validate_target_pointer(state, publication)
        # ``doc_id`` is the Fetch result identity alias for the target
        # publication.  Keep it in the registration so the returned startup
        # envelope and the read-only dispatcher projection expose the same
        # fields without coordinator-side reconstruction.
        metadata = {"mode": mode, "publication_number": publication, "doc_id": publication}
        if local_pdf_path is not None:
            source, _path, _digest = _staged_source(root, local_pdf_path, kind="patent_pdf")
            metadata["local_pdf_path"] = source
            input_files.append(source)
        if doc_id is not None or input_origin is not None or batch_id is not None or d_result_file is not None:
            raise FetchStartError("target_patent received comparative-only source arguments")
    elif mode == "comparative_docs":
        if doc_id is None:
            raise FetchStartError("comparative_docs requires explicit doc_id")
        normalized_doc_id = _normalise_publication(doc_id, "doc_id")
        if input_origin not in FETCH_INPUT_ORIGINS:
            raise FetchStartError("comparative_docs requires a valid input_origin")
        has_reply_citations = any(
            isinstance(item, dict) and item.get("oa_citations_file")
            for item in state.get("reply_rounds", {}).values()
        )
        if reply_round_id is None and (state.get("contract_version", 0) >= 7 or (not (root / "task_info.json").exists() and has_reply_citations)):
            try:
                reply_round_id = REPLY_CONTEXT.infer_round(root, state, normalized_doc_id)
            except ValueError as exc:
                raise FetchStartError(str(exc)) from exc
        reply_context = REPLY_CONTEXT.derive(root, state, reply_round_id, normalized_doc_id) if reply_round_id else None
        if reply_context:
            if input_origin != "user_publication_id":
                raise FetchStartError("Reply citation Fetch requires user_publication_id")
            task_id = reply_context["task_id"]
            input_files.extend([
                reply_context["oa_citations_file"], reply_context["oa_citations_snapshot_file"],
                reply_context["previous_office_action"]["result_file"], reply_context["previous_office_action"]["file_path"],
            ])
        else:
            task_id = _task_info_identity(root)
            input_files.append("task_info.json")
        if input_origin == "user_local_pdf":
            if local_pdf_path is None or batch_id is not None or d_result_file is not None:
                raise FetchStartError("user_local_pdf requires local_pdf_path and null batch/d_result pointers")
            local_source, _path, _digest = _staged_source(root, local_pdf_path, kind="patent_pdf")
            input_files.append(local_source)
        elif input_origin == "screen_selected":
            if not batch_id or not d_result_file or local_pdf_path is not None:
                raise FetchStartError("screen_selected requires batch_id/d_result_file and no local_pdf_path")
            if source_round_id is None or search_goal is None:
                raise FetchStartError("screen_selected requires source_round_id and search_goal")
            d_result, _path = _relative_path(root, d_result_file, "d_result_file")
            d_result_path = _regular_file(root, d_result, "d_result_file")
            try:
                screen_payload = json.loads(d_result_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise FetchStartError("screen_selected d_result_file is unreadable") from exc
            queues = [
                item
                for name in ("need_fulltext", "optional_fulltext")
                for item in (screen_payload.get(name, []) if isinstance(screen_payload, dict) else [])
                if isinstance(item, dict)
            ]
            expected_queue = {
                "doc_id": normalized_doc_id,
                "doc_type": "patent",
                "source_round_id": _clean(source_round_id, "source_round_id"),
                "search_goal": _clean(search_goal, "search_goal"),
                "d_result_file": d_result,
            }
            if sum(all(item.get(key) == value for key, value in expected_queue.items()) for item in queues) != 1:
                raise FetchStartError("screen_selected candidate is not uniquely bound to d_result_file")
            input_files.append(d_result)
        else:
            if local_pdf_path is not None or batch_id is not None or d_result_file is not None:
                raise FetchStartError("user_publication_id requires null source pointers")
        metadata = {
            "mode": mode,
            "doc_id": normalized_doc_id,
            "doc_type": "patent",
            "source_round_id": _clean(source_round_id, "source_round_id") if source_round_id is not None else "user_provided",
            "search_goal": _clean(search_goal, "search_goal") if search_goal is not None else "user_provided",
            "input_origin": input_origin,
            "batch_id": batch_id if input_origin == "screen_selected" else None,
            "d_result_file": d_result if input_origin == "screen_selected" else None,
        }
        if input_origin == "user_local_pdf":
            metadata["local_pdf_path"] = input_files[-1]
        metadata["task_id"] = task_id
        if reply_context:
            metadata.update({"reply_round_id": reply_round_id, "reply_fetch_context": reply_context, "contract_version": 6})
    elif mode == "candidate_document":
        if any(value is not None for value in (publication_number, input_origin, local_pdf_path, batch_id, d_result_file, search_goal, support_doc_id, title, source_path, source_sha256)):
            raise FetchStartError("candidate_document received legacy Fetch source arguments")
        metadata, _role_io, input_files = _candidate_document_metadata(
            root,
            state,
            fetch_contract_version=fetch_contract_version,
            executor=executor,
            provenance=provenance,
            source_material_id=source_material_id,
            source_candidate_id=source_candidate_id,
            source_round_id=source_round_id,
            purpose=purpose,
            doc_type=doc_type,
            doc_id=doc_id,
            identity_kind=identity_kind,
        )
    elif mode == "material_normalization":
        if any(value is not None for value in (publication_number, doc_id, input_origin, local_pdf_path, batch_id, d_result_file, search_goal, support_doc_id, title, source_path, source_sha256, provenance, source_candidate_id, doc_type, identity_kind)):
            raise FetchStartError("material_normalization received publication identity/source arguments")
        metadata, _role_io, input_files = _material_normalization_metadata(
            root,
            state,
            fetch_contract_version=fetch_contract_version,
            executor=executor,
            source_material_id=source_material_id,
            purpose=purpose,
        )
        if source_round_id is not None and source_round_id != metadata["source"]["source_round_id"]:
            raise FetchStartError("material_normalization source_round_id does not match registered material")
    else:
        if support_doc_id is None or SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is None:
            raise FetchStartError("review_support_document requires a lowercase safe support_doc_id")
        if title is None:
            raise FetchStartError("review_support_document requires title")
        if source_path is None or source_sha256 is None:
            raise FetchStartError("review_support_document requires source_path and source_sha256")
        source, _path, digest = _staged_source(
            root, source_path, kind="review_support_document", expected_sha=source_sha256
        )
        metadata = {
            "mode": mode,
            "support_doc_id": support_doc_id,
            "title": _clean(title, "title"),
            "source_type": "user_provided",
            "source_path": source,
            "source_sha256": digest,
            "classification": "review_support",
        }
        input_files.append(source)
        if any(value is not None for value in (publication_number, doc_id, input_origin, local_pdf_path, batch_id, d_result_file, source_round_id, search_goal)):
            raise FetchStartError("review_support_document received non-support source arguments")

    context = _context(root, state, mode=mode, attempt_id=attempt_id, metadata=metadata, input_files=input_files)
    context.update({
        "status": "registered",
        "agent": "fetch",
        "workspace_root": str(root.resolve()),
        "state_file": str(state_path),
    })
    if mode == "comparative_docs":
        context["doc_task"] = {
            "doc_id": metadata["doc_id"],
            "doc_type": metadata["doc_type"],
            "source_round_id": metadata["source_round_id"],
            "search_goal": metadata["search_goal"],
            "input_origin": metadata["input_origin"],
            "batch_id": metadata["batch_id"],
            "d_result_file": metadata["d_result_file"],
            **({"local_pdf_path": metadata["local_pdf_path"]} if "local_pdf_path" in metadata else {}),
        }
    elif mode == "review_support_document":
        context["review_support_task"] = {
            "support_doc_id": metadata["support_doc_id"],
            "title": metadata["title"],
            "source_type": metadata["source_type"],
            "source_path": metadata["source_path"],
            "source_sha256": metadata["source_sha256"],
            "classification": metadata["classification"],
        }
    tasks = state.get("tasks")
    running = state.get("running_tasks")
    if not isinstance(tasks, dict) or not isinstance(running, list) or any(not isinstance(item, dict) for item in running):
        raise FetchStartError("workflow state tasks/running_tasks are invalid")
    task = tasks.get(context["task_key"])
    next_id = _next_attempt_id(task)
    if next_id != attempt_id:
        raise FetchStartError(f"attempt_id must be next safe id {next_id}")
    if any(item.get("task_key") == context["task_key"] for item in running):
        raise FetchStartError("Fetch task already has a running marker")
    if task is not None:
        _validate_existing_task(task, metadata, attempt_id)

    attempt_metadata = dict(metadata)
    attempt_metadata.pop("task_id", None)
    attempt = {
        **attempt_metadata,
        "attempt_id": attempt_id,
        "status": "running",
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": list(input_files),
        "artifact_files": [],
        "candidate_file": context["candidate_file"],
        "fulltext_output_file": context["fulltext_output_file"],
    }
    marker = {
        "task_key": context["task_key"],
        "agent": "fetch",
        "attempt_id": attempt_id,
        "attempt_dir": context["attempt_dir"],
        "output_file": context["output_file"],
        "input_files": list(input_files),
        "status": "running",
    }
    if metadata.get("contract_version") in {6, 7}:
        marker["contract_version"] = metadata["contract_version"]
    if metadata.get("contract_version") == 7:
        marker["executor"] = dict(metadata["executor"])
    created: list[Path] = []
    token = _token(context["task_key"])

    def build_operations(locked: dict[str, Any]) -> list[dict[str, Any]]:
        # Rebuild all business checks against the locked state.  The initial
        # read is only a fast failure; this callback is the atomic authority.
        if locked.get("revision") != expected_revision:
            raise FetchStartError(f"expected revision {expected_revision}, found {locked.get('revision')!r}")
        if mode == "target_patent":
            _validate_target_pointer(locked, metadata["publication_number"])
        elif mode == "comparative_docs" and metadata.get("reply_fetch_context"):
            observed = REPLY_CONTEXT.derive(root, locked, metadata["reply_round_id"], metadata["doc_id"])
            if observed != metadata["reply_fetch_context"]:
                raise FetchStartError("Reply citation Fetch source changed before registration")
        elif mode == "candidate_document":
            locked_metadata, _locked_io, _locked_files = _candidate_document_metadata(
                root,
                locked,
                fetch_contract_version=fetch_contract_version,
                executor=executor,
                provenance=provenance,
                source_material_id=source_material_id,
                source_candidate_id=source_candidate_id,
                source_round_id=source_round_id,
                purpose=purpose,
                doc_type=doc_type,
                doc_id=doc_id,
                identity_kind=identity_kind,
            )
            if locked_metadata != metadata:
                raise FetchStartError("candidate Fetch source changed before atomic registration")
        elif mode == "material_normalization":
            locked_metadata, _locked_io, _locked_files = _material_normalization_metadata(
                root,
                locked,
                fetch_contract_version=fetch_contract_version,
                executor=executor,
                source_material_id=source_material_id,
                purpose=purpose,
            )
            if locked_metadata != metadata:
                raise FetchStartError("normalization material changed before atomic registration")
        locked_tasks = locked.get("tasks")
        locked_running = locked.get("running_tasks")
        if not isinstance(locked_tasks, dict) or not isinstance(locked_running, list) or any(not isinstance(item, dict) for item in locked_running):
            raise FetchStartError("workflow state tasks/running_tasks are invalid")
        current = locked_tasks.get(context["task_key"])
        if _next_attempt_id(current) != attempt_id:
            raise FetchStartError(f"attempt_id must be next safe id {_next_attempt_id(current)}")
        if any(item.get("task_key") == context["task_key"] for item in locked_running):
            raise FetchStartError("Fetch task already has a running marker")
        if current is not None:
            _validate_existing_task(current, metadata, attempt_id)
        if current is None:
            task_value = {
                "agent": "fetch",
                **_stable_task_metadata(metadata),
                "status": "running",
                "selected_attempt": None,
                "attempts": [attempt],
            }
            operations: list[dict[str, Any]] = [{"op": "add", "path": f"/tasks/{token}", "value": task_value}]
        else:
            operations = [
                {"op": "add", "path": f"/tasks/{token}/attempts/-", "value": attempt},
                {"op": "replace", "path": f"/tasks/{token}/status", "value": "running"},
            ]
        if mode == "candidate_document":
            documents = locked.get("documents")
            if not isinstance(documents, dict):
                raise FetchStartError("v7 candidate Fetch requires state.documents object")
            candidate_id = metadata["source_candidate_id"]
            candidate_token = _token(candidate_id)
            document = documents.get(candidate_id)
            if document is None:
                operations.append(
                    {
                        "op": "add",
                        "path": f"/documents/{candidate_token}",
                        "value": {
                            "doc_id": metadata["doc_id"],
                            "doc_type": metadata["doc_type"],
                            "identity_kind": metadata["identity_kind"],
                            "task_key": context["task_key"],
                            "status": "fetch_running",
                            "selected_f_attempt": None,
                            "selected_result_file": None,
                            "selected_fulltext_file": None,
                            "source_candidate_id": candidate_id,
                        },
                    }
                )
            else:
                if not isinstance(document, dict):
                    raise FetchStartError("existing v7 document pointer is invalid")
                if any(document.get(field) != metadata[field] for field in ("doc_id", "doc_type", "identity_kind", "task_key", "source_candidate_id")):
                    raise FetchStartError("existing v7 document identity is immutable")
                if any(document.get(field) is not None for field in ("selected_f_attempt", "selected_result_file", "selected_fulltext_file")):
                    raise FetchStartError("v7 candidate already has a selected Fetch attempt")
                if document.get("status") != "fetch_running":
                    operations.append({"op": "replace", "path": f"/documents/{candidate_token}/status", "value": "fetch_running"})
        create_attempt_dir(root, context["attempt_dir"], created)
        operations.append({"op": "add", "path": "/running_tasks/-", "value": marker})
        return operations

    committed = False
    try:
        revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations)
        committed = True
    finally:
        if not committed:
            for relative in reversed(created):
                try:
                    SECURITY.remove_directory(root, relative, "Fetch attempt directory")
                except (OSError, SECURITY.SecurityError):
                    pass

    context["revision"] = revision
    return context, created


def start_attempt(
    state_value: Path,
    expected_revision: int,
    attempt_id: str,
    mode: str,
    *,
    publication_number: str | None = None,
    doc_id: str | None = None,
    input_origin: str | None = None,
    local_pdf_path: str | None = None,
    batch_id: str | None = None,
    d_result_file: str | None = None,
    source_round_id: str | None = None,
    search_goal: str | None = None,
    support_doc_id: str | None = None,
    title: str | None = None,
    source_path: str | None = None,
    source_sha256: str | None = None,
    fetch_contract_version: int | None = None,
    executor: dict[str, Any] | None = None,
    provenance: str | None = None,
    source_material_id: str | None = None,
    source_candidate_id: str | None = None,
    purpose: str | None = None,
    doc_type: str | None = None,
    identity_kind: str | None = None,
    reply_round_id: str | None = None,
) -> dict[str, Any]:
    state_path = _state_path(Path(state_value))
    payload, _mode = UPDATER.read_recovered_state(state_path)
    state = json.loads(payload.decode("utf-8"))
    attempt_id = _normalise_attempt_id(attempt_id)
    context, _created = _build_registration(
        state_path,
        state,
        expected_revision=expected_revision,
        attempt_id=attempt_id,
        mode=mode,
        publication_number=publication_number,
        doc_id=doc_id,
        input_origin=input_origin,
        local_pdf_path=local_pdf_path,
        batch_id=batch_id,
        d_result_file=d_result_file,
        source_round_id=source_round_id,
        search_goal=search_goal,
        support_doc_id=support_doc_id,
        title=title,
        source_path=source_path,
        source_sha256=source_sha256,
        fetch_contract_version=fetch_contract_version,
        executor=executor,
        provenance=provenance,
        source_material_id=source_material_id,
        source_candidate_id=source_candidate_id,
        purpose=purpose,
        doc_type=doc_type,
        identity_kind=identity_kind,
        reply_round_id=reply_round_id,
    )
    return context


def create_attempt_dir(root: Path, relative: str, created: list[Path] | None = None) -> Path:
    try:
        return SECURITY.make_directory(root, relative, exist_ok=False, created=created)
    except FileExistsError as exc:
        raise FetchStartError("attempt_dir already exists") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--expected-revision", required=True, type=int)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--mode", required=True, choices=sorted(FETCH_MODES))
    parser.add_argument("--publication-number")
    parser.add_argument("--doc-id")
    parser.add_argument("--input-origin", choices=sorted(FETCH_INPUT_ORIGINS))
    parser.add_argument("--local-pdf-path")
    parser.add_argument("--batch-id")
    parser.add_argument("--d-result-file")
    parser.add_argument("--source-round-id")
    parser.add_argument("--search-goal")
    parser.add_argument("--support-doc-id")
    parser.add_argument("--title")
    parser.add_argument("--source-path")
    parser.add_argument("--source-sha256")
    parser.add_argument("--fetch-contract-version", type=int)
    parser.add_argument("--executor-mode", choices=sorted(V7_EXECUTOR_MODES))
    parser.add_argument("--execution-id")
    parser.add_argument("--provenance", choices=sorted(V7_PROVENANCE))
    parser.add_argument("--source-material-id")
    parser.add_argument("--source-candidate-id")
    parser.add_argument("--purpose", choices=sorted(V7_PURPOSES))
    parser.add_argument("--doc-type", choices=sorted(V7_DOC_TYPES))
    parser.add_argument("--identity-kind", choices=sorted(V7_IDENTITY_KINDS))
    parser.add_argument("--reply-round-id", help="exact registered OA citation route (contract 6)")
    try:
        args = parser.parse_args(argv)
        result = start_attempt(
            args.state,
            args.expected_revision,
            args.attempt_id,
            args.mode,
            publication_number=args.publication_number,
            doc_id=args.doc_id,
            input_origin=args.input_origin,
            local_pdf_path=args.local_pdf_path,
            batch_id=args.batch_id,
            d_result_file=args.d_result_file,
            source_round_id=args.source_round_id,
            search_goal=args.search_goal,
            support_doc_id=args.support_doc_id,
            title=args.title,
            source_path=args.source_path,
            source_sha256=args.source_sha256,
            fetch_contract_version=args.fetch_contract_version,
            executor=(
                {"mode": args.executor_mode, "execution_id": args.execution_id}
                if args.executor_mode is not None or args.execution_id is not None
                else None
            ),
            provenance=args.provenance,
            source_material_id=args.source_material_id,
            source_candidate_id=args.source_candidate_id,
            purpose=args.purpose,
            doc_type=args.doc_type,
            identity_kind=args.identity_kind,
            reply_round_id=args.reply_round_id,
        )
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
