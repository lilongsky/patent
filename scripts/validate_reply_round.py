#!/usr/bin/env python3
"""Validate the optional V1 office-action reply branch for one case workspace."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import importlib.util
import json
import re
import sys
import unicodedata
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "reply_round_state_updater", ROOT / "scripts" / "update_workflow_state.py"
)
assert _STATE_UPDATER_SPEC and _STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(_STATE_UPDATER_SPEC)
_STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)
_SECURITY_SPEC = importlib.util.spec_from_file_location(
    "reply_security_round", Path(__file__).with_name("reply_security.py")
)
assert _SECURITY_SPEC and _SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(_SECURITY_SPEC)
_SECURITY_SPEC.loader.exec_module(SECURITY)
FETCH_VALIDATOR_PATH = ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location("reply_round_fetch_validator", FETCH_VALIDATOR_PATH)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)
CLAIM_ANCHOR_PATH = ROOT / "scripts" / "claim_anchor.py"
CLAIM_ANCHOR_SPEC = importlib.util.spec_from_file_location("claim_anchor", CLAIM_ANCHOR_PATH)
assert CLAIM_ANCHOR_SPEC and CLAIM_ANCHOR_SPEC.loader
CLAIM_ANCHOR = importlib.util.module_from_spec(CLAIM_ANCHOR_SPEC)
CLAIM_ANCHOR_SPEC.loader.exec_module(CLAIM_ANCHOR)
REPLY_EVIDENCE_PATH = ROOT / "scripts" / "reply_evidence.py"
REPLY_EVIDENCE_SPEC = importlib.util.spec_from_file_location("reply_evidence", REPLY_EVIDENCE_PATH)
assert REPLY_EVIDENCE_SPEC and REPLY_EVIDENCE_SPEC.loader
REPLY_EVIDENCE = importlib.util.module_from_spec(REPLY_EVIDENCE_SPEC)
REPLY_EVIDENCE_SPEC.loader.exec_module(REPLY_EVIDENCE)
LEGAL_VERDICTS_SPEC = importlib.util.spec_from_file_location("reply_legal_verdicts", ROOT / "scripts/legal_verdicts.py")
assert LEGAL_VERDICTS_SPEC and LEGAL_VERDICTS_SPEC.loader
LEGAL_VERDICTS = importlib.util.module_from_spec(LEGAL_VERDICTS_SPEC)
LEGAL_VERDICTS_SPEC.loader.exec_module(LEGAL_VERDICTS)

normalize_application_number = FETCH_VALIDATOR.normalize_application_number
application_numbers_equal = FETCH_VALIDATOR.application_numbers_equal


_READ_OVERRIDES: ContextVar[dict[Path, object] | None] = ContextVar(
    "reply_round_read_overrides", default=None
)


@contextmanager
def read_overrides(overrides: dict[Path, object]):
    token = _READ_OVERRIDES.set(overrides)
    try:
        yield
    finally:
        _READ_OVERRIDES.reset(token)


def _read_path(path: Path, label: str = "file"):
    overrides = _READ_OVERRIDES.get()
    if overrides is not None and Path(path) in overrides:
        return overrides[Path(path)]
    return SECURITY.read_path(path, label)


ROUND_RE = re.compile(r"^oa_(\d{2})_reply$")
INPUT_ROLES = {
    "previous_office_action", "applicant_statement", "amended_claims", "unchanged_declaration",
    "current_claims", "original_publication", "original_claims", "original_description",
    "original_drawings", "original_abstract", "original_abstract_drawings",
}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COPY_RE = re.compile(
    r"^reply_rounds/(oa_\d{2}_reply)/inputs/([a-z0-9_]+)/([0-9a-f]{64})(\.[^/]+)$"
)
MANIFEST_RE = re.compile(r"^reply_rounds/(oa_\d{2}_reply)/input_manifests/([0-9a-f]{64})\.json$")
REPLY_INPUT_RE = re.compile(r"reply_rounds/oa_\d{2}_reply/(?:inputs|input_manifests)/")
CASE_DOCUMENT_ATTEMPT_RE = re.compile(
    r"(?:^|/)(?:attempts/case_document_oa_\d{2}_[a-z0-9_]+/|reply_rounds/oa_\d{2}_reply/inputs/[a-z0-9_]+/)"
)
CLAIM_MARKER_RE = CLAIM_ANCHOR.CLAIM_MARKER_RE

RECHECK_TASK_RE = re.compile(r"^reply-(feature|compare|judge):oa_(\d{2})(?::([A-Za-z0-9._:/-]+))?$")
RECHECK_DOC_ID_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
RECHECK_DOI_DOC_ID_RE = re.compile(r"^NPL:10\.[0-9]{4,9}/[A-Za-z0-9._:/-]+$")
CASE_TASK_RE = re.compile(r"^case-document:oa_(\d{2}):([a-z0-9_]+)$")
OUTCOMES = {"negative", "mixed", "overcome", "unassessable"}
PRECHECK_ROUTES = {
    "reuse_existing_chain",
    "reuse_feature_compare_rerun_judge",
    "rerun_feature_compare_judge",
    "full_review_required",
}
PRECHECK_SCHEMA_VERSION = 2
BASIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
CHALLENGE_STATUSES = {
    "none",
    "denied",
    "evidence_requested",
    "denied_and_evidence_requested",
}
COMMON_KNOWLEDGE_STATUSES = {
    "not_used",
    "presumed_established",
    "sufficient",
    "needs_review",
    "requires_full_review",
}
ORDINARY_COMMON_KNOWLEDGE_STATUSES = COMMON_KNOWLEDGE_STATUSES - {"presumed_established"}
REPLY_LEGAL_FIELDS = {"claims_allowable", "rejection_type", "claim_results", "office_action_reasoning", "novelty_conclusion", "inventive_step_conclusion"}
_WORKFLOW_SEMANTICS = None


def _workflow_semantics():
    # Load at validation time: the workflow validator itself imports this
    # module for Reply routes, so an eager import would create a cycle.
    global _WORKFLOW_SEMANTICS
    if _WORKFLOW_SEMANTICS is None:
        spec = importlib.util.spec_from_file_location("reply_shared_semantics", ROOT / "scripts/validate_workflow_contract.py")
        assert spec and spec.loader
        _WORKFLOW_SEMANTICS = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_WORKFLOW_SEMANTICS)
    return _WORKFLOW_SEMANTICS


def validate_reply_feature_semantics(path: Path, result: dict, task_info: dict, errors: list[str]) -> None:
    _workflow_semantics().validate_feature_result(path, result, errors)
    _workflow_semantics().validate_claim_feature_semantics(path, result, task_info, errors)


def validate_reply_compare_semantics(task_dir: Path, path: Path, feature: object, result: dict, fetched: dict, errors: list[str]) -> None:
    fulltext_path = resolve_under(task_dir, fetched.get("file"), f"{path}: selected fulltext", errors)
    fulltext = None
    if fulltext_path is not None:
        try:
            snapshot = _read_path(fulltext_path, "selected Fetch fulltext")
            require(snapshot.digest == fetched.get("sha256"), f"{path}: selected Fetch fulltext changed bytes", errors)
            fulltext = SECURITY.decode_text(snapshot, "selected Fetch fulltext")
        except SECURITY.SecurityError as exc:
            errors.append(f"{path}: {exc}")
    _workflow_semantics().validate_compare_feature_evidence(path, feature, result.get("feature_matrix"), fulltext, errors)


def validate_judge_only_reused_semantics(task_dir: Path, state: dict, feature: dict, feature_path: Path, compares: list, errors: list[str]) -> None:
    """A new reuse request needs original claims and source quotations as proof."""
    info_path = resolve_under(task_dir, feature.get("task_info_file"), "judge-only original Feature task_info", errors)
    if info_path is None:
        return
    try:
        snapshot = _read_path(info_path, "judge-only original Feature task_info")
        require(snapshot.digest == feature.get("task_info_sha256"), "judge-only original Feature task_info hash mismatch; full rerun required", errors)
        original_info = SECURITY.parse_json(snapshot, "judge-only original Feature task_info")
        require(isinstance(original_info, dict) and sha256_json(original_info.get("claims")) == feature.get("claims_sha256"), "judge-only original Feature claims hash mismatch; full rerun required", errors)
    except SECURITY.SecurityError as exc:
        errors.append(str(exc))
        return
    if not isinstance(original_info, dict):
        return
    validate_reply_feature_semantics(feature_path, feature, original_info, errors)
    fetches = selected_fetch_fulltexts(task_dir, state, errors)
    for compare, compare_path, _digest in compares:
        fetched = fetches.get(compare.get("doc_id"))
        require(isinstance(fetched, dict), f"{compare_path}: judge-only Compare needs selected Fetch evidence", errors)
        if isinstance(fetched, dict):
            require(compare.get("selected_fulltext_file") == fetched["file"] and compare.get("selected_fulltext_sha256") == fetched["sha256"], f"{compare_path}: judge-only Compare source path/hash mismatch", errors)
            validate_reply_compare_semantics(task_dir, compare_path, feature, compare, fetched, errors)


def validate_reply_legal_conclusions(result: dict, path: Path, claims: object, errors: list[str], *, compare_doc_ids: set[str] | None = None) -> None:
    require(REPLY_LEGAL_FIELDS <= set(result), f"{path}: Reply Judge requires complete legal conclusions", errors)
    for field in ("office_action_reasoning", "novelty_conclusion", "inventive_step_conclusion"):
        require(isinstance(result.get(field), str) and bool(result[field].strip()), f"{path}: {field} must be non-empty", errors)
    rows = result.get("claim_results")
    expected = [claim.get("claim_number") for claim in claims if isinstance(claim, dict)] if isinstance(claims, list) else []
    require(bool(expected) and isinstance(rows, list) and [row.get("claim_number") for row in rows if isinstance(row, dict)] == expected, f"{path}: claim_results must cover current claims in order exactly once", errors)
    allowable = []
    types = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            errors.append(f"{path}: claim_result must be an object")
            continue
        value, rejection = row.get("claims_allowable"), row.get("rejection_type")
        require(type(value) is bool or value is None, f"{path}: claim_result claims_allowable must be boolean or null", errors)
        rejection_valid = isinstance(rejection, str) or rejection is None
        require(rejection_valid and rejection in {"novelty", "inventive_step", "no_prior_art", "none", None}, f"{path}: claim_result rejection_type is invalid", errors)
        require(rejection_valid and ((value is False and rejection in {"novelty", "inventive_step"}) or (value is True and rejection in {"none", "no_prior_art"}) or (value is None and rejection is None)), f"{path}: claim_result legal conclusion is inconsistent", errors)
        docs = row.get("compare_doc_ids")
        require(isinstance(docs, list) and all(isinstance(item, str) for item in docs) and len(docs) == len(set(docs)), f"{path}: claim_result compare_doc_ids are required", errors)
        if isinstance(docs, list) and all(isinstance(item, str) for item in docs) and compare_doc_ids is not None:
            require(set(docs) <= compare_doc_ids, f"{path}: claim_result contains unselected Compare document", errors)
        if value is False:
            require(bool(docs), f"{path}: rejected claim requires selected Compare evidence", errors)
        allowable.append(value)
        types.append(rejection)
    aggregate = False if False in allowable else None if None in allowable else True
    rejection = "novelty" if "novelty" in types else "inventive_step" if "inventive_step" in types else None if None in types else "no_prior_art" if types and all(item == "no_prior_art" for item in types) else "none"
    require(result.get("claims_allowable") is aggregate and result.get("rejection_type") == rejection, f"{path}: aggregate legal conclusion disagrees with claim_results", errors)
ROUND_FIELDS = {
    "notice_round", "application_number", "status", "input_manifest_file", "input_manifest_sha256",
    "input_manifest_snapshot_file",
    "selected_case_documents",
    "selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply",
    "oa_task_info_file", "oa_task_info_sha256", "oa_task_info_snapshot_file",
    "oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file",
    "selected_evidence_recheck", "full_review_handoff",
}
TASK_INFO_FIELDS = {
    "task_id", "publication_number", "patent_title", "claims", "abstract",
    "ipc_classifications", "applicant_type", "priority_dates", "filing_date",
    "publication_date", "prior_art_cutoff_date", "date_boundary_status",
}
ROUND_STATUSES = {
    "awaiting_input", "input_ready", "amendment_reviewed", "reply_prechecked", "reply_reviewed",
    "drafted", "completed", "awaiting_full_review", "blocked",
}
OUTPUT_NAMES = {
    "negative": "office_action_response.md",
    "mixed": "office_action_response.draft.md",
    "overcome": "novelty_inventiveness_overcome_analysis.md",
}
POSITIVE_OPINION_RE = re.compile(
    r"(?:申请人(?:的)?(?:(?:上述|相关|所作)(?:的)?)?|上述|该|相关)"
    r"(?:意见|陈述|主张|所述|理由|说法)"
    r"[\s，、：:；;（）()]{0,8}(?:(?:是|为|属)\s*)?(?:正确|成立|有理|合理|有道理|充分|正确无误|应予采纳|值得采纳|应予支持|值得肯定|具有说服力)"
)
ASSESSMENT_KINDS = {
    "negative": "negative_reason",
    "review_note": "review_reason",
    "overcome": "overcome_reason",
    "unassessable": "unassessable_reason",
}
CLAIM_BASIS_STATUSES = {"explicit", "necessarily_implied", "absent", "ambiguous"}
ARGUMENT_MERITS = {"supported", "unsupported", "needs_recheck"}
OUTCOME_IMPACTS = {"none", "may_change", "changes"}
CHAIN_COVERAGE = {"covered", "not_covered", "uncertain"}


def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)


def sha256_file(path: Path) -> str:
    return _read_path(path, "file").digest


def validate_result_hash(path: Path, expected: object, label: str, errors: list[str]) -> None:
    require(valid_hash(expected), f"{label}: result_sha256 must be SHA-256", errors)
    if not valid_hash(expected):
        return
    try:
        actual = _read_path(path, label).digest
    except SECURITY.SecurityError:
        errors.append(f"{label}: result is unreadable")
        return
    require(actual == expected, f"{label}: result SHA-256 mismatch", errors)


def sha256_json(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


sha256_text = CLAIM_ANCHOR.sha256_text


normalize_claim_text = CLAIM_ANCHOR.normalize_claim_text

_claim_body = CLAIM_ANCHOR._claim_body


extract_complete_claims = CLAIM_ANCHOR.extract_complete_claims



def is_reply_input_path(value: object) -> bool:
    return isinstance(value, str) and REPLY_INPUT_RE.search(value) is not None


def is_case_document_path(value: object) -> bool:
    return isinstance(value, str) and CASE_DOCUMENT_ATTEMPT_RE.search(value) is not None


def load_json(path: Path, errors: list[str], label: str) -> dict | None:
    try:
        if path.name == "workflow_state.json":
            payload, _mode = STATE_UPDATER.read_state_readonly(path)
            value = json.loads(payload.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError(f"{label} is not an object")
        else:
            value = SECURITY.parse_json(_read_path(path, label), label)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        errors.append(f"{label}: unreadable JSON: {exc}")
        return None
    return value


def resolve_under(root: Path, relative: object, label: str, errors: list[str]) -> Path | None:
    if not isinstance(relative, str) or not relative:
        errors.append(f"{label}: path must be a non-empty task-relative string")
        return None
    try:
        return SECURITY.lexical_path(root, relative)
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: path is not safely task-relative: {exc}")
        return None


def valid_hash(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def unique_attempt(
    attempts: object, attempt_id: object, label: str, errors: list[str]
) -> dict | None:
    matches = [
        item for item in attempts
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    require(bool(matches), f"{label}: selected attempt is not registered", errors)
    require(len(matches) == 1, f"{label}: attempt identity is duplicated", errors)
    return matches[0] if len(matches) == 1 else None


def _selected_snapshot(
    task_dir: Path,
    pointer: dict,
    source_field: str,
    expected_sha: object,
    label: str,
    errors: list[str],
) -> tuple[object, Path] | None:
    if not valid_hash(expected_sha):
        return None
    snapshot_field = {
        "input_manifest_file": "input_manifest_snapshot_file",
        "oa_task_info_file": "oa_task_info_snapshot_file",
        "oa_citations_file": "oa_citations_snapshot_file",
        "result_file": "result_snapshot_file",
        "file_path": "file_snapshot_file",
        "claim_anchor_file": "claim_anchor_snapshot_file",
        "output_file": "output_snapshot_file",
        "attempt_output_file": "attempt_output_snapshot_file",
    }.get(source_field)
    if snapshot_field is None:
        source = pointer.get(source_field)
        is_snapshot = False
    else:
        source = pointer.get(snapshot_field)
        is_snapshot = True
        require(
            isinstance(source, str),
            f"{label}: {snapshot_field} is required",
            errors,
        )
        if not isinstance(source, str):
            return None
    path = resolve_under(task_dir, source, label, errors)
    if path is None:
        return None
    if is_snapshot:
        parts = Path(source).parts if isinstance(source, str) else ()
        snapshot_name = parts[1] if len(parts) == 2 and isinstance(parts[1], str) else ""
        require(
            len(parts) == 2 and parts[0] == ".reply-snapshots"
            and snapshot_name in {
                f"{expected_sha}{suffix}" for suffix in (".json", ".md", ".txt", ".pdf", ".bin")
            },
            f"{label}: snapshot path is not content-addressed",
            errors,
        )
    original_source = pointer.get(source_field)
    original_path = resolve_under(task_dir, original_source, f"{label} original", errors)
    if original_path is None:
        return None
    try:
        original = _read_path(original_path, f"{label} original")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label} original unreadable: {exc}")
        return None
    require(original.digest == expected_sha, f"{label} original SHA-256 mismatch", errors)
    try:
        snapshot = _read_path(path, label)
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: unreadable: {exc}")
        return None
    require(snapshot.digest == expected_sha, f"{label} SHA-256 mismatch", errors)
    require(
        original.digest == snapshot.digest and original.data == snapshot.data,
        f"{label}: original and snapshot contents differ",
        errors,
    )
    return snapshot, path


def _selected_attempt_snapshot(
    task_dir: Path,
    task_key: str,
    attempt: dict,
    expected_sha: object,
    label: str,
    errors: list[str],
) -> tuple[object, Path] | None:
    """Read a selected attempt only through its immutable result snapshot."""
    try:
        SECURITY.validate_root_selected_attempt(
            task_dir,
            task_key,
            attempt.get("attempt_id"),
            attempt.get("attempt_dir"),
            attempt.get("output_file"),
            label=label,
        )
    except SECURITY.SecurityError as exc:
        errors.append(str(exc))
        return None
    return _selected_snapshot(
        task_dir,
        {
            "result_file": attempt.get("output_file"),
            "result_snapshot_file": attempt.get("result_snapshot_file"),
        },
        "result_file",
        expected_sha,
        label,
        errors,
    )


def valid_numbers(value: object, *, allow_empty: bool = True) -> bool:
    return (
        isinstance(value, list)
        and (allow_empty or bool(value))
        and all(type(item) is int and item > 0 for item in value)
        and len(value) == len(set(value))
    )


def validate_feature_matrix(feature: object, matrix: object, path: Path, errors: list[str]) -> None:
    atomic = feature.get("atomic_features") if isinstance(feature, dict) else None
    expected_ids = [
        item.get("id")
        for item in atomic
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id")
    ] if isinstance(atomic, list) else []
    require(
        isinstance(atomic, list) and bool(atomic),
        f"{path}: selected Feature.atomic_features must be a non-empty array",
        errors,
    )
    require(
        isinstance(atomic, list)
        and len(expected_ids) == len(atomic)
        and len(expected_ids) == len(set(expected_ids)),
        f"{path}: selected Feature.atomic_features ids must be unique non-empty strings",
        errors,
    )
    require(isinstance(matrix, list) and bool(matrix), f"{path}: feature_matrix must be a non-empty array", errors)
    matrix_ids: list[str] = []
    for item in matrix if isinstance(matrix, list) else []:
        require(isinstance(item, dict), f"{path}: feature_matrix item must be an object", errors)
        if not isinstance(item, dict):
            continue
        feature_id = item.get("feature_id")
        require(isinstance(feature_id, str) and bool(feature_id), f"{path}: feature_matrix feature_id is invalid", errors)
        require(item.get("match_status") in {"full", "partial", "missing"}, f"{path}: feature_matrix match_status is invalid", errors)
        if isinstance(feature_id, str) and feature_id:
            matrix_ids.append(feature_id)
    require(
        len(matrix_ids) == len(set(matrix_ids)),
        f"{path}: feature_matrix feature_id must appear exactly once",
        errors,
    )
    require(
        len(matrix_ids) == len(expected_ids) and set(matrix_ids) == set(expected_ids),
        f"{path}: feature_matrix must exactly cover selected Feature.atomic_features",
        errors,
    )


def reply_task_key(kind: str, notice_round: int) -> str:
    return f"{kind}:oa_{notice_round:02d}"


def recheck_task_key_fs(doc_id: str) -> str:
    """Map a logical document id to a deterministic, collision-free key."""
    if not isinstance(doc_id, str):
        raise ValueError("document id is invalid for a recheck filesystem key")
    if "/" in doc_id:
        doi_match = RECHECK_DOI_DOC_ID_RE.fullmatch(doc_id)
        suffix = doc_id.split("/", 1)[1] if doi_match is not None else ""
        if doi_match is None or any(part in {"", ".", ".."} for part in suffix.split("/")):
            raise ValueError("document id is invalid for a recheck filesystem key")
        # A slash-bearing DOI is always encoded as one filename component.
        return "~" + "".join(f"{ord(char):02X}" for char in doc_id)
    if RECHECK_DOC_ID_RE.fullmatch(doc_id) is None:
        raise ValueError("document id is invalid for a recheck filesystem key")
    if re.fullmatch(r"NPL:arXiv:\d{4}\.\d{5}", doc_id):
        return doc_id.replace(":", "_").replace(".", "_")
    if re.fullmatch(r"[A-Za-z0-9-]+", doc_id):
        return doc_id
    return "~" + "".join(f"{ord(char):02X}" for char in doc_id)


def expected_output(round_id: str, outcome: str) -> str | None:
    filename = OUTPUT_NAMES.get(outcome)
    return None if filename is None else f"reply_rounds/{round_id}/oa_{round_id[3:5]}_{filename}"


def validate_manifest(
    task_dir: Path, round_id: str, round_state: dict, errors: list[str]
) -> tuple[dict | None, dict[str, str]]:
    label = f"{task_dir}/workflow_state.json: reply_rounds[{round_id!r}]"
    manifest_file = round_state.get("input_manifest_file")
    manifest_sha = round_state.get("input_manifest_sha256")
    match = MANIFEST_RE.fullmatch(manifest_file) if isinstance(manifest_file, str) else None
    require(
        match is not None and match.group(1) == round_id and match.group(2) == manifest_sha,
        f"{label}: input_manifest_file must be a content-addressed immutable manifest",
        errors,
    )
    require(valid_hash(manifest_sha), f"{label}: input_manifest_sha256 must be SHA-256", errors)
    path = resolve_under(task_dir, manifest_file, f"{label}: input_manifest_file", errors)
    if path is None:
        errors.append(f"{label}: immutable input manifest is missing")
        return None, {}
    manifest_read = _selected_snapshot(
        task_dir,
        round_state,
        "input_manifest_file",
        manifest_sha,
        f"{label}: input manifest",
        errors,
    )
    if manifest_read is None:
        errors.append(f"{label}: immutable input manifest is missing")
        return None, {}
    manifest_snapshot, _manifest_snapshot_path = manifest_read
    try:
        manifest = SECURITY.parse_json(manifest_snapshot, str(path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None, {}
    require(manifest.get("schema_version") == 1, f"{path}: schema_version must be 1", errors)
    require(manifest.get("reply_round_id") == round_id, f"{path}: reply_round_id mismatch", errors)
    require(manifest.get("notice_round") == round_state.get("notice_round"), f"{path}: notice_round mismatch", errors)
    require(
        application_numbers_equal(manifest.get("application_number"), round_state.get("application_number")),
        f"{path}: application_number mismatch",
        errors,
    )
    entries = manifest.get("inputs")
    require(isinstance(entries, list) and entries, f"{path}: inputs must be a non-empty array", errors)
    hashes: dict[str, str] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            errors.append(f"{path}: input entry must be an object")
            continue
        role = entry.get("role")
        copy_path = entry.get("copy_path")
        source_sha = entry.get("source_sha256")
        copy_sha = entry.get("copy_sha256")
        require(isinstance(role, str) and role in INPUT_ROLES and role not in hashes, f"{path}: input role is invalid or duplicated", errors)
        require(valid_hash(source_sha) and source_sha == copy_sha, f"{path}: {role!r} hash mismatch", errors)
        require(entry.get("source_kind") in {"user_file", "case_verified"}, f"{path}: {role!r} source_kind is invalid", errors)
        if role == "current_claims":
            require(entry.get("source_kind") == "case_verified", f"{path}: current_claims must be case_verified", errors)
        match = COPY_RE.fullmatch(copy_path) if isinstance(copy_path, str) else None
        require(
            match is not None and match.group(1) == round_id and match.group(2) == role and match.group(3) == copy_sha,
            f"{path}: {role!r} copy_path must be the immutable reply input path",
            errors,
        )
        copied = resolve_under(task_dir, copy_path, f"{path}: {role!r} copy_path", errors)
        if copied is not None:
            try:
                copied_snapshot = _read_path(copied, f"{path}: {role!r} immutable copy")
            except SECURITY.SecurityError as exc:
                errors.append(f"{path}: {role!r} immutable copy is missing: {exc}")
            else:
                require(copied_snapshot.digest == copy_sha, f"{path}: {role!r} immutable copy hash mismatch", errors)
                if copied.suffix.casefold() == ".pdf":
                    require(copied_snapshot.data[:5] == b"%PDF-", f"{path}: {role!r} PDF magic mismatch", errors)
        assertion = entry.get("user_identity_assertion")
        if assertion is not None:
            if copied is None or copied.suffix.casefold() != ".pdf":
                errors.append(f"{path}: {role!r} user_identity_assertion requires a PDF copy")
            else:
                try:
                    bound = FETCH_VALIDATOR.bind_user_identity_assertion(
                        assertion,
                        source_copy_path=copy_path,
                        source_copy_sha256=copy_sha,
                        case_document_role=role,
                        reply_round_id=round_id,
                        application_number=manifest.get("application_number"),
                    )
                except (TypeError, ValueError) as exc:
                    errors.append(f"{path}: {role!r} user_identity_assertion is invalid: {exc}")
                else:
                    require(
                        assertion == bound,
                        f"{path}: {role!r} user_identity_assertion must bind the immutable copy and round",
                        errors,
                    )
        if isinstance(role, str) and valid_hash(copy_sha):
            hashes[role] = copy_sha
    validate_manifest_roles(path, hashes, manifest, errors)
    return manifest, hashes


def validate_manifest_roles(path: Path, hashes: dict[str, str], manifest: dict, errors: list[str]) -> None:
    missing = {"previous_office_action", "applicant_statement"} - set(hashes)
    require(not missing, f"{path}: missing required input roles {sorted(missing)}", errors)
    changed = "amended_claims" in hashes
    unchanged = "unchanged_declaration" in hashes
    require(changed != unchanged, f"{path}: exactly one claims route is required", errors)
    if unchanged:
        entries = {entry.get("role"): entry for entry in manifest.get("inputs", []) if isinstance(entry, dict)}
        require("current_claims" in hashes, f"{path}: unchanged route requires current_claims", errors)
        current = entries.get("current_claims", {})
        require(current.get("source_kind") == "case_verified", f"{path}: unchanged current_claims must be case_verified", errors)
    has_publication = "original_publication" in hashes
    has_parts = {"original_claims", "original_description"} <= set(hashes)
    require(has_publication or has_parts, f"{path}: original application input is incomplete", errors)


def selected_named_json(
    task_dir: Path,
    state: dict,
    round_state: dict,
    field: str,
    agent: str,
    expected_key: str,
    round_id: str,
    errors: list[str],
    *,
    require_result_hash: bool = True,
) -> tuple[dict | None, Path | None]:
    label = f"reply_rounds selected {field}"
    pointer = round_state.get(field)
    require(isinstance(pointer, dict), f"{label}: pointer is required", errors)
    if not isinstance(pointer, dict):
        return None, None
    require(pointer.get("task_key") == expected_key, f"{label}: task_key must be {expected_key}", errors)
    attempt_id = pointer.get("attempt_id")
    result_file = pointer.get("result_file")
    require(isinstance(attempt_id, str) and attempt_id, f"{label}: attempt_id is required", errors)
    pointer_hash = pointer.get("result_sha256")
    if require_result_hash:
        require(valid_hash(pointer_hash), f"{label}: result_sha256 must be SHA-256", errors)
    path = resolve_under(task_dir, result_file, f"{label}: result_file", errors)
    task = state.get("tasks", {}).get(expected_key) if isinstance(state.get("tasks"), dict) else None
    require(isinstance(task, dict) and task.get("agent") == agent, f"{label}: task is not registered", errors)
    if isinstance(task, dict):
        require(task.get("reply_round_id") == round_id, f"{label}: task is not bound to {round_id}", errors)
        require(task.get("selected_attempt") == attempt_id, f"{label}: pointer must match task selected_attempt", errors)
        found = unique_attempt(attempts := task.get("attempts", []), attempt_id, label, errors)
        require(
            isinstance(found, dict) and found.get("status") in {"completed", "late_completed"} and found.get("output_file") == result_file,
            f"{label}: selected immutable attempt is invalid",
            errors,
        )
        if require_result_hash and isinstance(found, dict):
            require(valid_hash(found.get("result_sha256")), f"{label}: selected attempt result_sha256 must be SHA-256", errors)
            require(found.get("result_sha256") == pointer_hash, f"{label}: pointer/result attempt SHA-256 mismatch", errors)
    if path is None:
        errors.append(f"{label}: selected result is missing")
        return None, path
    snapshot_result = _selected_snapshot(
        task_dir, pointer, "result_file", pointer_hash, f"{label} selected result", errors
    ) if require_result_hash else None
    if require_result_hash and snapshot_result is None:
        return None, path
    if require_result_hash:
        snapshot, _snapshot_path = snapshot_result
    else:
        try:
            snapshot = _read_path(path, f"{label}: result")
        except SECURITY.SecurityError as exc:
            errors.append(f"{label}: selected result is missing: {exc}")
            return None, path
    try:
        result = SECURITY.parse_json(snapshot, str(path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None, path
    if result is not None:
        require(result.get("task_key") == expected_key, f"{path}: task_key mismatch", errors)
        require(result.get("attempt_id") == attempt_id, f"{path}: attempt_id mismatch", errors)
    return result, path


def selected_json(
    task_dir: Path,
    state: dict,
    round_state: dict,
    field: str,
    agent: str,
    notice_round: int,
    errors: list[str],
) -> tuple[dict | None, Path | None]:
    return selected_named_json(
        task_dir,
        state,
        round_state,
        field,
        agent,
        reply_task_key(agent, notice_round),
        f"oa_{notice_round:02d}_reply",
        errors,
    )


def validate_identity(
    result: dict, path: Path, round_id: str, round_state: dict, manifest_hashes: dict[str, str], errors: list[str]
) -> None:
    require(result.get("reply_round_id") == round_id, f"{path}: reply_round_id mismatch", errors)
    require(result.get("notice_round") == round_state.get("notice_round"), f"{path}: notice_round mismatch", errors)
    require(
        application_numbers_equal(result.get("application_number"), round_state.get("application_number")),
        f"{path}: application_number mismatch",
        errors,
    )
    require(result.get("input_manifest_file") == round_state.get("input_manifest_file"), f"{path}: input_manifest_file mismatch", errors)
    require(result.get("input_manifest_sha256") == round_state.get("input_manifest_sha256"), f"{path}: input_manifest_sha256 mismatch", errors)
    require(result.get("input_hashes") == manifest_hashes, f"{path}: input_hashes must exactly match immutable inputs", errors)


def validate_issue(value: object, label: str, errors: list[str], *, reasoned: bool = False) -> None:
    require(isinstance(value, dict), f"{label}: must be an object", errors)
    if not isinstance(value, dict):
        return
    require(value.get("outcome") in {"clear", "minor_issue", "serious_issue"}, f"{label}: outcome is invalid", errors)
    require(valid_numbers(value.get("affected_claim_numbers")), f"{label}: affected_claim_numbers is invalid", errors)
    require(isinstance(value.get("basis_files"), list), f"{label}: basis_files must be an array", errors)
    if reasoned:
        reasons = value.get("reasons")
        require(
            isinstance(reasons, list) and bool(reasons)
            and all(isinstance(item, str) and item.strip() for item in reasons),
            f"{label}: reasons must contain non-empty analysis",
            errors,
        )


def validate_issue_part(value: object, label: str, errors: list[str]) -> None:
    require(isinstance(value, dict), f"{label}: must be an object", errors)
    if not isinstance(value, dict):
        return
    outcome = value.get("outcome")
    numbers = value.get("affected_claim_numbers")
    reasons = value.get("reasons")
    require(outcome in {"clear", "minor_issue", "serious_issue"}, f"{label}: outcome is invalid", errors)
    require(valid_numbers(numbers), f"{label}: affected_claim_numbers is invalid", errors)
    require(
        isinstance(reasons, list) and bool(reasons)
        and all(isinstance(item, str) and item.strip() for item in reasons),
        f"{label}: reasons must contain non-empty analysis",
        errors,
    )
    if outcome == "clear":
        require(numbers == [], f"{label}: clear outcome cannot have affected claims", errors)
    else:
        require(bool(numbers), f"{label}: issue outcome needs affected claims", errors)


def _read_selected_claim_text(
    task_dir: Path, case_document_files: dict[str, str], role: str, errors: list[str]
) -> str | None:
    relative = case_document_files.get(role)
    path = resolve_under(task_dir, relative, f"selected case document {role}", errors)
    if path is None:
        errors.append(f"selected case document {role}: claim text is missing")
        return None
    try:
        return SECURITY.decode_text(_read_path(path, f"selected case document {role}"), f"selected case document {role}")
    except SECURITY.SecurityError as exc:
        errors.append(f"{path}: claim text is unreadable: {exc}")
        return None


def validate_claim_anchors(
    task_dir: Path,
    case_document_files: dict[str, str],
    numbers: object,
    checks: object,
    errors: list[str],
    *,
    anchor_payload: dict | None = None,
    require_anchor: bool = False,
) -> None:
    """Bind every declared complete claim to both selected normalized sources.

    When *anchor_payload* is provided all mechanical fields (numbers, texts,
    hashes) are cross‑checked against the canonical anchor file.  Otherwise a
    direct source‑file extraction fallback is used.

    When *require_anchor* is True and *anchor_payload* is None the function
    fails immediately — no fallback to direct source parsing is permitted.
    """
    if not valid_numbers(numbers) or not isinstance(checks, list):
        return

    if require_anchor and anchor_payload is None:
        errors.append("selected amendment validation requires claim_anchors.json — no source fallback permitted")
        return

    if anchor_payload is not None:
        stmt_anchors = {
            item["claim_number"]: item
            for item in anchor_payload.get("statement_complete_claim_anchors", [])
            if isinstance(item, dict)
        }
        auth_anchors = {
            item["claim_number"]: item
            for item in anchor_payload.get("authority_claim_anchors", [])
            if isinstance(item, dict)
        }
        declared = numbers if isinstance(numbers, list) else []
        require(
            declared == sorted(stmt_anchors),
            "selected statement_complete_claim_numbers must match anchor file",
            errors,
        )
        for check in checks:
            if not isinstance(check, dict):
                continue
            number = check.get("claim_number")
            if type(number) is not int:
                continue
            stmt = stmt_anchors.get(number)
            auth = auth_anchors.get(number)
            if stmt is None:
                errors.append(f"selected claim {number}: not in anchor file statement anchors")
                continue
            if auth is None:
                errors.append(f"selected claim {number}: not in anchor file authority anchors")
                continue
            require(
                check.get("statement_text") == stmt["canonical_text"],
                f"selected claim {number}: statement_text must match anchor file",
                errors,
            )
            require(
                check.get("authority_text") == auth["canonical_text"],
                f"selected claim {number}: authority_text must match anchor file",
                errors,
            )
            require(
                check.get("statement_hash") == stmt["hash"],
                f"selected claim {number}: statement_hash must match anchor file",
                errors,
            )
            require(
                check.get("authority_hash") == auth["hash"],
                f"selected claim {number}: authority_hash must match anchor file",
                errors,
            )
        return

    # fallback: directly re‑extract from source files
    statement_text = _read_selected_claim_text(task_dir, case_document_files, "applicant_statement", errors)
    authority_role = "amended_claims" if "amended_claims" in case_document_files else "current_claims"
    authority_text = _read_selected_claim_text(task_dir, case_document_files, authority_role, errors)
    if statement_text is None or authority_text is None:
        return
    statement_claims = extract_complete_claims(statement_text, explicit_only=True)
    authority_claims = extract_complete_claims(authority_text)
    declared = numbers if isinstance(numbers, list) else []
    require(
        list(statement_claims) == declared,
        "selected applicant statement complete claims must exactly match declared claims",
        errors,
    )
    for number in declared:
        require(number in statement_claims, f"selected applicant statement claim {number} is not complete", errors)
        require(number in authority_claims, f"selected authority claim {number} is not complete", errors)
    for check in checks:
        if not isinstance(check, dict):
            continue
        number = check.get("claim_number")
        statement_value = check.get("statement_text")
        authority_value = check.get("authority_text")
        require(
            isinstance(statement_value, str) and bool(normalize_claim_text(statement_value)),
            f"selected claim {number}: statement_text is required",
            errors,
        )
        require(
            isinstance(authority_value, str) and bool(normalize_claim_text(authority_value)),
            f"selected claim {number}: authority_text is required",
            errors,
        )
        if not isinstance(statement_value, str) or not isinstance(authority_value, str):
            continue
        normalized_statement = normalize_claim_text(statement_value)
        normalized_authority = normalize_claim_text(authority_value)
        require(
            valid_hash(check.get("statement_hash")) and check.get("statement_hash") == sha256_text(normalized_statement),
            f"selected claim {number}: statement_hash must hash statement_text",
            errors,
        )
        require(
            valid_hash(check.get("authority_hash")) and check.get("authority_hash") == sha256_text(normalized_authority),
            f"selected claim {number}: authority_hash must hash authority_text",
            errors,
        )
        require(
            statement_claims.get(number) == normalized_statement,
            f"selected claim {number}: statement_text is not the selected complete claim",
            errors,
        )
        require(
            authority_claims.get(number) == normalized_authority,
            f"selected claim {number}: authority_text is not the selected complete claim",
            errors,
        )


def _get_amendment_attempt_dir(
    state: dict, task_dir: Path, notice_round: int, attempt_id: str, errors: list[str],
) -> Path | None:
    task_key = f"amendment-review:oa_{notice_round:02d}"
    task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), dict) else None
    if not isinstance(task, dict):
        errors.append(f"cannot resolve amendment-review task {task_key!r}")
        return None
    attempts = task.get("attempts", [])
    attempt = unique_attempt(attempts, attempt_id, f"selected amendment-review {attempt_id!r}", errors)
    if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_dir"), str):
        errors.append(f"cannot resolve selected amendment-review attempt_dir for {attempt_id!r}")
        return None
    attempt_dir_rel = Path(attempt["attempt_dir"])
    if attempt_dir_rel.is_absolute():
        errors.append(f"attempt_dir is not workspace-relative: {attempt_dir_rel}")
        return None
    attempt_dir = (task_dir / attempt_dir_rel).resolve()
    try:
        attempt_dir.relative_to(task_dir)
    except ValueError:
        errors.append(f"attempt_dir escapes workspace: {attempt_dir}")
        return None
    for part in [attempt_dir] + list(attempt_dir.parents):
        if part == task_dir:
            break
        try:
            if part.is_symlink():
                errors.append(f"attempt_dir contains symlink: {part}")
                return None
        except OSError:
            pass
    return attempt_dir


def validate_claim_anchor_file(
    task_dir: Path,
    result: dict,
    result_path: Path,
    case_document_files: dict[str, str],
    state: dict,
    notice_round: int,
    errors: list[str],
    *,
    case_document_pointers: dict | None = None,
    anchor_pointer: dict | None = None,
) -> dict | None:
    """Validate the immutable claim_anchors.json, regenerate expected anchors,
    and return the anchor payload for cross‑checking.

    Requires the anchor file to reside inside the selected amendment-review
    attempt_dir, its hash to match *claim_anchor_sha256*, its source paths and
    hashes to match the selected case‑document files, and its anchor content
    to equal a freshly regenerated payload.
    """
    anchor_file_rel = result.get("claim_anchor_file")
    anchor_sha = result.get("claim_anchor_sha256")
    require(
        isinstance(anchor_file_rel, str) and anchor_file_rel,
        f"{result_path}: claim_anchor_file is required",
        errors,
    )
    require(
        valid_hash(anchor_sha),
        f"{result_path}: claim_anchor_sha256 must be SHA-256",
        errors,
    )
    if not isinstance(anchor_file_rel, str) or not anchor_file_rel or not valid_hash(anchor_sha):
        return None

    attempt_id = result.get("attempt_id")
    if not isinstance(attempt_id, str):
        errors.append(f"{result_path}: attempt_id is required")
        return None

    attempt_dir = _get_amendment_attempt_dir(state, task_dir, notice_round, attempt_id, errors)
    if attempt_dir is None:
        return None

    # The selected attempt owns one exact, state-bound anchor.  Do not accept
    # a merely nearby file or reconstruct mechanics from source as a fallback.
    registered_attempt_dir_rel = None
    task_key_state = f"amendment-review:oa_{notice_round:02d}"
    task_state = state.get("tasks", {}).get(task_key_state) if isinstance(state.get("tasks"), dict) else None
    reg = None
    if isinstance(task_state, dict):
        atts = task_state.get("attempts", [])
        reg = unique_attempt(atts, attempt_id, f"{result_path}: selected amendment attempt", errors)
        if isinstance(reg, dict):
            registered_attempt_dir_rel = reg.get("attempt_dir")
    if not isinstance(reg, dict) or not isinstance(registered_attempt_dir_rel, str):
        errors.append(f"{result_path}: selected amendment attempt registration is incomplete")
        return None
    expected_attempt_dir_rel = (
        f"attempts/amendment_review_oa_{notice_round:02d}/{attempt_id}"
    )
    require(
        registered_attempt_dir_rel == expected_attempt_dir_rel,
        f"{result_path}: state attempt_dir must be the exact amendment-review attempt directory",
        errors,
    )
    expected_anchor_rel = str(Path(registered_attempt_dir_rel) / "claim_anchors.json")
    require(
        anchor_file_rel == expected_anchor_rel,
        f"{result_path}: claim_anchor_file must be exactly <attempt_dir>/claim_anchors.json",
        errors,
    )
    registered_anchor_sha = reg.get("claim_anchor_sha256")
    require(
        reg.get("claim_anchor_file") == expected_anchor_rel,
        f"{result_path}: state attempt claim_anchor_file must be exactly <attempt_dir>/claim_anchors.json",
        errors,
    )
    require(
        valid_hash(registered_anchor_sha) and registered_anchor_sha == anchor_sha,
        f"{result_path}: state attempt claim_anchor_sha256 mismatch",
        errors,
    )
    input_files = reg.get("input_files")
    artifact_files = reg.get("artifact_files")
    require(
        isinstance(input_files, list) and input_files.count(expected_anchor_rel) == 1,
        f"{result_path}: state attempt input_files must contain exactly one claim_anchors.json",
        errors,
    )
    require(
        isinstance(artifact_files, list) and artifact_files.count(expected_anchor_rel) == 1,
        f"{result_path}: state attempt artifact_files must contain exactly one claim_anchors.json",
        errors,
    )

    anchor_path = resolve_under(
        task_dir, anchor_file_rel, f"{result_path}: claim_anchor_file", errors,
    )
    if anchor_path is None:
        return None
    require(
        anchor_path == attempt_dir / "claim_anchors.json",
        f"{result_path}: claim_anchors.json must be exactly the selected attempt artifact",
        errors,
    )
    anchor_source_pointer = dict(anchor_pointer) if isinstance(anchor_pointer, dict) else {}
    anchor_source_pointer.setdefault("claim_anchor_file", anchor_file_rel)
    anchor_source_pointer.setdefault("claim_anchor_sha256", anchor_sha)
    anchor_read = _selected_snapshot(
        task_dir,
        anchor_source_pointer,
        "claim_anchor_file",
        anchor_sha,
        f"{result_path}: claim_anchors.json",
        errors,
    )
    if anchor_read is None:
        return None
    anchor_snapshot, _anchor_snapshot_path = anchor_read
    try:
        anchor = SECURITY.parse_json(anchor_snapshot, str(anchor_path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{anchor_path}: unreadable JSON: {exc}")
        return None
    require(
        anchor.get("schema_version") == CLAIM_ANCHOR.ANCHOR_SCHEMA_VERSION,
        f"{anchor_path}: anchor schema_version mismatch",
        errors,
    )

    anchor_source = anchor.get("source", {})
    anchor_stmt = anchor_source.get("applicant_statement", {})
    anchor_auth = anchor_source.get("authority", {})
    anchor_stmt_rel = anchor_stmt.get("relative_path") if isinstance(anchor_stmt, dict) else None
    anchor_auth_rel = anchor_auth.get("relative_path") if isinstance(anchor_auth, dict) else None
    require(
        anchor_stmt_rel == case_document_files.get("applicant_statement"),
        f"{anchor_path}: applicant_statement source path mismatch",
        errors,
    )
    authority_role = "amended_claims" if "amended_claims" in case_document_files else "current_claims"
    if "applicant_statement" not in case_document_files or authority_role not in case_document_files:
        errors.append(f"{result_path}: selected case-document roles are incomplete for claim anchors")
        return None
    require(
        anchor_auth_rel == case_document_files.get(authority_role),
        f"{anchor_path}: authority source path mismatch",
        errors,
    )

    statement_path = resolve_under(
        task_dir, case_document_files["applicant_statement"],
        f"{anchor_path}: applicant_statement", errors,
    )
    authority_path = resolve_under(
        task_dir, case_document_files[authority_role],
        f"{anchor_path}: {authority_role}", errors,
    )
    if statement_path is None or authority_path is None:
        return None

    anchor_stmt_sha = anchor_stmt.get("source_sha256") if isinstance(anchor_stmt, dict) else None
    anchor_auth_sha = anchor_auth.get("source_sha256") if isinstance(anchor_auth, dict) else None
    statement_pointer = case_document_pointers.get("applicant_statement") if isinstance(case_document_pointers, dict) else None
    authority_pointer = case_document_pointers.get(authority_role) if isinstance(case_document_pointers, dict) else None
    statement_read = _selected_snapshot(
        task_dir,
        statement_pointer if isinstance(statement_pointer, dict) else {"file_path": case_document_files["applicant_statement"]},
        "file_path",
        anchor_stmt_sha,
        f"{anchor_path}: applicant_statement",
        errors,
    )
    authority_read = _selected_snapshot(
        task_dir,
        authority_pointer if isinstance(authority_pointer, dict) else {"file_path": case_document_files[authority_role]},
        "file_path",
        anchor_auth_sha,
        f"{anchor_path}: {authority_role}",
        errors,
    )
    if statement_read is None or authority_read is None:
        return None
    statement_snapshot, _statement_snapshot_path = statement_read
    authority_snapshot, _authority_snapshot_path = authority_read
    require(
        statement_snapshot.digest == anchor_stmt_sha,
        f"{anchor_path}: applicant_statement source_sha256 mismatch",
        errors,
    )
    require(
        authority_snapshot.digest == anchor_auth_sha,
        f"{anchor_path}: {authority_role} source_sha256 mismatch",
        errors,
    )

    try:
        expected = CLAIM_ANCHOR.build_anchor_payload(
            statement_path,
            authority_path,
            task_dir,
            statement_snapshot=statement_snapshot,
            authority_snapshot=authority_snapshot,
        )
    except ValueError as exc:
        errors.append(f"{anchor_path}: containment check failed: {exc}")
        return None

    require(
        anchor.get("statement_complete_claim_anchors") == expected.get("statement_complete_claim_anchors"),
        f"{anchor_path}: statement anchors do not match regenerated expected",
        errors,
    )
    require(
        anchor.get("authority_claim_anchors") == expected.get("authority_claim_anchors"),
        f"{anchor_path}: authority anchors do not match regenerated expected",
        errors,
    )

    return anchor


def selected_root_result(
    task_dir: Path,
    state: dict,
    task_key: str,
    agent: str,
    errors: list[str],
    *,
    require_snapshot: bool = False,
) -> tuple[dict | None, Path | None, str | None]:
    """Resolve one immutable selected result from the ordinary (non-reply) chain."""
    task = state.get("tasks", {}).get(task_key) if isinstance(state.get("tasks"), dict) else None
    require(
        isinstance(task, dict) and task.get("agent") == agent and task.get("reply_round_id") is None,
        f"selected root {task_key}: task is not registered",
        errors,
    )
    if not isinstance(task, dict):
        return None, None, None
    attempt_id = task.get("selected_attempt")
    attempts = task.get("attempts")
    require(
        isinstance(attempts, list),
        f"selected root {task_key} attempts must be an array",
        errors,
    )
    if not isinstance(attempts, list):
        return None, None, None
    attempt = unique_attempt(attempts, attempt_id, f"selected root {task_key}", errors)
    require(
        isinstance(attempt, dict) and attempt.get("status") in {"completed", "late_completed"},
        f"selected root {task_key}: selected attempt is invalid",
        errors,
    )
    if not isinstance(attempt, dict):
        return None, None, None
    expected_hash = attempt.get("result_sha256")
    require(valid_hash(expected_hash), f"selected root {task_key}: result_sha256 must be SHA-256", errors)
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
        errors.append(str(exc))
        return None, None, expected_hash if valid_hash(expected_hash) else None
    if require_snapshot:
        selected = _selected_attempt_snapshot(
            task_dir,
            task_key,
            attempt,
            expected_hash,
            f"selected root {task_key}",
            errors,
        )
        if selected is None:
            return None, path, expected_hash if valid_hash(expected_hash) else None
        snapshot, _snapshot_path = selected
    else:
        try:
            snapshot = _read_path(path, f"selected root {task_key}")
        except SECURITY.SecurityError as exc:
            errors.append(f"selected root {task_key}: result is missing: {exc}")
            return None, None, expected_hash if valid_hash(expected_hash) else None
        require(snapshot.digest == expected_hash, f"selected root {task_key}: result SHA-256 mismatch", errors)
    try:
        result = SECURITY.parse_json(snapshot, str(path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None, None, expected_hash if valid_hash(expected_hash) else None
    if isinstance(result, dict):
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
            errors.append(str(exc))
        if task_key == "judge":
            validate_ordinary_judge_result(result, path, errors)
    return result, path, expected_hash if valid_hash(expected_hash) else None


def selected_root_compares(
    task_dir: Path,
    state: dict,
    doc_ids: list[str],
    errors: list[str],
    *,
    require_snapshot: bool = False,
) -> list[tuple[dict, Path, str]]:
    """Resolve root selected compares in the requested document order."""
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    by_doc: dict[str, tuple[dict, Path, str]] = {}
    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict):
            continue
        if (
            task.get("agent") != "compare"
            or task.get("reply_round_id") is not None
            or not isinstance(task.get("selected_attempt"), str)
        ):
            continue
        result, path, result_hash = selected_root_result(
            task_dir,
            state,
            task_key,
            "compare",
            errors,
            require_snapshot=require_snapshot,
        )
        if isinstance(result, dict) and path is not None and isinstance(result_hash, str) and isinstance(result.get("doc_id"), str):
            by_doc[result["doc_id"]] = (result, path, result_hash)
    require(set(doc_ids) <= set(by_doc), "selected root compares do not cover every requested D1/D2", errors)
    return [by_doc[doc_id] for doc_id in doc_ids if doc_id in by_doc]


def selected_root_all_compares(
    task_dir: Path,
    state: dict,
    errors: list[str],
    *,
    require_snapshot: bool = False,
) -> list[tuple[dict, Path, str]]:
    """Resolve every selected root Compare result in state order.

    A Judge keeps its complete Compare input trace.  Consumers may adopt only
    a subset of those documents, so callers that validate the trace need this
    complete set separately from the literature actually cited in the reply.
    """
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    results: list[tuple[dict, Path, str]] = []
    for task_key, task in tasks.items():
        if (
            not isinstance(task_key, str)
            or not isinstance(task, dict)
            or task.get("agent") != "compare"
            or task.get("reply_round_id") is not None
            or not isinstance(task.get("selected_attempt"), str)
        ):
            continue
        result, path, result_hash = selected_root_result(
            task_dir, state, task_key, "compare", errors,
            require_snapshot=require_snapshot,
        )
        if isinstance(result, dict) and path is not None and valid_hash(result_hash):
            results.append((result, path, result_hash))
    return results


def selected_reply_round_compares(
    task_dir: Path,
    state: dict,
    round_id: str,
    errors: list[str],
) -> dict[str, str]:
    """Return selected reply Compare result paths and hashes for a round."""
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    result: dict[str, str] = {}
    number = round_id[3:5] if ROUND_RE.fullmatch(round_id) else ""
    for task_key, task in tasks.items():
        if (
            not isinstance(task_key, str)
            or not isinstance(task, dict)
            or task.get("agent") != "compare"
            or task.get("reply_round_id") != round_id
            or not task_key.startswith(f"reply-compare:oa_{number}:")
            or not isinstance(task.get("selected_attempt"), str)
        ):
            continue
        attempt_id = task.get("selected_attempt")
        attempts = task.get("attempts")
        attempt = unique_attempt(attempts, attempt_id, f"selected reply compare {task_key}", errors)
        if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
            continue
        pointer = {
            "task_key": task_key,
            "attempt_id": attempt_id,
            "result_file": attempt.get("output_file"),
            "result_sha256": attempt.get("result_sha256"),
            "result_snapshot_file": attempt.get("result_snapshot_file"),
        }
        payload, path = selected_named_json(
            task_dir, state, {"selected": pointer}, "selected", "compare", task_key, round_id, errors
        )
        if isinstance(payload, dict) and path is not None and valid_hash(attempt.get("result_sha256")):
            result[str(path.relative_to(task_dir))] = attempt["result_sha256"]
    return result


def validate_claim_reuse(
    task_dir: Path, state: dict | None, result: dict, path: Path, material_status: object,
    errors: list[str],
) -> None:
    change_type = result.get("claim_change_type")
    projections = result.get("claim_projection")
    feature_reusable = result.get("feature_reusable")
    compare_reusable = result.get("compare_reusable")
    judge_recheck = result.get("judge_recheck_required")
    require(
        change_type in {"unchanged", "exact_recomposition", "semantic_change", "uncertain"},
        f"{path}: claim_change_type is invalid",
        errors,
    )
    require(isinstance(projections, list), f"{path}: claim_projection must be an array", errors)
    expected = {
        "unchanged": (True, True, False, "not_material"),
        "exact_recomposition": (True, True, True, "material"),
        "semantic_change": (False, False, True, "material"),
        "uncertain": (False, False, False, "unknown"),
    }.get(change_type)
    if expected is not None:
        require(
            (feature_reusable, compare_reusable, judge_recheck, material_status) == expected,
            f"{path}: claim reuse flags are inconsistent with claim_change_type",
            errors,
        )
    if change_type != "exact_recomposition":
        require(projections == [], f"{path}: only exact_recomposition may contain claim_projection", errors)
        return
    require(bool(projections), f"{path}: exact_recomposition needs claim_projection", errors)
    projected_claims: list[int] = []
    all_feature_ids: set[str] = set()
    for projection in projections if isinstance(projections, list) else []:
        if not isinstance(projection, dict):
            errors.append(f"{path}: claim_projection item must be an object")
            continue
        claim_number = projection.get("new_claim_number")
        source_claims = projection.get("source_claim_numbers")
        feature_ids = projection.get("reused_feature_ids")
        projected_claims.append(claim_number if type(claim_number) is int else -1)
        require(type(claim_number) is int and claim_number > 0, f"{path}: projected claim number is invalid", errors)
        require(
            valid_numbers(source_claims, allow_empty=False) and len(source_claims) >= 2,
            f"{path}: exact recomposition must combine at least two source claims",
            errors,
        )
        require(
            isinstance(feature_ids, list) and bool(feature_ids)
            and all(isinstance(item, str) and item for item in feature_ids)
            and len(feature_ids) == len(set(feature_ids)),
            f"{path}: reused_feature_ids is invalid",
            errors,
        )
        require(projection.get("new_or_changed_feature_exists") is False, f"{path}: exact recomposition cannot add a feature", errors)
        require(projection.get("relationship_changed") is False, f"{path}: exact recomposition cannot change relationships", errors)
        if isinstance(feature_ids, list):
            for feature_id in feature_ids:
                if isinstance(feature_id, str):
                    all_feature_ids.add(feature_id)
    require(len(projected_claims) == len(set(projected_claims)), f"{path}: projected claims must be unique", errors)
    if state is None:
        return
    feature, _feature_path, _feature_hash = selected_root_result(task_dir, state, "feature", "feature", errors)
    atomic = feature.get("atomic_features") if isinstance(feature, dict) else None
    require(isinstance(atomic, list) and atomic, f"{path}: exact recomposition needs selected root atomic_features", errors)
    if not isinstance(atomic, list):
        return
    indexed = {
        item.get("id"): item for item in atomic
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    require(all_feature_ids <= set(indexed), f"{path}: claim_projection references unknown feature ids", errors)
    for projection in projections:
        if not isinstance(projection, dict):
            continue
        source_claims = projection.get("source_claim_numbers")
        feature_ids = projection.get("reused_feature_ids")
        if not isinstance(source_claims, list) or not isinstance(feature_ids, list):
            continue
        expected_feature_ids = {
            feature_id for feature_id, item in indexed.items()
            if item.get("source_claim") in source_claims
        }
        represented_claims = {
            item.get("source_claim") for item in indexed.values()
            if item.get("source_claim") in source_claims
        }
        require(
            set(source_claims) == represented_claims,
            f"{path}: every source claim must exist in selected root features",
            errors,
        )
        require(
            set(feature_ids) == expected_feature_ids,
            f"{path}: projected features must exactly cover their source_claim_numbers",
            errors,
        )


def validate_amendment(
    task_dir: Path,
    result: dict,
    path: Path,
    round_id: str,
    round_state: dict,
    manifest: dict,
    hashes: dict[str, str],
    case_document_files: dict[str, str],
    errors: list[str],
    *,
    state: dict | None = None,
) -> tuple[str | None, dict | None]:
    validate_identity(result, path, round_id, round_state, hashes, errors)
    schema_version = result.get("schema_version", 1)
    require(schema_version in {1, 2, 3}, f"{path}: amendment schema_version is invalid", errors)
    reasoned = schema_version in {2, 3}
    require(
        result.get("case_document_files") == case_document_files,
        f"{path}: case_document_files must exactly match selected normalized case documents",
        errors,
    )
    source = result.get("claim_source")
    require(isinstance(source, dict), f"{path}: claim_source must be an object", errors)
    if isinstance(source, dict):
        expected_authority = "amended_claims" if "amended_claims" in hashes else "case_verified_current_claims"
        require(source.get("authority") == expected_authority, f"{path}: claim authority is invalid", errors)
        entries = {entry.get("role") for entry in manifest.get("inputs", []) if isinstance(entry, dict)}
        expected_basis = "both_separate_parts_preferred" if {"original_publication", "original_claims", "original_description"} <= entries else (
            "separate_parts" if {"original_claims", "original_description"} <= entries else "public_text"
        )
        require(source.get("original_basis") == expected_basis, f"{path}: original filing priority is invalid", errors)
        require(isinstance(source.get("conflict"), bool), f"{path}: claim_source.conflict must be boolean", errors)
    basis = result.get("claims_basis")
    require(isinstance(basis, dict), f"{path}: claims_basis must be an object", errors)
    if isinstance(basis, dict):
        require(basis.get("kind") in {"authoritative", "hypothetical"}, f"{path}: claims_basis.kind is invalid", errors)
        require(valid_hash(basis.get("claims_sha256")), f"{path}: claims_basis.claims_sha256 is invalid", errors)
        source_hashes = basis.get("source_input_hashes")
        require(
            isinstance(source_hashes, list) and source_hashes and all(valid_hash(item) for item in source_hashes) and len(source_hashes) == len(set(source_hashes)),
            f"{path}: claims_basis.source_input_hashes is invalid",
            errors,
        )
        if isinstance(source_hashes, list):
            require(set(source_hashes) <= set(hashes.values()), f"{path}: claims_basis must derive from immutable inputs", errors)
            authority_role = "amended_claims" if "amended_claims" in hashes else "current_claims"
            require(hashes.get(authority_role) in source_hashes, f"{path}: claims_basis must include the authoritative claims input", errors)
    if reasoned:
        changes = result.get("amendment_changes")
        require(isinstance(changes, list), f"{path}: amendment_changes must be an array", errors)
        change_numbers: list[int] = []
        allowed_kinds = {"add", "delete", "replace", "reorder", "dependency", "subject_or_category", "text_only"}
        for change in changes if isinstance(changes, list) else []:
            if not isinstance(change, dict):
                errors.append(f"{path}: amendment change must be an object")
                continue
            number = change.get("claim_number")
            change_numbers.append(number if type(number) is int else -1)
            kinds = change.get("kinds")
            locations = change.get("basis_locations")
            require(type(number) is int and number > 0, f"{path}: amendment change claim_number is invalid", errors)
            require(
                isinstance(kinds, list) and bool(kinds)
                and all(isinstance(item, str) for item in kinds)
                and len(kinds) == len(set(kinds)) and set(kinds) <= allowed_kinds,
                f"{path}: amendment change kinds are invalid",
                errors,
            )
            require(isinstance(change.get("summary"), str) and change["summary"].strip(), f"{path}: amendment change needs summary", errors)
            require(
                isinstance(locations, list) and bool(locations)
                and all(isinstance(item, str) and item.strip() for item in locations),
                f"{path}: amendment change needs basis_locations",
                errors,
            )
        require(len(change_numbers) == len(set(change_numbers)), f"{path}: amendment_changes must have one entry per claim", errors)
        require(bool(changes) is ("amended_claims" in hashes), f"{path}: amendment_changes must match the amended/unchanged route", errors)
    numbers = result.get("statement_complete_claim_numbers")
    checks = result.get("statement_claim_checks")
    require(valid_numbers(numbers), f"{path}: statement_complete_claim_numbers is invalid", errors)
    require(isinstance(checks, list), f"{path}: statement_claim_checks must be an array", errors)
    check_numbers: list[int] = []
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict):
            errors.append(f"{path}: statement claim check must be an object")
            continue
        number = check.get("claim_number")
        check_numbers.append(number if type(number) is int else -1)
        require(valid_hash(check.get("statement_hash")), f"{path}: statement claim hash is invalid", errors)
        require(valid_hash(check.get("authority_hash")), f"{path}: authority claim hash is invalid", errors)
        require(check.get("comparison") in {"match", "non_substantive_difference", "substantive_mismatch"}, f"{path}: statement claim comparison is invalid", errors)
    require(check_numbers == (numbers or []), f"{path}: every complete statement claim must be checked in order", errors)
    anchor = None
    if state is not None and isinstance(round_state.get("notice_round"), int):
        anchor = validate_claim_anchor_file(
            task_dir, result, path, case_document_files, state,
            round_state["notice_round"], errors,
            case_document_pointers=round_state.get("selected_case_documents"),
            anchor_pointer=round_state.get("selected_amendment_review"),
        )
    validate_claim_anchors(
        task_dir, case_document_files, numbers, checks, errors,
        anchor_payload=anchor,
        require_anchor=(state is not None),
    )
    non_substantive = result.get("non_substantive_differences")
    require(isinstance(non_substantive, list), f"{path}: non_substantive_differences must be an array", errors)
    non_substantive_numbers: list[int] = []
    for difference in non_substantive if isinstance(non_substantive, list) else []:
        if not isinstance(difference, dict):
            errors.append(f"{path}: non-substantive difference must be an object")
            continue
        number = difference.get("claim_number")
        non_substantive_numbers.append(number if type(number) is int else -1)
        require(isinstance(difference.get("difference"), str) and difference["difference"].strip(), f"{path}: non-substantive difference needs text", errors)
    materiality = result.get("materiality")
    require(isinstance(materiality, dict), f"{path}: materiality must be an object", errors)
    if isinstance(materiality, dict):
        status = materiality.get("status")
        require(status in {"not_material", "material", "unknown"}, f"{path}: materiality status is invalid", errors)
        reasons = materiality.get("reasons")
        require(isinstance(reasons, list), f"{path}: materiality reasons must be an array", errors)
        if reasoned:
            require(
                bool(reasons) and all(isinstance(item, str) and item.strip() for item in reasons),
                f"{path}: materiality reasons must contain non-empty analysis",
                errors,
            )
        require(
            materiality.get("requires_existing_evidence_recheck") is (status == "material"),
            f"{path}: materiality recheck flag is inconsistent",
            errors,
        )
        if schema_version == 3:
            validate_claim_reuse(task_dir, state, result, path, status, errors)
    validate_issue(result.get("article_33"), f"{path}: article_33", errors, reasoned=reasoned)
    validate_issue(result.get("clarity_support"), f"{path}: clarity_support", errors)
    if reasoned:
        article = result.get("article_33")
        if isinstance(article, dict):
            require(article.get("outcome") in {"clear", "serious_issue"}, f"{path}: Article 33 has no minor_issue outcome", errors)
            require(
                article.get("affected_claim_numbers") == [] if article.get("outcome") == "clear" else bool(article.get("affected_claim_numbers")),
                f"{path}: Article 33 affected claims are inconsistent with outcome",
                errors,
            )
        combined = result.get("clarity_support")
        if isinstance(combined, dict):
            clarity = combined.get("clarity")
            support = combined.get("support")
            validate_issue_part(clarity, f"{path}: clarity_support.clarity", errors)
            validate_issue_part(support, f"{path}: clarity_support.support", errors)
            if isinstance(clarity, dict) and isinstance(support, dict):
                severity = {"clear": 0, "minor_issue": 1, "serious_issue": 2}
                clarity_numbers = clarity.get("affected_claim_numbers") if isinstance(clarity.get("affected_claim_numbers"), list) else []
                support_numbers = support.get("affected_claim_numbers") if isinstance(support.get("affected_claim_numbers"), list) else []
                expected_outcome = max(
                    (clarity.get("outcome"), support.get("outcome")),
                    key=lambda item: severity.get(item, -1),
                )
                expected_numbers = list(dict.fromkeys([
                    *clarity_numbers,
                    *support_numbers,
                ]))
                combined_numbers = combined.get("affected_claim_numbers") if isinstance(combined.get("affected_claim_numbers"), list) else []
                require(combined.get("outcome") == expected_outcome, f"{path}: clarity_support outcome must aggregate clarity/support", errors)
                require(set(combined_numbers) == set(expected_numbers), f"{path}: clarity_support affected claims must aggregate clarity/support", errors)
    entries_by_role = {
        entry.get("role"): entry for entry in manifest.get("inputs", []) if isinstance(entry, dict)
    }
    permitted_basis_roles = {
        "amended_claims", "current_claims", "original_publication", "original_claims",
        "original_description", "original_drawings",
    }
    permitted_basis = permitted_basis_roles | {
        entry.get("copy_path") for role, entry in entries_by_role.items()
        if role in permitted_basis_roles and isinstance(entry, dict)
    }
    for field in ("article_33", "clarity_support"):
        issue = result.get(field)
        if not isinstance(issue, dict) or issue.get("outcome") == "clear":
            continue
        basis_files = issue.get("basis_files")
        require(bool(basis_files), f"{path}: {field} issue needs original filing basis", errors)
        if isinstance(basis_files, list):
            require(all(isinstance(item, str) and item in permitted_basis for item in basis_files), f"{path}: {field} basis cannot use abstract material", errors)
            if {"original_claims", "original_description"} <= set(entries_by_role):
                has_primary_basis = any(
                    item in {"original_claims", "original_description", entries_by_role["original_claims"].get("copy_path"), entries_by_role["original_description"].get("copy_path")}
                    for item in basis_files
                )
                require(has_primary_basis, f"{path}: {field} issue must use original claims/description first", errors)
    hypothesis = result.get("hypothesis")
    require(isinstance(hypothesis, dict), f"{path}: hypothesis must be an object", errors)
    if isinstance(hypothesis, dict):
        hypothesis_status = hypothesis.get("status")
        numbers = hypothesis.get("affected_claim_numbers")
        require(hypothesis_status in {"not_needed", "unique", "ambiguous", "unreliable"}, f"{path}: hypothesis status is invalid", errors)
        require(valid_numbers(numbers, allow_empty=hypothesis_status != "unique"), f"{path}: hypothesis affected_claim_numbers is invalid", errors)
        affected_claims = hypothesis.get("affected_claims")
        if hypothesis_status == "unique":
            require(isinstance(affected_claims, list) and affected_claims, f"{path}: unique hypothesis needs complete hypothetical claims", errors)
            claim_numbers: list[int] = []
            for claim in affected_claims if isinstance(affected_claims, list) else []:
                if not isinstance(claim, dict):
                    errors.append(f"{path}: hypothetical claim must be an object")
                    continue
                number = claim.get("claim_number")
                claim_numbers.append(number if type(number) is int else -1)
                require(isinstance(claim.get("full_text"), str) and claim["full_text"].strip(), f"{path}: hypothetical claim needs full_text", errors)
            require(claim_numbers == numbers, f"{path}: hypothetical claims must exactly match affected_claim_numbers in order", errors)
        else:
            require(affected_claims in (None, []), f"{path}: only a unique hypothesis may contain complete hypothetical claims", errors)
        if reasoned:
            require(isinstance(hypothesis.get("reason"), str) and hypothesis["reason"].strip(), f"{path}: hypothesis needs a reason", errors)
    gate = result.get("gate")
    require(isinstance(gate, dict), f"{path}: gate must be an object", errors)
    gate_status = gate.get("status") if isinstance(gate, dict) else None
    require(gate_status in {"proceed", "draft_only", "blocked_input", "blocked_full_review", "rerun_existing_evidence"}, f"{path}: amendment gate is invalid", errors)
    if reasoned and isinstance(gate, dict):
        require(isinstance(gate.get("reason"), str) and gate["reason"].strip(), f"{path}: amendment gate needs a reason", errors)
    comparisons = [check.get("comparison") for check in checks if isinstance(check, dict)] if isinstance(checks, list) else []
    expected_non_substantive = [
        check.get("claim_number") for check in checks if isinstance(check, dict) and check.get("comparison") == "non_substantive_difference"
    ] if isinstance(checks, list) else []
    require(non_substantive_numbers == expected_non_substantive, f"{path}: every non-substantive claim difference needs one ordered prompt", errors)
    material_status = materiality.get("status") if isinstance(materiality, dict) else None
    hypothesis_status = hypothesis.get("status") if isinstance(hypothesis, dict) else None
    serious_issue = any(
        isinstance(result.get(field), dict) and result[field].get("outcome") == "serious_issue"
        for field in ("article_33", "clarity_support")
    )
    if isinstance(basis, dict):
        expected_kind = "hypothetical" if hypothesis_status == "unique" else "authoritative"
        require(basis.get("kind") == expected_kind, f"{path}: claims_basis.kind must match the authoritative/hypothetical review", errors)
    if "substantive_mismatch" in comparisons or (isinstance(source, dict) and source.get("conflict") is True):
        expected_gate = "blocked_input"
    elif hypothesis_status in {"ambiguous", "unreliable"} or material_status == "unknown" or (serious_issue and hypothesis_status != "unique"):
        expected_gate = "blocked_full_review"
    elif expected_non_substantive:
        expected_gate = "draft_only"
    elif material_status == "material":
        expected_gate = "rerun_existing_evidence"
    else:
        expected_gate = "proceed"
    require(gate_status == expected_gate, f"{path}: amendment gate must be {expected_gate}", errors)
    return gate_status if isinstance(gate_status, str) else None, basis if isinstance(basis, dict) else None


def validate_selected_case_documents(
    task_dir: Path,
    state: dict,
    round_id: str,
    round_state: dict,
    manifest: dict,
    *,
    require_all: bool,
    errors: list[str],
) -> dict[str, str]:
    """Use the fetch validator before amendment-review may consume a normalized case document."""
    task_dir = task_dir.resolve()
    label = f"reply_rounds[{round_id!r}]: selected_case_documents"
    entries = {
        entry.get("role"): entry
        for entry in manifest.get("inputs", [])
        if isinstance(entry, dict) and isinstance(entry.get("role"), str)
    }
    pointers = round_state.get("selected_case_documents")
    if pointers is None and not require_all:
        return {}
    require(isinstance(pointers, dict), f"{label} must be a role-to-pointer mapping", errors)
    if not isinstance(pointers, dict):
        return {}
    if require_all:
        require(set(pointers) == set(entries), f"{label} must select exactly every manifest role", errors)
    else:
        require(set(pointers) <= set(entries), f"{label} contains a role absent from the manifest", errors)
    normalized: dict[str, str] = {}
    notice_round = round_state.get("notice_round")
    application_number = round_state.get("application_number")
    for role, pointer in pointers.items():
        entry = entries.get(role)
        if not isinstance(role, str) or not isinstance(entry, dict):
            errors.append(f"{label}: selected case-document role {role!r} is missing or malformed")
            continue
        if type(notice_round) is not int:
            continue
        expected_key = f"case-document:oa_{notice_round:02d}:{role}"
        result, result_path = selected_named_json(
            task_dir, state, {"pointer": pointer}, "pointer", "fetch", expected_key, round_id, errors,
        )
        if not isinstance(pointer, dict):
            errors.append(f"{label}[{role!r}]: selected pointer must be an object")
            continue
        task = state.get("tasks", {}).get(expected_key) if isinstance(state.get("tasks"), dict) else None
        attempt_id = pointer.get("attempt_id") if isinstance(pointer, dict) else None
        task_attempts = task.get("attempts", []) if isinstance(task, dict) else []
        attempt = unique_attempt(task_attempts, attempt_id, f"{label}[{role!r}]", errors)
        expected_attempt_dir = f"attempts/case_document_oa_{notice_round:02d}_{role}/{attempt_id}"
        require(
            isinstance(attempt, dict) and attempt.get("attempt_dir") == expected_attempt_dir,
            f"{label}[{role!r}]: selected attempt_dir must be round-scoped",
            errors,
        )
        if not isinstance(result, dict) or result_path is None or not isinstance(attempt_id, str) or not isinstance(attempt, dict):
            continue
        fetch_errors = FETCH_VALIDATOR.validate_result(
            result, "case_document", expected_key, attempt_id,
            result.get("file_path") if isinstance(result.get("file_path"), str) else None,
            task_dir, result_path,
            registered_attempt=attempt,
        )
        errors.extend(f"{result_path}: fetch {error}" for error in fetch_errors)
        require(result.get("status") == "success", f"{label}[{role!r}]: selected case document must be successful", errors)
        require(result.get("case_document_role") == role, f"{label}[{role!r}]: case_document_role mismatch", errors)
        require(
            application_numbers_equal(result.get("application_number"), application_number),
            f"{label}[{role!r}]: application_number mismatch",
            errors,
        )
        require(result.get("notice_round") == notice_round and result.get("reply_round_id") == round_id, f"{label}[{role!r}]: round identity mismatch", errors)
        require(result.get("source_copy_path") == entry.get("copy_path"), f"{label}[{role!r}]: source_copy_path must match manifest", errors)
        require(result.get("source_copy_sha256") == entry.get("copy_sha256"), f"{label}[{role!r}]: source_copy_sha256 must match manifest", errors)
        manifest_assertion = entry.get("user_identity_assertion")
        attempt_assertion = attempt.get("user_identity_assertion")
        result_identity = result.get("identity_check")
        result_assertion = result_identity.get("user_identity_assertion") if isinstance(result_identity, dict) else None
        uses_user_identity = (
            isinstance(result_identity, dict)
            and result_identity.get("identity_basis") == FETCH_VALIDATOR.USER_IDENTITY_BASIS
        )
        if uses_user_identity:
            require(
                manifest_assertion is not None,
                f"{label}[{role!r}]: user identity assertion is not registered in the input manifest",
                errors,
            )
            try:
                expected_attempt_assertion = FETCH_VALIDATOR.bind_user_identity_assertion(
                    manifest_assertion,
                    source_copy_path=entry.get("copy_path"),
                    source_copy_sha256=entry.get("copy_sha256"),
                    case_document_role=role,
                    reply_round_id=round_id,
                    application_number=manifest.get("application_number"),
                    task_key=expected_key,
                    attempt_id=attempt_id,
                    attempt_dir=expected_attempt_dir,
                )
            except (TypeError, ValueError) as exc:
                errors.append(f"{label}[{role!r}]: user identity assertion is invalid: {exc}")
            else:
                require(
                    attempt_assertion == expected_attempt_assertion,
                    f"{label}[{role!r}]: selected attempt user identity assertion is not registered",
                    errors,
                )
                require(
                    result_assertion == attempt_assertion,
                    f"{label}[{role!r}]: result user identity assertion does not match registered attempt",
                    errors,
                )
        elif result_assertion is not None:
            errors.append(f"{label}[{role!r}]: user identity assertion is not used by the selected result")
        require(
            isinstance(pointer.get("file_path"), str)
            and pointer.get("file_path") == result.get("file_path"),
            f"{label}[{role!r}]: selected pointer must bind result file_path",
            errors,
        )
        require(
            valid_hash(pointer.get("file_sha256")),
            f"{label}[{role!r}]: selected pointer file_sha256 must be SHA-256",
            errors,
        )
        artifact = resolve_under(task_dir, result.get("file_path"), f"{label}[{role!r}]: file_path", errors)
        attempt_dir = task_dir / expected_attempt_dir
        require(
            artifact is not None and artifact.suffix == ".md" and artifact.is_relative_to(attempt_dir),
            f"{label}[{role!r}]: normalized Markdown must stay in the selected attempt",
            errors,
        )
        artifact_read = _selected_snapshot(
            task_dir,
            pointer if isinstance(pointer, dict) else {},
            "file_path",
            pointer.get("file_sha256") if isinstance(pointer, dict) else None,
            f"{label}[{role!r}]: normalized Markdown",
            errors,
        )
        if artifact is not None and artifact.suffix == ".md" and artifact.is_relative_to(attempt_dir) and artifact_read is not None:
            normalized[role] = str(artifact.relative_to(task_dir))
    return normalized


def validate_current_claims_origin(
    task_dir: Path, state: dict, round_id: str, manifest: dict, errors: list[str]
) -> None:
    """Reuse only a prior selected authoritative claims artifact from this case."""
    task_dir = task_dir.resolve()
    entries = {
        entry.get("role"): entry
        for entry in manifest.get("inputs", [])
        if isinstance(entry, dict) and isinstance(entry.get("role"), str)
    }
    current = entries.get("current_claims")
    if not isinstance(current, dict):
        return
    origin = current.get("verified_case_document")
    source_role = origin.get("source_role", "current_claims") if isinstance(origin, dict) else None
    require(
        isinstance(origin, dict)
        and isinstance(origin.get("reply_round_id"), str)
        and isinstance(origin.get("task_key"), str)
        and isinstance(origin.get("attempt_id"), str)
        and isinstance(origin.get("result_file"), str)
        and isinstance(origin.get("file_path"), str)
        and valid_hash(origin.get("file_sha256")),
        f"{task_dir}: current_claims must record its selected case-document origin",
        errors,
    )
    if not isinstance(origin, dict):
        return
    require(source_role in {"current_claims", "amended_claims"}, f"{task_dir}: current_claims origin source_role is invalid", errors)
    if source_role not in {"current_claims", "amended_claims"}:
        return
    origin_round_id = origin.get("reply_round_id")
    rounds = state.get("reply_rounds") if isinstance(state.get("reply_rounds"), dict) else {}
    origin_state = rounds.get(origin_round_id) if isinstance(origin_round_id, str) else None
    target_state = rounds.get(round_id)
    origin_match = ROUND_RE.fullmatch(origin_round_id) if isinstance(origin_round_id, str) else None
    target_match = ROUND_RE.fullmatch(round_id) if isinstance(round_id, str) else None
    origin_is_prior = (
        origin_match is not None
        and target_match is not None
        and int(origin_match.group(1)) < int(target_match.group(1))
    )
    require(
        origin_is_prior
        and isinstance(origin_state, dict)
        and isinstance(target_state, dict)
        and application_numbers_equal(origin_state.get("application_number"), target_state.get("application_number")),
        f"{task_dir}: current_claims origin must be a prior selected reply round",
        errors,
    )
    if (
        not isinstance(origin_state, dict)
        or not isinstance(target_state, dict)
        or not isinstance(origin_round_id, str)
        or not origin_is_prior
        or not application_numbers_equal(origin_state.get("application_number"), target_state.get("application_number"))
    ):
        return
    origin_errors: list[str] = []
    origin_manifest, _hashes = validate_manifest(task_dir, origin_round_id, origin_state, origin_errors)
    if origin_manifest is None:
        errors.extend(origin_errors)
        return
    normalized = validate_selected_case_documents(
        task_dir, state, origin_round_id, origin_state, origin_manifest, require_all=False, errors=origin_errors
    )
    pointers = origin_state.get("selected_case_documents")
    pointer = pointers.get(source_role) if isinstance(pointers, dict) else None
    expected = normalized.get(source_role)
    if origin_errors:
        errors.extend(origin_errors)
    require(not origin_errors, f"{task_dir}: current_claims origin selected case-document is invalid", errors)
    origin_file = resolve_under(task_dir, expected, f"{task_dir}: current_claims origin file_path", errors)
    origin_read = _selected_snapshot(
        task_dir,
        pointer if isinstance(pointer, dict) else {},
        "file_path",
        origin.get("file_sha256"),
        f"{task_dir}: current_claims origin file",
        errors,
    ) if isinstance(expected, str) else None
    require(
        isinstance(pointer, dict)
        and origin.get("task_key") == pointer.get("task_key")
        and origin.get("attempt_id") == pointer.get("attempt_id")
        and origin.get("result_file") == pointer.get("result_file")
        and origin.get("file_path") == expected
        and origin.get("file_sha256") == pointer.get("file_sha256")
        and origin.get("file_sha256") == current.get("source_sha256"),
        f"{task_dir}: current_claims origin must exactly match the prior selected normalized file and SHA-256",
        errors,
    )
    if "source_role" in origin or "result_sha256" in origin:
        require(isinstance(pointer, dict) and valid_hash(origin.get("result_sha256")) and origin.get("result_sha256") == pointer.get("result_sha256"), f"{task_dir}: current_claims origin result_sha256 must match the selected source result", errors)
    require(
        origin_file is not None and origin_read is not None,
        f"{task_dir}: current_claims origin file SHA-256 mismatch",
        errors,
    )


def validate_material_task_info(
    task_dir: Path,
    round_id: str,
    round_state: dict,
    amendment: dict,
    errors: list[str],
    *,
    required: bool | None = None,
) -> tuple[dict | None, Path | None]:
    material = amendment.get("materiality", {}).get("status") if isinstance(amendment.get("materiality"), dict) else None
    required = material == "material" if required is None else required
    path_field = round_state.get("oa_task_info_file")
    sha_field = round_state.get("oa_task_info_sha256")
    if not required:
        require(
            path_field is None and sha_field is None
            and round_state.get("oa_task_info_snapshot_file") is None
            and round_state.get("selected_evidence_recheck") is None,
            f"reply_rounds[{round_id!r}]: only material changes may create recheck state without a selected evidence-recheck route",
            errors,
        )
        return None, None
    expected = f"reply_rounds/{round_id}/oa_{round_id[3:5]}_task_info.json"
    handoff = round_state.get("full_review_handoff")
    if handoff is not None:
        spec = importlib.util.spec_from_file_location("reply_task_info_path_handoff", ROOT / "scripts/resume_reply_full_review.py")
        assert spec and spec.loader
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        handoff_errors = bridge.validate_frozen_handoff(task_dir, handoff)
        errors.extend(handoff_errors)
        if not handoff_errors:
            expected = f"reply_rounds/{round_id}/full_review_task_info/{sha_field}.json"
    require(path_field == expected, f"reply_rounds[{round_id!r}]: evidence recheck requires {expected}", errors)
    require(valid_hash(sha_field), f"reply_rounds[{round_id!r}]: oa_task_info_sha256 must be SHA-256", errors)
    path = resolve_under(task_dir, path_field, f"reply_rounds[{round_id!r}]: oa_task_info_file", errors)
    if path is None:
        errors.append(f"reply_rounds[{round_id!r}]: material oa_NN_task_info.json is missing")
        return None, path
    task_info_read = _selected_snapshot(
        task_dir,
        round_state,
        "oa_task_info_file",
        sha_field,
        f"reply_rounds[{round_id!r}]: oa_NN_task_info.json",
        errors,
    )
    if task_info_read is None:
        errors.append(f"reply_rounds[{round_id!r}]: oa_NN_task_info.json hash mismatch")
        return None, path
    task_info_snapshot, _task_info_snapshot_path = task_info_read
    try:
        payload = SECURITY.parse_json(task_info_snapshot, str(path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None, path
    if payload is not None:
        require(payload.get("reply_round_id") == round_id, f"{path}: reply_round_id mismatch", errors)
        require(payload.get("notice_round") == round_state.get("notice_round"), f"{path}: notice_round mismatch", errors)
        require(
            application_numbers_equal(payload.get("application_number"), round_state.get("application_number")),
            f"{path}: application_number mismatch",
            errors,
        )
        missing = sorted(TASK_INFO_FIELDS - payload.keys())
        require(not missing, f"{path}: oa_NN_task_info.json missing existing TASK_INFO_FIELDS {missing}", errors)
        basis = amendment.get("claims_basis")
        if isinstance(basis, dict):
            require(
                sha256_json(payload.get("claims")) == basis.get("claims_sha256"),
                f"{path}: task_info claims must match amendment claims_basis hash",
                errors,
            )
        hypothesis = amendment.get("hypothesis")
        if isinstance(hypothesis, dict) and hypothesis.get("status") == "unique":
            for claim in hypothesis.get("affected_claims", []):
                if not isinstance(claim, dict):
                    continue
                number = claim.get("claim_number")
                matches = [
                    item for item in payload.get("claims", [])
                    if isinstance(item, dict) and item.get("claim_number") == number
                ] if isinstance(payload.get("claims"), list) else []
                require(
                    len(matches) == 1 and matches[0].get("text") == claim.get("full_text"),
                    f"{path}: task_info hypothetical claim {number} must match the amendment-review full_text",
                    errors,
                )
    return payload, path


def selected_fetch_fulltexts(task_dir: Path, state: dict, errors: list[str]) -> dict[str, dict[str, str]]:
    """Return only artifacts selected by completed comparative-doc fetch attempts."""
    selected: dict[str, dict[str, str]] = {}
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return selected
    for task_key, task in tasks.items():
        if not isinstance(task, dict) or task.get("agent") != "fetch":
            continue
        attempt_id = task.get("selected_attempt")
        attempts = task.get("attempts")
        attempt = unique_attempt(attempts, attempt_id, f"selected fetch {task_key}", errors)
        if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
            continue
        result_path = resolve_under(task_dir, attempt.get("output_file"), f"selected fetch {task_key}", errors)
        if result_path is None or not result_path.is_file():
            continue
        result = load_json(result_path, errors, str(result_path))
        mode = result.get("mode") if isinstance(result, dict) else None
        if not isinstance(result, dict) or mode not in {"comparative_docs", "external_document"} or result.get("status") != "success":
            continue
        fetch_errors = FETCH_VALIDATOR.validate_result(
            result, mode, task_key, attempt_id,
            result.get("file_path") if isinstance(result.get("file_path"), str) else None,
            task_dir, result_path,
            registered_attempt=attempt, workflow_state=state,
        )
        errors.extend(f"{result_path}: fetch {error}" for error in fetch_errors)
        require(result.get("task_key") == task_key and result.get("attempt_id") == attempt_id, f"{result_path}: selected fetch identity mismatch", errors)
        doc_id = result.get("doc_id")
        if not isinstance(doc_id, str) and mode == "external_document":
            external_doc_id = result.get("external_doc_id")
            if isinstance(external_doc_id, str) and external_doc_id:
                doc_id = f"NPL:{external_doc_id}"
        artifact = result.get("file_path")
        fulltext = resolve_under(task_dir, artifact, f"{result_path}: file_path", errors)
        if not isinstance(doc_id, str) or not doc_id or fulltext is None or not fulltext.is_file():
            continue
        relative = str(fulltext.relative_to(task_dir))
        if is_case_document_path(relative) or is_reply_input_path(relative):
            errors.append(f"{result_path}: case_document/reply input cannot be selected as prior-art fulltext")
            continue
        selected[doc_id] = {
            "file": relative,
            "sha256": sha256_file(fulltext),
            "result_file": str(result_path.relative_to(task_dir)),
            "task_key": task_key,
        }
    return selected


def selected_prior_art_doc_ids(state: dict, errors: list[str]) -> set[str]:
    """Return the pre-existing documents selected by the ordinary workflow state."""
    documents = state.get("documents")
    require(
        isinstance(documents, dict) and bool(documents),
        "reply round must preserve selected prior-art documents in workflow_state documents",
        errors,
    )
    selected: set[str] = set()
    for doc_id, record in documents.items() if isinstance(documents, dict) else []:
        if not isinstance(doc_id, str) or not isinstance(record, dict) or doc_id.startswith("case-document:"):
            continue
        selected_attempt_id = record.get("selected_f_attempt")
        if (
            selected_attempt_id is None
            and record.get("f_status") in {"abandoned", "failed", "not_started"}
        ):
            continue
        attempts = record.get("f_attempts")
        attempt = unique_attempt(attempts, selected_attempt_id, f"workflow_state documents[{doc_id!r}]", errors)
        require(
            isinstance(selected_attempt_id, str) and isinstance(attempt, dict),
            f"workflow_state documents[{doc_id!r}] must have a selected fetch attempt",
            errors,
        )
        if isinstance(attempt, dict):
            fulltext_file = attempt.get("fulltext_file")
            require(
                isinstance(fulltext_file, str) and not is_case_document_path(fulltext_file) and not is_reply_input_path(fulltext_file),
                f"workflow_state documents[{doc_id!r}] selected fulltext is invalid",
                errors,
            )
            if isinstance(fulltext_file, str) and not is_case_document_path(fulltext_file) and not is_reply_input_path(fulltext_file):
                selected.add(doc_id)
    return selected


def selected_reply_prior_art_doc_ids(
    task_dir: Path,
    state: dict,
    round_id: str,
    round_state: dict,
    errors: list[str],
) -> set[str]:
    """Return the literature explicitly cited by this reply's selected OA.

    New reply rounds register ``oa_NN_citations.json``.  The table is checked
    against the selected normalized OA and its immutable snapshot before its
    publication numbers are admitted to Fetch/Compare/Judge.  Historical
    fixtures without this optional binding retain the original selected-root
    document fallback so they can still be read and validated.
    """
    citation_fields = (
        round_state.get("oa_citations_file"),
        round_state.get("oa_citations_sha256"),
        round_state.get("oa_citations_snapshot_file"),
    )
    if all(value is None for value in citation_fields):
        return selected_prior_art_doc_ids(state, errors)
    label = f"reply_rounds[{round_id!r}]: OA citations"
    path_field, hash_field, snapshot_field = citation_fields
    expected_path = f"reply_rounds/{round_id}/oa_{round_id[3:5]}_citations.json"
    require(path_field == expected_path, f"{label}: oa_citations_file must be {expected_path}", errors)
    require(valid_hash(hash_field), f"{label}: oa_citations_sha256 must be SHA-256", errors)
    require(
        snapshot_field == f".reply-snapshots/{hash_field}.json" if valid_hash(hash_field) else False,
        f"{label}: oa_citations_snapshot_file must be content-addressed",
        errors,
    )
    if not valid_hash(hash_field):
        return set()
    table_read = _selected_snapshot(
        task_dir,
        round_state,
        "oa_citations_file",
        hash_field,
        label,
        errors,
    )
    if table_read is None:
        return set()
    table_snapshot, table_path = table_read
    try:
        table = SECURITY.parse_json(table_snapshot, str(table_path))
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: unreadable JSON: {exc}")
        return set()
    require(
        table.get("schema_version") == REPLY_EVIDENCE.SCHEMA_VERSION,
        f"{label}: schema_version is invalid",
        errors,
    )
    selected_docs = round_state.get("selected_case_documents")
    oa_pointer = selected_docs.get("previous_office_action") if isinstance(selected_docs, dict) else None
    source_file = table.get("source_file")
    source_sha = table.get("source_sha256")
    require(
        isinstance(oa_pointer, dict)
        and source_file == oa_pointer.get("file_path")
        and source_sha == oa_pointer.get("file_sha256"),
        f"{label}: source must bind selected previous_office_action",
        errors,
    )
    source_path = resolve_under(task_dir, source_file, f"{label}: source_file", errors)
    if source_path is None or not valid_hash(source_sha):
        return set()
    try:
        source_snapshot = _read_path(source_path, f"{label}: source")
        source_text = SECURITY.decode_text(source_snapshot, f"{label}: source")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: source is unreadable: {exc}")
        return set()
    require(source_snapshot.digest == source_sha, f"{label}: source SHA-256 mismatch", errors)
    citations = table.get("citations")
    require(isinstance(citations, list) and bool(citations), f"{label}: citations must be non-empty", errors)
    result: set[str] = set()
    expected_number = 1
    for citation in citations if isinstance(citations, list) else []:
        if not isinstance(citation, dict):
            errors.append(f"{label}: citation must be an object")
            continue
        label_value = citation.get("label")
        publication = citation.get("publication_number")
        line_number = citation.get("source_line")
        source_text_line = citation.get("source_text")
        require(label_value == f"D{expected_number}", f"{label}: citation labels must be D1..Dn", errors)
        require(
            isinstance(publication, str) and bool(publication) and re.fullmatch(r"(?:CN|EP|US|WO|JP|KR|DE|GB|FR|ES)[A-Z]?\d{5,14}(?:[A-Z]\d?)?", publication, re.IGNORECASE),
            f"{label}: publication_number is invalid",
            errors,
        )
        lines = source_text.splitlines()
        observed_line = lines[line_number - 1] if type(line_number) is int and 0 < line_number <= len(lines) else None
        require(
            isinstance(observed_line, str) and " ".join(observed_line.split()) == source_text_line,
            f"{label}: citation source_text does not match source_line",
            errors,
        )
        if isinstance(publication, str) and publication:
            result.add(publication.upper())
        expected_number += 1
    require(len(result) == len(citations) if isinstance(citations, list) else False, f"{label}: citation publications must be unique", errors)
    return result


def _skip_unselected_reply_recheck_task(
    task_key: object, task: dict, round_id: str | None
) -> bool:
    match = RECHECK_TASK_RE.fullmatch(task_key) if isinstance(task_key, str) else None
    return bool(
        match is not None
        and round_id == f"oa_{match.group(2)}_reply"
        and task.get("reply_round_id") == round_id
        and task.get("selected_attempt") is None
        and task.get("status") in {"running", "failed", "interrupted"}
    )


def _selected_reply_evidence_pointer(
    state: dict, round_id: str | None, task_key: object, attempt_id: object
) -> dict | None:
    if not isinstance(round_id, str) or not isinstance(task_key, str):
        return None
    rounds = state.get("reply_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, dict) else None
    recheck = round_state.get("selected_evidence_recheck") if isinstance(round_state, dict) else None
    if not isinstance(recheck, dict):
        return None
    pointers = [recheck.get("feature"), recheck.get("judge"), *(recheck.get("compares") or [])]
    return next(
        (
            pointer for pointer in pointers
            if isinstance(pointer, dict)
            and pointer.get("task_key") == task_key
            and pointer.get("attempt_id") == attempt_id
        ),
        None,
    )


def selected_evidence_files(
    task_dir: Path,
    state: dict,
    errors: list[str],
    *,
    round_id: str | None = None,
    allowed_doc_ids: set[str] | None = None,
    selected_fulltexts: dict[str, dict[str, str]] | None = None,
    payloads: dict[str, dict] | None = None,
    owner_paths: set[str] | None = None,
    require_root_snapshots: bool = False,
    include_root: bool = True,
    frozen_history: dict[str, dict] | None = None,
) -> set[str]:
    """Return only selected, hashed compare/judge results bound to allowed literature."""
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return set()
    selected: list[tuple[str, dict, dict, Path, bool]] = []

    def strings(value: object):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)

    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict) or task.get("agent") not in {"compare", "judge"}:
            continue
        task_round = task.get("reply_round_id")
        if not include_root and task_round is None:
            continue
        if round_id is not None:
            if task_key.startswith("reply-") and task_round != round_id:
                errors.append(f"selected evidence {task_key}: reply task is not bound to {round_id}")
                continue
            if task_round is not None and task_round != round_id:
                errors.append(f"selected evidence {task_key}: task is bound to another reply round")
                continue
        attempt_id = task.get("selected_attempt")
        if _skip_unselected_reply_recheck_task(task_key, task, round_id):
            continue
        attempts = task.get("attempts")
        attempt = unique_attempt(attempts, attempt_id, f"selected evidence {task_key}", errors)
        if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
            continue
        prior = frozen_history.get(task_key) if isinstance(frozen_history, dict) else None
        if isinstance(prior, dict) and all(attempt.get(field) == prior.get(field) for field in ("attempt_id", "result_sha256", "output_file", "attempt_dir")) and _selected_reply_evidence_pointer(state, round_id, task_key, attempt_id) is None:
            # This exact result was validated against the immutable prior
            # checkpoint. It is not a member of the new current analysis.
            continue
        result_label = f"selected evidence {task_key}"
        try:
            _attempt_dir, result_path = SECURITY.validate_root_selected_attempt(
                task_dir,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                attempt.get("output_file"),
                label=result_label,
            )
        except SECURITY.SecurityError as exc:
            errors.append(str(exc))
            continue
        if result_path is None or not result_path.is_file():
            continue
        result_sha256 = attempt.get("result_sha256")
        require(valid_hash(result_sha256), f"{result_label}: result_sha256 must be SHA-256", errors)
        if not valid_hash(result_sha256):
            continue

        selected_pointer = _selected_reply_evidence_pointer(
            state, round_id, task_key, attempt_id
        )
        immutable = False
        if isinstance(selected_pointer, dict):
            require(
                selected_pointer.get("result_file") == attempt.get("output_file"),
                f"{result_label}: selected pointer output_file mismatch",
                errors,
            )
            if selected_pointer.get("result_file") != attempt.get("output_file"):
                continue
            pointer_hash = selected_pointer.get("result_sha256")
            require(
                pointer_hash == result_sha256,
                f"{result_label}: selected pointer hash mismatch",
                errors,
            )
            selected_binding = _selected_snapshot(
                task_dir,
                selected_pointer,
                "result_file",
                pointer_hash,
                result_label,
                errors,
            ) if pointer_hash == result_sha256 else None
            if selected_binding is None:
                continue
            result_snapshot, _snapshot_path = selected_binding
            immutable = True
        elif task_round is None and require_root_snapshots:
            selected_binding = _selected_attempt_snapshot(
                task_dir,
                task_key,
                attempt,
                result_sha256,
                result_label,
                errors,
            )
            if selected_binding is None:
                continue
            result_snapshot, _snapshot_path = selected_binding
            immutable = True
        else:
            try:
                result_snapshot = _read_path(result_path, result_label)
            except SECURITY.SecurityError as exc:
                errors.append(f"{result_label}: result is unreadable: {exc}")
                continue
            require(result_snapshot.digest == result_sha256, f"{result_label}: result SHA-256 mismatch", errors)
        try:
            payload = SECURITY.parse_json(result_snapshot, str(result_path))
        except SECURITY.SecurityError as exc:
            errors.append(f"{result_path}: unreadable JSON: {exc}")
            payload = None
        if not isinstance(payload, dict):
            continue
        try:
            SECURITY.validate_root_selected_attempt(
                task_dir,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                attempt.get("output_file"),
                payload=payload,
                label=result_label,
            )
        except SECURITY.SecurityError as exc:
            errors.append(str(exc))
            continue
        for value in strings(payload):
            if is_reply_input_path(value):
                errors.append(f"{result_path}: reply input cannot be used as prior-art evidence")
            if is_case_document_path(value):
                errors.append(f"{result_path}: case_document artifact cannot be used as prior-art evidence")
        if task_round is None and task.get("agent") == "judge":
            validate_ordinary_judge_result(payload, result_path, errors)
        selected.append((task_key, task, payload, result_path, immutable))
        if payloads is not None:
            payloads[str(result_path.relative_to(task_dir))] = payload

    fetches = selected_fulltexts or {}
    permitted = allowed_doc_ids if allowed_doc_ids is not None else set(fetches)
    compare_files_by_scope: dict[object, dict[str, str]] = {}
    compare_paths: set[str] = set()
    for task_key, _task, payload, result_path, immutable in selected:
        if _task.get("agent") != "compare":
            continue
        doc_id = payload.get("doc_id")
        require(isinstance(doc_id, str) and doc_id, f"{result_path}: selected compare doc_id is required", errors)
        if not isinstance(doc_id, str) or not doc_id:
            continue
        require(doc_id in permitted, f"{result_path}: selected compare literature is not allowed", errors)
        selected_fetch = fetches.get(doc_id)
        if selected_fulltexts is not None:
            require(selected_fetch is not None, f"{result_path}: selected compare has no selected fetch fulltext", errors)
            selected_file = selected_fetch.get("file") if isinstance(selected_fetch, dict) else None
            require(
                payload.get("selected_fulltext_file") == selected_file,
                f"{result_path}: selected_fulltext_file must use selected fetch artifact",
                errors,
            )
            if isinstance(selected_fetch, dict) and "selected_fulltext_sha256" in payload:
                require(
                    payload.get("selected_fulltext_sha256") == selected_fetch.get("sha256"),
                    f"{result_path}: selected_fulltext_sha256 mismatch",
                    errors,
                )
        if task_key.startswith("reply-compare:"):
            match = RECHECK_TASK_RE.fullmatch(task_key)
            require(
                match is not None and match.group(3) == doc_id,
                f"{result_path}: recheck compare task/doc identity mismatch",
                errors,
            )
        relative = str(result_path.relative_to(task_dir))
        if owner_paths is not None and immutable:
            owner_paths.add(relative)
        scope = _task.get("reply_round_id")
        if not isinstance(scope, (str, type(None))):
            scope = "<invalid-reply-round>"
        compare_files_by_scope.setdefault(scope, {})[doc_id] = relative
        compare_paths.add(relative)

    files = set(compare_paths)
    for task_key, task, payload, result_path, _immutable in selected:
        if task.get("agent") != "judge":
            continue
        scope = task.get("reply_round_id")
        if not isinstance(scope, (str, type(None))):
            scope = "<invalid-reply-round>"
        compare_files = compare_files_by_scope.get(scope, {})
        if not compare_files and task_key.startswith("reply-judge:"):
            compare_files = compare_files_by_scope.get(None, {})
        doc_values = [payload.get("closest_prior_art_id")]
        secondary = payload.get("secondary_prior_art_ids")
        if isinstance(secondary, list):
            doc_values.extend(secondary)
        doc_ids = [item for item in doc_values if isinstance(item, str) and item not in {"公知常识", "common_knowledge"}]
        for doc_id in doc_ids:
            require(doc_id in permitted, f"{result_path}: selected judge literature is not allowed", errors)
        compare_refs = payload.get("compare_result_files")
        if doc_ids:
            require(isinstance(compare_refs, list), f"{result_path}: selected judge compare_result_files is required", errors)
        if isinstance(compare_refs, list):
            require(
                all(isinstance(item, str) and item in set(compare_files.values()) for item in compare_refs),
                f"{result_path}: selected judge must bind selected compare results",
                errors,
            )
            if doc_ids:
                expected_refs = [compare_files.get(doc_id) for doc_id in doc_ids]
                require(
                    all(isinstance(item, str) for item in expected_refs)
                    and set(expected_refs) <= set(compare_refs),
                    f"{result_path}: selected judge compare results do not cover its literature",
                    errors,
                )
        if task_key.startswith("reply-judge:"):
            match = RECHECK_TASK_RE.fullmatch(task_key)
            require(match is not None and round_id == f"oa_{match.group(2)}_reply", f"{result_path}: recheck judge is not round-bound", errors)
        files.add(str(result_path.relative_to(task_dir)))
    return files


def selected_evidence_hashes(
    task_dir: Path,
    state: dict,
    relative_files: set[str],
    errors: list[str],
    *,
    round_id: str | None = None,
) -> dict[str, str]:
    """Resolve hashes only from selected compare/judge attempts."""
    hashes: dict[str, str] = {}
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict):
            continue
        if task.get("agent") not in {"compare", "judge"}:
            continue
        attempt_id = task.get("selected_attempt")
        if _skip_unselected_reply_recheck_task(task_key, task, round_id):
            continue
        attempts = task.get("attempts")
        attempt = unique_attempt(attempts, attempt_id, f"selected evidence {task_key}", errors)
        if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
            continue
        relative = attempt.get("output_file")
        if relative not in relative_files:
            continue
        try:
            SECURITY.validate_root_selected_attempt(
                task_dir,
                task_key,
                attempt_id,
                attempt.get("attempt_dir"),
                relative,
                label=f"selected evidence {task_key}",
            )
        except SECURITY.SecurityError as exc:
            errors.append(str(exc))
            continue
        result_hash = attempt.get("result_sha256")
        require(valid_hash(result_hash), f"selected evidence {task_key}: result_sha256 must be SHA-256", errors)
        if not valid_hash(result_hash):
            continue
        if relative in hashes:
            require(
                hashes[relative] == result_hash,
                f"selected evidence {relative}: selected hashes disagree",
                errors,
            )
        else:
            hashes[relative] = result_hash
    for relative in relative_files:
        require(
            relative in hashes,
            f"selected evidence {relative}: file is not a selected compare/judge attempt",
            errors,
        )
    return hashes


def _evidence_basis_owners(
    payload: dict,
    relative: str,
    basis_ids: list[str],
    errors: list[str],
    *,
    trusted: bool,
    selected_paths: set[str],
) -> tuple[set[str], bool]:
    """Return owners and whether the artifact made an explicit owner claim."""
    fields = ("basis_id", "basis_ids", "evidence_by_basis", "evidence_files_by_basis")
    explicit = any(field in payload for field in fields)
    if not trusted:
        # A judge result may contain its own per-basis output, but it cannot
        # make that output an owner of evidence.
        return set(), explicit
    if not explicit:
        # A legacy owner-less artifact is safe only for one selected basis and
        # only after its immutable selected path was verified by the caller.
        return ({basis_ids[0]} if len(basis_ids) == 1 else set()), False

    selected = set(basis_ids)
    declarations: list[set[str]] = []
    invalid = False

    if "basis_id" in payload:
        value = payload.get("basis_id")
        if not valid_basis_id(value) or value not in selected:
            errors.append(f"selected evidence {relative}: basis_id is outside selected precheck")
            invalid = True
        else:
            declarations.append({value})

    if "basis_ids" in payload:
        values = payload.get("basis_ids")
        if not isinstance(values, list) or not values:
            errors.append(f"selected evidence {relative}: basis_ids must be a non-empty array")
            invalid = True
        elif any(not valid_basis_id(value) for value in values):
            errors.append(f"selected evidence {relative}: basis_ids must contain basis-id strings")
            invalid = True
        elif len(values) != len(set(values)):
            errors.append(f"selected evidence {relative}: basis_ids must be unique")
            invalid = True
        elif any(value not in selected for value in values):
            errors.append(f"selected evidence {relative}: basis_ids are outside selected precheck")
            invalid = True
        elif values != [basis_id for basis_id in basis_ids if basis_id in values]:
            errors.append(f"selected evidence {relative}: basis_ids must follow selected precheck order")
            invalid = True
        else:
            declarations.append(set(values))

    for field in ("evidence_by_basis", "evidence_files_by_basis"):
        if field not in payload:
            continue
        mapping = payload.get(field)
        if not isinstance(mapping, dict):
            errors.append(f"selected evidence {relative}: {field} must be an object")
            invalid = True
            continue
        owners: set[str] = set()
        for owner, values in mapping.items():
            if not valid_basis_id(owner) or owner not in selected:
                errors.append(f"selected evidence {relative}: {field} has an outside basis owner")
                invalid = True
                continue
            if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
                errors.append(f"selected evidence {relative}: {field} values must be string arrays")
                invalid = True
                continue
            if len(values) != len(set(values)):
                errors.append(f"selected evidence {relative}: {field} values must be unique")
                invalid = True
            if any(value not in selected_paths for value in values):
                errors.append(f"selected evidence {relative}: {field} references unselected evidence")
                invalid = True
            if relative in values:
                owners.add(owner)
        declarations.append(owners)

    if invalid or not declarations:
        return set(), True
    owners = declarations[0]
    if any(value != owners for value in declarations[1:]):
        errors.append(f"selected evidence {relative}: owner fields disagree")
        return set(), True
    return owners, True


def build_evidence_registry(
    task_dir: Path,
    entries: dict[str, str],
    basis_ids: list[str],
    errors: list[str],
    *,
    payloads: dict[str, dict] | None = None,
    trusted_owner_paths: set[str] | None = None,
) -> dict[str, tuple[Path, str, set[str]]]:
    """Bind evidence paths to selected bytes and an explicit per-basis owner."""
    registry: dict[str, tuple[Path, str, set[str]]] = {}
    for relative, expected_hash in entries.items():
        path = resolve_under(task_dir, relative, f"selected evidence {relative}", errors)
        if path is None:
            continue
        payload = payloads.get(relative) if isinstance(payloads, dict) else None
        if payload is None:
            validate_result_hash(path, expected_hash, f"selected evidence {relative}", errors)
            payload = load_json(path, errors, f"selected evidence {relative}")
        if not isinstance(payload, dict):
            continue
        owners, _explicit = _evidence_basis_owners(
            payload,
            relative,
            basis_ids,
            errors,
            trusted=isinstance(trusted_owner_paths, set) and relative in trusted_owner_paths,
            selected_paths=set(entries),
        )
        registry[relative] = (path, expected_hash, owners)
    return registry


def selected_root_judge_doc_ids(task_dir: Path, state: dict, errors: list[str]) -> list[str] | None:
    """Return literature from the selected root judge without any prior-art fallback."""
    before = len(errors)
    result, _path, _result_hash = selected_root_result(
        task_dir, state, "judge", "judge", errors, require_snapshot=True
    )
    if len(errors) != before or not isinstance(result, dict):
        if len(errors) == before:
            errors.append("selected root judge: result is invalid")
        return None

    closest = result.get("closest_prior_art_id")
    secondary = result.get("secondary_prior_art_ids")
    require(
        isinstance(closest, str) and closest and closest not in {"公知常识", "common_knowledge"},
        "selected root judge: closest_prior_art_id is invalid",
        errors,
    )
    if "secondary_prior_art_ids" in result:
        require(isinstance(secondary, list), "selected root judge: secondary_prior_art_ids must be an array", errors)
    secondary_ids = secondary if isinstance(secondary, list) else []
    require(
        all(isinstance(item, str) and item and item not in {"公知常识", "common_knowledge"} for item in secondary_ids),
        "selected root judge: secondary_prior_art_ids are invalid",
        errors,
    )
    valid_ids = (
        isinstance(closest, str)
        and bool(closest)
        and all(isinstance(item, str) and bool(item) for item in secondary_ids)
    )
    doc_ids = [closest] + secondary_ids if valid_ids else []
    require(bool(doc_ids) and len(doc_ids) == len(set(doc_ids)), "selected root judge: literature ids are invalid", errors)
    if len(errors) != before:
        return None
    return doc_ids or None


def validate_recheck_metadata(
    task_dir: Path,
    result: dict,
    path: Path,
    task_info_path: Path,
    task_info_sha256: str,
    claims_sha256: object,
    errors: list[str],
) -> None:
    require(result.get("task_info_file") == str(task_info_path.relative_to(task_dir)), f"{path}: task_info_file mismatch", errors)
    require(result.get("task_info_sha256") == task_info_sha256, f"{path}: task_info_sha256 mismatch", errors)
    require(result.get("claims_sha256") == claims_sha256, f"{path}: claims_sha256 mismatch", errors)


def validate_ordinary_judge_result(result: dict, path: Path, errors: list[str]) -> None:
    """Keep the ordinary root judge on its strict evidence contract."""
    common = result.get("common_knowledge")
    if isinstance(common, dict):
        status = common.get("evidence_status")
        require(
            status != "presumed_established",
            f"{path}: ordinary judge cannot use presumed common knowledge",
            errors,
        )
        if status in {"sufficient", "established"}:
            evidence = common.get("evidence_files", common.get("evidence"))
            require(
                isinstance(evidence, list) and bool(evidence)
                or isinstance(evidence, str) and bool(evidence),
                f"{path}: ordinary judge common-knowledge sufficiency requires evidence",
                errors,
            )
    basis_results = result.get("common_knowledge_basis_results")
    if isinstance(basis_results, list):
        for item in basis_results:
            if not isinstance(item, dict):
                continue
            status = item.get("evidence_status")
            require(
                status != "presumed_established",
                f"{path}: ordinary judge cannot use presumed common-knowledge basis results",
                errors,
            )
            if status in {"sufficient", "established"}:
                evidence_files = item.get("evidence_files")
                require(
                    isinstance(evidence_files, list) and bool(evidence_files),
                    f"{path}: ordinary judge common-knowledge basis requires evidence",
                    errors,
                )
    evidence = result.get("common_knowledge_evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if isinstance(item, dict) and item.get("ck_type") in {"obvious", "documented"}:
                value = item.get("evidence")
                require(
                    isinstance(value, str) and bool(value.strip())
                    or isinstance(value, list) and bool(value),
                    f"{path}: ordinary judge common-knowledge evidence is required",
                    errors,
                )


def validate_evidence_recheck(
    task_dir: Path,
    state: dict,
    round_id: str,
    round_state: dict,
    amendment: dict,
    task_info_path: Path | None,
    task_info: dict | None,
    errors: list[str],
) -> tuple[bool, set[str]]:
    start = len(errors)
    semantic_contract = reply_semantics_required(state, round_id, round_state)
    pointer = round_state.get("selected_evidence_recheck")
    require(isinstance(pointer, dict), f"reply_rounds[{round_id!r}]: material amendment requires selected_evidence_recheck", errors)
    if not isinstance(pointer, dict) or task_info_path is None or task_info is None:
        return False, set()
    mode = pointer.get("mode", "full")
    require(mode in {"full", "judge_only"}, f"reply_rounds[{round_id!r}]: recheck mode is invalid", errors)
    expected_fields = (
        {"mode", "existing_doc_ids", "judge"}
        if mode == "judge_only"
        else ({"existing_doc_ids", "feature", "compares", "judge"} | ({"mode"} if "mode" in pointer else set()))
    )
    require(set(pointer) == expected_fields, f"reply_rounds[{round_id!r}]: recheck pointers are incomplete", errors)
    doc_ids = pointer.get("existing_doc_ids")
    require(isinstance(doc_ids, list) and doc_ids and all(isinstance(item, str) and item for item in doc_ids) and len(doc_ids) == len(set(doc_ids)), f"reply_rounds[{round_id!r}]: existing_doc_ids is invalid", errors)
    task_info_sha256 = round_state.get("oa_task_info_sha256")
    basis = amendment.get("claims_basis") if isinstance(amendment.get("claims_basis"), dict) else {}
    claims_sha256 = basis.get("claims_sha256") if isinstance(basis, dict) else None
    notice_round = round_state.get("notice_round")
    if type(notice_round) is not int:
        return False, set()
    precheck: dict | None = None
    precheck_path: Path | None = None
    _manifest, manifest_hashes = validate_manifest(task_dir, round_id, round_state, errors)
    amendment_pointer = round_state.get("selected_amendment_review")
    amendment_path = resolve_under(
        task_dir,
        amendment_pointer.get("result_file") if isinstance(amendment_pointer, dict) else None,
        f"reply_rounds[{round_id!r}]: selected amendment review",
        errors,
    )
    if amendment_path is not None:
        precheck, precheck_path = selected_named_json(
            task_dir,
            state,
            round_state,
            "selected_reply_precheck",
            "reply-review",
            f"reply-review-precheck:oa_{notice_round:02d}",
            round_id,
            errors,
        )
        if precheck is not None and precheck_path is not None:
            precheck_route = validate_reply_precheck(
                task_dir,
                precheck,
                precheck_path,
                amendment_path,
                amendment,
                round_id,
                round_state,
                manifest_hashes,
                errors,
            )
        else:
            precheck_route = None
    else:
        precheck_route = None
    if precheck_route is not None:
        expected_mode = "judge_only" if precheck_route == "reuse_feature_compare_rerun_judge" else "full"
        require(
            mode == expected_mode,
            f"reply_rounds[{round_id!r}]: recheck mode must match selected precheck route",
            errors,
        )
    citation_binding = any(
        round_state.get(field) is not None
        for field in ("oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file")
    )
    if citation_binding:
        allowed_citations = selected_reply_prior_art_doc_ids(
            task_dir, state, round_id, round_state, errors
        )
        require(
            isinstance(doc_ids, list) and set(doc_ids) == allowed_citations,
            f"reply_rounds[{round_id!r}]: recheck must cover exactly selected OA citations",
            errors,
        )
    else:
        # A full reply recheck may establish its evidence entirely from the
        # selected OA Fetch and reply Compare results.  Preserve validation of
        # a baseline chain when any root Compare/Judge task is still present,
        # but do not require an unrelated root chain after it was retired.
        tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
        root_chain_present = any(
            isinstance(task, dict)
            and task.get("reply_round_id") is None
            and task.get("agent") in {"compare", "judge"}
            for task in tasks.values()
        )
        if mode == "judge_only" or root_chain_present:
            root_judge_doc_ids = selected_root_judge_doc_ids(task_dir, state, errors)
            if root_judge_doc_ids is not None:
                require(doc_ids == root_judge_doc_ids, f"reply_rounds[{round_id!r}]: recheck must cover every selected root-judge D1/D2", errors)
    if mode == "judge_only":
        require(
            amendment.get("schema_version") == 3
            and amendment.get("claim_change_type") in {"unchanged", "exact_recomposition"},
            f"reply_rounds[{round_id!r}]: judge-only recheck requires reusable unchanged or recomposed claims",
            errors,
        )
        feature, feature_path, feature_hash = selected_root_result(
            task_dir,
            state,
            "feature",
            "feature",
            errors,
            require_snapshot=True,
        )
        compares = selected_root_compares(
            task_dir,
            state,
            doc_ids if isinstance(doc_ids, list) else [],
            errors,
            require_snapshot=True,
        )
        if semantic_contract and isinstance(feature, dict) and feature_path is not None:
            validate_judge_only_reused_semantics(task_dir, state, feature, feature_path, compares, errors)
        compare_files = [str(path.relative_to(task_dir)) for _result, path, _result_hash in compares]
        compare_hashes = [result_hash for _result, _path, result_hash in compares]
        all_root_compares = selected_root_all_compares(
            task_dir, state, errors, require_snapshot=True
        )
        all_root_compare_by_file = {
            str(path.relative_to(task_dir)): result_hash
            for _result, path, result_hash in all_root_compares
        }
        for compare, compare_path, _compare_hash in compares:
            matrix = compare.get("feature_matrix")
            validate_feature_matrix(feature, matrix, compare_path, errors)
        nested = {"judge": pointer.get("judge")}
        judge, judge_path = selected_named_json(
            task_dir, state, nested, "judge", "judge", f"reply-judge:oa_{notice_round:02d}", round_id, errors
        )
        if judge is not None and judge_path is not None:
            validate_recheck_metadata(task_dir, judge, judge_path, task_info_path, task_info_sha256, claims_sha256, errors)
            if precheck is not None and precheck_path is not None:
                judge_pointer = pointer.get("judge") if isinstance(pointer.get("judge"), dict) else {}
                evidence_entries = {
                    relative: result_hash
                    for relative, result_hash in zip(compare_files, compare_hashes)
                    if isinstance(relative, str) and valid_hash(result_hash)
                }
                evidence_payloads = {
                    str(compare_path.relative_to(task_dir)): compare
                    for compare, compare_path, _compare_hash in compares
                }
                judge_relative = str(judge_path.relative_to(task_dir))
                judge_hash = judge_pointer.get("result_sha256")
                if valid_hash(judge_hash):
                    evidence_entries[judge_relative] = judge_hash
                    evidence_payloads[judge_relative] = judge
                evidence_registry = build_evidence_registry(
                    task_dir,
                    evidence_entries,
                    [item.get("basis_id") for item in precheck.get("points", []) if isinstance(item, dict)],
                    errors,
                    payloads=evidence_payloads,
                    trusted_owner_paths=set(compare_files),
                )
                validate_reply_judge_result(
                    task_dir, judge, judge_path, round_state, precheck, precheck_path, errors,
                    allowed_evidence=evidence_registry,
                    semantic_contract=semantic_contract,
                )
            require(feature_path is not None and judge.get("feature_result_file") == str(feature_path.relative_to(task_dir)), f"{judge_path}: feature_result_file must reuse selected root feature", errors)
            require(valid_hash(feature_hash) and judge.get("feature_result_sha256") == feature_hash, f"{judge_path}: feature_result_sha256 mismatch", errors)
            judge_files = judge.get("compare_result_files")
            judge_hashes = judge.get("compare_result_sha256s")
            require(
                isinstance(judge_files, list) and isinstance(judge_hashes, list)
                and len(judge_files) == len(judge_hashes)
                and set(compare_files) <= set(judge_files),
                f"{judge_path}: compare_result_files must cover selected root compares",
                errors,
            )
            if isinstance(judge_files, list) and isinstance(judge_hashes, list):
                for relative, digest in zip(judge_files, judge_hashes):
                    require(
                        isinstance(relative, str)
                        and relative in all_root_compare_by_file
                        and digest == all_root_compare_by_file.get(relative),
                        f"{judge_path}: compare trace contains an unselected root compare",
                        errors,
                    )
            require(judge.get("claim_projection") == amendment.get("claim_projection"), f"{judge_path}: claim_projection mismatch", errors)
        files = set(compare_files)
        if judge_path is not None:
            files.add(str(judge_path.relative_to(task_dir)))
        return len(errors) == start, files
    feature_pointer = pointer.get("feature")
    feature_hash = feature_pointer.get("result_sha256") if isinstance(feature_pointer, dict) else None
    nested = {"feature": feature_pointer}
    feature, feature_path = selected_named_json(
        task_dir, state, nested, "feature", "feature", f"reply-feature:oa_{notice_round:02d}", round_id, errors
    )
    if feature is not None and feature_path is not None:
        validate_recheck_metadata(task_dir, feature, feature_path, task_info_path, task_info_sha256, claims_sha256, errors)
        if semantic_contract:
            validate_reply_feature_semantics(feature_path, feature, task_info, errors)
    fetches = selected_fetch_fulltexts(task_dir, state, errors)
    compare_pointers = pointer.get("compares")
    require(isinstance(compare_pointers, list) and len(compare_pointers) == len(doc_ids or []), f"reply_rounds[{round_id!r}]: recheck needs one compare per existing D1/D2", errors)
    compare_files: list[str] = []
    compare_hashes: list[object] = []
    compare_payloads: dict[str, dict] = {}
    for doc_id, compare_pointer in zip(doc_ids if isinstance(doc_ids, list) else [], compare_pointers if isinstance(compare_pointers, list) else []):
        nested = {"compare": compare_pointer}
        compare_hash = compare_pointer.get("result_sha256") if isinstance(compare_pointer, dict) else None
        result, path = selected_named_json(
            task_dir, state, nested, "compare", "compare", f"reply-compare:oa_{notice_round:02d}:{doc_id}", round_id, errors
        )
        fetched = fetches.get(doc_id)
        require(fetched is not None, f"reply_rounds[{round_id!r}]: {doc_id} has no selected fetch fulltext", errors)
        if result is None or path is None or fetched is None:
            continue
        require(result.get("doc_id") == doc_id, f"{path}: recheck compare doc_id mismatch", errors)
        validate_recheck_metadata(task_dir, result, path, task_info_path, task_info_sha256, claims_sha256, errors)
        require(result.get("feature_result_file") == str(feature_path.relative_to(task_dir)) if feature_path else False, f"{path}: feature_result_file mismatch", errors)
        require(valid_hash(feature_hash) and result.get("feature_result_sha256") == feature_hash, f"{path}: feature_result_sha256 mismatch", errors)
        require(result.get("selected_fulltext_file") == fetched["file"], f"{path}: selected_fulltext_file must use selected fetch artifact", errors)
        require(result.get("selected_fulltext_sha256") == fetched["sha256"], f"{path}: selected_fulltext_sha256 mismatch", errors)
        if semantic_contract:
            validate_reply_compare_semantics(task_dir, path, feature, result, fetched, errors)
        else:
            validate_feature_matrix(feature, result.get("feature_matrix"), path, errors)
        compare_files.append(str(path.relative_to(task_dir)))
        compare_hashes.append(compare_hash)
        compare_payloads[str(path.relative_to(task_dir))] = result
    nested = {"judge": pointer.get("judge")}
    judge, judge_path = selected_named_json(
        task_dir, state, nested, "judge", "judge", f"reply-judge:oa_{notice_round:02d}", round_id, errors
    )
    if judge is not None and judge_path is not None:
        validate_recheck_metadata(task_dir, judge, judge_path, task_info_path, task_info_sha256, claims_sha256, errors)
        if precheck is not None and precheck_path is not None:
            judge_pointer = pointer.get("judge") if isinstance(pointer.get("judge"), dict) else {}
            evidence_entries = {
                relative: result_hash
                for relative, result_hash in zip(compare_files, compare_hashes)
                if isinstance(relative, str) and valid_hash(result_hash)
            }
            evidence_payloads = dict(compare_payloads)
            judge_relative = str(judge_path.relative_to(task_dir))
            judge_hash = judge_pointer.get("result_sha256")
            if valid_hash(judge_hash):
                evidence_entries[judge_relative] = judge_hash
                evidence_payloads[judge_relative] = judge
            evidence_registry = build_evidence_registry(
                task_dir,
                evidence_entries,
                [item.get("basis_id") for item in precheck.get("points", []) if isinstance(item, dict)],
                errors,
                payloads=evidence_payloads,
                trusted_owner_paths=set(compare_files),
            )
            validate_reply_judge_result(
                task_dir, judge, judge_path, round_state, precheck, precheck_path, errors,
                allowed_evidence=evidence_registry,
                semantic_contract=semantic_contract,
            )
        require(judge.get("feature_result_file") == str(feature_path.relative_to(task_dir)) if feature_path else False, f"{judge_path}: feature_result_file mismatch", errors)
        require(valid_hash(feature_hash) and judge.get("feature_result_sha256") == feature_hash, f"{judge_path}: feature_result_sha256 mismatch", errors)
        judge_files = judge.get("compare_result_files")
        judge_hashes = judge.get("compare_result_sha256s")
        require(
            isinstance(judge_files, list) and isinstance(judge_hashes, list)
            and len(judge_files) == len(judge_hashes)
            and set(compare_files) <= set(judge_files),
            f"{judge_path}: compare_result_files must cover recheck compares",
            errors,
        )
        if isinstance(judge_files, list) and isinstance(judge_hashes, list):
            expected_by_file = dict(zip(compare_files, compare_hashes))
            if any(
                round_state.get(field) is not None
                for field in ("oa_citations_file", "oa_citations_sha256", "oa_citations_snapshot_file")
            ):
                trace_by_file = selected_reply_round_compares(task_dir, state, round_id, errors)
            else:
                trace_by_file = expected_by_file
            for relative, digest in zip(judge_files, judge_hashes):
                require(
                    isinstance(relative, str)
                    and relative in trace_by_file
                    and trace_by_file.get(relative) == digest,
                    f"{judge_path}: compare trace contains an invalid recheck compare",
                    errors,
                )
    files = set(compare_files)
    if judge_path is not None:
        files.add(str(judge_path.relative_to(task_dir)))
    return len(errors) == start, files


def valid_basis_id(value: object) -> bool:
    return isinstance(value, str) and BASIS_ID_RE.fullmatch(value) is not None


def validate_basis_points(
    result: dict,
    path: Path,
    errors: list[str],
    *,
    require_schema: bool,
) -> tuple[list[str], list[dict]]:
    """Validate the immutable per-point identity used by precheck/recheck/final."""
    if require_schema:
        require(
            result.get("schema_version") == PRECHECK_SCHEMA_VERSION,
            f"{path}: precheck schema_version {PRECHECK_SCHEMA_VERSION} is required",
            errors,
        )
    points = result.get("points")
    basis_ids: list[str] = []
    basis_points: list[dict] = []
    for item in points if isinstance(points, list) else []:
        if not isinstance(item, dict):
            continue
        basis_id = item.get("basis_id")
        challenge_status = item.get("challenge_status")
        used_in_prior = item.get("used_in_prior_office_action")
        require(
            valid_basis_id(basis_id),
            f"{path}: point basis_id is invalid",
            errors,
        )
        require(
            challenge_status in CHALLENGE_STATUSES,
            f"{path}: point challenge_status is invalid",
            errors,
        )
        require(
            type(used_in_prior) is bool,
            f"{path}: point used_in_prior_office_action must be boolean",
            errors,
        )
        if valid_basis_id(basis_id):
            basis_ids.append(basis_id)
            basis_points.append(item)
    require(
        len(basis_ids) == len(set(basis_ids)),
        f"{path}: point basis_id must be unique",
        errors,
    )
    if require_schema:
        declared = result.get("basis_ids")
        require(
            isinstance(declared, list)
            and declared == basis_ids
            and len(declared) == len(set(declared))
            and all(valid_basis_id(item) for item in declared),
            f"{path}: basis_ids must exactly match the ordered point basis_id set",
            errors,
        )
    return basis_ids, basis_points


def validate_argument_points(
    result: dict,
    path: Path,
    errors: list[str],
    *,
    require_basis: bool = False,
    require_basis_schema: bool = True,
) -> list[int]:
    points = result.get("points")
    require(isinstance(points, list) and points, f"{path}: points must be a non-empty array", errors)
    point_ids = [item.get("point_id") for item in points if isinstance(item, dict)] if isinstance(points, list) else []
    require(point_ids == list(range(1, len(point_ids) + 1)), f"{path}: points must be sequential and ordered", errors)
    for item in points if isinstance(points, list) else []:
        if not isinstance(item, dict):
            errors.append(f"{path}: point must be an object")
            continue
        require(isinstance(item.get("argument_summary"), str) and item["argument_summary"].strip(), f"{path}: point argument_summary must be non-empty", errors)
        require(item.get("claim_basis") in CLAIM_BASIS_STATUSES, f"{path}: point claim_basis is invalid", errors)
        require(item.get("argument_merit") in ARGUMENT_MERITS, f"{path}: point argument_merit is invalid", errors)
        require(item.get("outcome_impact") in OUTCOME_IMPACTS, f"{path}: point outcome_impact is invalid", errors)
        require(item.get("chain_coverage") in CHAIN_COVERAGE, f"{path}: point chain_coverage is invalid", errors)
        if item.get("claim_basis") == "absent":
            require(item.get("outcome_impact") == "none", f"{path}: absent limitation cannot directly affect the current claim outcome", errors)
        counterfactual = item.get("counterfactual_issue")
        if counterfactual is not None:
            require(isinstance(counterfactual, dict), f"{path}: counterfactual_issue must be an object", errors)
            if isinstance(counterfactual, dict):
                require(
                    item.get("claim_basis") == "absent"
                    and isinstance(counterfactual.get("assumption"), str)
                    and counterfactual["assumption"].strip()
                    and isinstance(counterfactual.get("requires_evidence_recheck"), bool),
                    f"{path}: counterfactual_issue is invalid",
                    errors,
                )
    if require_basis:
        validate_basis_points(result, path, errors, require_schema=require_basis_schema)
    return point_ids


def validate_precheck_binding(
    task_dir: Path,
    result: dict,
    path: Path,
    round_state: dict,
    precheck: dict,
    precheck_path: Path,
    errors: list[str],
) -> list[str]:
    """Bind a downstream result to the exact selected precheck bytes and IDs."""
    pointer = round_state.get("selected_reply_precheck")
    expected_file = str(precheck_path.relative_to(task_dir))
    expected_hash = pointer.get("result_sha256") if isinstance(pointer, dict) else None
    expected_ids = precheck.get("basis_ids")
    require(
        isinstance(pointer, dict) and valid_hash(expected_hash),
        f"{path}: selected precheck pointer must contain a SHA-256",
        errors,
    )
    if valid_hash(expected_hash):
        validate_result_hash(precheck_path, expected_hash, f"{path}: selected precheck", errors)
    require(
        result.get("precheck_file") == expected_file,
        f"{path}: precheck_file must match selected precheck path",
        errors,
    )
    require(
        result.get("precheck_sha256") == expected_hash,
        f"{path}: precheck_sha256 must match selected precheck hash",
        errors,
    )
    require(
        isinstance(expected_ids, list)
        and result.get("basis_ids") == expected_ids,
        f"{path}: basis_ids must match selected precheck",
        errors,
    )
    return expected_ids if isinstance(expected_ids, list) else []


def validate_common_knowledge_basis_results(
    result: dict,
    path: Path,
    precheck_points: list[dict],
    errors: list[str],
    *,
    allowed_evidence: dict[str, tuple[Path, str, set[str]]] | None = None,
) -> dict[str, str]:
    """Apply common-knowledge rules independently to every precheck basis."""
    expected_ids = [item.get("basis_id") for item in precheck_points]
    expected = {
        item.get("basis_id"): item
        for item in precheck_points
        if valid_basis_id(item.get("basis_id"))
    }
    values = result.get("common_knowledge_basis_results")
    require(
        isinstance(values, list) and values,
        f"{path}: common_knowledge_basis_results must be a non-empty array",
        errors,
    )
    actual_ids: list[str] = []
    statuses: dict[str, str] = {}
    required_fields = {
        "basis_id",
        "used_in_prior_office_action",
        "challenge_status",
        "evidence_status",
        "evidence_files",
    }
    for item in values if isinstance(values, list) else []:
        if not isinstance(item, dict):
            errors.append(f"{path}: common-knowledge basis result must be an object")
            continue
        require(
            set(item) == required_fields,
            f"{path}: common-knowledge basis result fields are invalid",
            errors,
        )
        basis_id = item.get("basis_id")
        actual_ids.append(basis_id if isinstance(basis_id, str) else "")
        prior = expected.get(basis_id)
        require(
            isinstance(prior, dict),
            f"{path}: common-knowledge basis_id does not correspond to precheck",
            errors,
        )
        if not isinstance(prior, dict):
            continue
        challenge_status = prior.get("challenge_status")
        used_in_prior = prior.get("used_in_prior_office_action")
        evidence_status = item.get("evidence_status")
        evidence_files = item.get("evidence_files")
        require(
            item.get("challenge_status") == challenge_status,
            f"{path}: common-knowledge challenge_status does not match precheck",
            errors,
        )
        require(
            item.get("used_in_prior_office_action") is used_in_prior,
            f"{path}: common-knowledge prior-use flag does not match precheck",
            errors,
        )
        require(
            evidence_status in COMMON_KNOWLEDGE_STATUSES,
            f"{path}: common-knowledge evidence_status is invalid",
            errors,
        )
        require(
            isinstance(evidence_files, list)
            and all(isinstance(value, str) and value for value in evidence_files)
            and len(evidence_files) == len(set(evidence_files))
            if isinstance(evidence_files, list)
            else False,
            f"{path}: common-knowledge evidence_files is invalid",
            errors,
        )
        if isinstance(evidence_files, list) and allowed_evidence is not None:
            for value in evidence_files:
                binding = allowed_evidence.get(value)
                require(
                    binding is not None,
                    f"{path}: common-knowledge evidence_files are not selected evidence",
                    errors,
                )
                if binding is None:
                    continue
                evidence_path, evidence_hash, owners = binding
                validate_result_hash(
                    evidence_path,
                    evidence_hash,
                    f"{path}: common-knowledge evidence {value}",
                    errors,
                )
                require(
                    basis_id in owners,
                    f"{path}: common-knowledge evidence {value} belongs to another basis",
                    errors,
                )
        if used_in_prior is False:
            require(
                evidence_status == "requires_full_review" and evidence_files == [],
                f"{path}: an unmatched/new common-knowledge basis cannot be presumed",
                errors,
            )
        elif challenge_status == "none":
            require(
                evidence_status == "presumed_established" and evidence_files == [],
                f"{path}: unchallenged prior common knowledge must be presumed without evidence",
                errors,
            )
        else:
            require(
                evidence_status in {"sufficient", "needs_review"},
                f"{path}: challenged common knowledge must use ordinary evidence statuses",
                errors,
            )
            if evidence_status == "sufficient":
                require(
                    bool(evidence_files),
                    f"{path}: challenged common knowledge cannot be sufficient without evidence",
                    errors,
                )
        if valid_basis_id(basis_id):
            statuses[basis_id] = evidence_status
    require(
        actual_ids == expected_ids,
        f"{path}: common-knowledge basis results must exactly cover precheck basis_ids in order",
        errors,
    )
    return statuses


def validate_reply_judge_result(
    task_dir: Path,
    result: dict,
    path: Path,
    round_state: dict,
    precheck: dict,
    precheck_path: Path,
    errors: list[str],
    *,
    allowed_evidence: dict[str, tuple[Path, str, set[str]]] | None,
    semantic_contract: bool = True,
) -> dict[str, str]:
    """Validate the only judge path allowed to use the Reply V1 exception."""
    citation_fields = ("oa_citations_file", "oa_citations_sha256")
    # Legacy rounds without a registered citation table retain their original
    # root-document contract. A registered table is an exact Judge dependency.
    if any(result.get(field) is not None for field in citation_fields) or (semantic_contract and any(round_state.get(field) is not None for field in citation_fields)):
        for field in citation_fields:
            require(
                result.get(field) == round_state.get(field)
                and isinstance(round_state.get(field), str)
                and (field != "oa_citations_sha256" or valid_hash(result.get(field))),
                f"{path}: {field} must exactly match selected OA citations",
                errors,
            )
        _selected_snapshot(
            task_dir, round_state, "oa_citations_file", round_state.get("oa_citations_sha256"),
            f"{path}: selected OA citations", errors,
        )
    task_info_path = resolve_under(task_dir, round_state.get("oa_task_info_file"), f"{path}: Reply Judge claims", errors)
    task_info = load_json(task_info_path, errors, "Reply Judge task info") if task_info_path is not None else None
    compare_ids: set[str] = set()
    for relative in result.get("compare_result_files", []) if isinstance(result.get("compare_result_files"), list) else []:
        if not isinstance(relative, str):
            continue
        compare_path = resolve_under(task_dir, relative, f"{path}: Reply Judge Compare", errors)
        compare = load_json(compare_path, errors, "Reply Judge Compare") if compare_path is not None else None
        if isinstance(compare, dict) and isinstance(compare.get("doc_id"), str):
            compare_ids.add(compare["doc_id"])
    if semantic_contract:
        validate_reply_legal_conclusions(result, path, task_info.get("claims") if isinstance(task_info, dict) else None, errors, compare_doc_ids=compare_ids)
    basis_ids = validate_precheck_binding(
        task_dir, result, path, round_state, precheck, precheck_path, errors
    )
    _declared_ids, precheck_points = validate_basis_points(
        precheck, precheck_path, errors, require_schema=True
    )
    require(
        basis_ids == _declared_ids,
        f"{path}: reply-judge basis_ids do not match selected precheck",
        errors,
    )
    require(
        isinstance(allowed_evidence, dict),
        f"{path}: reply-judge selected evidence registry is required",
        errors,
    )
    return validate_common_knowledge_basis_results(
        result, path, precheck_points, errors,
        allowed_evidence=allowed_evidence,
    )


def validate_reply_precheck(
    task_dir: Path,
    result: dict,
    path: Path,
    amendment_path: Path,
    amendment: dict,
    round_id: str,
    round_state: dict,
    hashes: dict[str, str],
    errors: list[str],
) -> str | None:
    validate_identity(result, path, round_id, round_state, hashes, errors)
    require(
        result.get("schema_version") == PRECHECK_SCHEMA_VERSION,
        f"{path}: unsupported precheck schema_version",
        errors,
    )
    require(result.get("phase") == "precheck", f"{path}: phase must be precheck", errors)
    require(result.get("amendment_review_file") == str(amendment_path.relative_to(task_dir)), f"{path}: amendment_review_file mismatch", errors)
    amendment_pointer = round_state.get("selected_amendment_review")
    amendment_hash = amendment_pointer.get("result_sha256") if isinstance(amendment_pointer, dict) else None
    require(valid_hash(amendment_hash) and result.get("amendment_review_sha256") == amendment_hash, f"{path}: amendment_review_sha256 mismatch", errors)
    route = result.get("route")
    require(route in PRECHECK_ROUTES, f"{path}: precheck route is invalid", errors)
    validate_argument_points(result, path, errors)
    _basis_ids, basis_points = validate_basis_points(result, path, errors, require_schema=True)
    require(result.get("uses_new_prior_art") is False, f"{path}: precheck must not introduce new prior art", errors)
    require(result.get("automatic_search") is False, f"{path}: precheck must not auto-search", errors)
    change_type = amendment.get("claim_change_type")
    points = result.get("points")
    if isinstance(points, list):
        if any(
            item.get("used_in_prior_office_action") is False
            for item in basis_points
        ):
            require(
                route == "full_review_required",
                f"{path}: a new or unmatched basis requires full review",
                errors,
            )
        if any(
            item.get("challenge_status") != "none"
            for item in basis_points
        ):
            require(
                route != "reuse_existing_chain",
                f"{path}: a challenged basis cannot reuse the existing chain unchanged",
                errors,
            )
        require(
            route == "full_review_required"
            or all(item.get("claim_basis") != "ambiguous" and item.get("chain_coverage") != "not_covered" for item in points if isinstance(item, dict)),
            f"{path}: ambiguous claim basis or uncovered argument requires full review",
            errors,
        )
        needs_recheck = any(
            item.get("argument_merit") == "needs_recheck"
            or item.get("chain_coverage") == "uncertain"
            or (
                isinstance(item.get("counterfactual_issue"), dict)
                and item["counterfactual_issue"].get("requires_evidence_recheck") is True
            )
            for item in points if isinstance(item, dict)
        )
        require(
            not needs_recheck or route != "reuse_existing_chain",
            f"{path}: a point needing evidence recheck cannot reuse the existing chain unchanged",
            errors,
        )
    if amendment.get("schema_version") == 3:
        if change_type == "exact_recomposition":
            require(route != "reuse_existing_chain", f"{path}: exact recomposition must re-judge the new claim combination", errors)
        elif change_type == "semantic_change":
            require(route in {"rerun_feature_compare_judge", "full_review_required"}, f"{path}: semantic change must rerun the full existing chain", errors)
        elif change_type == "uncertain":
            require(route == "full_review_required", f"{path}: uncertain claim change requires full review", errors)
        require(
            route != "reuse_feature_compare_rerun_judge" or change_type in {"unchanged", "exact_recomposition"},
            f"{path}: feature/compare reuse is limited to unchanged claims or exact recomposition",
            errors,
        )
    return route if route in PRECHECK_ROUTES else None


def validate_reply_review(
    task_dir: Path,
    result: dict,
    path: Path,
    amendment_path: Path,
    amendment: dict,
    round_id: str,
    round_state: dict,
    hashes: dict[str, str],
    selected_fulltexts: dict[str, dict[str, str]],
    allowed_prior_art_doc_ids: set[str],
    selected_evidence: set[str],
    recheck_valid: bool,
    recheck_evidence: set[str],
    errors: list[str],
    *,
    precheck_route: str | None = None,
    precheck: dict | None = None,
    evidence_registry: dict[str, tuple[Path, str, set[str]]] | None = None,
) -> str | None:
    validate_identity(result, path, round_id, round_state, hashes, errors)
    require(
        isinstance(precheck, dict) and precheck_route in PRECHECK_ROUTES,
        f"{path}: final reply-review requires a selected supported precheck",
        errors,
    )
    require(result.get("phase") == "final", f"{path}: phase must be final", errors)
    if precheck is not None:
        require(result.get("route") == precheck_route, f"{path}: final route must match selected precheck", errors)
    elif "phase" in result:
        require(result.get("route") == precheck_route, f"{path}: final route must match selected precheck", errors)
    require(result.get("amendment_review_file") == str(amendment_path.relative_to(task_dir)), f"{path}: amendment_review_file mismatch", errors)
    amendment_pointer = round_state.get("selected_amendment_review")
    amendment_hash = amendment_pointer.get("result_sha256") if isinstance(amendment_pointer, dict) else None
    require(valid_hash(amendment_hash) and result.get("amendment_review_sha256") == amendment_hash, f"{path}: amendment_review_sha256 mismatch", errors)
    outcome = result.get("outcome")
    require(outcome in OUTCOMES, f"{path}: outcome is invalid", errors)
    precheck_binding_required = (
        precheck is not None
        or result.get("phase") == "final"
        or any(field in result for field in ("precheck_file", "precheck_sha256", "basis_ids"))
    )
    precheck_points: list[dict] = []
    precheck_basis_ids: list[str] = []
    if precheck_binding_required:
        require(
            isinstance(evidence_registry, dict)
            or precheck_route == "reuse_existing_chain",
            f"{path}: final selected evidence registry is required",
            errors,
        )
        require(
            result.get("schema_version") == PRECHECK_SCHEMA_VERSION,
            f"{path}: final schema_version {PRECHECK_SCHEMA_VERSION} is required",
            errors,
        )
        precheck_pointer = round_state.get("selected_reply_precheck")
        precheck_result_file = (
            precheck_pointer.get("result_file")
            if isinstance(precheck_pointer, dict)
            else None
        )
        selected_precheck_path = resolve_under(
            task_dir,
            precheck_result_file,
            f"{path}: selected precheck result_file",
            errors,
        )
        require(
            isinstance(precheck, dict) and selected_precheck_path is not None,
            f"{path}: a valid selected precheck is required",
            errors,
        )
        if isinstance(precheck, dict) and selected_precheck_path is not None:
            precheck_basis_ids, precheck_points = validate_basis_points(
                precheck, selected_precheck_path, errors, require_schema=True
            )
            validate_precheck_binding(
                task_dir,
                result,
                path,
                round_state,
                precheck,
                selected_precheck_path,
                errors,
            )
    fulltexts = result.get("prior_art_fulltext_files")
    require(isinstance(fulltexts, list), f"{path}: prior_art_fulltext_files must be an array", errors)
    allowed_files = {
        item["file"] for doc_id, item in selected_fulltexts.items()
        if doc_id in allowed_prior_art_doc_ids
    }
    for relative in fulltexts if isinstance(fulltexts, list) else []:
        require(
            isinstance(relative, str) and relative in allowed_files,
            f"{path}: prior-art fulltext must be a selected fetch artifact from pre-existing D1/D2",
            errors,
        )
    if outcome != "unassessable":
        require(bool(fulltexts), f"{path}: reply outcome requires selected D1/D2 fulltext", errors)
    points = result.get("points")
    plan = result.get("reply_plan")
    if result.get("phase") == "final":
        point_ids = validate_argument_points(
            result,
            path,
            errors,
            require_basis=precheck_binding_required and precheck is not None,
            require_basis_schema=False,
        )
        selected_precheck_points = precheck.get("points") if isinstance(precheck, dict) else None
        if isinstance(selected_precheck_points, list) and isinstance(points, list):
            require(len(points) == len(selected_precheck_points), f"{path}: final points must match selected precheck", errors)
            for current, prior in zip(points, selected_precheck_points):
                if isinstance(current, dict) and isinstance(prior, dict):
                    require(
                        current.get("point_id") == prior.get("point_id")
                        and current.get("argument_summary") == prior.get("argument_summary")
                        and current.get("claim_basis") == prior.get("claim_basis"),
                        f"{path}: final point identity and claim basis must match selected precheck",
                        errors,
                    )
                    if precheck_binding_required:
                        require(
                            current.get("basis_id") == prior.get("basis_id")
                            and current.get("challenge_status") == prior.get("challenge_status")
                            and current.get("used_in_prior_office_action") == prior.get("used_in_prior_office_action"),
                            f"{path}: final point basis identity/challenge must match selected precheck",
                            errors,
                        )
            if precheck_binding_required:
                require(
                    result.get("basis_ids") == precheck_basis_ids,
                    f"{path}: final basis_ids must match selected precheck",
                    errors,
                )
    else:
        require(isinstance(points, list) and points, f"{path}: points must be a non-empty array", errors)
        point_ids = [item.get("point_id") for item in points if isinstance(item, dict)] if isinstance(points, list) else []
        require(point_ids == list(range(1, len(point_ids) + 1)), f"{path}: points must be sequential and ordered", errors)
        for item in points if isinstance(points, list) else []:
            if not isinstance(item, dict):
                errors.append(f"{path}: point must be an object")
                continue
            require(isinstance(item.get("argument_summary"), str) and item["argument_summary"].strip(), f"{path}: point argument_summary must be non-empty", errors)
    require(isinstance(plan, list) and plan, f"{path}: reply_plan must be a non-empty array", errors)
    plan_ids = [item.get("point_id") for item in plan if isinstance(item, dict)] if isinstance(plan, list) else []
    require(plan_ids == point_ids, f"{path}: every point must have one ordered reply plan", errors)
    dispositions = []
    plan_basis_ids: list[str] = []
    uses_recheck = (
        precheck_route in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}
        if precheck_route is not None
        else amendment.get("materiality", {}).get("status") == "material"
    )
    for item in plan if isinstance(plan, list) else []:
        if not isinstance(item, dict):
            errors.append(f"{path}: reply plan item must be an object")
            continue
        disposition = item.get("disposition")
        dispositions.append(disposition)
        basis_id = item.get("basis_id")
        if precheck_binding_required:
            plan_basis_ids.append(basis_id if isinstance(basis_id, str) else "")
            require(
                valid_basis_id(basis_id),
                f"{path}: reply plan basis_id is invalid",
                errors,
            )
        require(disposition in {"negative", "review_note", "overcome", "unassessable"}, f"{path}: reply disposition is invalid", errors)
        assessment = item.get("assessment")
        require(isinstance(assessment, dict), f"{path}: reply assessment must be an object", errors)
        if isinstance(assessment, dict):
            require(assessment.get("kind") == ASSESSMENT_KINDS.get(disposition), f"{path}: reply assessment kind must match disposition", errors)
            require(isinstance(assessment.get("text"), str) and assessment["text"].strip(), f"{path}: reply assessment text must be non-empty", errors)
        evidence_files = item.get("evidence_files")
        require(isinstance(evidence_files, list), f"{path}: reply evidence_files must be an array", errors)
        if isinstance(evidence_files, list):
            allowed_evidence = recheck_evidence if uses_recheck else selected_evidence
            require(
                all(isinstance(item, str) and item in allowed_evidence for item in evidence_files),
                f"{path}: reply evidence_files must be selected compare/judge outputs",
                errors,
            )
            if precheck_binding_required and isinstance(evidence_registry, dict):
                for evidence_file in evidence_files:
                    binding = evidence_registry.get(evidence_file)
                    require(
                        binding is not None,
                        f"{path}: reply evidence {evidence_file} is not registered for this route",
                        errors,
                    )
                    if binding is not None:
                        evidence_path, evidence_hash, owners = binding
                        validate_result_hash(
                            evidence_path,
                            evidence_hash,
                            f"{path}: reply evidence {evidence_file}",
                            errors,
                        )
                        require(
                            basis_id in owners,
                            f"{path}: reply evidence {evidence_file} belongs to another basis",
                            errors,
                        )
        if disposition in {"negative", "overcome"}:
            require(bool(evidence_files), f"{path}: {disposition} reply point requires evidence", errors)
    if precheck_binding_required:
        require(
            plan_basis_ids == precheck_basis_ids,
            f"{path}: reply plan basis_ids must exactly match selected precheck",
            errors,
        )
        basis_statuses = validate_common_knowledge_basis_results(
            result,
            path,
            precheck_points,
            errors,
            allowed_evidence=evidence_registry,
        )
        plan_by_basis = {
            item.get("basis_id"): item
            for item in plan
            if isinstance(item, dict)
        }
        for basis_id, evidence_status in basis_statuses.items():
            if evidence_status == "needs_review":
                require(
                    plan_by_basis.get(basis_id, {}).get("disposition") == "review_note",
                    f"{path}: challenged basis {basis_id!r} requires a review_note only for that item",
                    errors,
                )
    common = result.get("common_knowledge")
    require(isinstance(common, dict), f"{path}: common_knowledge must be an object", errors)
    if isinstance(common, dict):
        evidence_status = common.get("evidence_status")
        used_in_prior = common.get("used_in_prior_office_action")
        allowed_common_statuses = (
            COMMON_KNOWLEDGE_STATUSES | {"per_basis"}
            if precheck_binding_required
            else ORDINARY_COMMON_KNOWLEDGE_STATUSES
        )
        require(evidence_status in allowed_common_statuses, f"{path}: common_knowledge evidence_status is invalid", errors)
        require(type(used_in_prior) is bool, f"{path}: common_knowledge used_in_prior_office_action must be boolean", errors)
        if not precheck_binding_required and evidence_status == "sufficient":
            require(
                any(
                    isinstance(item, dict)
                    and isinstance(item.get("evidence_files"), list)
                    and bool(item["evidence_files"])
                    for item in (plan if isinstance(plan, list) else [])
                ),
                f"{path}: ordinary common-knowledge sufficiency requires evidence",
                errors,
            )
        if precheck_binding_required:
            statuses = list(basis_statuses.values())
            expected_status = statuses[0] if statuses and len(set(statuses)) == 1 else "per_basis"
            require(evidence_status == expected_status, f"{path}: common_knowledge aggregate status is inconsistent with basis results", errors)
            require(
                used_in_prior is all(
                    item.get("used_in_prior_office_action") is True
                    for item in precheck_points
                ),
                f"{path}: common_knowledge prior-use aggregate is inconsistent with basis results",
                errors,
            )
        if evidence_status == "presumed_established":
            require(used_in_prior is True, f"{path}: presumed common knowledge must come from the prior office action", errors)
        if type(used_in_prior) is bool and used_in_prior is False and evidence_status != "not_used":
            require(outcome == "unassessable", f"{path}: new common-knowledge basis requires full review", errors)
        if evidence_status == "requires_full_review":
            require(outcome == "unassessable", f"{path}: common-knowledge requires full review", errors)
        if evidence_status == "needs_review":
            require(outcome == "mixed" and "review_note" in dispositions, f"{path}: insufficient common-knowledge evidence requires mixed draft", errors)
    require(result.get("uses_new_prior_art") is False, f"{path}: reply review must not introduce new prior art", errors)
    require(result.get("automatic_search") is False, f"{path}: reply review must not auto-search", errors)
    handoff = result.get("full_review_handoff")
    require(isinstance(handoff, bool), f"{path}: full_review_handoff must be boolean", errors)
    gate = amendment.get("gate", {}).get("status") if isinstance(amendment.get("gate"), dict) else None
    minor_issue = any(
        isinstance(amendment.get(field), dict) and amendment[field].get("outcome") == "minor_issue"
        for field in ("article_33", "clarity_support")
    )
    require(result.get("existing_evidence_rechecked") is uses_recheck, f"{path}: existing-evidence recheck is inconsistent", errors)
    if uses_recheck:
        require(recheck_valid, f"{path}: existing_evidence_rechecked needs selected recheck pointers", errors)
    if precheck_route is not None:
        require(precheck_route != "full_review_required", f"{path}: full-review precheck cannot produce a final reply review", errors)
    if minor_issue:
        require(outcome == "mixed", f"{path}: minor Article 33/clarity/support issue requires mixed draft", errors)
    if outcome == "negative":
        require(all(item == "negative" for item in dispositions), f"{path}: negative outcome requires only negative replies", errors)
        require(gate in {"proceed", "rerun_existing_evidence"} and not handoff, f"{path}: negative outcome cannot bypass an amendment gate", errors)
    elif outcome == "mixed":
        require("review_note" in dispositions or gate == "draft_only", f"{path}: mixed outcome requires a review note", errors)
        require(gate in {"proceed", "draft_only", "rerun_existing_evidence"}, f"{path}: mixed outcome cannot bypass an amendment gate", errors)
        require(not handoff, f"{path}: mixed outcome cannot be a full-review handoff", errors)
    elif outcome == "overcome":
        require(all(item == "overcome" for item in dispositions), f"{path}: overcome outcome requires every point overcome", errors)
        require(not handoff, f"{path}: overcome outcome cannot be a full-review handoff", errors)
    elif outcome == "unassessable":
        require(handoff is True, f"{path}: unassessable outcome requires full_review_handoff", errors)
    return outcome if outcome in OUTCOMES else None


def derive_reply_legal_projection(judge: dict) -> list[str]:
    labels = {
        "novelty": "维持新颖性审查意见",
        "inventive_step": "维持创造性审查意见",
        "none": "现有证据不足以维持新颖性或创造性审查意见",
        "no_prior_art": "现有证据不足以维持新颖性或创造性审查意见",
        None: "尚不能作出确定法律结论",
    }
    return [f"权利要求{row['claim_number']}：{labels[row.get('rejection_type')]}。" for row in judge.get("claim_results", []) if isinstance(row, dict) and type(row.get("claim_number")) is int and row.get("rejection_type") in labels]


def reply_semantics_required(state: dict, round_id: str, round_state: dict) -> bool:
    """Keep registered historical terminal bytes on their original contract."""
    if round_state.get("status") not in {"completed", "drafted", "awaiting_full_review"}:
        return True
    for task in state.get("tasks", {}).values():
        if not isinstance(task, dict) or task.get("reply_round_id") != round_id:
            continue
        selected = task.get("selected_attempt")
        attempts = task.get("attempts")
        if isinstance(attempts, list) and any(isinstance(attempt, dict) and attempt.get("attempt_id") == selected and attempt.get("reply_semantic_contract_version") == 1 for attempt in attempts):
            return True
    return False


def validate_frozen_reply_history(task_dir: Path, state: dict, round_id: str, round_state: dict, errors: list[str]) -> dict[str, dict]:
    """Validate the preserved old chain using only its frozen checkpoint inputs."""
    handoff = round_state.get("full_review_handoff")
    if not isinstance(handoff, dict):
        return {}
    start = len(errors)
    checkpoint_path = resolve_under(task_dir, handoff.get("checkpoint_snapshot_file"), "full-review prior checkpoint", errors)
    checkpoint = load_json(checkpoint_path, errors, "full-review prior checkpoint") if checkpoint_path else None
    prior = handoff.get("prior_task_selections")
    require(isinstance(prior, dict), f"{round_id}: full-review prior_task_selections must be an object", errors)
    if not isinstance(checkpoint, dict) or not isinstance(prior, dict):
        return {}
    historical = json.loads(json.dumps(state))
    historical["reply_rounds"][round_id] = checkpoint
    for key, binding in prior.items():
        task = historical.get("tasks", {}).get(key)
        require(isinstance(binding, dict) and isinstance(task, dict) and task.get("reply_round_id") == round_id, f"{round_id}: frozen prior task identity changed", errors)
        if not isinstance(binding, dict) or not isinstance(task, dict):
            continue
        attempt = unique_attempt(task.get("attempts"), binding.get("attempt_id"), f"{round_id}: frozen prior {key}", errors)
        require(isinstance(attempt, dict) and attempt.get("status") in {"completed", "late_completed"}, f"{round_id}: frozen prior {key} is not terminal", errors)
        if not isinstance(attempt, dict):
            continue
        require(all(attempt.get(field) == binding.get(field) for field in ("attempt_id", "result_sha256", "output_file", "attempt_dir")), f"{round_id}: frozen prior {key} registration changed", errors)
        output = resolve_under(task_dir, binding.get("output_file"), f"{round_id}: frozen prior {key} output", errors)
        if output is not None:
            validate_result_hash(output, binding.get("result_sha256"), f"{round_id}: frozen prior {key}", errors)
        task.update(selected_attempt=binding.get("attempt_id"), status="completed")
    if len(errors) != start:
        return {}
    amendment, amendment_path = selected_json(task_dir, historical, checkpoint, "selected_amendment_review", "amendment-review", checkpoint.get("notice_round"), errors)
    if not isinstance(amendment, dict) or amendment_path is None:
        return {}
    pointer = checkpoint.get("selected_evidence_recheck")
    if isinstance(pointer, dict):
        task_info, task_info_path = validate_material_task_info(task_dir, round_id, checkpoint, amendment, errors, required=True)
        validate_evidence_recheck(task_dir, historical, round_id, checkpoint, amendment, task_info_path, task_info, errors)
        evidence_pointers = [pointer.get("feature"), pointer.get("judge"), *(pointer.get("compares") or [])]
        for selected in evidence_pointers:
            if not isinstance(selected, dict):
                continue
            binding = prior.get(selected.get("task_key"))
            require(isinstance(binding, dict) and selected.get("attempt_id") == binding.get("attempt_id") and selected.get("result_file") == binding.get("output_file") and selected.get("result_sha256") == binding.get("result_sha256"), f"{round_id}: prior analysis selection does not match frozen checkpoint", errors)
    return prior if len(errors) == start else {}


def selected_final_judge(task_dir: Path, state: dict, round_id: str, round_state: dict, errors: list[str]) -> tuple[dict | None, Path | None]:
    recheck = round_state.get("selected_evidence_recheck")
    if isinstance(recheck, dict):
        return selected_named_json(task_dir, state, {"judge": recheck.get("judge")}, "judge", "judge", f"reply-judge:oa_{round_state['notice_round']:02d}", round_id, errors)
    result, path, _digest = selected_root_result(task_dir, state, "judge", "judge", errors)
    return result, path


def validate_final_judge_consistency(task_dir: Path, state: dict, round_id: str, round_state: dict, review: dict, errors: list[str]) -> dict | None:
    judge, path = selected_final_judge(task_dir, state, round_id, round_state, errors)
    if not isinstance(judge, dict) or path is None:
        require(False, f"{round_id}: final Reply requires selected Judge legal conclusions", errors)
        return None
    require(type(judge.get("claims_allowable")) is bool or ("claims_allowable" in judge and judge.get("claims_allowable") is None), f"{path}: selected Judge legal conclusion is missing", errors)
    require(isinstance(judge.get("claim_results"), list) and bool(judge["claim_results"]), f"{path}: selected Judge claim_results are required", errors)
    outcome = review.get("outcome")
    if outcome == "negative":
        require(judge.get("claims_allowable") is False and judge.get("rejection_type") in {"novelty", "inventive_step"}, f"{round_id}: negative Reply disagrees with selected Judge legal conclusion", errors)
    elif outcome == "overcome":
        require(judge.get("claims_allowable") is True and judge.get("rejection_type") in {"none", "no_prior_art"}, f"{round_id}: overcome Reply disagrees with selected Judge legal conclusion", errors)
    for item in review.get("reply_plan", []) if isinstance(review.get("reply_plan"), list) else []:
        if not isinstance(item, dict):
            continue
        if judge.get("claims_allowable") is True:
            require(item.get("disposition") != "negative", f"{round_id}: negative reply_plan disagrees with selected Judge legal conclusion", errors)
        elif judge.get("claims_allowable") is False and all(row.get("claims_allowable") is False for row in judge.get("claim_results", []) if isinstance(row, dict)):
            require(item.get("disposition") != "overcome", f"{round_id}: overcome reply_plan disagrees with selected Judge legal conclusion", errors)
    return judge


def validate_markdown(
    path: Path, outcome: str, point_ids: list[int], plan: list[dict], amendment: dict, errors: list[str], *, text: str | None = None, legal_projection: list[str] | None = None, selected_judge: dict | None = None
) -> None:
    if text is None:
        try:
            text = SECURITY.decode_text(_read_path(path, "selected Markdown"), "selected Markdown")
        except SECURITY.SecurityError as exc:
            errors.append(f"{path}: unreadable Markdown: {exc}")
            return
    text = LEGAL_VERDICTS.visible_markdown(text)
    stripped = [line for line in text.splitlines() if line.strip()]
    try:
        json.loads(text)
        is_json = True
    except json.JSONDecodeError:
        is_json = False
    require(not is_json and not any(line.lstrip().startswith("{") for line in stripped), f"{path}: output must be plain Markdown", errors)
    require(not any(line.lstrip().startswith("#") for line in stripped), f"{path}: output must not use Markdown headings", errors)
    require(
        not any(line.lstrip().startswith("|") or "|---" in line for line in stripped)
        and re.search(r"(?m)^\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$", text) is None
        and "<table" not in text.casefold(),
        f"{path}: output must not contain a table",
        errors,
    )
    require(not re.search(r"\*\*|__", text), f"{path}: output must not contain Markdown bold", errors)
    require(not re.search(r"\[\^[^\]\r\n]+\](?::)?", text), f"{path}: output must not contain footnotes", errors)
    require(POSITIVE_OPINION_RE.search(text) is None, f"{path}: output cannot affirm applicant opinion", errors)
    if legal_projection is not None:
        author_text = LEGAL_VERDICTS.current_author_markdown(text)
        conclusion_lines = [line.strip() for line in author_text.splitlines() if re.fullmatch(r"权利要求\d+：[\s\S]+。", line.strip()) and any(term in line for term in ("审查意见", "法律结论"))]
        require(bool(legal_projection) and conclusion_lines == legal_projection, f"{path}: Reply legal conclusions must exactly match selected Judge in claim order", errors)
        require(isinstance(selected_judge, dict), f"{path}: selected Judge is required for Reply legal verdicts", errors)
        if isinstance(selected_judge, dict):
            errors.extend(f"{path}: Reply legal verdict contradicts selected Judge: {issue}" for issue in LEGAL_VERDICTS.legal_verdict_conflicts(text, selected_judge))
    article_33 = amendment.get("article_33")
    clarity_support = amendment.get("clarity_support")
    needs_amendment_section = (
        isinstance(article_33, dict) and article_33.get("outcome") != "clear"
    ) or (
        isinstance(clarity_support, dict) and clarity_support.get("outcome") == "serious_issue"
    )
    if needs_amendment_section:
        if outcome == "overcome":
            section_scope = text
            section = re.search(r"(?m)^关于修改文本的审查\s*$", section_scope)
            require(
                section is not None and bool(stripped) and stripped[0] == "关于修改文本的审查",
                f"{path}: amendment issues need an independent opening review section",
                errors,
            )
        else:
            response_title = text.find("对申请人意见的答复")
            section_scope = text[:response_title] if response_title > 0 else ""
            section = re.search(r"(?m)^关于修改文本的审查\s*$", section_scope)
            require(section is not None, f"{path}: amendment issues need an independent pre-reply review section", errors)
        if section is not None:
            require(bool(section_scope[section.end():].strip()), f"{path}: amendment review section must state the issue", errors)
            hypothesis = amendment.get("hypothesis")
            if isinstance(hypothesis, dict) and hypothesis.get("status") == "unique":
                for claim in hypothesis.get("affected_claims", []):
                    if not isinstance(claim, dict):
                        continue
                    number = claim.get("claim_number")
                    full_text = claim.get("full_text")
                    require(
                        isinstance(full_text, str)
                        and re.search(rf"权利要求\s*{number}\s*[：:]\s*{re.escape(full_text)}", section_scope) is not None,
                        f"{path}: amendment review section must list complete hypothetical claim {number}",
                        errors,
                    )
    if outcome in {"negative", "mixed"}:
        applicant_start = text.find("申请人认为：")
        response_start = text.find("对此，审查员答复如下：")
        require(
            "对申请人意见的答复" in text and 0 <= applicant_start < response_start,
            f"{path}: reply body opening is missing",
            errors,
        )
        applicant_ids = [int(value) for value in re.findall(r"(?m)^\s*（(\d+)）", text[applicant_start:response_start] if applicant_start >= 0 and response_start >= 0 else "")]
        require(applicant_ids == point_ids, f"{path}: applicant summaries must correspond one-to-one in order", errors)
        reply_text = text[response_start:] if response_start >= 0 else ""
        output_ids = [int(value) for value in re.findall(r"针对（(\d+)）", reply_text)]
        require(output_ids == point_ids, f"{path}: points and replies must correspond one-to-one in order", errors)
        if outcome == "mixed":
            matches = list(re.finditer(r"针对（(\d+)）", reply_text))
            segments = {
                int(match.group(1)): reply_text[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(reply_text)]
                for index, match in enumerate(matches)
            }
            for item in plan:
                if item.get("disposition") in {"review_note", "overcome"}:
                    require("【复核注：" in segments.get(item.get("point_id"), ""), f"{path}: mixed {item.get('point_id')} needs an inline review note", errors)
        differences = amendment.get("non_substantive_differences")
        if isinstance(differences, list) and differences:
            opening = text.find("对申请人意见的答复")
            preface = text[:opening] if opening >= 0 else ""
            note_ids = [int(value) for value in re.findall(r"【复核注：[^】]*权利要求\s*(\d+)[^】]*】", preface)]
            expected_ids = [item.get("claim_number") for item in differences if isinstance(item, dict)]
            require(preface.lstrip().startswith("【复核注：") and note_ids == expected_ids, f"{path}: non-substantive differences need ordered opening review prompts", errors)
    if outcome == "negative":
        require("【复核注：" not in text, f"{path}: final response cannot contain review notes", errors)
        require(stripped and stripped[-1] == "综上，申请人的意见不具有说服力。", f"{path}: final response must end with the negative conclusion", errors)
    elif outcome == "mixed":
        require("【复核注：" in text, f"{path}: mixed response requires inline review notes", errors)
        require("综上" not in text, f"{path}: mixed response must not contain a conclusion", errors)
    elif outcome == "overcome":
        require("不具有说服力" not in text, f"{path}: overcome analysis must not force a negative conclusion", errors)
        require(
            re.search(r"(?:现有.*(?:证据|理由)|审查(?:证据|理由).*(?:不足|未能)|证据不足|理由不足)", text) is not None,
            f"{path}: overcome analysis must be grounded in existing evidence or insufficient reasoning",
            errors,
        )


def validate_reply_output(
    task_dir: Path, state: dict, round_id: str, round_state: dict, amendment: dict, review: dict, outcome: str, errors: list[str]
) -> None:
    label = f"reply_rounds selected reply"
    pointer = round_state.get("selected_reply")
    if outcome == "unassessable":
        require(pointer is None, f"{label}: unassessable outcome must not generate Markdown", errors)
        return
    require(isinstance(pointer, dict), f"{label}: pointer is required", errors)
    if not isinstance(pointer, dict):
        return
    notice_round = round_state["notice_round"]
    expected_key = reply_task_key("reply", notice_round)
    expected_file = expected_output(round_id, outcome)
    require(pointer.get("task_key") == expected_key, f"{label}: task_key must be {expected_key}", errors)
    require(pointer.get("output_file") == expected_file, f"{label}: output file does not match outcome", errors)
    pointer_hash = pointer.get("result_sha256")
    require(valid_hash(pointer_hash), f"{label}: result_sha256 must be SHA-256", errors)
    attempt_output_file = pointer.get("attempt_output_file")
    require(
        isinstance(attempt_output_file, str) and attempt_output_file,
        f"{label}: attempt_output_file must be the selected attempt-local Markdown",
        errors,
    )
    attempt_id = pointer.get("attempt_id")
    found = None
    task = state.get("tasks", {}).get(expected_key) if isinstance(state.get("tasks"), dict) else None
    require(isinstance(task, dict) and task.get("agent") == "reply", f"{label}: task is not registered", errors)
    if isinstance(task, dict):
        require(task.get("reply_round_id") == round_id, f"{label}: task is not bound to {round_id}", errors)
        require(task.get("selected_attempt") == attempt_id, f"{label}: pointer must match selected_attempt", errors)
        attempts = task.get("attempts", [])
        require(isinstance(attempts, list), f"{label}: task attempts must be an array", errors)
        if not isinstance(attempts, list):
            attempts = []
        found = unique_attempt(attempts, attempt_id, label, errors)
        require(
            isinstance(found, dict)
            and found.get("status") in {"completed", "late_completed"}
            and found.get("output_file") == attempt_output_file
            and found.get("delivery_file") == expected_file,
            f"{label}: reply attempt is invalid or does not separate attempt output from delivery file",
            errors,
        )
        if isinstance(found, dict):
            require(valid_hash(found.get("result_sha256")), f"{label}: reply attempt result_sha256 must be SHA-256", errors)
            require(found.get("result_sha256") == pointer_hash, f"{label}: pointer/result attempt SHA-256 mismatch", errors)
    attempt_output = resolve_under(task_dir, attempt_output_file, f"{label}: attempt_output_file", errors)
    attempt_snapshot = _selected_snapshot(
        task_dir, pointer, "attempt_output_file", pointer_hash,
        f"{label}: attempt-local Markdown", errors,
    )
    if attempt_output is None or attempt_snapshot is None:
        errors.append(f"{label}: attempt-local Markdown is missing")
        return
    if isinstance(found, dict):
        attempt_dir = resolve_under(task_dir, found.get("attempt_dir"), f"{label}: attempt_dir", errors)
        require(
            attempt_dir is not None and attempt_output.is_relative_to(attempt_dir),
            f"{label}: attempt_output_file must stay inside the selected attempt_dir",
            errors,
        )
    output = resolve_under(task_dir, expected_file, f"{label}: delivery_file", errors)
    output_snapshot = _selected_snapshot(
        task_dir, pointer, "output_file", pointer_hash,
        f"{label}: root delivery Markdown", errors,
    )
    if output is None or output_snapshot is None:
        errors.append(f"{label}: root delivery Markdown is missing")
        return
    _attempt_bytes, _attempt_snapshot_path = attempt_snapshot
    delivery_bytes, _delivery_snapshot_path = output_snapshot
    try:
        delivery_text = SECURITY.decode_text(delivery_bytes, f"{label}: root delivery Markdown")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: root delivery Markdown is unreadable: {exc}")
        return
    points = review.get("points", [])
    point_ids = [item.get("point_id") for item in points if isinstance(item, dict)]
    plan = [item for item in review.get("reply_plan", []) if isinstance(item, dict)]
    validate_markdown(output, outcome, point_ids, plan, amendment, errors, text=delivery_text, legal_projection=review.get("_selected_judge_legal_projection"), selected_judge=review.get("_selected_judge_legal_conclusions"))
    expected_paths = {task_dir / expected_output(round_id, candidate) for candidate in OUTPUT_NAMES}
    for candidate in expected_paths - {output}:
        require(not candidate.exists(), f"{candidate}: filename conflicts with selected reply outcome", errors)


def validate_pending_reply_output(
    task_dir: Path,
    state: dict,
    round_id: str,
    round_state: dict,
    amendment: dict,
    review: dict,
    outcome: str,
    errors: list[str],
) -> None:
    """Allow only a fully registered, hash-bound reply candidate before selection.

    The reply agent must materialize its attempt-local output and the current
    delivery copy before the selector can hash and select them.  Keeping that
    candidate under the stage helper's running marker makes the intervening
    state revision valid without treating the Markdown as selected.
    """
    outputs = {candidate: task_dir / expected_output(round_id, candidate) for candidate in OUTPUT_NAMES}
    present = {candidate: path for candidate, path in outputs.items() if path.exists()}
    if not present:
        return
    require(outcome in OUTPUT_NAMES, f"reply_rounds[{round_id!r}]: pending reply has no Markdown outcome", errors)
    expected_delivery = outputs.get(outcome)
    require(set(present) == {outcome}, f"reply_rounds[{round_id!r}]: pending reply has conflicting delivery files", errors)
    if expected_delivery is None:
        return
    notice_round = round_state.get("notice_round")
    task_key = reply_task_key("reply", notice_round) if isinstance(notice_round, int) else None
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    task = tasks.get(task_key) if isinstance(task_key, str) else None
    require(
        isinstance(task, dict)
        and task.get("agent") == "reply"
        and task.get("reply_round_id") == round_id
        and task.get("status") == "running"
        and task.get("selected_attempt") is None,
        f"reply_rounds[{round_id!r}]: pending delivery lacks a running reply task",
        errors,
    )
    attempts = task.get("attempts") if isinstance(task, dict) else None
    if not isinstance(attempts, list):
        errors.append(f"reply_rounds[{round_id!r}]: pending reply task attempts must be an array")
        return
    running_attempts = [item for item in attempts if isinstance(item, dict) and item.get("status") == "running"]
    require(len(running_attempts) == 1, f"reply_rounds[{round_id!r}]: pending delivery needs one running attempt", errors)
    if len(running_attempts) != 1:
        return
    attempt = running_attempts[0]
    attempt_id = attempt.get("attempt_id")
    expected_dir = f"attempts/reply_oa_{notice_round:02d}/{attempt_id}" if isinstance(notice_round, int) and isinstance(attempt_id, str) else None
    expected_local = f"{expected_dir}/{expected_delivery.name}" if expected_dir else None
    require(
        attempt.get("attempt_dir") == expected_dir
        and attempt.get("output_file") == expected_local
        and attempt.get("delivery_file") == str(expected_delivery.relative_to(task_dir)),
        f"reply_rounds[{round_id!r}]: pending reply attempt path is invalid",
        errors,
    )
    local = resolve_under(task_dir, expected_local, f"reply_rounds[{round_id!r}]: pending attempt output", errors)
    result_hash = attempt.get("result_sha256")
    require(valid_hash(result_hash), f"reply_rounds[{round_id!r}]: pending reply result_sha256 must be SHA-256", errors)
    if local is None or not local.is_file():
        errors.append(f"reply_rounds[{round_id!r}]: pending attempt-local Markdown is missing")
        return
    validate_result_hash(local, result_hash, f"reply_rounds[{round_id!r}]: pending attempt-local Markdown", errors)
    validate_result_hash(expected_delivery, result_hash, f"reply_rounds[{round_id!r}]: pending delivery Markdown", errors)
    points = review.get("points", [])
    point_ids = [item.get("point_id") for item in points if isinstance(item, dict)]
    plan = [item for item in review.get("reply_plan", []) if isinstance(item, dict)]
    validate_markdown(expected_delivery, outcome, point_ids, plan, amendment, errors, legal_projection=review.get("_selected_judge_legal_projection"), selected_judge=review.get("_selected_judge_legal_conclusions"))
    running = state.get("running_tasks")
    markers = [
        item for item in running if isinstance(item, dict)
        and item.get("task_key") == task_key and item.get("attempt_id") == attempt_id
    ] if isinstance(running, list) else []
    require(len(markers) == 1, f"reply_rounds[{round_id!r}]: pending reply running marker is missing", errors)
    if len(markers) == 1:
        marker = markers[0]
        require(
            marker.get("agent") == "reply"
            and marker.get("attempt_dir") == expected_dir
            and marker.get("output_file") == expected_local
            and marker.get("input_files") == attempt.get("input_files")
            and marker.get("status") == "running",
            f"reply_rounds[{round_id!r}]: pending reply running marker is invalid",
            errors,
        )


def require_no_reply_work(
    task_dir: Path, state: dict, round_id: str, round_state: dict, *, hard: bool, errors: list[str]
) -> None:
    label = f"reply_rounds[{round_id!r}]"
    require(
        not round_state.get("selected_reply_precheck") and not round_state.get("selected_reply_review") and not round_state.get("selected_reply"),
        f"{label}: blocked checkpoint cannot select reply-review/reply work",
        errors,
    )
    for outcome in OUTPUT_NAMES:
        output = task_dir / expected_output(round_id, outcome)
        require(not output.exists(), f"{output}: checkpoint must not generate Markdown", errors)
    if hard and isinstance(round_state.get("notice_round"), int):
        suffix = f"oa_{round_state['notice_round']:02d}"
        tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
        downstream_keys = (f"reply-review-precheck:{suffix}", f"reply-review:{suffix}", f"reply:{suffix}")
        for task_key in downstream_keys:
            task = tasks.get(task_key)
            if task is None:
                continue
            require(isinstance(task, dict), f"{label}: hard amendment gate downstream task {task_key!r} must be an object", errors)
            if not isinstance(task, dict):
                continue
            handoff = round_state.get("full_review_handoff")
            prior = handoff.get("prior_task_selections", {}).get(task_key) if isinstance(handoff, dict) else None
            attempts = task.get("attempts")
            if isinstance(prior, dict) and task.get("selected_attempt") == prior.get("attempt_id") and isinstance(attempts, list):
                matching = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == prior.get("attempt_id")]
                terminal = all(isinstance(item, dict) and item.get("status") in {"completed", "late_completed", "failed", "interrupted"} for item in attempts)
                newer = any(isinstance(item, dict) and item.get("status") in {"completed", "late_completed"} and str(item.get("attempt_id")) > str(prior.get("attempt_id")) for item in attempts)
                if len(matching) == 1 and terminal and not newer and matching[0].get("status") in {"completed", "late_completed"} and all(matching[0].get(field) == prior.get(field) for field in ("attempt_id", "result_sha256", "output_file", "attempt_dir")):
                    output = resolve_under(task_dir, prior.get("output_file"), f"{label}: frozen prior stage", errors)
                    if output is not None:
                        validate_result_hash(output, prior.get("result_sha256"), f"{label}: frozen prior stage", errors)
                        continue
            require(
                task.get("selected_attempt") is None,
                f"{label}: hard amendment gate downstream task {task_key!r} may not select an attempt",
                errors,
            )
            require(
                task.get("status") in {"failed", "interrupted"},
                f"{label}: hard amendment gate downstream task {task_key!r} must remain failed or interrupted",
                errors,
            )
            attempts = task.get("attempts")
            require(isinstance(attempts, list), f"{label}: hard amendment gate downstream task {task_key!r} must retain an attempts array", errors)
            for attempt in attempts if isinstance(attempts, list) else []:
                require(isinstance(attempt, dict), f"{label}: hard amendment gate downstream attempt must be an object", errors)
                if isinstance(attempt, dict):
                    require(
                        attempt.get("status") in {"failed", "interrupted"},
                        f"{label}: hard amendment gate downstream attempt {task_key!r}/{attempt.get('attempt_id')!r} must remain failed or interrupted",
                        errors,
                    )
        running_tasks = state.get("running_tasks")
        if isinstance(running_tasks, list):
            for running in running_tasks:
                if isinstance(running, dict) and running.get("task_key") in downstream_keys:
                    require(False, f"{label}: hard amendment gate forbids downstream running task {running.get('task_key')!r}", errors)


def validate_round(task_dir: Path, state: dict, round_id: str, round_state: object, errors: list[str]) -> None:
    label = f"{task_dir}/workflow_state.json: reply_rounds[{round_id!r}]"
    require(isinstance(round_state, dict), f"{label}: must be an object", errors)
    if not isinstance(round_state, dict):
        return
    require(set(round_state) <= ROUND_FIELDS, f"{label}: state must contain only reply pointers, hashes, identity and status", errors)
    handoff = round_state.get("full_review_handoff")
    frozen_history = {}
    if handoff is not None:
        require(isinstance(handoff, dict), f"{label}: full_review_handoff must be a frozen checkpoint record", errors)
        if isinstance(handoff, dict):
            spec = importlib.util.spec_from_file_location("reply_full_review_handoff", ROOT / "scripts/resume_reply_full_review.py")
            assert spec and spec.loader
            bridge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bridge)
            handoff_errors = bridge.validate_frozen_handoff(task_dir, handoff)
            errors.extend(handoff_errors)
            if not handoff_errors:
                frozen_history = validate_frozen_reply_history(task_dir, state, round_id, round_state, errors)
    match = ROUND_RE.fullmatch(round_id)
    require(match is not None, f"{label}: round id is invalid", errors)
    notice_round = round_state.get("notice_round")
    require(type(notice_round) is int and 0 < notice_round < 100, f"{label}: notice_round must be 01-99", errors)
    if match is not None and type(notice_round) is int:
        require(int(match.group(1)) == notice_round, f"{label}: notice_round does not match round id", errors)
    require(isinstance(round_state.get("application_number"), str) and round_state["application_number"].strip(), f"{label}: application_number is required", errors)
    status = round_state.get("status")
    require(status in ROUND_STATUSES, f"{label}: status is invalid", errors)
    if status == "awaiting_input":
        require(not round_state.get("selected_amendment_review"), f"{label}: input gate cannot select amendment review", errors)
        require(not round_state.get("selected_case_documents"), f"{label}: input gate cannot select case documents", errors)
        require(not round_state.get("oa_task_info_file") and not round_state.get("oa_task_info_sha256") and not round_state.get("oa_task_info_snapshot_file") and not round_state.get("selected_evidence_recheck"), f"{label}: input gate cannot create recheck state", errors)
        require_no_reply_work(task_dir, state, round_id, round_state, hard=False, errors=errors)
        return
    manifest, hashes = validate_manifest(task_dir, round_id, round_state, errors)
    if manifest is None or type(notice_round) is not int:
        return
    validate_current_claims_origin(task_dir, state, round_id, manifest, errors)
    if isinstance(handoff, dict):
        spec = importlib.util.spec_from_file_location("reply_handoff_claim_source", ROOT / "scripts/build_reply_task_info.py")
        assert spec and spec.loader
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        try:
            role, pointer, _source_path, _source_hash, source_text = builder._selected_claim_source(task_dir, state, round_id)
            require(sha256_json(builder.BUILDER.extract_claims(source_text)) == handoff.get("claims_sha256"), f"{label}: full-review handoff no longer matches authoritative claims", errors)
            source = handoff.get("claims_source")
            fields = ("task_key", "attempt_id", "result_file", "result_sha256", "file_path", "file_sha256")
            require(isinstance(source, dict) and source.get("role") == role and all(source.get(field) == pointer.get(field) for field in fields), f"{label}: full-review handoff claim source is not the selected authoritative source", errors)
        except (OSError, ValueError) as exc:
            errors.append(f"{label}: invalid full-review claim source: {exc}")
    if status == "input_ready":
        validate_selected_case_documents(task_dir, state, round_id, round_state, manifest, require_all=False, errors=errors)
        require(not round_state.get("selected_amendment_review"), f"{label}: input-ready round cannot select amendment review", errors)
        require(not round_state.get("oa_task_info_file") and not round_state.get("oa_task_info_sha256") and not round_state.get("oa_task_info_snapshot_file") and not round_state.get("selected_evidence_recheck"), f"{label}: input-ready round cannot create recheck state", errors)
        require_no_reply_work(task_dir, state, round_id, round_state, hard=False, errors=errors)
        return
    case_document_files = validate_selected_case_documents(
        task_dir, state, round_id, round_state, manifest, require_all=True, errors=errors
    )
    amendment, amendment_path = selected_json(task_dir, state, round_state, "selected_amendment_review", "amendment-review", notice_round, errors)
    if amendment is None or amendment_path is None:
        return
    gate, _basis = validate_amendment(
        task_dir, amendment, amendment_path, round_id, round_state, manifest, hashes, case_document_files, errors,
        state=state,
    )
    if gate == "blocked_input":
        require(status == "blocked", f"{label}: blocked_input amendment gate requires status=blocked", errors)
        require(not round_state.get("oa_task_info_file") and not round_state.get("oa_task_info_sha256") and not round_state.get("oa_task_info_snapshot_file") and not round_state.get("selected_evidence_recheck"), f"{label}: blocked input must not create recheck state", errors)
        require_no_reply_work(task_dir, state, round_id, round_state, hard=True, errors=errors)
        return
    if gate == "blocked_full_review":
        require(status == "awaiting_full_review", f"{label}: full-review amendment gate requires status=awaiting_full_review", errors)
        require(not round_state.get("oa_task_info_file") and not round_state.get("oa_task_info_sha256") and not round_state.get("oa_task_info_snapshot_file") and not round_state.get("selected_evidence_recheck"), f"{label}: full-review gate must not create recheck state", errors)
        require_no_reply_work(task_dir, state, round_id, round_state, hard=True, errors=errors)
        return
    material = amendment.get("materiality", {}).get("status") if isinstance(amendment.get("materiality"), dict) else None
    recheck_state_started = any(
        round_state.get(field) is not None
        for field in ("oa_task_info_file", "oa_task_info_sha256", "oa_task_info_snapshot_file", "selected_evidence_recheck")
    )
    if status == "blocked" or (
        status == "awaiting_full_review"
        and not round_state.get("selected_reply_review")
        and not round_state.get("selected_reply_precheck")
    ):
        require(False, f"{label}: {status} is valid only for a blocking amendment gate or unassessable reply review", errors)
        require_no_reply_work(task_dir, state, round_id, round_state, hard=False, errors=errors)
        return
    if status == "amendment_reviewed":
        validate_material_task_info(
            task_dir, round_id, round_state, amendment, errors,
            required=recheck_state_started,
        )
        require_no_reply_work(task_dir, state, round_id, round_state, hard=False, errors=errors)
        return
    precheck_route: str | None = None
    precheck_valid = False
    precheck_result: dict | None = None
    precheck_checkpoint = False
    precheck_pointer = round_state.get("selected_reply_precheck")
    if precheck_pointer is not None:
        precheck, precheck_path = selected_named_json(
            task_dir,
            state,
            round_state,
            "selected_reply_precheck",
            "reply-review",
            f"reply-review-precheck:oa_{notice_round:02d}",
            round_id,
            errors,
        )
        if precheck is None or precheck_path is None:
            return
        precheck_result = precheck
        precheck_error_count = len(errors)
        precheck_route = validate_reply_precheck(
            task_dir, precheck, precheck_path, amendment_path, amendment,
            round_id, round_state, hashes, errors,
        )
        precheck_valid = len(errors) == precheck_error_count
        if status == "reply_prechecked" and not round_state.get("selected_reply_review"):
            require(not round_state.get("selected_reply"), f"{label}: precheck checkpoint cannot select Markdown", errors)
            precheck_checkpoint = True
    else:
        require(status != "reply_prechecked", f"{label}: reply_prechecked status requires selected_reply_precheck", errors)
        require(
            not round_state.get("selected_reply_review"),
            f"{label}: final reply-review requires selected_reply_precheck",
            errors,
        )
    needs_recheck = (
        precheck_route in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}
        if precheck_route is not None else material == "material"
    )
    task_info, task_info_path = validate_material_task_info(
        task_dir, round_id, round_state, amendment, errors,
        required=(
            material == "material"
            if precheck_route is None
            else needs_recheck and recheck_state_started
        ),
    )
    if precheck_route == "full_review_required":
        require(status == "awaiting_full_review", f"{label}: full-review precheck must await full review", errors)
        require(not round_state.get("selected_reply_review") and not round_state.get("selected_reply"), f"{label}: full-review precheck cannot select final reply work", errors)
        for candidate in OUTPUT_NAMES:
            require(not (task_dir / expected_output(round_id, candidate)).exists(), f"{label}: full-review precheck cannot generate Markdown", errors)
        return
    selected_fulltexts = selected_fetch_fulltexts(task_dir, state, errors)
    has_recheck = isinstance(round_state.get("selected_evidence_recheck"), dict)
    recheck_valid, recheck_evidence = (
        validate_evidence_recheck(task_dir, state, round_id, round_state, amendment, task_info_path, task_info, errors)
        if has_recheck else (False, set())
    )
    if needs_recheck and round_state.get("selected_reply_review"):
        require(has_recheck and recheck_valid, f"{label}: final reply-review requires selected_evidence_recheck", errors)
    if has_recheck:
        pointer = round_state.get("selected_evidence_recheck")
        if precheck_route in {"reuse_feature_compare_rerun_judge", "rerun_feature_compare_judge"}:
            expected_mode = (
                "judge_only" if precheck_route == "reuse_feature_compare_rerun_judge" else "full"
            )
            require(pointer.get("mode", "full") == expected_mode, f"{label}: recheck mode must match precheck route", errors)
        existing_doc_ids = pointer.get("existing_doc_ids") if isinstance(pointer, dict) else None
        selected_prior_art = selected_reply_prior_art_doc_ids(
            task_dir, state, round_id, round_state, errors
        )
        recheck_doc_ids = {item for item in existing_doc_ids if isinstance(item, str)} if isinstance(existing_doc_ids, list) else set()
        require(
            recheck_doc_ids <= selected_prior_art,
            f"{label}: recheck existing_doc_ids must be pre-existing selected literature",
            errors,
        )
        allowed_doc_ids = recheck_doc_ids & selected_prior_art
    else:
        allowed_doc_ids = selected_reply_prior_art_doc_ids(
            task_dir, state, round_id, round_state, errors
        )
    evidence_payloads: dict[str, dict] = {}
    evidence_owner_paths: set[str] = set()
    selected_evidence = selected_evidence_files(
        task_dir,
        state,
        errors,
        round_id=round_id,
        allowed_doc_ids=allowed_doc_ids,
        selected_fulltexts=selected_fulltexts,
        payloads=evidence_payloads,
        owner_paths=evidence_owner_paths,
        require_root_snapshots=has_recheck,
        include_root=not (precheck_valid and precheck_route == "rerun_feature_compare_judge"),
        frozen_history=frozen_history,
    )
    if precheck_checkpoint:
        return
    evidence_paths = selected_evidence | recheck_evidence
    evidence_hashes = selected_evidence_hashes(
        task_dir, state, evidence_paths, errors, round_id=round_id
    )
    evidence_registry = (
        build_evidence_registry(
            task_dir,
            evidence_hashes,
            [
                item.get("basis_id")
                for item in (precheck_result.get("points", []) if isinstance(precheck_result, dict) else [])
                if isinstance(item, dict) and valid_basis_id(item.get("basis_id"))
            ],
            errors,
            payloads=evidence_payloads,
            trusted_owner_paths=evidence_owner_paths,
        )
        if precheck_result is not None and precheck_route != "reuse_existing_chain"
        else None
    )
    review, review_path = selected_json(task_dir, state, round_state, "selected_reply_review", "reply-review", notice_round, errors)
    if review is None or review_path is None:
        return
    outcome = validate_reply_review(
        task_dir, review, review_path, amendment_path, amendment, round_id, round_state, hashes,
        selected_fulltexts, allowed_doc_ids, selected_evidence, recheck_valid, recheck_evidence, errors,
        precheck_route=precheck_route, precheck=precheck_result,
        evidence_registry=evidence_registry,
    )
    if outcome != "unassessable" and reply_semantics_required(state, round_id, round_state):
        final_judge = validate_final_judge_consistency(task_dir, state, round_id, round_state, review, errors)
        if isinstance(final_judge, dict):
            review = {**review, "_selected_judge_legal_projection": derive_reply_legal_projection(final_judge), "_selected_judge_legal_conclusions": final_judge}
    if outcome is None:
        return
    if gate == "draft_only":
        require(outcome == "mixed", f"{label}: draft_only amendment gate permits only mixed draft", errors)
    if status == "reply_reviewed":
        require(not round_state.get("selected_reply"), f"{label}: reply-review checkpoint cannot select Markdown", errors)
        validate_pending_reply_output(task_dir, state, round_id, round_state, amendment, review, outcome, errors)
        return
    if outcome == "unassessable":
        require(status == "awaiting_full_review", f"{label}: unassessable outcome must await full review", errors)
        for candidate in OUTPUT_NAMES:
            require(not (task_dir / expected_output(round_id, candidate)).exists(), f"{label}: unassessable outcome cannot generate Markdown", errors)
    elif outcome == "mixed":
        require(status == "drafted", f"{label}: mixed outcome must remain drafted", errors)
    else:
        require(status == "completed", f"{label}: {outcome} outcome must be completed", errors)
    validate_reply_output(task_dir, state, round_id, round_state, amendment, review, outcome, errors)


def validate_reply_task_bindings(task_dir: Path, state: dict, rounds: dict, errors: list[str]) -> None:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict):
            continue
        agent = task.get("agent")
        # Proactive amendment review is an independent pre-review stage.  It
        # intentionally has no oa_NN reply-round namespace, so the reply
        # validator must leave its task history to the proactive contract.
        if (
            agent == "amendment-review"
            and task.get("mode") == "proactive_amendment"
        ):
            continue
        round_id: str | None = None
        expected_agent: str | None = None
        match = re.fullmatch(r"(amendment-review|reply-review-precheck|reply-review|reply):oa_(\d{2})", task_key)
        if match:
            expected_agent, number = match.groups()
            if expected_agent == "reply-review-precheck":
                expected_agent = "reply-review"
            round_id = f"oa_{number}_reply"
        else:
            recheck = RECHECK_TASK_RE.fullmatch(task_key)
            if recheck:
                kind, number, doc_id = recheck.groups()
                expected_agent = kind
                round_id = f"oa_{number}_reply"
                if (kind == "compare") != bool(doc_id):
                    errors.append(f"workflow_state reply recheck task {task_key!r} has invalid namespace")
                try:
                    doc_id_fs = recheck_task_key_fs(doc_id) if doc_id else None
                except ValueError:
                    doc_id_fs = None
                    errors.append(f"workflow_state reply recheck task {task_key!r} has an invalid document id")
                expected_prefix = (
                    f"attempts/reply_{kind}_oa_{number}_{doc_id_fs}/" if kind == "compare" and doc_id_fs
                    else f"attempts/reply_{kind}_oa_{number}/"
                )
                for attempt in task.get("attempts", []) if isinstance(task.get("attempts"), list) else []:
                    if isinstance(attempt, dict):
                        expected_attempt_dir = expected_prefix + str(attempt.get("attempt_id", ""))
                        require(
                            attempt.get("attempt_dir") == expected_attempt_dir,
                            f"workflow_state reply recheck task {task_key!r} attempt_dir is not round-scoped",
                            errors,
                        )
            else:
                case = CASE_TASK_RE.fullmatch(task_key)
                if case:
                    number, role = case.groups()
                    expected_agent = "fetch"
                    round_id = f"oa_{number}_reply"
                    expected_prefix = f"attempts/case_document_oa_{number}_{role}/"
                    for attempt in task.get("attempts", []) if isinstance(task.get("attempts"), list) else []:
                        if isinstance(attempt, dict):
                            expected_attempt_dir = expected_prefix + str(attempt.get("attempt_id", ""))
                            require(
                                attempt.get("attempt_dir") == expected_attempt_dir,
                                f"workflow_state case document {task_key!r} attempt_dir is not round-scoped",
                                errors,
                            )
                elif agent == "fetch":
                    for attempt in task.get("attempts", []) if isinstance(task.get("attempts"), list) else []:
                        if not isinstance(attempt, dict) or attempt.get("status") not in {"completed", "late_completed"}:
                            continue
                        result_path = resolve_under(task_dir, attempt.get("output_file"), f"workflow_state fetch {task_key!r}", errors)
                        result = load_json(result_path, errors, str(result_path)) if result_path is not None and result_path.is_file() else None
                        if isinstance(result, dict) and result.get("mode") == "case_document":
                            errors.append(f"workflow_state case_document task {task_key!r} is not round-bound")
        if round_id is None:
            if agent in {"amendment-review", "reply-review", "reply"} or task_key.startswith(("reply-", "case-document")):
                errors.append(f"workflow_state reply task {task_key!r} has invalid or unbound namespace")
            continue
        require(round_id in rounds, f"workflow_state reply task {task_key!r} has no reply_round binding", errors)
        require(agent == expected_agent, f"workflow_state reply task {task_key!r} agent mismatch", errors)
        require(task.get("reply_round_id") == round_id, f"workflow_state reply task {task_key!r} is not bound to {round_id}", errors)
        if agent in {"amendment-review", "reply-review", "reply"} and task.get("status") == "completed" and not task.get("selected_attempt"):
            errors.append(f"workflow_state reply task {task_key!r} status=completed must have selected_attempt")


def validate_case_documents_stay_outside_prior_art(state: dict, errors: list[str]) -> None:
    documents = state.get("documents")
    if not isinstance(documents, dict):
        return

    def visit(value: object) -> None:
        if isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif is_case_document_path(value):
            errors.append("workflow_state documents must not point to a case_document attempt")

    for doc_id, record in documents.items():
        serialized = json.dumps(record, ensure_ascii=False) if isinstance(record, (dict, list)) else str(record)
        require(
            not str(doc_id).startswith("case-document:") and "case-document:" not in serialized,
            f"workflow_state documents[{doc_id!r}] must not contain a case_document task",
            errors,
        )
        visit(record)


def validate_attempt_identities(state: dict, errors: list[str]) -> None:
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    for task_key, task in tasks.items():
        if not isinstance(task_key, str) or not isinstance(task, dict):
            continue
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            continue
        seen: set[object] = set()
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            attempt_id = attempt.get("attempt_id")
            if not isinstance(attempt_id, str):
                errors.append(f"workflow_state task {task_key!r}: attempt_id must be a string")
                continue
            if attempt_id in seen:
                errors.append(f"workflow_state task {task_key!r}: attempt identity is duplicated")
            else:
                seen.add(attempt_id)


def validate_reply_rounds(task_dir: Path, state: dict, errors: list[str]) -> None:
    task_dir = task_dir.resolve()
    rounds = state.get("reply_rounds")
    validate_attempt_identities(state, errors)
    if rounds is None:
        validate_reply_task_bindings(task_dir, state, {}, errors)
        validate_case_documents_stay_outside_prior_art(state, errors)
        return
    require(isinstance(rounds, dict), f"{task_dir}/workflow_state.json: reply_rounds must be an object", errors)
    if not isinstance(rounds, dict):
        validate_reply_task_bindings(task_dir, state, {}, errors)
        validate_case_documents_stay_outside_prior_art(state, errors)
        return
    validate_reply_task_bindings(task_dir, state, rounds, errors)
    validate_case_documents_stay_outside_prior_art(state, errors)
    for round_id, round_state in rounds.items():
        if not isinstance(round_id, str):
            errors.append(f"{task_dir}/workflow_state.json: reply round id must be a string")
            continue
        try:
            validate_round(task_dir, state, round_id, round_state, errors)
        except Exception:
            errors.append(f"{task_dir}/workflow_state.json: reply round {round_id!r} is malformed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True, type=Path)
    args = parser.parse_args()
    task_dir = args.task.resolve()
    errors: list[str] = []
    state = load_json(task_dir / "workflow_state.json", errors, str(task_dir / "workflow_state.json"))
    if state is not None:
        validate_reply_rounds(task_dir, state, errors)
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        return 1
    print("reply round: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
