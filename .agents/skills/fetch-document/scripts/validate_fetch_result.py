#!/usr/bin/env python3
"""Validate one fetch result without loading its full text into model context."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import re
import stat
import sys
import unicodedata
import urllib.parse
from pathlib import Path


CONTRACT_PATH = Path(__file__).parents[1] / "references/result-contract.json"
LOCAL_PDF_OCR_SOURCES = {"local_pdf", "paddleocr_vl", "deepseek_ocr_2"}
LOCAL_TARGET_PUBLIC_PDF_SOURCES = {"local_public_pdf", "pypdf", "paddleocr_vl", "deepseek_ocr_2"}
CASE_DOCUMENT_ROLES = {
    "previous_office_action",
    "applicant_statement",
    "amended_claims",
    "unchanged_declaration",
    "current_claims",
    "original_publication",
    "original_claims",
    "original_description",
    "original_drawings",
    "original_abstract",
    "original_abstract_drawings",
}
CASE_COPY_RE = re.compile(
    r"^reply_rounds/(oa_(\d{2})_reply)/inputs/([a-z0-9_]+)/([0-9a-f]{64})(\.[^/]+)$"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANUAL_INPUT_RE = re.compile(
    r"^manual_inputs/(patent_pdf|paper_fulltext|external_document|review_support_document)/([0-9a-f]{64})(\.[a-z0-9]{1,10})$"
)
CASE_TASK_RE = re.compile(r"^case-document:(oa_(\d{2})):([a-z0-9_]+)$")
PROACTIVE_CLAIMS_INPUT_RE = re.compile(
    r"^proactive_amendments/inputs/amended_claims/([0-9a-f]{64})(\.[a-z0-9]{1,10})$"
)
PROACTIVE_PUBLIC_INPUT_RE = re.compile(
    r"^proactive_amendments/inputs/public_text/([0-9a-f]{64})(\.[a-z0-9]{1,10})$"
)
PROACTIVE_CLAIMS_TASK_RE = re.compile(
    r"^proactive_amended_claims$"
)
PROACTIVE_CLAIMS_MODES = {"proactive_amended_claims"}
SUPPORT_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
CN_A_PUBLICATION_RE = re.compile(r"^CN\d+A$")
CN_APPLICATION_RE = re.compile(r"^\d{13}$")
TARGET_APPLICATION_STATUSES = {
    "not_requested", "passed", "no_match", "ambiguous", "mismatch", "missing", "unavailable", "invalid",
}
CASE_DOCUMENT_APPLICATION_OBSERVATIONS = {"not_present", "unreadable"}
USER_IDENTITY_BASIS = "user_assertion"
USER_ASSERTION_BASIS_TYPES = {
    "renamed_filename",
    "prior_user_explanation",
    "renamed_filename_and_prior_user_explanation",
}
USER_ASSERTION_CASE_ASSOCIATION = "same_case_workspace"


def _load_history_contract():
    """Load the pure workflow history validator without service dependencies."""

    contract_path = Path(__file__).resolve().parents[4] / "scripts" / "web_history_contract.py"
    spec = importlib.util.spec_from_file_location("fetch_result_web_history_contract", contract_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("workflow web history contract is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_material_source_contract():
    path = Path(__file__).resolve().parents[4] / "scripts" / "material_intake.py"
    spec = importlib.util.spec_from_file_location("fetch_result_material_source", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("workflow material source contract is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _registered_history_attempt_dir(workspace_root: Path, value: object) -> Path | None:
    if not isinstance(value, str) or not value or Path(value).is_absolute() or "\\" in value:
        return None
    relative = Path(value)
    if any(part in {"", ".", ".."} for part in relative.parts):
        return None
    candidate = workspace_root / relative
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace_root.resolve(strict=True))
    except (OSError, ValueError):
        return None
    cursor = workspace_root
    for part in relative.parts:
        cursor = cursor / part
        try:
            info = cursor.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
    return resolved


def load_contract() -> dict:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_staged_source(
    workspace_root: Path,
    path_value: object,
    digest_value: object,
    kind: str,
    label: str,
    errors: list[str],
    *,
    require_pdf: bool = False,
) -> Path | None:
    # Ordinary local inputs use the manual_inputs namespace.  Proactive
    # amendment inputs are deliberately kept in their own immutable pair
    # namespace, but use the same path/hash/magic checks.
    if kind == "proactive_amended_claims":
        match = PROACTIVE_CLAIMS_INPUT_RE.fullmatch(path_value) if isinstance(path_value, str) else None
        digest_group = 1
    elif kind == "proactive_public_text":
        match = PROACTIVE_PUBLIC_INPUT_RE.fullmatch(path_value) if isinstance(path_value, str) else None
        digest_group = 1
    else:
        match = MANUAL_INPUT_RE.fullmatch(path_value) if isinstance(path_value, str) else None
        digest_group = 2
    if match is None or (kind not in {"proactive_amended_claims", "proactive_public_text"} and match.group(1) != kind):
        errors.append(f"{label} must use a staged content-addressed {kind} path")
        return None
    digest = match.group(digest_group)
    if digest_value is not None and digest_value != digest:
        errors.append(f"{label} source hash mismatch")
        return None
    candidate = workspace_root / path_value
    try:
        resolved = candidate.resolve()
        resolved.relative_to(workspace_root)
    except (OSError, ValueError):
        errors.append(f"{label} source copy escapes workspace_root")
        return None
    cursor = candidate
    while cursor != workspace_root:
        if cursor.is_symlink():
            errors.append(f"{label} source copy contains a symlink")
            return None
        cursor = cursor.parent
    if not resolved.is_file():
        errors.append(f"{label} source copy is missing")
        return None
    if require_pdf:
        with resolved.open("rb") as handle:
            if handle.read(5) != b"%PDF-":
                errors.append(f"{label} source copy is not a PDF")
                return None
    if sha256_file(resolved) != digest:
        errors.append(f"{label} source hash mismatch")
        return None
    return resolved


def template_for_mode(
    mode: str, contract: dict, *, input_origin: str | None = None,
    task_id: str | None = None,
) -> dict:
    mode_contract = contract["modes"].get(mode)
    if mode_contract is None:
        raise ValueError(f"unknown mode: {mode}")
    origins = mode_contract.get("input_origins", [])
    if input_origin is not None and input_origin not in origins:
        raise ValueError(f"invalid input_origin for {mode}: {input_origin}")
    fields = (
        contract["common_required"]
        + mode_contract["required"]
        + mode_contract.get("identity_fields", [])
        + mode_contract.get("optional", [])
    )
    template = {field: None for field in fields}
    template["mode"] = mode
    if "input_origin" in template:
        template["input_origin"] = input_origin
    if task_id is not None:
        template["task_id"] = task_id
    template["attempts"] = []
    if "priority_dates" in template:
        template["priority_dates"] = []
    if "identity_check" in template:
        template["identity_check"] = {
            field: None for field in (
                mode_contract.get("identity_required", [])
                + mode_contract.get("identity_optional", [])
            )
        }
    return template


def workspace_publication_number(
    workspace_root: Path, *, registered_attempt: dict | None = None,
    workflow_state: dict | None = None, task_key: str | None = None,
    attempt_id: str | None = None,
) -> str:
    if not workspace_root.is_absolute():
        raise ValueError("workspace_root must be absolute")
    scripts = Path(__file__).resolve().parents[4] / "scripts"
    if workflow_state is None and (workspace_root / "workflow_state.json").exists():
        spec = importlib.util.spec_from_file_location("fetch_identity_state", scripts / "update_workflow_state.py")
        assert spec and spec.loader
        updater = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(updater)
        payload, _mode = updater.read_state_readonly(workspace_root / "workflow_state.json")
        workflow_state = json.loads(payload)
    task = workflow_state.get("tasks", {}).get(task_key) if isinstance(workflow_state, dict) else None
    if registered_attempt is None and isinstance(task, dict):
        matches = [item for item in task.get("attempts", []) if item.get("attempt_id") == attempt_id]
        if len(matches) == 1:
            registered_attempt = matches[0]
    if isinstance(registered_attempt, dict) and registered_attempt.get("reply_round_id"):
        spec = importlib.util.spec_from_file_location("fetch_identity_reply", scripts / "reply_fetch_context.py")
        assert spec and spec.loader
        context = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(context)
        expected = registered_attempt.get("reply_fetch_context")
        if not isinstance(expected, dict) or not isinstance(workflow_state, dict):
            raise ValueError("Reply Fetch requires its registered identity context")
        observed = context.derive(workspace_root, workflow_state, registered_attempt["reply_round_id"], registered_attempt.get("doc_id"))
        if observed != expected:
            raise ValueError("Reply Fetch identity context changed")
        return observed["task_id"]
    if isinstance(task, dict) and task.get("reply_round_id"):
        raise ValueError("Reply Fetch requires its registered attempt identity context")
    try:
        task_info = json.loads((workspace_root.resolve() / "task_info.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"comparative_docs requires readable task_info.json: {exc}") from exc
    publication_number = task_info.get("publication_number") if isinstance(task_info, dict) else None
    if not isinstance(publication_number, str) or not publication_number.strip():
        raise ValueError("comparative_docs requires task_info.json publication_number")
    return publication_number


def normalize_application_number(value: object) -> str:
    normalized = (
        re.sub(r"[^A-Za-z0-9]", "", unicodedata.normalize("NFKC", value)).upper()
        if isinstance(value, str) else ""
    )
    if normalized.startswith("CN"):
        normalized = normalized[2:]
    # Google Patents often displays a CN application as CN<application>A;
    # the trailing A is the publication suffix, not part of the application.
    if normalized.endswith("A") and normalized[:-1].isdigit():
        normalized = normalized[:-1]
    return normalized


def application_numbers_equal(left: object, right: object) -> bool:
    """Compare application identities after formatting normalization.

    Empty values never compare equal.  This prevents a missing PDF identity
    from being treated as a successful match merely because both sides were
    normalized to an empty string.
    """
    normalized_left = normalize_application_number(left)
    normalized_right = normalize_application_number(right)
    return bool(normalized_left and normalized_right and normalized_left == normalized_right)


def _registered_case_document_attempt(
    workspace_root: Path,
    task_key: str,
    attempt_id: str,
    errors: list[str],
) -> dict | None:
    """Load the one state attempt allowed to authorize a user-assertion result."""
    state_path = workspace_root / "workflow_state.json"
    if state_path.is_symlink() or not state_path.is_file():
        errors.append("case_document user assertion requires workflow_state.json with a registered attempt")
        return None
    try:
        state_path.resolve(strict=True).relative_to(workspace_root)
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        errors.append("case_document user assertion requires a readable workflow_state.json")
        return None
    tasks = state.get("tasks") if isinstance(state, dict) else None
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != "fetch":
        errors.append("case_document user assertion requires a registered fetch task")
        return None
    attempts = task.get("attempts")
    matches = [
        item for item in attempts
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    if len(matches) != 1:
        errors.append("case_document user assertion requires one registered attempt")
        return None
    attempt = matches[0]
    if attempt.get("status") not in {"running", "completed", "late_completed"}:
        errors.append("case_document user assertion requires a live or completed registered attempt")
        return None
    return attempt


def _validate_user_identity_assertion_shape(
    assertion: object,
    *,
    result: dict,
    registered_attempt: dict | None,
    role: object,
    errors: list[str],
) -> bool:
    """Validate a user assertion's explicit case/document binding.

    A user assertion is an input provenance record, not OCR evidence.  The
    start-attempt helper adds the immutable copy and attempt bindings; this
    validator then requires the result to echo those bindings exactly.
    """
    if not isinstance(assertion, dict):
        errors.append("case_document identity_check user_identity_assertion is required")
        return False
    valid = True
    basis_type = assertion.get("basis_type")
    if basis_type not in USER_ASSERTION_BASIS_TYPES:
        errors.append("case_document user_identity_assertion basis_type is invalid")
        valid = False
    document_type = assertion.get("document_type")
    if document_type != role:
        errors.append("case_document user_identity_assertion document type does not match role")
        valid = False
    if assertion.get("case_association") != USER_ASSERTION_CASE_ASSOCIATION:
        errors.append("case_document user_identity_assertion case association is invalid")
        valid = False
    statement = assertion.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        errors.append("case_document user_identity_assertion statement is required")
        valid = False

    if not isinstance(registered_attempt, dict):
        errors.append("case_document user assertion requires the registered attempt binding")
    binding_source = registered_attempt if isinstance(registered_attempt, dict) else result
    expected_bindings = {
        "source_copy_path": result.get("source_copy_path"),
        "source_copy_sha256": result.get("source_copy_sha256"),
        "case_document_role": role,
        "reply_round_id": result.get("reply_round_id"),
        "application_number": result.get("application_number"),
        "task_key": result.get("task_key"),
        "attempt_id": result.get("attempt_id"),
        "attempt_dir": result.get("attempt_dir"),
    }
    expected_bindings.update({
        field: binding_source[field]
        for field in ("task_key", "attempt_id", "attempt_dir")
        if isinstance(registered_attempt, dict) and field in binding_source
    })
    # Every assertion must bind to the exact staged material, case round,
    # application and newly registered immutable attempt.
    for field, expected in expected_bindings.items():
        actual = assertion.get(field)
        if field == "application_number":
            matches = application_numbers_equal(actual, expected)
        else:
            matches = actual == expected
        if not matches:
            errors.append(f"case_document user_identity_assertion {field} does not match registered material")
            valid = False
    if isinstance(registered_attempt, dict):
        registered_assertion = registered_attempt.get("user_identity_assertion")
        if not isinstance(registered_assertion, dict):
            errors.append("case_document user_identity_assertion is missing from the registered attempt")
            valid = False
        elif assertion != registered_assertion:
            errors.append("case_document user_identity_assertion does not match the registered attempt")
            valid = False
    return valid


def validate_case_document_user_identity(
    result: dict, errors: list[str], workspace_root: Path,
    registered_attempt: dict | None = None,
) -> bool:
    """Validate the PDF/no-visible-application-number user-confirmation path.

    Returns ``True`` when the result uses this path.  The normal identity path
    remains unchanged when ``identity_basis`` is absent.
    """
    identity = result.get("identity_check")
    if not isinstance(identity, dict):
        return False
    basis = identity.get("identity_basis")
    assertion = identity.get("user_identity_assertion")
    observation = identity.get("application_number_observation")
    user_path = basis is not None or assertion is not None or observation is not None
    if not user_path:
        return False
    if basis != USER_IDENTITY_BASIS:
        errors.append("case_document identity_check identity_basis must be user_assertion")
    if identity.get("observed_application_number") is not None:
        errors.append("case_document user assertion requires observed_application_number=null")
    if observation not in CASE_DOCUMENT_APPLICATION_OBSERVATIONS:
        errors.append("case_document application_number_observation is invalid")
    role = result.get("case_document_role")
    copy_path = result.get("source_copy_path")
    copy_sha = result.get("source_copy_sha256")
    copy_match = CASE_COPY_RE.fullmatch(copy_path) if isinstance(copy_path, str) else None
    if copy_match is None or not copy_path.casefold().endswith(".pdf"):
        errors.append("case_document user assertion requires a staged PDF source copy")
    else:
        try:
            candidate = workspace_root / copy_path
            cursor = workspace_root
            for part in Path(copy_path).parts:
                cursor /= part
                if cursor.is_symlink():
                    raise ValueError("source copy contains a symlink")
            copy = candidate.resolve(strict=True)
            copy.relative_to(workspace_root)
            if not copy.is_file() or copy.read_bytes()[:5] != b"%PDF-":
                errors.append("case_document user assertion source copy is not a readable PDF")
        except (OSError, ValueError):
            errors.append("case_document user assertion source copy is unsafe")
    _validate_user_identity_assertion_shape(
        assertion,
        result=result,
        registered_attempt=registered_attempt,
        role=role,
        errors=errors,
    )
    return True


def bind_user_identity_assertion(
    assertion: object,
    *,
    source_copy_path: str,
    source_copy_sha256: str,
    case_document_role: str,
    reply_round_id: str,
    application_number: str,
    task_key: str | None = None,
    attempt_id: str | None = None,
    attempt_dir: str | None = None,
) -> dict:
    """Attach immutable material/round/attempt identity to a user assertion."""
    if not isinstance(assertion, dict):
        raise ValueError("user_identity_assertion must be an object")
    required = {
        "basis_type": assertion.get("basis_type"),
        "document_type": assertion.get("document_type"),
        "case_association": assertion.get("case_association"),
        "statement": assertion.get("statement"),
    }
    if required["basis_type"] not in USER_ASSERTION_BASIS_TYPES:
        raise ValueError("user_identity_assertion basis_type is invalid")
    if required["document_type"] != case_document_role:
        raise ValueError("user_identity_assertion document_type does not match case_document_role")
    if required["case_association"] != USER_ASSERTION_CASE_ASSOCIATION:
        raise ValueError("user_identity_assertion case_association is invalid")
    if not isinstance(required["statement"], str) or not required["statement"].strip():
        raise ValueError("user_identity_assertion statement is required")
    existing_bindings = {
        "source_copy_path": source_copy_path,
        "source_copy_sha256": source_copy_sha256,
        "case_document_role": case_document_role,
        "reply_round_id": reply_round_id,
        "application_number": application_number,
    }
    if task_key is not None:
        existing_bindings["task_key"] = task_key
    if attempt_id is not None:
        existing_bindings["attempt_id"] = attempt_id
    if attempt_dir is not None:
        existing_bindings["attempt_dir"] = attempt_dir
    for field, expected in existing_bindings.items():
        if field not in assertion:
            continue
        actual = assertion[field]
        matches = application_numbers_equal(actual, expected) if field == "application_number" else actual == expected
        if not matches:
            raise ValueError(f"user_identity_assertion {field} does not match registered material")
    bound = dict(assertion)
    bound.update(existing_bindings)
    return bound


def normalize_doc_id(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""


def _v7_file(workspace_root: Path, relative: object, label: str, errors: list[str]) -> Path | None:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        errors.append(f"{label} must be a case-relative path")
        return None
    path = Path(relative)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        errors.append(f"{label} must be a safe case-relative path")
        return None
    current = workspace_root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            errors.append(f"{label} contains a symlink")
            return None
    try:
        info = current.lstat()
    except OSError:
        errors.append(f"{label} is missing")
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        errors.append(f"{label} must be a unique regular file")
        return None
    return current


def _v7_date(value: object) -> datetime.date | None:
    if not isinstance(value, str):
        return None
    try:
        if re.fullmatch(r"[0-9]{8}", value):
            return datetime.datetime.strptime(value, "%Y%m%d").date()
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return datetime.date.fromisoformat(value)
    except ValueError:
        pass
    return None


def _v7_identity_equal(kind: object, observed: object, requested: object) -> bool:
    if not isinstance(observed, str) or not isinstance(requested, str):
        return False
    if kind == "publication_number":
        return normalize_doc_id(observed) == normalize_doc_id(requested)
    if kind == "doi":
        def doi(value: str) -> str:
            value = value.strip()
            value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.IGNORECASE)
            return value.casefold()
        return doi(observed) == doi(requested)
    if kind == "url":
        return observed.strip() == requested.strip()
    return observed.strip().casefold() == requested.strip().casefold()


def _v7_evidence(workspace_root: Path, value: object, label: str, errors: list[str]) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("locator"), str) or not value["locator"].strip():
        errors.append(f"{label} needs a typed path/hash/locator record")
        return
    evidence_file = _v7_file(workspace_root, value.get("path"), label, errors)
    digest = value.get("sha256")
    if evidence_file is not None and (not isinstance(digest, str) or sha256_file(evidence_file) != digest):
        errors.append(f"{label} hash differs from raw evidence")


def _validate_v7_fetch(
    result: dict, mode: str, task_key: str, attempt_id: str,
    workspace_root: Path, registered_attempt: dict | None,
    workflow_state: dict | None,
) -> list[str]:
    """Validate source, raw evidence and normalized bytes against the attempt.

    Identity/date findings are separate from successful normalization: an
    unverified candidate may be read, but cannot become Compare evidence.
    """
    errors: list[str] = []
    if not isinstance(registered_attempt, dict) or registered_attempt.get("contract_version") != 7:
        return ["v7 Fetch requires its registered contract-7 attempt"]
    if not isinstance(workflow_state, dict) or workflow_state.get("contract_version") != 7:
        return ["v7 Fetch requires its registered contract-7 state"]
    contract = load_contract()
    mode_contract = contract["modes"][mode]
    required = set(contract["common_required"]) | set(mode_contract["required"])
    missing = sorted(required - result.keys())
    if missing:
        errors.append("missing fields: " + ", ".join(missing))
    for name, expected in (
        ("task_key", task_key), ("attempt_id", attempt_id),
        ("task_id", workflow_state.get("task_id")), ("mode", mode),
        ("fetch_contract_version", 7), ("source", registered_attempt.get("source")),
        ("purpose", registered_attempt.get("purpose", "document_review")),
    ):
        if result.get(name) != expected:
            errors.append(f"{name} differs from registered Fetch attempt")
    if result.get("method") not in mode_contract["methods"]:
        errors.append(f"invalid method for {mode}")
    if result.get("status") not in contract["statuses"]:
        errors.append("invalid status")
    source = result.get("source")
    if not isinstance(source, dict) or source.get("provenance") not in {"user", "material_citation", "retrieval"}:
        errors.append("source provenance is invalid")
    else:
        if source["provenance"] == "retrieval" and not isinstance(source.get("source_round_id"), str):
            errors.append("retrieval source needs a real round ID")
        if source["provenance"] != "retrieval" and source.get("source_round_id") is not None:
            errors.append("direct source_round_id must be null")
    if result.get("purpose") not in {"document_review", "novelty_search", "gap_search", "common_knowledge_evidence"}:
        errors.append("purpose is invalid")
    coordination = workflow_state.get("coordination", {})
    materials = coordination.get("materials", {}) if isinstance(coordination, dict) else {}
    material_id = source.get("source_material_id") if isinstance(source, dict) else None
    material = materials.get(material_id) if isinstance(materials, dict) else None
    if not isinstance(material, dict):
        errors.append("source material is not registered")
    else:
        source_file = _v7_file(workspace_root, material.get("path"), "source material", errors)
        if source_file is not None and sha256_file(source_file) != material.get("sha256"):
            errors.append("source material hash differs from registration")
    if mode == "candidate_document":
        candidate_id = source.get("source_candidate_id") if isinstance(source, dict) else None
        candidates = coordination.get("candidates", {}) if isinstance(coordination, dict) else {}
        candidate = candidates.get(candidate_id) if isinstance(candidates, dict) else None
        if not isinstance(candidate, dict) or candidate.get("material_id") != material_id:
            errors.append("source candidate/material binding is invalid")
        elif candidate.get("source_artifact") is not None:
            try:
                if not isinstance(material, dict):
                    raise ValueError("candidate source material is missing")
                normalized_path, normalized_sha = _load_material_source_contract().resolve_candidate_normalization_source(workspace_root, workflow_state, material, candidate)
                normalized = _v7_file(workspace_root, normalized_path, "candidate normalized source", errors)
                if normalized is not None and sha256_file(normalized) != normalized_sha:
                    errors.append("candidate normalized source hash mismatch")
            except (ValueError, OSError) as exc:
                errors.append(f"candidate normalized source is invalid: {exc}")
        if task_key != f"fetch_candidate_{candidate_id}":
            errors.append("candidate task key differs from source candidate")
        for name in ("doc_type", "doc_id", "identity_kind"):
            if result.get(name) != registered_attempt.get(name):
                errors.append(f"{name} differs from registered candidate identity")
        if result.get("doc_type") not in {"patent", "paper", "external"}:
            errors.append("doc_type is invalid")
        identity = result.get("identity_check")
        if not isinstance(identity, dict) or identity.get("status") not in {"verified", "unverified", "ambiguous", "mismatch"}:
            errors.append("identity_check status is invalid")
        elif identity["status"] == "verified":
            observed = identity.get("observed_identity")
            requested_kind, requested_id = result.get("identity_kind"), result.get("doc_id")
            if not isinstance(observed, dict) or observed.get("kind") != requested_kind or not isinstance(requested_id, str):
                errors.append("verified identity kind does not match requested document")
            else:
                observed_id = observed.get("value")
                if not _v7_identity_equal(requested_kind, observed_id, requested_id):
                    errors.append("verified observed identity does not match requested document")
            _v7_evidence(workspace_root, identity.get("evidence"), "identity evidence", errors)
        try:
            task_info = json.loads((workspace_root / "task_info.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            task_info = None
        date_status = result.get("publication_date_status")
        if date_status not in {"verified", "unverified", "unavailable", "not_applicable"}:
            errors.append("publication_date_status is invalid")
        elif date_status == "verified":
            publication_date = _v7_date(result.get("publication_date"))
            if publication_date is None:
                errors.append("verified publication date must be a real calendar date")
            _v7_evidence(workspace_root, result.get("publication_date_evidence"), "publication date evidence", errors)
            cutoff = _v7_date(task_info.get("prior_art_cutoff_date")) if isinstance(task_info, dict) else None
            if result.get("status") == "success" and result.get("purpose") != "document_review" and (cutoff is None or publication_date is None or publication_date >= cutoff):
                errors.append("prior-art publication date must precede the case cutoff")
        elif date_status == "not_applicable":
            if result.get("doc_type") != "external" or result.get("purpose") != "document_review":
                errors.append("evidence-use publication date cannot be not_applicable")
        if result.get("status") == "success" and result.get("purpose") != "document_review" and date_status != "verified":
            errors.append("evidence-use candidate needs verified publication date")
        if result.get("status") == "success" and result.get("doc_type") == "external" and result.get("purpose") != "document_review":
            archive = result.get("archive_evidence")
            if not isinstance(archive, dict):
                errors.append("external prior art requires a historical archive receipt")
            else:
                try:
                    history = _load_history_contract()
                    selected = history.validate_archive_receipt(
                        workspace_root, workspace_root / registered_attempt["attempt_dir"], archive,
                        expected_url=str(result.get("doc_id")),
                        expected_cutoff=task_info.get("prior_art_cutoff_date") if isinstance(task_info, dict) else None,
                        expected_body_file=result.get("file_path"),
                        expected_body_sha256=result.get("fulltext_sha256"),
                        method=result.get("method"), result=result, attempt=registered_attempt,
                        errors=errors,
                    )
                    if selected is None:
                        errors.append("external prior art lacks a selected historical body")
                except (KeyError, ValueError, TypeError) as exc:
                    errors.append(f"historical archive evidence invalid: {exc}")
    else:
        if not isinstance(source, dict) or source.get("source_candidate_id") is not None:
            errors.append("material normalization cannot bind a prior-art candidate")
        if result.get("purpose") != "document_review":
            errors.append("material normalization purpose must be document_review")
        if result.get("doc_id") is not None or result.get("identity_check") is not None:
            errors.append("material normalization does not establish document identity")
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        errors.append("attempts must be a non-empty array")
    else:
        for index, item in enumerate(attempts):
            if not isinstance(item, dict) or not isinstance(item.get("source"), str) or item.get("status") not in {"success", "failed", "partial"}:
                errors.append(f"attempts[{index}] needs source and status")
                continue
            if item.get("status") == "success":
                evidence_path = item.get("raw_evidence_path") or item.get("source_copy_path")
                evidence_hash = item.get("raw_evidence_sha256") or item.get("source_copy_sha256")
                evidence_file = _v7_file(workspace_root, evidence_path, f"attempts[{index}] raw evidence", errors)
                if evidence_file is not None and (not isinstance(evidence_hash, str) or sha256_file(evidence_file) != evidence_hash):
                    errors.append(f"attempts[{index}] raw evidence hash mismatch")
                if item.get("source") not in {"local_text", "local_html", "local_pdf", "existing_file", "pypdf", "paddleocr_vl", "deepseek_ocr_2"} and not item.get("source_url"):
                    errors.append(f"attempts[{index}] provider source URL is missing")
        if mode == "candidate_document":
            raw_bindings = {
                (item.get("raw_evidence_path") or item.get("source_copy_path"), item.get("raw_evidence_sha256") or item.get("source_copy_sha256"))
                for item in attempts if isinstance(item, dict) and item.get("status") == "success"
            }
            evidence_records = [
                result.get("identity_check", {}).get("evidence") if isinstance(result.get("identity_check"), dict) else None,
                result.get("publication_date_evidence"),
            ]
            for label, evidence in zip(("identity", "publication date"), evidence_records):
                if isinstance(evidence, dict) and (evidence.get("path"), evidence.get("sha256")) not in raw_bindings:
                    errors.append(f"{label} evidence is not bound to a successful raw acquisition")
    if result.get("status") == "success":
        expected_file = registered_attempt.get("fulltext_output_file")
        if result.get("file_path") != expected_file:
            errors.append("file_path differs from registered fulltext output")
        fulltext = _v7_file(workspace_root, expected_file, "normalized fulltext", errors)
        if fulltext is not None:
            if fulltext.suffix != ".md":
                errors.append("normalized fulltext must be Markdown")
            fulltext_bytes = fulltext.read_bytes()
            if result.get("fulltext_sha256") != hashlib.sha256(fulltext_bytes).hexdigest():
                errors.append("normalized fulltext hash mismatch")
            try:
                count = len(fulltext_bytes.decode("utf-8"))
            except UnicodeError:
                errors.append("normalized fulltext is not UTF-8")
            else:
                if result.get("char_count") != count or count == 0:
                    errors.append("normalized fulltext char_count mismatch or empty")
        if result.get("error_code") is not None or result.get("error") is not None:
            errors.append("successful Fetch needs null error fields")
    elif result.get("file_path") is not None:
        errors.append("non-success Fetch file_path must be null")
    if result.get("status") == "failed":
        if not isinstance(result.get("error_code"), str) or not result["error_code"].strip():
            errors.append("failed Fetch needs a nonempty error_code")
        if not isinstance(result.get("error"), str) or not result["error"].strip():
            errors.append("failed Fetch needs a nonempty error")
        if result.get("fulltext_sha256") is not None or result.get("char_count") != 0:
            errors.append("failed Fetch cannot claim normalized fulltext")
    return errors


def validate_target_application_identity(
    result: dict, errors: list[str], workspace_root: Path,
    registered_attempt: dict | None = None,
) -> None:
    fields = (
        "requested_application_number", "resolved_publication_number",
        "observed_application_number", "application_identity_status",
    )
    present = [field in result for field in fields]
    if not any(present):
        return  # Legacy publication-number target results remain readable.
    missing = [field for field in fields if field not in result]
    if missing:
        errors.append("target application identity fields must be complete: " + ", ".join(missing))
        return
    requested = result["requested_application_number"]
    resolved = result["resolved_publication_number"]
    observed = result["observed_application_number"]
    identity_status = result["application_identity_status"]
    if identity_status not in TARGET_APPLICATION_STATUSES:
        errors.append("target application_identity_status is invalid")
        return
    if requested is None:
        if identity_status != "not_requested":
            errors.append("publication-number target must use application_identity_status=not_requested")
        if resolved is not None and normalize_doc_id(resolved) != normalize_doc_id(result.get("doc_id")):
            errors.append("publication-number target resolved_publication_number must match doc_id")
        return
    if not isinstance(requested, str) or CN_APPLICATION_RE.fullmatch(normalize_application_number(requested)) is None:
        errors.append("target requested_application_number is invalid")
    attempts = [attempt for attempt in result.get("attempts", []) if isinstance(attempt, dict)]
    discovery_attempts = [
        attempt for attempt in attempts
        if attempt.get("source") == "google_patents_application_discovery"
    ]
    direct_known_publication = not discovery_attempts
    local_attempts = [
        attempt for attempt in attempts
        if attempt.get("source") == "local_public_pdf"
        and attempt.get("application_identity_status") == identity_status
    ]
    local_public_pdf = result.get("method") == "public_pdf" and bool(local_attempts)
    if local_public_pdf:
        if len(local_attempts) != 1 or local_attempts[0].get("status") != "success":
            errors.append("local public PDF identity attempt must be exactly one successful attempt")
        else:
            local_attempt = local_attempts[0]
            copy_path = local_attempt.get("source_copy_path")
            copy_sha256 = local_attempt.get("source_copy_sha256")
            registered_source = registered_attempt.get("local_pdf_source") if isinstance(registered_attempt, dict) else None
            if isinstance(registered_source, dict):
                if result.get("local_pdf_source") != registered_source:
                    errors.append("target local_pdf_source differs from the registered attempt")
                if copy_path != registered_source.get("path") or copy_sha256 != registered_source.get("sha256"):
                    errors.append("local public PDF source copy differs from the registered material path/hash")
                registered_pdf = _v7_file(
                    workspace_root, registered_source.get("path"), "registered target PDF", errors,
                )
                if registered_pdf is not None:
                    try:
                        with registered_pdf.open("rb") as handle:
                            if handle.read(5) != b"%PDF-":
                                errors.append("registered target local source is not a PDF")
                    except OSError as exc:
                        errors.append(f"registered target local PDF cannot be read: {exc}")
                    if sha256_file(registered_pdf) != registered_source.get("sha256"):
                        errors.append("registered target local PDF hash mismatch")
            else:
                public_kind = "proactive_public_text" if (
                    isinstance(copy_path, str)
                    and PROACTIVE_PUBLIC_INPUT_RE.fullmatch(copy_path) is not None
                ) else "patent_pdf"
                validate_staged_source(
                    workspace_root, copy_path, copy_sha256, public_kind,
                    "local public PDF", errors, require_pdf=True,
                )
            if normalize_doc_id(local_attempt.get("observed_publication_number")) != normalize_doc_id(result.get("doc_id")):
                errors.append("local public PDF observed_publication_number mismatch")
            if not isinstance(local_attempt.get("expected_title"), str) or not local_attempt["expected_title"].strip() or local_attempt.get("observed_title") != local_attempt["expected_title"]:
                errors.append("local public PDF title identity mismatch")
            sources = {str(attempt.get("source", "")).strip().casefold() for attempt in attempts}
            invalid_sources = sorted(sources - LOCAL_TARGET_PUBLIC_PDF_SOURCES)
            if invalid_sources:
                errors.append("local public PDF attempts must use only local PDF or OCR sources: " + ", ".join(invalid_sources))
            if isinstance(registered_source, dict):
                expected_source = registered_attempt.get("source") if isinstance(registered_attempt, dict) else None
                if result.get("source") != expected_source:
                    errors.append("target source provenance differs from the registered local material")
                parse_only = registered_attempt.get("local_parse_only") is True
                if result.get("local_parse_only") is not parse_only:
                    errors.append("target local_parse_only differs from the registered attempt")
                if parse_only and sources & {"paddleocr_vl", "deepseek_ocr_2"}:
                    errors.append("local_parse_only target Fetch cannot use remote OCR")
                if not sources <= LOCAL_TARGET_PUBLIC_PDF_SOURCES:
                    errors.append("registered local target PDF cannot be replaced by online acquisition")
    if direct_known_publication and identity_status in {"no_match", "ambiguous", "invalid"}:
        errors.append("known-publication target cannot use discovery-only application identity status")
    if identity_status in {"passed", "mismatch", "missing"}:
        page_attempts = [
            attempt for attempt in attempts
            if attempt.get("source") == "google_patents"
            and attempt.get("application_identity_status") == identity_status
        ]
        if not page_attempts and not local_public_pdf:
            errors.append("application-number target requires a Google Patents page identity attempt or a verified local public-PDF identity attempt")
    elif direct_known_publication and identity_status == "unavailable" and not any(
        isinstance(attempt, dict)
        and attempt.get("source") == "google_patents"
        and attempt.get("status") == "failed"
        for attempt in result.get("attempts", [])
    ):
        errors.append("known-publication target requires a failed Google Patents page attempt")
    if identity_status == "passed":
        if not isinstance(resolved, str) or CN_A_PUBLICATION_RE.fullmatch(normalize_doc_id(resolved)) is None:
            errors.append("application-number target must resolve one CN A publication")
        if normalize_doc_id(resolved) != normalize_doc_id(result.get("doc_id")):
            errors.append("application-number target doc_id must equal resolved_publication_number")
        if normalize_application_number(observed) != normalize_application_number(requested):
            errors.append("application-number target observed_application_number mismatch")
    elif result.get("status") == "success":
        errors.append("unresolved application-number target must not be successful")


def validate_result(
    result: dict, mode: str, task_key: str, attempt_id: str,
    fulltext_output_file: str | None, workspace_root: Path, result_file: Path | None = None,
    *, allow_legacy_comparative: bool = True, expected_input_origin: str | None = None,
    registered_attempt: dict | None = None,
    workflow_state: dict | None = None,
) -> list[str]:
    if mode in {"candidate_document", "material_normalization"}:
        if not workspace_root.is_absolute():
            return ["workspace_root must be absolute"]
        return _validate_v7_fetch(
            result, mode, task_key, attempt_id, workspace_root.resolve(),
            registered_attempt, workflow_state,
        )
    errors: list[str] = []
    if not workspace_root.is_absolute():
        errors.append("workspace_root must be absolute")
        return errors
    workspace_root = workspace_root.resolve()
    if result_file is not None:
        try:
            result_file.resolve().relative_to(workspace_root)
        except ValueError:
            errors.append("result_file must be inside workspace_root")
    artifact = None
    if fulltext_output_file is not None:
        fulltext_path = Path(fulltext_output_file)
        if fulltext_path.is_absolute():
            errors.append("fulltext_output_file must be task-relative")
            artifact = None
        else:
            artifact = (workspace_root / fulltext_path).resolve()
            try:
                artifact.relative_to(workspace_root)
            except ValueError:
                errors.append("fulltext_output_file escapes workspace_root")
                artifact = None
    contract = load_contract()
    mode_contract = contract["modes"].get(mode)
    if mode_contract is None:
        return [f"unknown mode: {mode}"]
    if mode == "case_document" and registered_attempt is None:
        identity = result.get("identity_check")
        user_identity_path = (
            isinstance(identity, dict)
            and (
                identity.get("identity_basis") is not None
                or identity.get("application_number_observation") is not None
                or identity.get("user_identity_assertion") is not None
            )
        )
        if user_identity_path:
            registered_attempt = _registered_case_document_attempt(
                workspace_root, task_key, attempt_id, errors
            )
    required = set(contract["common_required"]) | set(mode_contract["required"])
    legacy_comparative = mode == "comparative_docs" and "input_origin" not in result
    if legacy_comparative and allow_legacy_comparative:
        required.discard("input_origin")
    missing = sorted(required - result.keys())
    if missing:
        errors.append(f"missing fields: {', '.join(missing)}")
    if result.get("mode") != mode:
        errors.append("mode mismatch")
    if result.get("task_key") != task_key:
        errors.append("task_key mismatch")
    if result.get("attempt_id") != attempt_id:
        errors.append("attempt_id mismatch")
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        errors.append("attempts must be a non-empty array")
    else:
        attempt_required = set(contract["attempt_required"])
        for index, attempt in enumerate(attempts):
            if not isinstance(attempt, dict):
                errors.append(f"attempts[{index}] must be an object")
                continue
            attempt_missing = sorted(attempt_required - attempt.keys())
            if attempt_missing:
                errors.append(f"attempts[{index}] missing: {', '.join(attempt_missing)}")
    if result.get("require_ocr") is True:
        ocr_success = {
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("status") == "success"
        } & {"paddleocr_vl", "deepseek_ocr_2"}
        if not ocr_success:
            errors.append("require_ocr requires a successful OCR source")

    if result.get("status") not in contract["statuses"]:
        errors.append("invalid status")
    method = result.get("method")
    if method is not None and method not in mode_contract.get("methods", []):
        errors.append(f"invalid method for {mode}: {method}")
    if mode == "target_patent":
        validate_target_application_identity(result, errors, workspace_root, registered_attempt)
        if result.get("status") == "success":
            if not isinstance(result.get("doc_id"), str) or CN_A_PUBLICATION_RE.fullmatch(result["doc_id"]) is None:
                errors.append("successful target doc_id must be a CN A publication number")
            elif result.get("task_id") != result.get("doc_id"):
                errors.append("successful target task_id must equal resolved publication doc_id")
            claims_count = result.get("claims_count")
            if type(claims_count) is not int or claims_count <= 0:
                errors.append("target claims_count must be a positive integer")
            claims_section = result.get("claims_section")
            if not isinstance(claims_section, dict):
                errors.append("target claims_section must be an object")
            else:
                required_section = {"status", "source", "claim_count", "claim_numbers", "section_boundary"}
                missing_section = sorted(required_section - claims_section.keys())
                if missing_section:
                    errors.append("target claims_section missing: " + ", ".join(missing_section))
                if claims_section.get("status") != "complete":
                    errors.append("target claims_section.status must be complete")
                if claims_section.get("source") != "selected_fulltext":
                    errors.append("target claims_section.source must be selected_fulltext")
                if claims_section.get("claim_count") != claims_count:
                    errors.append("target claims_section.claim_count must equal claims_count")
                numbers = claims_section.get("claim_numbers")
                expected_numbers = list(range(1, claims_count + 1)) if type(claims_count) is int and claims_count > 0 else None
                if not isinstance(numbers, list) or numbers != expected_numbers:
                    errors.append("target claims_section.claim_numbers must be the complete 1..claims_count sequence")
                if claims_section.get("section_boundary") not in {"heading", "eof"}:
                    errors.append("target claims_section.section_boundary is invalid")
            if method == "google_patents_application_discovery":
                errors.append("application discovery alone cannot be a successful target fetch")
    if mode == "comparative_docs" and not legacy_comparative:
        input_origin = result.get("input_origin")
        origins = set(mode_contract.get("input_origins", []))
        if input_origin not in origins:
            errors.append("comparative_docs input_origin is invalid")
        if expected_input_origin is not None and input_origin != expected_input_origin:
            errors.append("comparative_docs input_origin does not match CLI input")
        try:
            publication_number = workspace_publication_number(
                workspace_root, registered_attempt=registered_attempt,
                workflow_state=workflow_state, task_key=task_key, attempt_id=attempt_id,
            )
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
        else:
            if result.get("task_id") != publication_number:
                errors.append("comparative_docs task_id must equal task_info publication_number")

        batch_id = result.get("batch_id")
        d_result_file = result.get("d_result_file")
        doc_id = result.get("doc_id")
        if not isinstance(doc_id, str) or not doc_id.strip():
            errors.append("comparative_docs doc_id must be a non-empty publication identifier")
        elif task_key != f"fetch_{doc_id}":
            errors.append("comparative_docs task_key must equal fetch_{doc_id}")
        if input_origin == "screen_selected":
            if not isinstance(batch_id, str) or not batch_id.strip():
                errors.append("screen_selected requires non-empty batch_id")
            if not isinstance(d_result_file, str) or not d_result_file.strip() or Path(d_result_file).is_absolute():
                errors.append("screen_selected requires task-relative d_result_file")
            else:
                screen_result = (workspace_root / d_result_file).resolve()
                try:
                    screen_result.relative_to(workspace_root)
                except ValueError:
                    errors.append("screen_selected d_result_file escapes workspace_root")
                else:
                    if not screen_result.is_file():
                        errors.append("screen_selected d_result_file is missing")
                    else:
                        try:
                            screen = json.loads(screen_result.read_text(encoding="utf-8"))
                        except (OSError, UnicodeError, json.JSONDecodeError):
                            errors.append("screen_selected d_result_file is unreadable")
                        else:
                            queues = [
                                item
                                for name in ("need_fulltext", "optional_fulltext")
                                for item in (screen.get(name, []) if isinstance(screen, dict) else [])
                                if isinstance(item, dict)
                            ]
                            expected = {
                                "doc_id": doc_id,
                                "doc_type": "patent",
                                "source_round_id": result.get("source_round_id"),
                                "search_goal": result.get("search_goal"),
                                "d_result_file": d_result_file,
                            }
                            if sum(all(item.get(key) == value for key, value in expected.items()) for item in queues) != 1:
                                errors.append("screen_selected candidate is not uniquely bound to the Screen queue")
            if method == "local_pdf_ocr":
                errors.append("screen_selected cannot use local_pdf_ocr")
        elif input_origin == "user_publication_id":
            if batch_id is not None or d_result_file is not None:
                errors.append("user_publication_id requires null batch_id and d_result_file")
            if method == "local_pdf_ocr":
                errors.append("user_publication_id cannot use local_pdf_ocr")
        elif input_origin == "user_local_pdf":
            if batch_id is not None or d_result_file is not None:
                errors.append("user_local_pdf requires null batch_id and d_result_file")
            if method != "local_pdf_ocr":
                errors.append("user_local_pdf requires method local_pdf_ocr")
            local_attempts = [
                attempt for attempt in (attempts if isinstance(attempts, list) else [])
                if isinstance(attempt, dict)
                and attempt.get("source") == "local_pdf"
            ]
            if len(local_attempts) != 1:
                errors.append("user_local_pdf requires exactly one local_pdf attempt")
            else:
                local_attempt = local_attempts[0]
                copy_path = local_attempt.get("source_copy_path")
                copy_sha256 = local_attempt.get("source_copy_sha256")
                validate_staged_source(
                    workspace_root, copy_path, copy_sha256, "patent_pdf",
                    "user_local_pdf", errors, require_pdf=True,
                )
                if result.get("status") == "success":
                    if local_attempt.get("status") != "success":
                        errors.append("successful user_local_pdf requires a successful local_pdf attempt")
                    observed = normalize_doc_id(local_attempt.get("observed_publication_number"))
                    if not observed or observed != normalize_doc_id(doc_id):
                        errors.append("user_local_pdf observed_publication_number mismatch")

        if input_origin in {"screen_selected", "user_publication_id"}:
            online_attempts = [
                attempt for attempt in (attempts if isinstance(attempts, list) else [])
                if isinstance(attempt, dict)
            ]
            google_attempts = [item for item in online_attempts if item.get("source") == "google_patents"]
            if not google_attempts:
                errors.append("online comparative acquisition must record a Google Patents attempt")
            if result.get("status") == "success":
                google_urls = {
                    f"https://patents.google.com/patent/{doc_id}/en",
                    f"https://patents.google.com/patent/{doc_id}/zh",
                }
                google_identity = any(
                    item.get("identity_match") is True and item.get("source_url") in google_urls
                    for item in google_attempts
                )
                fallback_identity = any(
                    item.get("status") == "success"
                    and normalize_doc_id(item.get("observed_publication_number")) == normalize_doc_id(doc_id)
                    and isinstance(item.get("source_url"), str)
                    and bool(item["source_url"].strip())
                    for item in online_attempts
                )
                if not google_identity and not fallback_identity:
                    errors.append("successful online comparative acquisition lacks exact publication identity evidence")
                if method == "google_patents_html" and not any(
                    item.get("status") == "success" and item.get("complete") is True
                    for item in google_attempts
                ):
                    errors.append("google_patents_html success requires one complete Google Patents attempt")
                if method == "google_patents_pdf" and not any(
                    item.get("source") == "google_patents_pdf" and item.get("status") == "success"
                    for item in online_attempts
                ):
                    errors.append("google_patents_pdf success requires one successful PDF attempt")
                if method == "existing_file":
                    errors.append("online comparative acquisition cannot use method existing_file")

    if mode == "comparative_docs" and (
        (legacy_comparative and method == "local_pdf_ocr")
        or result.get("input_origin") == "user_local_pdf"
    ):
        sources = {
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict)
        }
        invalid_sources = sorted(sources - LOCAL_PDF_OCR_SOURCES)
        if invalid_sources:
            errors.append(
                "local_pdf_ocr attempts must use only local PDF or OCR sources: "
                + ", ".join(invalid_sources)
            )
    if mode == "case_document":
        role = result.get("case_document_role")
        copy_path = result.get("source_copy_path")
        copy_sha256 = result.get("source_copy_sha256")
        notice_round = result.get("notice_round")
        match = CASE_COPY_RE.fullmatch(copy_path) if isinstance(copy_path, str) else None
        task_match = CASE_TASK_RE.fullmatch(task_key) if isinstance(task_key, str) else None
        if role not in CASE_DOCUMENT_ROLES:
            errors.append("case_document_role is invalid")
        if not isinstance(result.get("application_number"), str) or not result["application_number"].strip():
            errors.append("case_document requires application_number")
        if type(notice_round) is not int or not 0 < notice_round < 100:
            errors.append("case_document notice_round must be 01-99")
        expected_round_id = f"oa_{notice_round:02d}_reply" if type(notice_round) is int else None
        if result.get("reply_round_id") != expected_round_id:
            errors.append("case_document reply_round_id must match notice_round")
        if not isinstance(copy_sha256, str) or SHA256_RE.fullmatch(copy_sha256) is None:
            errors.append("case_document source_copy_sha256 is invalid")
        if (
            match is None
            or match.group(3) != role
            or match.group(4) != copy_sha256
            or (type(notice_round) is int and int(match.group(2)) != notice_round)
        ):
            errors.append("case_document source_copy_path must be an immutable reply input path")
        if (
            task_match is None
            or task_match.group(3) != role
            or (type(notice_round) is int and int(task_match.group(2)) != notice_round)
        ):
            errors.append("case_document task_key must bind role and oa_NN")
        expected_attempt_dir = (
            f"attempts/case_document_oa_{notice_round:02d}_{role}/{attempt_id}"
            if type(notice_round) is int and isinstance(role, str) else None
        )
        if result.get("attempt_dir") != expected_attempt_dir:
            errors.append("case_document attempt_dir must bind role and oa_NN")
        source_copy = None
        if isinstance(copy_path, str):
            candidate = Path(copy_path)
            if candidate.is_absolute():
                errors.append("case_document source_copy_path must be task-relative")
            else:
                source_copy = (workspace_root / candidate).resolve()
                try:
                    source_copy.relative_to(workspace_root)
                except ValueError:
                    errors.append("case_document source_copy_path escapes workspace_root")
                    source_copy = None
        if source_copy is None or not source_copy.is_file():
            errors.append("case_document source copy is missing")
        elif isinstance(copy_sha256, str) and SHA256_RE.fullmatch(copy_sha256):
            if sha256_file(source_copy) != copy_sha256:
                errors.append("case_document source copy hash mismatch")
            if source_copy.suffix.casefold() == ".pdf":
                with source_copy.open("rb") as handle:
                    if handle.read(5) != b"%PDF-":
                        errors.append("case_document source copy PDF magic mismatch")
        identity = result.get("identity_check")
        user_identity_path = validate_case_document_user_identity(
            result, errors, workspace_root, registered_attempt
        )
        if result.get("status") == "success":
            if not isinstance(identity, dict) or identity.get("status") != "passed":
                errors.append("case_document success requires identity_check.status=passed")
            elif missing_identity := sorted(
                set(mode_contract.get("identity_required", [])) - identity.keys()
            ):
                errors.append("case_document identity_check missing: " + ", ".join(missing_identity))
            else:
                expected_app = normalize_application_number(identity.get("expected_application_number"))
                observed_app = normalize_application_number(identity.get("observed_application_number"))
                result_app = normalize_application_number(result.get("application_number"))
                if user_identity_path:
                    # A missing application number in a PDF is a recorded
                    # observation, not proof that the file is malformed.  The
                    # user assertion validator above supplies the identity
                    # basis and exact staged-material binding.
                    if not expected_app or not result_app or expected_app != result_app:
                        errors.append("case_document identity_check does not match application_number")
                elif not all((expected_app, observed_app, result_app)) or expected_app != result_app or observed_app != result_app:
                    errors.append("case_document identity_check does not match application_number")
                applicability = identity.get("notice_round_applicability")
                allowed = {"required"} if role == "previous_office_action" else (
                    {"required", "not_applicable"} if role == "applicant_statement" else {"not_applicable"}
                )
                if applicability not in allowed:
                    errors.append("case_document identity_check notice_round applicability is invalid for role")
                elif applicability == "required" and (
                    identity.get("expected_notice_round") != notice_round
                    or identity.get("observed_notice_round") != notice_round
                ):
                    errors.append("case_document identity_check does not match notice_round")
                elif applicability == "not_applicable" and (
                    identity.get("expected_notice_round") is not None
                    or identity.get("observed_notice_round") is not None
                ):
                    errors.append("case_document non-round role must use null notice-round identity fields")
        if result.get("ocr_source") not in {"native_text", "pypdf", "paddleocr_vl", "deepseek_ocr_2"}:
            errors.append("case_document ocr_source is invalid")
        if result.get("status") == "success" and not str(result.get("file_path", "")).endswith(".md"):
            errors.append("case_document success requires normalized Markdown")
        sources = [
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict)
        ]
        invalid_sources = sorted(set(sources) - LOCAL_PDF_OCR_SOURCES - {"local_text", "pypdf", "existing_file"})
        if invalid_sources:
            errors.append("case_document attempts must stay local: " + ", ".join(invalid_sources))
        if sources.count("deepseek_ocr_2") > 1:
            errors.append("case_document allows at most one deepseek_ocr_2 fallback")
        if task_match is None:
            errors.append("case_document task_key must stay outside prior-art document namespaces")

    if mode in PROACTIVE_CLAIMS_MODES:
        task_match = PROACTIVE_CLAIMS_TASK_RE.fullmatch(task_key) if isinstance(task_key, str) else None
        if task_match is None:
            errors.append("proactive amended claims task_key is invalid")
        if result.get("task_id") is not None and (not isinstance(result.get("task_id"), str) or not result.get("task_id").strip()):
            errors.append("proactive amended claims task_id is invalid")
        copy_path = result.get("source_copy_path")
        copy_sha256 = result.get("source_copy_sha256")
        copy_match = PROACTIVE_CLAIMS_INPUT_RE.fullmatch(copy_path) if isinstance(copy_path, str) else None
        if copy_match is None:
            errors.append("proactive amended claims source_copy_path must be a staged amended_claims path")
        if not isinstance(copy_sha256, str) or SHA256_RE.fullmatch(copy_sha256) is None:
            errors.append("proactive amended claims source_copy_sha256 is invalid")
        elif copy_match is not None and copy_match.group(1) != copy_sha256:
            errors.append("proactive amended claims source_copy hash does not match path")
        if copy_match is not None:
            validate_staged_source(
                workspace_root, copy_path, copy_sha256, "proactive_amended_claims",
                "proactive amended claims", errors,
            )
        if result.get("status") == "success":
            claims_count = result.get("claims_count")
            if type(claims_count) is not int or claims_count <= 0:
                errors.append("proactive amended claims claims_count must be a positive integer")
            section = result.get("claims_section")
            if not isinstance(section, dict):
                errors.append("proactive amended claims claims_section is required")
            else:
                required_section = {"status", "source", "claim_count", "claim_numbers", "section_boundary"}
                missing_section = sorted(required_section - section.keys())
                if missing_section:
                    errors.append("proactive amended claims claims_section missing: " + ", ".join(missing_section))
                if section.get("status") != "complete":
                    errors.append("proactive amended claims claims_section.status must be complete")
                if section.get("source") not in {"selected_amended_claims", "selected_fulltext"}:
                    errors.append("proactive amended claims claims_section.source is invalid")
                if section.get("claim_count") != claims_count:
                    errors.append("proactive amended claims claims_section.claim_count must equal claims_count")
                numbers = section.get("claim_numbers")
                valid_numbers = (
                    type(claims_count) is int
                    and claims_count > 0
                    and isinstance(numbers, list)
                    and numbers == list(range(1, claims_count + 1))
                )
                if not valid_numbers:
                    errors.append("proactive amended claims claim_numbers must be the complete 1..claims_count sequence")
                if section.get("section_boundary") not in {"heading", "eof"}:
                    errors.append("proactive amended claims claims_section.section_boundary is invalid")
            if method not in {"local_text", "local_pdf_text", "local_pdf_ocr", "existing_file"}:
                errors.append("proactive amended claims success method is invalid")
        allowed_sources = {"local_text", "local_pdf", "pypdf", "paddleocr_vl", "deepseek_ocr_2", "existing_file"}
        sources = [
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict)
        ]
        invalid_sources = sorted(set(sources) - allowed_sources)
        if invalid_sources:
            errors.append("proactive amended claims attempts must stay local: " + ", ".join(invalid_sources))
        if sources.count("deepseek_ocr_2") > 1:
            errors.append("proactive amended claims allows at most one deepseek_ocr_2 fallback")
        if result.get("status") == "success" and not str(result.get("file_path", "")).endswith(".md"):
            errors.append("proactive amended claims success requires normalized Markdown")

    if mode == "paper_doi" and method == "manual_fulltext_ocr":
        manual_attempts = [
            attempt for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict) and attempt.get("source") == "manual_fulltext"
        ]
        if len(manual_attempts) != 1:
            errors.append("manual_fulltext_ocr requires exactly one manual_fulltext attempt")
        else:
            validate_staged_source(
                workspace_root,
                manual_attempts[0].get("source_copy_path"),
                manual_attempts[0].get("source_copy_sha256"),
                "paper_fulltext",
                "manual_fulltext_ocr",
                errors,
            )

    if mode == "external_document":
        source_path = result.get("source_path")
        web_binding = result.get("web_search_binding")
        web_bound = isinstance(web_binding, dict) or result.get("source_type") == "web_search"
        if result.get("source_type") == "web_search" and not isinstance(web_binding, dict):
            errors.append("web_search external_document requires web_search_binding")
        if isinstance(web_binding, dict) and result.get("source_type") != "web_search":
            errors.append("web_search_binding requires source_type=web_search")
        if method in {"exact_url", "exact_url_pdf_ocr", "archive_snapshot", "archive_snapshot_pdf_ocr"}:
            parsed = urllib.parse.urlsplit(source_path) if isinstance(source_path, str) else None
            valid_url = (
                isinstance(source_path, str)
                and parsed is not None
                and parsed.scheme.casefold() in {"http", "https"}
                and bool(parsed.netloc)
                and source_path == source_path.strip()
            )
            if not valid_url:
                errors.append("exact URL external_document requires an absolute HTTP(S) source_path")
            elif method in {"exact_url", "archive_snapshot", "archive_snapshot_pdf_ocr"} and not web_bound:
                errors.append("exact_url is reserved for a bound WebSearch candidate")
            elif method == "exact_url_pdf_ocr" and not web_bound and parsed.scheme.casefold() != "https":
                # Preserve the historical external-document contract for
                # manually registered URLs.  HTTP is allowed only for the
                # explicit WebSearch candidate path.
                errors.append("exact_url_pdf_ocr requires an HTTPS source_path unless bound to WebSearch")
        else:
            validate_staged_source(
                workspace_root, source_path, None, "external_document",
                "external_document", errors,
            )

    if mode == "review_support_document":
        support_doc_id = result.get("support_doc_id")
        source_path = result.get("source_path")
        source_sha256 = result.get("source_sha256")
        if not isinstance(support_doc_id, str) or SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is None:
            errors.append("review_support_document support_doc_id must be a lowercase safe slug")
        elif task_key != f"fetch_support_{support_doc_id}":
            errors.append("review_support_document task_key must equal fetch_support_{support_doc_id}")
        if not isinstance(result.get("title"), str) or not result["title"].strip():
            errors.append("review_support_document title is required")
        if result.get("source_type") != "user_provided":
            errors.append("review_support_document source_type must be user_provided")
        if result.get("classification") != "review_support":
            errors.append("review_support_document classification must be review_support")
        if not isinstance(source_sha256, str) or SHA256_RE.fullmatch(source_sha256) is None:
            errors.append("review_support_document source_sha256 is invalid")
        validate_staged_source(
            workspace_root, source_path, source_sha256, "review_support_document",
            "review_support_document", errors,
        )
        allowed_sources = {
            "local_pdf", "local_image", "local_html", "local_text", "pypdf",
            "paddleocr_vl", "deepseek_ocr_2", "existing_file",
        }
        support_sources = {
            str(attempt.get("source", "")).strip().casefold()
            for attempt in (attempts if isinstance(attempts, list) else [])
            if isinstance(attempt, dict)
        }
        invalid_sources = sorted(support_sources - allowed_sources)
        if invalid_sources:
            errors.append("review_support_document attempts must stay local: " + ", ".join(invalid_sources))
        if result.get("status") == "success" and not str(result.get("file_path", "")).endswith(".md"):
            errors.append("review_support_document success requires normalized Markdown")

    if result.get("status") == "success":
        if fulltext_output_file is None:
            errors.append("success requires task-relative fulltext_output_file")
        if result.get("file_path") != fulltext_output_file:
            errors.append("file_path must exactly equal fulltext_output_file")
        if artifact is None or not artifact.is_file():
            errors.append("formal artifact is missing")
        else:
            actual_count = len(artifact.read_text(encoding="utf-8"))
            if result.get("char_count") != actual_count:
                errors.append(f"char_count mismatch: expected {actual_count}")
        if result.get("error_code") is not None or result.get("error") is not None:
            errors.append("success requires null error_code and error")
        if mode == "paper_doi":
            identity = result.get("identity_check")
            if not isinstance(identity, dict) or identity.get("status") != "passed":
                errors.append("paper success requires identity_check.status=passed")
            elif missing_identity := sorted(
                set(mode_contract.get("identity_required", [])) - identity.keys()
            ):
                errors.append(f"identity_check missing: {', '.join(missing_identity)}")
    elif result.get("file_path") is not None:
        errors.append("non-success result requires null file_path")

    # History-enabled external documents are validated by the same pure
    # receipt contract used by the workflow validator.  A standalone call has
    # no authoritative case cutoff/attempt binding, so it must fail clearly
    # instead of treating the optional result fields as a complete check.
    if mode == "external_document":
        try:
            history = _load_history_contract()
        except Exception as exc:
            if history_enabled := (
                result.get("web_history_contract_version") is not None
                or result.get("archive_evidence") is not None
                or result.get("method") in {"archive_snapshot", "archive_snapshot_pdf_ocr"}
            ):
                errors.append(f"history-enabled Fetch cannot load workflow history contract: {exc}")
        else:
            strict_history_dispatch = (
                isinstance(registered_attempt, dict)
                and registered_attempt.get("history_dispatch_version") == history.HISTORY_DISPATCH_VERSION
            )
            if history.history_enabled(result) or strict_history_dispatch:
                if not isinstance(workflow_state, dict) or not isinstance(registered_attempt, dict):
                    errors.append(
                        "history-enabled Fetch requires workflow_state and registered attempt context"
                    )
                else:
                    attempt_dir = _registered_history_attempt_dir(
                        workspace_root,
                        registered_attempt.get("attempt_dir"),
                    )
                    if attempt_dir is None:
                        errors.append(
                            "history-enabled Fetch requires a safe registered attempt_dir"
                        )
                    elif result_file is None:
                        errors.append(
                            "history-enabled Fetch requires its registered result_file"
                        )
                    else:
                        projection = None
                        if strict_history_dispatch:
                            tasks = workflow_state.get("tasks")
                            registered_task = tasks.get(task_key) if isinstance(tasks, dict) else None
                            projection = history.validate_history_dispatch(
                                workspace_root,
                                workflow_state,
                                registered_task if isinstance(registered_task, dict) else None,
                                registered_attempt,
                                result=result,
                                errors=errors,
                            )
                            cutoff = workflow_state.get("prior_art_cutoff_date")
                            if isinstance(projection, dict) and isinstance(cutoff, str):
                                projection = history.derive_post_fetch_history_dispatch(
                                    projection,
                                    result,
                                    prior_art_cutoff_date=cutoff,
                                    label=f"{result_file}: postFetch",
                                    errors=errors,
                                )
                        expected_query = projection.get("historical_query") if isinstance(projection, dict) else None
                        trigger = projection.get("historical_trigger") if isinstance(projection, dict) else None
                        high_only = (
                            strict_history_dispatch
                            and isinstance(trigger, dict)
                            and trigger.get("high_relevance") is True
                            and trigger.get("page_claim_before_cutoff") is not True
                        )
                        history.validate_history_fetch(
                            workspace_root,
                            attempt_dir,
                            result_file,
                            result,
                            workflow_state,
                            attempt=registered_attempt,
                            expected_query=expected_query if isinstance(expected_query, dict) else None,
                            require_receipt=isinstance(expected_query, dict),
                            require_selected=high_only and result.get("status") == "success",
                            errors=errors,
                        )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--result-file", required=True, type=Path)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--fulltext-output-file", required=True)
    parser.add_argument(
        "--input-origin",
        choices=("screen_selected", "user_publication_id", "user_local_pdf"),
    )
    parser.add_argument("--print-template", action="store_true")
    args = parser.parse_args()

    if args.mode == "comparative_docs" and args.input_origin is None:
        parser.error("comparative_docs requires --input-origin")
    if args.mode != "comparative_docs" and args.input_origin is not None:
        parser.error("--input-origin is only valid for comparative_docs")

    if args.print_template:
        try:
            task_id = workspace_publication_number(args.workspace_root, task_key=args.task_key, attempt_id=args.attempt_id) if args.mode == "comparative_docs" else None
            print(json.dumps(template_for_mode(
                args.mode, load_contract(), input_origin=args.input_origin, task_id=task_id,
            ), indent=2))
        except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
            print(f"invalid result contract: {exc}", file=sys.stderr)
            return 1
        return 0

    try:
        result = json.loads(args.result_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"invalid result JSON: {exc}", file=sys.stderr)
        return 1
    workflow_state = None
    registered_attempt = None
    state_path = args.workspace_root / "workflow_state.json"
    try:
        if state_path.exists():
            scripts = Path(__file__).resolve().parents[4] / "scripts"
            spec = importlib.util.spec_from_file_location("fetch_cli_committed_state", scripts / "update_workflow_state.py")
            assert spec and spec.loader
            updater = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(updater)
            payload, _mode = updater.read_state_readonly(state_path)
            state_value = json.loads(payload)
        else:
            state_value = None
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"invalid committed workflow state: {exc}", file=sys.stderr)
        return 1
    if not isinstance(state_value, dict):
        state_value = None
    if isinstance(state_value, dict):
        workflow_state = state_value
        tasks = state_value.get("tasks")
        task = tasks.get(args.task_key) if isinstance(tasks, dict) else None
        attempts = task.get("attempts") if isinstance(task, dict) else None
        matches = [
            item for item in attempts
            if isinstance(item, dict) and item.get("attempt_id") == args.attempt_id
        ] if isinstance(attempts, list) else []
        if len(matches) == 1:
            registered_attempt = matches[0]
    errors = validate_result(
        result, args.mode, args.task_key, args.attempt_id,
        args.fulltext_output_file, args.workspace_root, args.result_file,
        allow_legacy_comparative=False, expected_input_origin=args.input_origin,
        registered_attempt=registered_attempt,
        workflow_state=workflow_state,
    )
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("fetch result: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
