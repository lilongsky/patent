#!/usr/bin/env python3
"""Build and immutably register task_info for one reply round.

Reply evidence must be evaluated against the claims selected for the current
office-action response.  The root ``task_info.json`` describes the published
application and is therefore kept byte-for-byte untouched; this entry point
copies its bibliographic fields and replaces only the claims/source binding
for the selected amendment (or verified unchanged claims).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_task_info_security", ROOT / "scripts" / "reply_security.py"
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)
_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "reply_task_info_updater", ROOT / "scripts" / "update_workflow_state.py"
)
assert _UPDATER_SPEC and _UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(_UPDATER_SPEC)
_UPDATER_SPEC.loader.exec_module(UPDATER)
_BUILDER_SPEC = importlib.util.spec_from_file_location(
    "reply_task_info_root_builder", ROOT / "scripts" / "build_task_info.py"
)
assert _BUILDER_SPEC and _BUILDER_SPEC.loader
BUILDER = importlib.util.module_from_spec(_BUILDER_SPEC)
_BUILDER_SPEC.loader.exec_module(BUILDER)
_CLAIM_ANCHOR_SPEC = importlib.util.spec_from_file_location(
    "reply_task_info_claim_anchor", ROOT / "scripts" / "claim_anchor.py"
)
assert _CLAIM_ANCHOR_SPEC and _CLAIM_ANCHOR_SPEC.loader
CLAIM_ANCHOR = importlib.util.module_from_spec(_CLAIM_ANCHOR_SPEC)
_CLAIM_ANCHOR_SPEC.loader.exec_module(CLAIM_ANCHOR)


ROUND_RE = re.compile(r"^oa_(\d{2})_reply$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DOWNSTREAM_AGENTS = {"feature", "search", "screen", "paper", "pscreen", "compare", "judge", "report"}
TASK_INFO_FIELDS = {
    "task_id", "publication_number", "patent_title", "claims", "abstract",
    "ipc_classifications", "applicant_type", "priority_dates", "filing_date",
    "publication_date", "prior_art_cutoff_date", "date_boundary_status",
}


def sha256_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def serialize_task_info(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        snapshot = SECURITY.read_path(path, label)
        value = SECURITY.parse_json(snapshot, label)
    except (OSError, UnicodeError, ValueError, SECURITY.SecurityError) as exc:
        raise ValueError(f"{label} is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _round_id(notice_round: int | None, round_id: str | None) -> str:
    if round_id is None:
        if type(notice_round) is not int or not 0 < notice_round < 100:
            raise ValueError("notice_round must be 01-99")
        round_id = f"oa_{notice_round:02d}_reply"
    if ROUND_RE.fullmatch(round_id) is None:
        raise ValueError("round_id must be oa_NN_reply")
    return round_id


def _safe(root: Path, value: object, label: str) -> Path:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError(f"{label} must be a task-relative path")
    try:
        path = SECURITY.lexical_path(root, value)
        snapshot = SECURITY.read_path(path, label)
    except SECURITY.SecurityError as exc:
        raise ValueError(f"{label} is invalid: {exc}") from exc
    if not path.is_file():
        raise ValueError(f"{label} is missing")
    return path


def _attempt_for(state: dict[str, Any], task_key: str, pointer: dict[str, Any], root: Path, label: str) -> tuple[dict, Path, str]:
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict):
        raise ValueError(f"{label}: task is not registered")
    if task.get("selected_attempt") != pointer.get("attempt_id"):
        raise ValueError(f"{label}: pointer must match selected attempt")
    attempts = task.get("attempts")
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == pointer.get("attempt_id")] if isinstance(attempts, list) else []
    if len(matches) != 1:
        raise ValueError(f"{label}: selected attempt is missing or duplicated")
    attempt = matches[0]
    if attempt.get("status") not in {"completed", "late_completed"}:
        raise ValueError(f"{label}: selected attempt is not complete")
    result_file = pointer.get("result_file")
    if result_file != attempt.get("output_file"):
        raise ValueError(f"{label}: result_file does not match selected attempt")
    expected = pointer.get("result_sha256")
    if not SHA256_RE.fullmatch(expected or "") or attempt.get("result_sha256") != expected:
        raise ValueError(f"{label}: result_sha256 is invalid or does not match attempt")
    try:
        SECURITY.validate_root_selected_attempt(
            root,
            task_key,
            pointer.get("attempt_id"),
            attempt.get("attempt_dir"),
            result_file,
            label=label,
        )
    except SECURITY.SecurityError as exc:
        raise ValueError(str(exc)) from exc
    path = _safe(root, result_file, f"{label} result_file")
    snapshot = SECURITY.read_path(path, label)
    if snapshot.digest != expected:
        raise ValueError(f"{label}: result SHA-256 changed")
    result = SECURITY.parse_json(snapshot, label)
    if not isinstance(result, dict):
        raise ValueError(f"{label}: result must be an object")
    return result, path, expected


def _selected_claim_source(root: Path, state: dict[str, Any], round_id: str) -> tuple[str, dict, Path, str, str]:
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    if not isinstance(round_state, dict):
        raise ValueError(f"reply round {round_id} is not registered")
    selected = round_state.get("selected_case_documents")
    if not isinstance(selected, dict):
        raise ValueError("selected case documents are required")
    role = "amended_claims" if isinstance(selected.get("amended_claims"), dict) else "current_claims"
    pointer = selected.get(role)
    if not isinstance(pointer, dict):
        raise ValueError("selected amended_claims or current_claims is required")
    task_key = pointer.get("task_key")
    result, _result_path, _result_sha = _attempt_for(state, task_key, pointer, root, f"selected {role}")
    file_path = pointer.get("file_path")
    file_sha = pointer.get("file_sha256")
    if not SHA256_RE.fullmatch(file_sha or ""):
        raise ValueError(f"selected {role}: file_sha256 is invalid")
    path = _safe(root, file_path, f"selected {role} file_path")
    snapshot = SECURITY.read_path(path, f"selected {role}")
    if snapshot.digest != file_sha:
        raise ValueError(f"selected {role}: file SHA-256 changed")
    if result.get("file_path") != file_path or result.get("file_sha256") not in {None, file_sha}:
        raise ValueError(f"selected {role}: result/file pointer mismatch")
    text = SECURITY.decode_text(snapshot, f"selected {role}")
    return role, pointer, path, file_sha, text


def _selected_case_document_source(
    root: Path, state: dict[str, Any], round_id: str, role: str
) -> tuple[dict, Path, str, str]:
    """Read one selected normalized case-document artifact with its binding."""
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    selected = round_state.get("selected_case_documents") if isinstance(round_state, dict) else None
    pointer = selected.get(role) if isinstance(selected, dict) else None
    if not isinstance(pointer, dict):
        raise ValueError(f"selected {role} case document is required")
    task_key = pointer.get("task_key")
    result, _result_path, _result_sha = _attempt_for(
        state, task_key, pointer, root, f"selected {role}"
    )
    file_path = pointer.get("file_path")
    file_sha = pointer.get("file_sha256")
    if not SHA256_RE.fullmatch(file_sha or ""):
        raise ValueError(f"selected {role}: file_sha256 is invalid")
    path = _safe(root, file_path, f"selected {role} file_path")
    snapshot = SECURITY.read_path(path, f"selected {role}")
    if snapshot.digest != file_sha:
        raise ValueError(f"selected {role}: file SHA-256 changed")
    if result.get("file_path") != file_path or result.get("file_sha256") not in {None, file_sha}:
        raise ValueError(f"selected {role}: result/file pointer mismatch")
    return pointer, path, file_sha, SECURITY.decode_text(snapshot, f"selected {role}")


def _validate_selected_claim_anchor(
    root: Path,
    state: dict[str, Any],
    round_id: str,
    amendment: dict[str, Any],
    amendment_pointer: dict[str, Any],
    authority_path: Path,
) -> tuple[str, str]:
    """Require the selected amendment's immutable anchor to match both sources."""
    anchor_file = amendment.get("claim_anchor_file")
    anchor_sha = amendment.get("claim_anchor_sha256")
    if not isinstance(anchor_file, str) or not SHA256_RE.fullmatch(anchor_sha or ""):
        raise ValueError("selected amendment review claim_anchors.json binding is required")
    pointer_anchor_file = amendment_pointer.get("claim_anchor_file")
    pointer_anchor_sha = amendment_pointer.get("claim_anchor_sha256")
    if pointer_anchor_file != anchor_file or pointer_anchor_sha != anchor_sha:
        raise ValueError("selected amendment review claim_anchors.json binding does not match result")
    anchor_path = _safe(root, anchor_file, "selected claim_anchors.json")
    expected_attempt_dir = Path(amendment_pointer.get("result_file", "")).parent
    if anchor_path != root / expected_attempt_dir / "claim_anchors.json":
        raise ValueError("claim_anchors.json must be owned by selected amendment attempt")
    anchor_snapshot = SECURITY.read_path(anchor_path, "selected claim_anchors.json")
    if anchor_snapshot.digest != anchor_sha:
        raise ValueError("selected claim_anchors.json SHA-256 changed")
    try:
        anchor = SECURITY.parse_json(anchor_snapshot, "selected claim_anchors.json")
    except SECURITY.SecurityError as exc:
        raise ValueError(f"selected claim_anchors.json is unreadable: {exc}") from exc
    _statement_pointer, statement_path, _statement_sha, _statement_text = _selected_case_document_source(
        root, state, round_id, "applicant_statement"
    )
    try:
        expected = CLAIM_ANCHOR.build_anchor_payload(
            statement_path, authority_path, root
        )
    except (OSError, UnicodeError, ValueError, CLAIM_ANCHOR.SECURITY.SecurityError) as exc:
        raise ValueError(f"selected claim_anchors.json sources are invalid: {exc}") from exc
    if anchor != expected:
        raise ValueError("selected claim_anchors.json does not match selected case documents")
    return anchor_file, anchor_sha


def _selected_amendment(root: Path, state: dict[str, Any], round_id: str) -> tuple[dict, dict, Path, str]:
    round_state = state["reply_rounds"][round_id]
    pointer = round_state.get("selected_amendment_review")
    if not isinstance(pointer, dict):
        raise ValueError("selected_amendment_review is required")
    task_key = pointer.get("task_key")
    if task_key != f"amendment-review:oa_{round_id[3:5]}":
        raise ValueError("selected amendment review task_key is invalid")
    result, path, digest = _attempt_for(state, task_key, pointer, root, "selected amendment review")
    if result.get("reply_round_id") not in {None, round_id}:
        raise ValueError("selected amendment review is bound to another reply round")
    return result, pointer, path, digest


def _downstream_started(state: dict[str, Any], round_id: str, root: Path) -> bool:
    running = state.get("running_tasks")
    if isinstance(running, list) and running:
        return True
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return False
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    precheck_key = f"reply-review-precheck:oa_{round_id[3:5]}"
    selected_precheck = (
        round_state.get("selected_reply_precheck")
        if isinstance(round_state, dict)
        else None
    )
    handoff = round_state.get("full_review_handoff") if isinstance(round_state, dict) else None
    prior_selections = handoff.get("prior_task_selections", {}) if isinstance(handoff, dict) else {}
    for task_key, task in tasks.items():
        if not isinstance(task, dict):
            continue
        if (
            task.get("reply_round_id") == round_id
            and not (isinstance(task_key, str) and task_key.startswith("case-document:"))
        ):
            # A selected, completed precheck is the required gate immediately
            # before this helper.  It is upstream context for task_info, while
            # feature/compare/judge/final/reply work remains downstream.
            if (
                task_key == precheck_key
                and isinstance(selected_precheck, dict)
                and selected_precheck.get("task_key") == precheck_key
                and selected_precheck.get("attempt_id") == task.get("selected_attempt")
                and isinstance(task.get("selected_attempt"), str)
            ):
                attempts = task.get("attempts")
                if isinstance(attempts, list) and any(
                    isinstance(attempt, dict)
                    and attempt.get("attempt_id") == task.get("selected_attempt")
                    and attempt.get("status") in {"completed", "late_completed"}
                    for attempt in attempts
                ):
                    continue
            # Amendment review and case-document attempts are upstream source
            # material; only the latter is excluded above because this branch
            # already scopes to the reply round.
            if task_key == f"amendment-review:oa_{round_id[3:5]}":
                continue
            if task.get("agent") == "fetch" and task.get("mode") == "comparative_docs":
                selected = [item for item in task.get("attempts", []) if isinstance(item, dict)
                    and item.get("attempt_id") == task.get("selected_attempt")]
                if len(selected) == 1 and selected[0].get("status") in {"completed", "late_completed"} and isinstance(selected[0].get("reply_fetch_context"), dict):
                    spec = importlib.util.spec_from_file_location("reply_builder_fetch_context", ROOT / "scripts/reply_fetch_context.py")
                    assert spec and spec.loader
                    context = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(context)
                    expected = context.derive(root, state, round_id, str(task_key).removeprefix("fetch_"))
                    if selected[0].get("reply_round_id") == round_id and selected[0]["reply_fetch_context"] == expected:
                        snapshot = SECURITY.read_path(SECURITY.lexical_path(root, selected[0].get("output_file")), "selected Reply Fetch")
                        if snapshot.digest != selected[0].get("result_sha256"):
                            raise ValueError("selected Reply Fetch hash changed")
                        continue
            attempts = task.get("attempts")
            prior = prior_selections.get(task_key)
            if isinstance(prior, dict) and isinstance(attempts, list):
                prior_id = prior.get("attempt_id")
                matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == prior_id]
                terminal = all(isinstance(item, dict) and item.get("status") in {"completed", "late_completed", "failed", "interrupted"} for item in attempts)
                bound_prior = (isinstance(prior_id, str) and task.get("selected_attempt") in {None, prior_id}
                    and len(matches) == 1 and matches[0].get("status") in {"completed", "late_completed"}
                    and all(matches[0].get(field) == prior.get(field) for field in ("result_sha256", "output_file", "attempt_dir")))
                newer = any(isinstance(item, dict) and item.get("status") in {"completed", "late_completed"}
                    and str(item.get("attempt_id")) > str(prior_id) for item in attempts)
                if terminal and bound_prior and not newer:
                    for item in attempts:
                        if item.get("status") in {"completed", "late_completed"}:
                            snapshot = SECURITY.read_path(SECURITY.lexical_path(root, item.get("output_file")), "prior Reply history")
                            if snapshot.digest != item.get("result_sha256"):
                                raise ValueError("full-review prior Reply history hash changed")
                    attempts = [item for item in attempts if item.get("status") not in {"completed", "late_completed"}]
            if isinstance(attempts, list) and any(
                isinstance(attempt, dict) and attempt.get("status") in {"running", "completed", "late_completed"}
                for attempt in attempts
            ):
                return True
    return False


def _build_payload(root: Path, state: dict[str, Any], round_id: str) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    if not isinstance(round_state, dict):
        raise ValueError(f"reply round {round_id} is not registered")
    amendment, amendment_pointer, amendment_path, amendment_sha = _selected_amendment(root, state, round_id)
    role, source_pointer, source_path, source_sha, source_text = _selected_claim_source(root, state, round_id)
    try:
        claims = BUILDER.extract_claims(source_text)
    except ValueError as exc:
        raise ValueError(f"selected {role} claims cannot be extracted: {exc}") from exc
    anchor_file, anchor_sha = _validate_selected_claim_anchor(
        root, state, round_id, amendment, amendment_pointer, source_path
    )
    basis = amendment.get("claims_basis")
    basis_sha = basis.get("claims_sha256") if isinstance(basis, dict) else None
    if not SHA256_RE.fullmatch(basis_sha or ""):
        raise ValueError("selected amendment claims_basis.claims_sha256 is invalid")
    if sha256_json(claims) != basis_sha:
        raise ValueError("selected claims do not match amendment-review claims_basis")
    root_task_info = _bibliographic_payload(root, state, round_id)
    payload = dict(root_task_info)
    payload["claims"] = claims
    payload["reply_round_id"] = round_id
    payload["notice_round"] = round_state.get("notice_round")
    payload["application_number"] = round_state.get("application_number")
    payload["target_fetch"] = dict(root_task_info.get("target_fetch") or {})
    payload["claims_source"] = {
        "source_type": role,
        "basis": "selected_case_document",
        "fulltext_file": str(source_path.relative_to(root)),
        "fulltext_sha256": source_sha,
        "fulltext_char_count": len(source_text),
        "section_start_line": BUILDER._claims_bounds(source_text.splitlines())[0] + 1,
        "section_end_line": BUILDER._claims_bounds(source_text.splitlines())[1],
        "section_boundary": "eof",
        "claim_count": len(claims),
        "claim_numbers": [item["claim_number"] for item in claims],
        "extraction": "numbered_claim_markers_v1",
        "path": str(source_path.relative_to(root)),
        "sha256": source_sha,
        "claim_anchor_file": anchor_file,
        "claim_anchor_sha256": anchor_sha,
    }
    payload["reply_claims_source"] = {
        "role": role,
        "task_key": source_pointer.get("task_key"),
        "attempt_id": source_pointer.get("attempt_id"),
        "file_path": str(source_path.relative_to(root)),
        "file_sha256": source_sha,
    }
    payload["amendment_review"] = {
        "result_file": str(amendment_path.relative_to(root)),
        "result_sha256": amendment_sha,
        "task_key": amendment_pointer.get("task_key"),
        "attempt_id": amendment_pointer.get("attempt_id"),
    }
    missing = sorted(TASK_INFO_FIELDS - payload.keys())
    if missing:
        raise ValueError(f"root task_info.json is missing fields: {', '.join(missing)}")
    serialized = serialize_task_info(payload)
    return payload, {
        "claims_source": source_pointer,
        "amendment": amendment_pointer,
        "source_path": source_path,
    }, serialized


def _bibliographic_payload(root: Path, state: dict[str, Any], round_id: str) -> dict[str, Any]:
    """Read an exact selected case source when no root review was requested."""
    if (root / "task_info.json").exists():
        payload = _load_json(root / "task_info.json", "root task_info.json")
        payload["bibliographic_source"] = {
            "kind": "root_task_info", "path": "task_info.json",
            "sha256": SECURITY.read_path(root / "task_info.json", "root task_info.json").digest,
        }
        return payload
    round_state = state["reply_rounds"][round_id]
    selected = round_state.get("selected_case_documents", {})
    role = "original_publication" if isinstance(selected.get("original_publication"), dict) else "original_description"
    pointer, path, digest, text = _selected_case_document_source(root, state, round_id, role)
    # Validate the selected document's identity, immutable source and snapshots
    # before treating its observed metadata as this case's bibliographic basis.
    spec = importlib.util.spec_from_file_location("reply_task_info_basis_validator", ROOT / "scripts" / "validate_reply_round.py")
    assert spec and spec.loader
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    errors: list[str] = []
    manifest, _hashes = validator.validate_manifest(root, round_id, round_state, errors)
    if manifest is not None:
        validator.validate_selected_case_documents(root, state, round_id, round_state, manifest, require_all=True, errors=errors)
    if errors:
        raise ValueError("Reply bibliographic source is invalid: " + "; ".join(errors))
    def observed(pattern: str) -> str | None:
        match = re.search(pattern, text, re.MULTILINE | re.IGNORECASE)
        return match.group(1).strip() if match else None
    publication = observed(r"(?:公[开告](?:[（(]公告[）)])?号|publication(?:_number| number))\s*[:：]?\s*([A-Z]{2}\d+[A-Z]\d?)\b")
    title = observed(r"(?:发明名称|名称|patent_title|title)\s*[:：]\s*(.+)$")
    def date_for(label: str) -> str | None:
        value = observed(r"(?:" + label + r")\s*[:：]?\s*(\d{4}[-./]?\d{2}[-./]?\d{2})")
        return BUILDER._valid_date(re.sub(r"[-./]", "", value)) if value else None
    filing = date_for(r"申请日|filing_date|filing date")
    public_date = date_for(r"公开日|公告日|publication_date|publication date")
    priority = date_for(r"优先权日|priority_date|priority date")
    cutoff = priority or filing
    return {
        "task_id": publication or round_state["application_number"],
        "publication_number": publication, "patent_title": title,
        "identity_kind": "publication_number" if publication else "application_number",
        "abstract": "", "ipc_classifications": [], "applicant_type": "unknown",
        "priority_dates": [priority] if priority else [], "filing_date": filing,
        "publication_date": public_date, "prior_art_cutoff_date": cutoff,
        "date_boundary_status": "confirmed" if cutoff else "blocked",
        "target_fetch": {},
        "bibliographic_source": {
            "kind": "selected_case_document", "role": role,
            "path": str(path.relative_to(root)), "sha256": digest,
            **{key: pointer[key] for key in ("task_key", "attempt_id", "result_file", "result_sha256")},
        },
    }


def build_reply_task_info(
    workspace_root: Path,
    notice_round: int | None = None,
    expected_revision: int | None = None,
    *,
    round_id: str | None = None,
) -> dict[str, Any]:
    root = Path(workspace_root).resolve()
    round_id = _round_id(notice_round, round_id)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a non-negative integer")
    state_path = root / "workflow_state.json"
    info: dict[str, Any] = {}

    def build_operations(state: dict[str, Any]):
        nonlocal info
        rounds = state.get("reply_rounds")
        round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
        if not isinstance(round_state, dict):
            raise ValueError(f"reply round {round_id} is not registered")
        if round_state.get("status") == "awaiting_full_review":
            raise ValueError("awaiting_full_review requires a checked full-review handoff before building reply task_info")
        if round_state.get("status") not in {"amendment_reviewed", "reply_prechecked"}:
            raise ValueError("reply task_info requires a reviewed amendment")
        if round_state.get("full_review_handoff") is not None:
            spec = importlib.util.spec_from_file_location("reply_task_info_handoff", ROOT / "scripts/resume_reply_full_review.py")
            assert spec and spec.loader
            handoff = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(handoff)
            errors = handoff.validate_frozen_handoff(root, round_state["full_review_handoff"])
            if errors:
                raise ValueError("invalid full-review handoff: " + "; ".join(errors))
        if _downstream_started(state, round_id, root):
            raise ValueError("cannot build reply task_info after downstream reply work has started")
        payload, bindings, serialized = _build_payload(root, state, round_id)
        digest = hashlib.sha256(serialized).hexdigest()
        output_rel = f"reply_rounds/{round_id}/oa_{round_id[3:5]}_task_info.json"
        if round_state.get("full_review_handoff") is not None:
            output_rel = f"reply_rounds/{round_id}/full_review_task_info/{digest}.json"
        snapshot_rel = f".reply-snapshots/{digest}.json"
        info = {"payload": payload, "serialized": serialized, "digest": digest, "output_rel": output_rel, "snapshot_rel": snapshot_rel, **bindings}
        existing = {
            round_state.get("oa_task_info_file"), round_state.get("oa_task_info_sha256"),
            round_state.get("oa_task_info_snapshot_file"),
        }
        desired = {output_rel, digest, snapshot_rel}
        if existing == desired:
            return UPDATER._NO_STATE_CHANGE
        if any(item is not None for item in existing):
            raise ValueError("reply task_info binding already exists with different content")
        return [
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_task_info_file", "value": output_rel},
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_task_info_sha256", "value": digest},
            {"op": "add", "path": f"/reply_rounds/{round_id}/oa_task_info_snapshot_file", "value": snapshot_rel},
        ]

    def before_replace() -> None:
        if not info:
            return
        SECURITY.install_bytes(root / info["output_rel"], info["serialized"], allow_existing_same=True, label="reply task_info")
        SECURITY.install_bytes(root / info["snapshot_rel"], info["serialized"], allow_existing_same=True, label="reply task_info snapshot")

    new_revision = UPDATER.update_state_checked(state_path, expected_revision, build_operations, before_replace=before_replace)
    state = _load_json(state_path, "workflow_state.json")
    round_state = state.get("reply_rounds", {}).get(round_id, {})
    return {
        "status": "reused" if new_revision == expected_revision else "registered",
        "reply_round_id": round_id,
        "revision": new_revision,
        "oa_task_info_file": round_state.get("oa_task_info_file"),
        "oa_task_info_sha256": round_state.get("oa_task_info_sha256"),
        "oa_task_info_snapshot_file": round_state.get("oa_task_info_snapshot_file"),
        "claims": info.get("payload", {}).get("claims"),
    }


build_task_info = build_reply_task_info


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--notice-round", type=int)
    parser.add_argument("--round-id")
    parser.add_argument("--expected-revision", required=True, type=int)
    args = parser.parse_args()
    try:
        result = build_reply_task_info(args.workspace_root, args.notice_round, args.expected_revision, round_id=args.round_id)
    except (OSError, UnicodeError, ValueError, SECURITY.SecurityError) as exc:
        print(f"REPLY_TASK_INFO_BUILD_FAILED: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
