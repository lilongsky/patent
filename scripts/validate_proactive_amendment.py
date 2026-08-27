#!/usr/bin/env python3
"""Small, fail-closed contracts for the proactive-amendment basis.

The normal reply validator deliberately owns office-action rounds.  This
module only validates the independent pair of user inputs, the selected local
claims fetch, the optional pre-review, and the coordinator-owned report
manifest.  It is intentionally not a lifecycle or runtime-state machine.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SECURITY_SPEC = importlib.util.spec_from_file_location(
    "proactive_amendment_security", ROOT / "scripts" / "reply_security.py"
)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)

BUILD_SPEC = importlib.util.spec_from_file_location(
    "proactive_amendment_build_task_info", ROOT / "scripts" / "build_task_info.py"
)
assert BUILD_SPEC and BUILD_SPEC.loader
BUILD_TASK_INFO = importlib.util.module_from_spec(BUILD_SPEC)
BUILD_SPEC.loader.exec_module(BUILD_TASK_INFO)


PROACTIVE_MODE = "proactive_amendment"
CLAIMS_MODE = "proactive_amended_claims"
CLAIMS_TASK_KEY = "proactive_amended_claims"
REVIEW_TASK_KEY = "amendment-review:proactive"
PROACTIVE_MODES = {PROACTIVE_MODE}
CLAIMS_MODES = {CLAIMS_MODE}
PROACTIVE_CLAIMS_TASK_KEYS = {CLAIMS_TASK_KEY}
PROACTIVE_REVIEW_TASK_KEYS = {REVIEW_TASK_KEY}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_RE = re.compile(r"^proactive_amendments/input_manifests/([0-9a-f]{64})\.json$")
INPUT_RE = re.compile(
    r"^proactive_amendments/inputs/(public_text|amended_claims)/([0-9a-f]{64})(\.[a-z0-9]{1,10})$"
)
CLAIMS_OUTPUT_RE = re.compile(
    r"^attempts/proactive_amended_claims/(attempt_\d{3})/normalized\.md$"
)
CLAIM_OUTCOMES = {"clear", "minor_issue", "serious_issue"}
GATE_STATUSES = {"proceed", "blocked_input", "blocked_full_review", "blocked"}
INPUT_CHECK_STATUSES = {"passed", "blocked"}
FORBIDDEN_SUPPORT_TERMS = (
    "超出说明书",
    "未超出说明书",
    "超出原说明书",
    "未超出原说明书",
    "超出权利要求",
    "未超出权利要求",
    "新增内容",
    "新内容",
)


def valid_hash(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_path(root: Path, value: object, label: str, errors: list[str]) -> Path | None:
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        errors.append(f"{label} must be a non-empty task-relative path")
        return None
    try:
        path = SECURITY.lexical_path(root, value)
    except SECURITY.SecurityError as exc:
        errors.append(f"{label} is unsafe: {exc}")
        return None
    current = root
    for part in Path(value).parts:
        current /= part
        if current.is_symlink():
            errors.append(f"{label} contains a symlink")
            return None
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        errors.append(f"{label} is missing or escapes workspace_root: {exc}")
        return None
    if not resolved.is_file():
        errors.append(f"{label} must be a regular file")
        return None
    return resolved


def _read_json(path: Path, label: str, errors: list[str]) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        errors.append(f"{label} is unreadable: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{label} must be a JSON object")
        return None
    return value


def _normalize_identity(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""


def _normalize_application(value: object) -> str:
    normalized = _normalize_identity(value)
    if normalized.startswith("CN"):
        normalized = normalized[2:]
    # Google Patents commonly appends the CN publication suffix ``A`` to the
    # displayed application number (for example CN202280025952.1A).  It is
    # not part of the application identity supplied by the user.
    if normalized.endswith("A") and normalized[:-1].isdigit():
        normalized = normalized[:-1]
    return normalized


def _hash_check(path: Path, expected: object, label: str, errors: list[str]) -> None:
    if not valid_hash(expected):
        errors.append(f"{label} hash must be a SHA-256")
    elif sha256_file(path) != expected:
        errors.append(f"{label} hash mismatch")


def validate_manifest(
    workspace_root: Path,
    manifest_file: str | Path,
    *,
    manifest_sha256: str | None = None,
    expected_application_number: str | None = None,
    expected_publication_number: str | None = None,
) -> tuple[dict | None, dict[str, dict], list[str]]:
    """Validate the immutable public-text/amended-claims pair."""
    root = Path(workspace_root).resolve()
    errors: list[str] = []
    relative = str(manifest_file) if isinstance(manifest_file, Path) else manifest_file
    match = MANIFEST_RE.fullmatch(relative) if isinstance(relative, str) else None
    if match is None:
        errors.append("proactive input manifest path must be content-addressed")
        return None, {}, errors
    path = _safe_path(root, relative, "proactive input manifest", errors)
    if path is None:
        return None, {}, errors
    declared_hash = manifest_sha256 or match.group(1)
    if valid_hash(declared_hash) and declared_hash != match.group(1):
        errors.append("proactive input manifest filename hash does not match manifest_sha256")
    _hash_check(path, declared_hash, "proactive input manifest", errors)
    manifest = _read_json(path, "proactive input manifest", errors)
    if manifest is None:
        return None, {}, errors
    if manifest.get("schema_version") != 1 or manifest.get("mode") != PROACTIVE_MODE:
        errors.append("proactive input manifest schema or mode is invalid")

    application = manifest.get("application_number")
    publication = manifest.get("publication_number")
    if application is None and publication is None:
        errors.append("proactive input manifest must bind application_number or publication_number")
    if application is not None and not re.fullmatch(r"[A-Z0-9]{1,32}", _normalize_application(application)):
        errors.append("proactive input manifest application_number is invalid")
    if publication is not None and not re.fullmatch(r"CN\d+A", _normalize_identity(publication)):
        errors.append("proactive input manifest publication_number is invalid")
    if expected_application_number is not None and _normalize_application(application) != _normalize_application(expected_application_number):
        errors.append("proactive input manifest application_number does not match workflow state")
    if expected_publication_number is not None and _normalize_identity(publication) != _normalize_identity(expected_publication_number):
        errors.append("proactive input manifest publication_number does not match workflow state")

    raw_entries = manifest.get("inputs")
    if not isinstance(raw_entries, list):
        errors.append("proactive input manifest inputs must be an array")
        return manifest, {}, errors
    entries: dict[str, dict] = {}
    for entry in raw_entries:
        if not isinstance(entry, dict):
            errors.append("proactive input manifest entries must be objects")
            continue
        role = entry.get("role")
        if role not in {"public_text", "amended_claims"}:
            errors.append(f"unsupported proactive input role: {role!r}")
            continue
        if role in entries:
            errors.append(f"duplicate proactive input role: {role}")
            continue
        copy_path = entry.get("copy_path")
        copy_hash = entry.get("copy_sha256")
        path_match = INPUT_RE.fullmatch(copy_path) if isinstance(copy_path, str) else None
        if path_match is None or path_match.group(1) != role or path_match.group(2) != copy_hash:
            errors.append(f"proactive {role} copy path/hash is invalid")
            continue
        source = _safe_path(root, copy_path, f"proactive {role} copy", errors)
        if source is not None:
            _hash_check(source, copy_hash, f"proactive {role} copy", errors)
            try:
                data = source.read_bytes()
            except OSError as exc:
                errors.append(f"proactive {role} copy is unreadable: {exc}")
                data = b""
            is_pdf = data[:5] == b"%PDF-"
            if source.suffix.casefold() == ".pdf" and not is_pdf:
                errors.append(f"proactive {role} copy is not a PDF")
            if role == "public_text" and not is_pdf:
                errors.append("proactive public_text copy must be a PDF because target Fetch uses local_public_pdf")
            expected_media = "application/pdf" if is_pdf else "text/plain"
            if role == "public_text":
                expected_media = "application/pdf"
            allowed_source_kinds = {"user_file"}
            if role == "public_text":
                allowed_source_kinds.add("selected_target_fetch")
            if entry.get("media_type") != expected_media or entry.get("source_kind") not in allowed_source_kinds:
                errors.append(f"proactive {role} metadata is invalid")
        entries[role] = entry
    if set(entries) != {"public_text", "amended_claims"}:
        errors.append("proactive input manifest must contain exactly public_text and amended_claims")
    return manifest, entries, errors


def _claims_from_text(text: str, expected_count: object, errors: list[str]) -> list[dict] | None:
    try:
        count = expected_count if type(expected_count) is int and expected_count > 0 else None
        return BUILD_TASK_INFO.extract_claims(text, expected_claim_count=count)
    except (TypeError, ValueError) as exc:
        errors.append(f"proactive amended claims are incomplete: {exc}")
        return None


def validate_claims_result(
    workspace_root: Path,
    result: dict,
    *,
    task_key: str | None = None,
    attempt_id: str | None = None,
    expected_input: dict | None = None,
    expected_output_file: str | None = None,
) -> list[str]:
    """Validate the selected local normalized amended-claims Fetch result."""
    root = Path(workspace_root).resolve()
    errors: list[str] = []
    if result.get("mode") != CLAIMS_MODE:
        errors.append("proactive amended claims result mode is invalid")
    if task_key is not None and result.get("task_key") != task_key:
        errors.append("proactive amended claims task_key mismatch")
    if attempt_id is not None and result.get("attempt_id") != attempt_id:
        errors.append("proactive amended claims attempt_id mismatch")
    if result.get("status") not in {"success", "partial", "failed"}:
        errors.append("proactive amended claims status is invalid")
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        errors.append("proactive amended claims attempts must be a non-empty array")
    elif any(not isinstance(item, dict) or not isinstance(item.get("source"), str) for item in attempts):
        errors.append("proactive amended claims attempts must contain source")

    source_path = result.get("source_copy_path")
    source_hash = result.get("source_copy_sha256")
    source_match = INPUT_RE.fullmatch(source_path) if isinstance(source_path, str) else None
    if source_match is None or source_match.group(1) != "amended_claims":
        errors.append("proactive amended claims source_copy_path must bind staged amended_claims")
    if not valid_hash(source_hash) or (source_match is not None and source_match.group(2) != source_hash):
        errors.append("proactive amended claims source_copy_sha256 is invalid")
    if expected_input is not None and (
        source_path != expected_input.get("copy_path") or source_hash != expected_input.get("copy_sha256")
    ):
        errors.append("proactive amended claims source does not match selected input manifest")
    if source_path is not None:
        source = _safe_path(root, source_path, "proactive amended claims source", errors)
        if source is not None:
            _hash_check(source, source_hash, "proactive amended claims source", errors)

    output_file = result.get("file_path")
    output_match = CLAIMS_OUTPUT_RE.fullmatch(output_file) if isinstance(output_file, str) else None
    if result.get("status") == "success" and output_match is None:
        errors.append("proactive amended claims success file_path must be attempt-local normalized.md")
    if output_match is not None and attempt_id is not None and output_match.group(1) != attempt_id:
        errors.append("proactive amended claims output attempt mismatch")
    if expected_output_file is not None and output_file != expected_output_file:
        errors.append("proactive amended claims file_path does not match selected pointer")
    artifact = _safe_path(root, output_file, "proactive amended claims artifact", errors) if output_file else None
    if result.get("status") == "success" and artifact is not None:
        try:
            text = artifact.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            errors.append(f"proactive amended claims artifact is unreadable: {exc}")
        else:
            if result.get("char_count") != len(text):
                errors.append("proactive amended claims char_count mismatch")
            claims = _claims_from_text(text, result.get("claims_count"), errors)
            section = result.get("claims_section")
            count = result.get("claims_count")
            expected_numbers = list(range(1, count + 1)) if type(count) is int and count > 0 else None
            if not isinstance(section, dict):
                errors.append("proactive amended claims claims_section is required")
            elif (
                section.get("status") != "complete"
                or section.get("source") not in {"selected_amended_claims", "selected_fulltext"}
                or section.get("claim_count") != count
                or section.get("claim_numbers") != expected_numbers
                or section.get("section_boundary") not in {"heading", "eof"}
            ):
                errors.append("proactive amended claims claims_section is incomplete")
            if claims is not None and result.get("claims_count") != len(claims):
                errors.append("proactive amended claims claims_count mismatch")
    if result.get("status") != "success" and output_file is not None:
        errors.append("non-success proactive amended claims result must not publish file_path")
    serialized = json.dumps(result, ensure_ascii=False)
    for forbidden in ("reply_rounds", "notice_round", "applicant_statement", "NPL:", "fetch_NPL_"):
        if forbidden in serialized:
            errors.append(f"proactive amended claims result contains forbidden marker {forbidden}")
    return errors


def _source_pointer(
    root: Path,
    value: object,
    label: str,
    errors: list[str],
    *,
    expected_path: str | None = None,
    expected_hash: str | None = None,
) -> None:
    if not isinstance(value, str):
        errors.append(f"{label}.path is required")
        return
    if expected_path is not None and value != expected_path:
        errors.append(f"{label}.path does not match selected pointer")
    path = _safe_path(root, value, label, errors)
    if not valid_hash(expected_hash):
        errors.append(f"{label}.sha256 is invalid")
    elif path is not None:
        _hash_check(path, expected_hash, label, errors)


def _finding(value: object, label: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{label} must be an object")
        return
    if value.get("outcome") not in CLAIM_OUTCOMES:
        errors.append(f"{label}.outcome is invalid")
    reasons = value.get("reasons")
    if not isinstance(reasons, list) or not reasons or any(not isinstance(item, str) or not item.strip() for item in reasons):
        errors.append(f"{label}.reasons must be a non-empty string array")
    affected = value.get("affected_claim_numbers", [])
    if not isinstance(affected, list) or any(type(item) is not int or item <= 0 for item in affected):
        errors.append(f"{label}.affected_claim_numbers is invalid")


def validate_review_result(
    workspace_root: Path,
    result: dict,
    *,
    task_key: str | None = None,
    attempt_id: str | None = None,
    claims_path: str | None = None,
    claims_sha256: str | None = None,
    description_path: str | None = None,
    description_sha256: str | None = None,
    enforce_support_wording: bool = True,
) -> list[str]:
    """Validate identity/input/clarity/support pre-review output.

    Article 33 intentionally has an exact two-level shape; no conclusion or
    reason may be attached while this phase is out of scope.
    """
    errors: list[str] = []
    for field in ("reply_rounds", "reply_round_id", "notice_round", "previous_office_action", "applicant_statement", "claim_anchor"):
        if field in result:
            errors.append(f"proactive review must not contain {field}")
    if result.get("schema_version") != 1 or result.get("mode") != PROACTIVE_MODE:
        errors.append("proactive review schema_version or mode is invalid")
    if task_key is not None and result.get("task_key") != task_key:
        errors.append("proactive review task_key mismatch")
    if attempt_id is not None and result.get("attempt_id") != attempt_id:
        errors.append("proactive review attempt_id mismatch")

    root = Path(workspace_root).resolve()
    claims_source = result.get("claims_source")
    description_source = result.get("description_source")
    if not isinstance(claims_source, dict):
        errors.append("proactive review claims_source is required")
    else:
        _source_pointer(root, claims_source.get("path"), "proactive review claims_source", errors, expected_path=claims_path, expected_hash=claims_source.get("sha256"))
        if claims_sha256 is not None and claims_source.get("sha256") != claims_sha256:
            errors.append("proactive review claims_source does not match selected claims SHA-256")
    if not isinstance(description_source, dict):
        errors.append("proactive review description_source is required")
    else:
        _source_pointer(root, description_source.get("path"), "proactive review description_source", errors, expected_path=description_path, expected_hash=description_source.get("sha256"))
        if description_sha256 is not None and description_source.get("sha256") != description_sha256:
            errors.append("proactive review description_source does not match selected description SHA-256")

    article = result.get("article_33")
    if article != {"status": "not_reviewed"}:
        errors.append("proactive review article_33 must be exactly {'status': 'not_reviewed'}")
    checks = result.get("input_checks")
    input_blocked = False
    if not isinstance(checks, dict):
        errors.append("proactive review input_checks is required")
    else:
        for field in ("identity", "completeness", "scope_determinacy"):
            finding = checks.get(field)
            if not isinstance(finding, dict):
                errors.append(f"proactive review input_checks.{field} is required")
                continue
            if finding.get("status") not in INPUT_CHECK_STATUSES:
                errors.append(f"proactive review input_checks.{field}.status is invalid")
            if finding.get("status") == "blocked":
                input_blocked = True
            reasons = finding.get("reasons")
            if not isinstance(reasons, list) or not reasons or any(not isinstance(item, str) or not item.strip() for item in reasons):
                errors.append(f"proactive review input_checks.{field}.reasons must be non-empty")

    clarity_support = result.get("clarity_support")
    if not isinstance(clarity_support, dict):
        errors.append("proactive review clarity_support is required")
    else:
        _finding(clarity_support.get("clarity"), "proactive review clarity_support.clarity", errors)
        _finding(clarity_support.get("support"), "proactive review clarity_support.support", errors)
        support = clarity_support.get("support")
        if enforce_support_wording and isinstance(support, dict) and isinstance(support.get("reasons"), list):
            if any(
                isinstance(reason, str) and any(term in reason for term in FORBIDDEN_SUPPORT_TERMS)
                for reason in support["reasons"]
            ):
                errors.append("proactive review support.reasons must describe description basis/support, not an Article 33 scope conclusion")
        if clarity_support.get("outcome") not in CLAIM_OUTCOMES:
            errors.append("proactive review clarity_support.outcome is invalid")
        basis_files = clarity_support.get("basis_files")
        if not isinstance(basis_files, list) or not basis_files or any(not isinstance(item, str) for item in basis_files):
            errors.append("proactive review clarity_support.basis_files is required")
        elif isinstance(claims_source, dict) and isinstance(description_source, dict):
            allowed = {claims_source.get("path"), description_source.get("path")}
            if len(basis_files) != 2 or set(basis_files) != allowed:
                errors.append("proactive review clarity_support.basis_files must exactly cover claims/description sources")

    gate = result.get("gate")
    if not isinstance(gate, dict) or gate.get("status") not in GATE_STATUSES or not isinstance(gate.get("reason"), str) or not gate.get("reason").strip():
        errors.append("proactive review gate requires status and reason")
    elif input_blocked and gate.get("status") not in {"blocked_input", "blocked"}:
        errors.append("blocked input checks require a blocked_input gate")
    elif not input_blocked and gate.get("status") == "blocked_input":
        errors.append("blocked_input gate requires a blocked input check")
    elif not input_blocked:
        outcome = clarity_support.get("outcome") if isinstance(clarity_support, dict) else None
        if outcome == "serious_issue" and gate.get("status") not in {"blocked_full_review", "blocked"}:
            errors.append("serious_issue clarity/support outcome requires a blocked_full_review or blocked gate")
        elif outcome in {"clear", "minor_issue"} and gate.get("status") != "proceed":
            errors.append("clear/minor_issue clarity/support outcome requires a proceed gate")
    return errors


def validate_report_manifest(
    workspace_root: Path,
    report: dict,
    *,
    claims_path: str | None = None,
    claims_sha256: str | None = None,
    description_path: str | None = None,
    description_sha256: str | None = None,
    selected_review: dict | None = None,
) -> list[str]:
    """Validate the coordinator-owned active report manifest."""
    errors: list[str] = []
    if not isinstance(report.get("review_basis"), dict) or report["review_basis"].get("mode") != PROACTIVE_MODE:
        errors.append("proactive report review_basis.mode is required")
    if report.get("article_33") != {"status": "not_reviewed"}:
        errors.append("proactive report article_33 must be exactly {'status': 'not_reviewed'}")
    root = Path(workspace_root).resolve()
    for value, label, expected_path, expected_hash in (
        (report.get("claims_basis"), "proactive report claims_basis", claims_path, claims_sha256),
        (report.get("description_basis"), "proactive report description_basis", description_path, description_sha256),
    ):
        if not isinstance(value, dict):
            errors.append(f"{label} is required")
            continue
        _source_pointer(root, value.get("path"), label, errors, expected_path=expected_path, expected_hash=value.get("sha256"))
        if expected_hash is not None and value.get("sha256") != expected_hash:
            errors.append(f"{label}.sha256 mismatch")

    pre_review = report.get("pre_review")
    if not isinstance(pre_review, dict):
        errors.append("proactive report pre_review is required")
        return errors
    required = {"task_key", "attempt_id", "result_file", "result_sha256", "claims_source", "description_source", "input_checks", "clarity_support", "article_33", "gate"}
    missing = sorted(required - set(pre_review))
    if missing:
        errors.append("proactive report pre_review fields are incomplete: " + ", ".join(missing))
        return errors
    if selected_review is not None:
        for report_field, selected_field in (("task_key", "task_key"), ("attempt_id", "selected_attempt"), ("result_file", "result_file"), ("result_sha256", "result_sha256"), ("claims_source", "claims_source"), ("description_source", "description_source"), ("article_33", "article_33")):
            if pre_review.get(report_field) != selected_review.get(selected_field):
                errors.append(f"proactive report pre_review.{report_field} does not match selected review")
    if pre_review.get("article_33") != {"status": "not_reviewed"}:
        errors.append("proactive report pre_review.article_33 must be exactly {'status': 'not_reviewed'}")
    result_path = _safe_path(root, pre_review.get("result_file"), "proactive report pre_review result", errors)
    result_hash = pre_review.get("result_sha256")
    if not valid_hash(result_hash):
        errors.append("proactive report pre_review.result_sha256 is required")
    if result_path is not None and valid_hash(result_hash):
        _hash_check(result_path, result_hash, "proactive report pre_review result", errors)
        review_result = _read_json(result_path, "proactive report pre_review result", errors)
        if review_result is not None:
            errors.extend(validate_review_result(root, review_result, task_key=pre_review.get("task_key"), attempt_id=pre_review.get("attempt_id"), claims_path=claims_path, claims_sha256=claims_sha256, description_path=description_path, description_sha256=description_sha256))
            for field in ("claims_source", "description_source", "input_checks", "clarity_support", "article_33", "gate"):
                if pre_review.get(field) != review_result.get(field):
                    errors.append(f"proactive report pre_review.{field} does not match result")
    return errors


def validate_state(workspace_root: Path, state: dict, *, require_selected_claims: bool = False) -> list[str]:
    """Validate only state-owned active pointers; do not scan attempts."""
    root = Path(workspace_root).resolve()
    basis = state.get("review_basis")
    if not isinstance(basis, dict):
        return []
    errors: list[str] = []
    if basis.get("mode") != PROACTIVE_MODE:
        errors.append("workflow_state.review_basis.mode must be proactive_amendment")
        return errors
    if basis.get("article_33") != {"status": "not_reviewed"}:
        errors.append("workflow_state.review_basis.article_33 must be exactly {'status': 'not_reviewed'}")
    if basis.get("application_number") is None and basis.get("publication_number") is None:
        errors.append("workflow_state.review_basis must carry the manifest application or publication identity")
    for field in ("reply_round_id", "notice_round", "previous_office_action", "applicant_statement"):
        if field in basis:
            errors.append(f"proactive review_basis must not contain {field}")
    manifest, entries, manifest_errors = validate_manifest(root, basis.get("input_manifest_file"), manifest_sha256=basis.get("input_manifest_sha256"), expected_application_number=basis.get("application_number") if isinstance(basis.get("application_number"), str) else None, expected_publication_number=basis.get("publication_number") if isinstance(basis.get("publication_number"), str) else None)
    errors.extend(manifest_errors)
    if manifest is None:
        return errors
    for role in ("public_text", "amended_claims"):
        expected = {"path": entries[role].get("copy_path"), "sha256": entries[role].get("copy_sha256")} if role in entries else None
        if basis.get(role) != expected:
            errors.append(f"proactive review_basis.{role} must match manifest entry")

    selected = basis.get("selected_amended_claims")
    if selected is None:
        if require_selected_claims:
            errors.append("proactive review_basis.selected_amended_claims is required")
        return errors
    required = {"task_key", "selected_attempt", "result_file", "result_sha256", "fulltext_file", "fulltext_sha256"}
    if not isinstance(selected, dict) or not required <= set(selected):
        errors.append("proactive selected_amended_claims pointer is incomplete")
        return errors
    if selected.get("task_key") != CLAIMS_TASK_KEY:
        errors.append("proactive selected_amended_claims task_key is invalid")
        return errors
    tasks = state.get("tasks")
    task = tasks.get(CLAIMS_TASK_KEY) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("agent") != "fetch" or task.get("selected_attempt") != selected.get("selected_attempt") or task.get("status") != "completed":
        errors.append("proactive selected_amended_claims must bind one completed fetch task")
        return errors
    attempts = task.get("attempts")
    attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected.get("selected_attempt")), None) if isinstance(attempts, list) else None
    if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
        errors.append("proactive selected_amended_claims attempt is not completed")
        return errors
    expected_dir = f"attempts/{CLAIMS_TASK_KEY}/{selected['selected_attempt']}"
    if attempt.get("attempt_dir") != expected_dir or attempt.get("output_file") != selected.get("result_file") or attempt.get("result_sha256") != selected.get("result_sha256"):
        errors.append("proactive selected_amended_claims pointer does not match attempt")
    if selected.get("result_file") != f"{expected_dir}/result.json" or selected.get("fulltext_file") != f"{expected_dir}/normalized.md":
        errors.append("proactive selected_amended_claims outputs must stay in its local namespace")
    amended_basis = basis.get("amended_claims")
    if not isinstance(amended_basis, dict) or attempt.get("input_files") != [amended_basis.get("path")]:
        errors.append("proactive amended claims attempt must consume only manifest amended_claims")
    result_path = _safe_path(root, selected.get("result_file"), "proactive selected amended claims result", errors)
    fulltext_path = _safe_path(root, selected.get("fulltext_file"), "proactive selected amended claims fulltext", errors)
    if result_path is not None:
        _hash_check(result_path, selected.get("result_sha256"), "proactive selected amended claims result", errors)
        result = _read_json(result_path, "proactive selected amended claims result", errors)
        if result is not None:
            errors.extend(validate_claims_result(root, result, task_key=CLAIMS_TASK_KEY, attempt_id=selected.get("selected_attempt"), expected_input=entries.get("amended_claims"), expected_output_file=selected.get("fulltext_file")))
    if fulltext_path is not None:
        _hash_check(fulltext_path, selected.get("fulltext_sha256"), "proactive selected amended claims fulltext", errors)

    selected_review = basis.get("selected_amendment_review")
    if selected_review is None:
        return errors
    if not isinstance(selected_review, dict) or not {"task_key", "selected_attempt", "result_file", "result_sha256", "claims_source", "description_source", "article_33"} <= set(selected_review):
        errors.append("proactive selected_amendment_review pointer is incomplete")
        return errors
    if selected_review.get("task_key") != REVIEW_TASK_KEY:
        errors.append("proactive selected_amendment_review task_key is invalid")
        return errors
    if selected_review.get("claims_source") != {"path": selected.get("fulltext_file"), "sha256": selected.get("fulltext_sha256")}:
        errors.append("proactive selected review claims_source does not match selected amended claims")
    if selected_review.get("article_33") != {"status": "not_reviewed"}:
        errors.append("proactive selected review article_33 must be exactly {'status': 'not_reviewed'}")
    review_task = tasks.get(REVIEW_TASK_KEY) if isinstance(tasks, dict) else None
    review_attempts = review_task.get("attempts") if isinstance(review_task, dict) else None
    review_attempt = next((item for item in review_attempts if isinstance(item, dict) and item.get("attempt_id") == selected_review.get("selected_attempt")), None) if isinstance(review_attempts, list) else None
    if not isinstance(review_task, dict) or review_task.get("agent") != "amendment-review" or review_task.get("mode") != PROACTIVE_MODE or review_task.get("status") != "completed" or review_task.get("selected_attempt") != selected_review.get("selected_attempt") or not isinstance(review_attempt, dict) or review_attempt.get("status") not in {"completed", "late_completed"}:
        errors.append("proactive selected_amendment_review must bind one completed review task")
        return errors
    review_path = _safe_path(root, selected_review.get("result_file"), "proactive selected review result", errors)
    expected_review_dir = f"attempts/amendment_review_proactive/{selected_review.get('selected_attempt')}"
    if review_attempt.get("attempt_dir") != expected_review_dir:
        errors.append("proactive selected review attempt_dir does not match its task namespace")
    if review_attempt.get("output_file") != selected_review.get("result_file"):
        errors.append("proactive selected review result_file mismatch")
    if review_attempt.get("result_sha256") != selected_review.get("result_sha256"):
        errors.append("proactive selected review result_sha256 mismatch")
    if selected_review.get("result_file") != f"{expected_review_dir}/result.json":
        errors.append("proactive selected review result_file is outside its task namespace")
    if review_path is None:
        return errors
    _hash_check(review_path, selected_review.get("result_sha256"), "proactive selected review result", errors)
    review_result = _read_json(review_path, "proactive selected review result", errors)
    target = state.get("target_patent")
    description_path = (target.get("selected_fulltext_file") or target.get("fulltext_file")) if isinstance(target, dict) else None
    description_sha = None
    if isinstance(description_path, str):
        description_file = _safe_path(root, description_path, "proactive selected public description", errors)
        if description_file is not None:
            description_sha = sha256_file(description_file)
    if selected_review.get("description_source") != {"path": description_path, "sha256": description_sha}:
        errors.append("proactive selected review description_source does not match selected target fulltext")
    if review_result is not None:
        errors.extend(validate_review_result(root, review_result, task_key=REVIEW_TASK_KEY, attempt_id=selected_review.get("selected_attempt"), claims_path=selected.get("fulltext_file"), claims_sha256=selected.get("fulltext_sha256"), description_path=description_path, description_sha256=description_sha))
    return errors


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", type=Path, required=True)
    parser.add_argument("--manifest-file", required=True)
    parser.add_argument("--manifest-sha256")
    args = parser.parse_args()
    _manifest, _entries, errors = validate_manifest(args.workspace_root, args.manifest_file, manifest_sha256=args.manifest_sha256)
    if errors:
        print("\n".join(errors))
        return 1
    print("proactive amendment manifest: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
