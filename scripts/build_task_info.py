#!/usr/bin/env python3
"""Build canonical task_info.json from the selected target Fetch artifact."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path


_STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "task_info_state_updater", Path(__file__).with_name("update_workflow_state.py")
)
assert _STATE_UPDATER_SPEC and _STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(_STATE_UPDATER_SPEC)
_STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)


CLAIM_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*)?\s*(?:(?:claim|权利要求)\s*)?"
    r"(\d{1,3})\s*[.．、:：)\]]\s*(?:\*\*)?\s*(.*)$",
    re.IGNORECASE,
)
CLAIMS_HEADING_RE = re.compile(r"^#{1,6}\s*(?:claims?|权利要求(?:书)?)\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^#{1,6}\s+\S")
CLAIM_LIKE_RE = re.compile(
    r"(?:一种|根据\s*权利要求|其特征在于|所述)|"
    r"(?:method|apparatus|device|system|medium|claim)",
    re.IGNORECASE,
)
DATE_RE = re.compile(r"^\d{8}$")
APPLICANT_TYPES = {"university", "research_institute", "enterprise", "individual", "unknown"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PROACTIVE_MANIFEST_RE = re.compile(r"^proactive_amendments/input_manifests/([0-9a-f]{64})\.json$")
PROACTIVE_INPUT_RE = re.compile(
    r"^proactive_amendments/inputs/(public_text|amended_claims)/([0-9a-f]{64})(\.[a-z0-9]{1,10})$"
)
CANONICAL_TARGET_TASK_KEY = "target_patent"
LEGACY_TARGET_TASK_KEY = "fetch:target"
DOWNSTREAM_AGENTS = {"feature", "search", "screen", "paper", "pscreen", "compare", "judge", "report"}
PROACTIVE_MODES = {"proactive_amendment"}


def normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).split())


def _claims_bounds(lines: list[str]) -> tuple[int, int]:
    def section_heading(line: str) -> bool:
        stripped = line.strip()
        return bool(HEADING_RE.match(stripped) and not CLAIM_RE.match(stripped))

    for index, line in enumerate(lines):
        if CLAIMS_HEADING_RE.fullmatch(line.strip()):
            end = next(
                (cursor for cursor in range(index + 1, len(lines)) if section_heading(lines[cursor])),
                len(lines),
            )
            return index + 1, end

    start = next(
        (
            index for index, line in enumerate(lines)
            if (match := CLAIM_RE.match(line)) and match.group(1) == "1" and CLAIM_LIKE_RE.search(match.group(2))
        ),
        None,
    )
    if start is None:
        raise ValueError("complete claims block not found")
    end = next(
        (index for index in range(start + 1, len(lines)) if section_heading(lines[index])),
        len(lines),
    )
    return start, end


def extract_claims(text: str, expected_claim_count: int | None = None) -> list[dict]:
    lines = text.splitlines()
    start, end = _claims_bounds(lines)
    claims: list[tuple[int, str]] = []
    number: int | None = None
    body: list[str] = []

    def finish() -> None:
        if number is not None:
            claim_text = normalize_text(" ".join(body))
            if claim_text:
                claims.append((number, claim_text))

    for line in lines[start:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("<div") or stripped.startswith("!["):
            continue
        match = CLAIM_RE.match(line)
        candidate = int(match.group(1)) if match else None
        expected = 1 if number is None else number + 1
        if match and candidate == expected:
            finish()
            number = candidate
            body = [match.group(2)]
        elif match and candidate is not None and candidate > expected:
            # Some OCR/PDF text has numbered paragraphs after the claims block.
            if expected_claim_count is not None and number == expected_claim_count:
                break
            raise ValueError(f"non-contiguous claim marker: expected {expected}, got {candidate}")
        elif number is not None:
            body.append(stripped)
    finish()

    numbers = [item[0] for item in claims]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise ValueError(f"claims must be a contiguous sequence from 1, got {numbers}")
    if expected_claim_count is not None and len(numbers) != expected_claim_count:
        raise ValueError(
            f"claims count does not match source metadata: expected {expected_claim_count}, got {len(numbers)}"
        )
    return [
        {
            "claim_number": claim_number,
            "type": "dependent" if dependencies(text, claim_number) else "independent",
            "category": claim_category(text),
            "text": text,
            "depends_on": dependencies(text, claim_number),
        }
        for claim_number, text in claims
    ]


def claims_source_metadata(
    text: str,
    claims: list[dict],
    fulltext_file: str,
    fulltext_sha256: str,
    *,
    expected_claim_count: int | None = None,
) -> dict:
    """Return deterministic evidence for the exact claims section parsed."""
    lines = text.splitlines()
    start, end = _claims_bounds(lines)
    metadata = {
        "fulltext_file": fulltext_file,
        "fulltext_sha256": fulltext_sha256,
        "fulltext_char_count": len(text),
        "section_start_line": start + 1,
        "section_end_line": end,
        "section_boundary": "heading" if end < len(lines) else "eof",
        "claim_count": len(claims),
        "claim_numbers": [claim.get("claim_number") for claim in claims],
        "extraction": "numbered_claim_markers_v1",
    }
    if expected_claim_count is not None:
        metadata["source_claim_count"] = expected_claim_count
    return metadata


def dependencies(claim: str, claim_number: int) -> list[int]:
    prefix = claim[:160]
    match = re.search(r"权利要求\s*([0-9、,，或和至到\-–\s]+)", prefix)
    if match is None:
        match = re.search(r"\bclaims?\s+([0-9,\s\-–orandto]+)", prefix, re.IGNORECASE)
    if match is None:
        return []
    numbers: list[int] = []
    for start, end in re.findall(r"(\d+)(?:\s*[-至到–]\s*(\d+))?", match.group(1)):
        first = int(start)
        last = int(end) if end else first
        numbers.extend(range(first, last + 1))
    return sorted(number for number in set(numbers) if 0 < number < claim_number)


def claim_category(claim: str) -> str:
    value = claim.lower()
    if "存储介质" in claim or "computer-readable" in value or "storage medium" in value:
        return "storage_medium"
    if "系统" in claim or re.search(r"\bsystem\b", value):
        return "system"
    if "装置" in claim or "设备" in claim or re.search(r"\b(?:apparatus|device)\b", value):
        return "apparatus"
    if "方法" in claim or re.search(r"\bmethod\b", value):
        return "method"
    return "other"


def _safe_file(root: Path, relative: object, label: str) -> Path:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError(f"{label} must be a task-relative path")
    lexical = root / relative
    current = root
    for component in Path(relative).parts:
        current /= component
        if current.is_symlink():
            raise ValueError(f"{label} contains an untrusted symlink")
    path = lexical.resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes workspace_root") from exc
    if not path.is_file():
        raise ValueError(f"{label} is missing")
    return path


def _load_json(path: Path, label: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is unreadable: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def _target_files(root: Path) -> tuple[dict, Path, str, str, dict]:
    state = _load_json(root / "workflow_state.json", "workflow_state.json")
    target = state.get("target_patent")
    if not isinstance(target, dict):
        raise ValueError("workflow_state.target_patent is missing")
    result_rel = target.get("selected_result_file") or target.get("result_file")
    fulltext_rel = target.get("selected_fulltext_file") or target.get("fulltext_file")
    result_path = _safe_file(root, result_rel, "selected target result")
    fulltext_path = _safe_file(root, fulltext_rel, "selected target fulltext")
    result = _load_json(result_path, "selected target result")
    declared_key = target.get("task_key")
    if declared_key is not None and declared_key not in {CANONICAL_TARGET_TASK_KEY, LEGACY_TARGET_TASK_KEY}:
        raise ValueError("workflow_state.target_patent.task_key is invalid")
    accepted_keys = {declared_key} if declared_key else {CANONICAL_TARGET_TASK_KEY, LEGACY_TARGET_TASK_KEY}
    if result.get("task_key") not in accepted_keys or result.get("mode") != "target_patent" or result.get("status") != "success":
        raise ValueError("selected target result is not a successful target Fetch")
    if result.get("attempt_id") != target.get("selected_f_attempt"):
        raise ValueError("selected target attempt mismatch")
    if result.get("file_path") != fulltext_rel:
        raise ValueError("selected target fulltext pointer mismatch")
    return result, fulltext_path, str(result_rel), str(fulltext_rel), state


def _selected_proactive_claims(
    root: Path,
    state: dict,
) -> tuple[dict, Path, str, str, list[dict]]:
    """Load the selected amended-claims artifact without consulting publication claims.

    The ordinary target Fetch artifact remains the source of bibliographic and
    description data.  This helper is the only active-mode path that can
    populate ``task_info.claims``.
    """
    basis = state.get("review_basis")
    if not isinstance(basis, dict) or basis.get("mode") not in PROACTIVE_MODES:
        raise ValueError("workflow_state.review_basis.mode must be proactive_amendment")
    selected = basis.get("selected_amended_claims")
    if not isinstance(selected, dict):
        raise ValueError("workflow_state.review_basis.selected_amended_claims is required")
    for field in (
        "task_key", "selected_attempt", "result_file", "result_sha256",
        "fulltext_file", "fulltext_sha256",
    ):
        if not isinstance(selected.get(field), str) or not selected[field].strip():
            raise ValueError(f"selected_amended_claims.{field} is required")
    if not SHA256_RE.fullmatch(selected["result_sha256"]) or not SHA256_RE.fullmatch(selected["fulltext_sha256"]):
        raise ValueError("selected_amended_claims result/fulltext SHA-256 is invalid")
    tasks = state.get("tasks")
    claims_task = tasks.get(selected["task_key"]) if isinstance(tasks, dict) else None
    if (
        selected["task_key"] != "proactive_amended_claims"
        or not isinstance(claims_task, dict)
        or claims_task.get("agent") != "fetch"
        or claims_task.get("selected_attempt") != selected["selected_attempt"]
        or claims_task.get("status") != "completed"
    ):
        raise ValueError("selected_amended_claims must bind one completed fetch task")
    claim_attempts = claims_task.get("attempts")
    claim_attempt = next(
        (item for item in claim_attempts if isinstance(item, dict) and item.get("attempt_id") == selected["selected_attempt"]),
        None,
    ) if isinstance(claim_attempts, list) else None
    if not isinstance(claim_attempt, dict) or claim_attempt.get("status") not in {"completed", "late_completed"}:
        raise ValueError("selected_amended_claims attempt is not completed")
    if (
        claim_attempt.get("output_file") != selected["result_file"]
        or claim_attempt.get("result_sha256") != selected["result_sha256"]
    ):
        raise ValueError("selected_amended_claims pointer does not match task attempt")
    expected_attempt_dir = f"attempts/proactive_amended_claims/{selected['selected_attempt']}"
    if claim_attempt.get("attempt_dir") != expected_attempt_dir:
        raise ValueError("selected amended claims attempt_dir is outside its immutable namespace")
    if selected["result_file"] != f"{expected_attempt_dir}/result.json" or selected["fulltext_file"] != f"{expected_attempt_dir}/normalized.md":
        raise ValueError("selected amended claims outputs must stay in the proactive attempt namespace")
    if claim_attempt.get("input_files") != [
        state.get("review_basis", {}).get("amended_claims", {}).get("path")
    ]:
        raise ValueError("selected amended claims attempt must consume only the manifest amended_claims input")
    result_path = _safe_file(root, selected["result_file"], "selected amended claims result")
    fulltext_path = _safe_file(root, selected["fulltext_file"], "selected amended claims fulltext")
    result = _load_json(result_path, "selected amended claims result")
    if hashlib.sha256(result_path.read_bytes()).hexdigest() != selected["result_sha256"]:
        raise ValueError("selected amended claims result SHA-256 mismatch")
    if result.get("mode") != "proactive_amended_claims":
        raise ValueError("selected amended claims result mode is invalid")
    if result.get("status") != "success" or result.get("task_key") != selected["task_key"]:
        raise ValueError("selected amended claims result is not a successful local Fetch")
    if result.get("attempt_id") != selected["selected_attempt"]:
        raise ValueError("selected amended claims attempt mismatch")
    if result.get("file_path") != selected["fulltext_file"]:
        raise ValueError("selected amended claims fulltext pointer mismatch")
    fulltext_raw = fulltext_path.read_bytes()
    fulltext_sha256 = hashlib.sha256(fulltext_raw).hexdigest()
    if fulltext_sha256 != selected["fulltext_sha256"]:
        raise ValueError("selected amended claims fulltext SHA-256 mismatch")
    text = fulltext_raw.decode("utf-8")
    if result.get("char_count") != len(text):
        raise ValueError("selected amended claims fulltext char_count mismatch")
    declared_count = result.get("claims_count")
    if type(declared_count) is not int or declared_count <= 0:
        raise ValueError("selected amended claims claims_count is required")
    claims = extract_claims(text, expected_claim_count=declared_count)
    section = result.get("claims_section")
    if (
        not isinstance(section, dict)
        or section.get("status") != "complete"
        or section.get("source") not in {"selected_amended_claims", "selected_fulltext"}
        or section.get("claim_count") != declared_count
        or section.get("claim_numbers") != list(range(1, declared_count + 1))
        or section.get("section_boundary") not in {"heading", "eof"}
    ):
        raise ValueError("selected amended claims section is incomplete")
    source_copy = result.get("source_copy_path")
    source_sha256 = result.get("source_copy_sha256")
    source_match = PROACTIVE_INPUT_RE.fullmatch(source_copy) if isinstance(source_copy, str) else None
    if source_match is None or source_match.group(1) != "amended_claims":
        raise ValueError("selected amended claims source is not the staged amended-claims input")
    if not isinstance(source_sha256, str) or SHA256_RE.fullmatch(source_sha256) is None or source_match.group(2) != source_sha256:
        raise ValueError("selected amended claims source SHA-256 is invalid")
    source_path = _safe_file(root, source_copy, "selected amended claims source")
    if hashlib.sha256(source_path.read_bytes()).hexdigest() != source_sha256:
        raise ValueError("selected amended claims source SHA-256 mismatch")
    return result, fulltext_path, selected["result_file"], selected["fulltext_file"], claims


def _proactive_manifest_sources(root: Path, basis: dict) -> dict[str, dict]:
    manifest_rel = basis.get("input_manifest_file")
    manifest_sha = basis.get("input_manifest_sha256")
    manifest_match = PROACTIVE_MANIFEST_RE.fullmatch(manifest_rel) if isinstance(manifest_rel, str) else None
    if manifest_match is None:
        raise ValueError("proactive input manifest path must be content-addressed")
    manifest_path = _safe_file(root, manifest_rel, "proactive input manifest")
    if not isinstance(manifest_sha, str) or SHA256_RE.fullmatch(manifest_sha) is None:
        raise ValueError("proactive input manifest SHA-256 is required")
    if manifest_match.group(1) != manifest_sha:
        raise ValueError("proactive input manifest filename hash does not match input_manifest_sha256")
    if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != manifest_sha:
        raise ValueError("proactive input manifest SHA-256 mismatch")
    manifest = _load_json(manifest_path, "proactive input manifest")
    if manifest.get("mode") not in PROACTIVE_MODES or manifest.get("schema_version") != 1:
        raise ValueError("proactive input manifest is invalid")
    normalize_identity = lambda value: re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""
    if manifest.get("application_number") is None and manifest.get("publication_number") is None:
        raise ValueError("proactive input manifest must bind an application or publication identity")
    if basis.get("application_number") is None and basis.get("publication_number") is None:
        raise ValueError("proactive review_basis must carry the manifest identity")
    if manifest.get("application_number") is not None and re.fullmatch(r"[A-Z0-9]{1,32}", normalize_identity(manifest.get("application_number")).removeprefix("CN")) is None:
        raise ValueError("proactive input manifest application_number is invalid")
    if manifest.get("publication_number") is not None and re.fullmatch(r"CN\d+A", normalize_identity(manifest.get("publication_number"))) is None:
        raise ValueError("proactive input manifest publication_number is invalid")
    for field in ("application_number", "publication_number"):
        if basis.get(field) is not None and normalize_identity(manifest.get(field)) != normalize_identity(basis.get(field)):
            raise ValueError(f"proactive manifest {field} does not match workflow state")
    entries = manifest.get("inputs")
    if not isinstance(entries, list):
        raise ValueError("proactive input manifest inputs are invalid")
    by_role = {
        entry.get("role"): entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("role"), str)
    }
    if set(by_role) != {"public_text", "amended_claims"}:
        raise ValueError("proactive input manifest must contain public_text and amended_claims")
    for role, entry in by_role.items():
        copy_path = entry.get("copy_path")
        copy_sha = entry.get("copy_sha256")
        if not isinstance(copy_path, str) or not isinstance(copy_sha, str) or SHA256_RE.fullmatch(copy_sha) is None:
            raise ValueError(f"proactive manifest {role} pointer is invalid")
        copy_match = PROACTIVE_INPUT_RE.fullmatch(copy_path)
        if copy_match is None or copy_match.group(1) != role or copy_match.group(2) != copy_sha:
            raise ValueError(f"proactive manifest {role} copy path/hash is invalid")
        copy_file = _safe_file(root, copy_path, f"proactive manifest {role} copy")
        copy_bytes = copy_file.read_bytes()
        if hashlib.sha256(copy_bytes).hexdigest() != copy_sha:
            raise ValueError(f"proactive manifest {role} copy SHA-256 mismatch")
        is_pdf = copy_bytes[:5] == b"%PDF-"
        if copy_file.suffix.casefold() == ".pdf" and not is_pdf:
            raise ValueError(f"proactive manifest {role} copy is not a PDF")
        expected_media = "application/pdf" if is_pdf else "text/plain"
        if role == "public_text":
            if not is_pdf:
                raise ValueError("proactive manifest public_text copy must be a PDF because target Fetch uses local_public_pdf")
            expected_media = "application/pdf"
        allowed_source_kinds = {"user_file"}
        if role == "public_text":
            # A proactive pair may explicitly reuse the PDF from an already
            # selected target Fetch.  The coordinator must still run a fresh
            # local target attempt against the manifest copy before this
            # binding can pass.
            allowed_source_kinds.add("selected_target_fetch")
        if entry.get("media_type") != expected_media or entry.get("source_kind") not in allowed_source_kinds:
            raise ValueError(f"proactive manifest {role} metadata is invalid")
        declared = basis.get(role)
        expected = {"path": copy_path, "sha256": copy_sha}
        if declared != expected:
            raise ValueError(f"proactive review_basis.{role} does not match the input manifest")
    return by_role


def _assert_proactive_public_binding(
    root: Path,
    state: dict,
    target_result: dict,
    public_entry: dict,
) -> None:
    """Ensure the supplied publication text is the selected target Fetch input."""
    copy_path = public_entry.get("copy_path")
    copy_sha256 = public_entry.get("copy_sha256")
    attempts = target_result.get("attempts")
    successful_local_public = [
        attempt for attempt in attempts if isinstance(attempt, dict)
        and attempt.get("source") == "local_public_pdf"
        and attempt.get("status") == "success"
    ] if isinstance(attempts, list) else []
    matches = [
        attempt for attempt in attempts if isinstance(attempt, dict)
        and attempt.get("source") == "local_public_pdf"
        and attempt.get("status") == "success"
        and attempt.get("source_copy_path") == copy_path
        and attempt.get("source_copy_sha256") == copy_sha256
    ] if isinstance(attempts, list) else []
    if len(matches) != 1 or len(successful_local_public) != 1 or target_result.get("method") != "public_pdf":
        raise ValueError("selected target Fetch is not bound to the manifest public_text input")
    target = state.get("target_patent")
    if not isinstance(target, dict):
        raise ValueError("selected target Fetch state is missing")
    task_key = target.get("task_key") or target_result.get("task_key")
    selected_attempt = target.get("selected_f_attempt")
    selected_result_file = target.get("selected_result_file") or target.get("result_file")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    state_attempts = task.get("attempts") if isinstance(task, dict) else None
    selected = next(
        (attempt for attempt in state_attempts if isinstance(attempt, dict) and attempt.get("attempt_id") == selected_attempt),
        None,
    ) if isinstance(state_attempts, list) else None
    input_files = selected.get("input_files") if isinstance(selected, dict) else None
    if (
        not isinstance(task, dict)
        or task.get("status") != "completed"
        or task.get("selected_attempt") != selected_attempt
        or not isinstance(selected, dict)
        or selected.get("status") not in {"completed", "late_completed"}
        or selected.get("output_file") != selected_result_file
        or input_files != [copy_path]
    ):
        raise ValueError("selected target Fetch attempt must consume manifest public_text exactly once")


def _valid_date(value: object) -> str | None:
    return value if isinstance(value, str) and DATE_RE.fullmatch(value) else None


def _normalize_application_identity(value: object) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]", "", value).upper() if isinstance(value, str) else ""
    if normalized.startswith("CN"):
        normalized = normalized[2:]
    # Google Patents may render a CN application as CN<application>A.  The
    # trailing A is the publication suffix, not part of the application token.
    if normalized.endswith("A") and normalized[:-1].isdigit():
        normalized = normalized[:-1]
    return normalized


def _safe_support_path(root: Path, value: object) -> Path | None:
    """Resolve a support pointer path without allowing traversal or aliases."""
    if not isinstance(value, str) or not value or "\\" in value:
        return None
    parts = value.split("/")
    if not parts or any(not part or part in {".", ".."} for part in parts):
        return None
    path = (root / value).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return None
    return path


def _ignorable_review_support_fetch(
    root: Path, state: dict, task_key: object, task: object
) -> bool:
    """Whether a selected support-only Fetch is irrelevant to claims basis."""
    if not isinstance(task, dict) or task.get("agent") != "fetch":
        return False
    support_documents = state.get("review_support_documents")
    if not isinstance(support_documents, dict):
        return False
    pointers = [
        (support_doc_id, pointer)
        for support_doc_id, pointer in support_documents.items()
        if isinstance(pointer, dict) and pointer.get("task_key") == task_key
    ]
    if len(pointers) != 1:
        return False
    support_doc_id, pointer = pointers[0]
    if (
        not isinstance(support_doc_id, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", support_doc_id) is None
        or task_key != f"fetch_support_{support_doc_id}"
        or pointer.get("classification") != "review_support"
        or not isinstance(pointer.get("title"), str)
        or not pointer["title"].strip()
    ):
        return False
    required_pointer_fields = {
        "selected_attempt", "result_file", "result_sha256",
        "fulltext_file", "fulltext_sha256",
    }
    if not required_pointer_fields <= set(pointer):
        return False
    selected = pointer.get("selected_attempt")
    if (
        task.get("status") != "completed"
        or task.get("selected_attempt") != selected
        or not isinstance(selected, str)
    ):
        return False
    attempts = task.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return False
    selected_attempts = [
        attempt for attempt in attempts
        if isinstance(attempt, dict) and attempt.get("attempt_id") == selected
    ]
    if len(selected_attempts) != 1:
        return False
    selected_attempt = selected_attempts[0]
    if selected_attempt.get("status") not in {"completed", "late_completed"}:
        return False
    if any(
        not isinstance(attempt, dict)
        or attempt.get("status") not in {"completed", "late_completed", "failed", "interrupted", "superseded"}
        for attempt in attempts
    ):
        return False
    result_file = pointer.get("result_file")
    fulltext_file = pointer.get("fulltext_file")
    if selected_attempt.get("output_file") != result_file:
        return False
    attempt_dir = _safe_support_path(root, selected_attempt.get("attempt_dir"))
    result_path = _safe_support_path(root, result_file)
    fulltext_path = _safe_support_path(root, fulltext_file)
    if (
        attempt_dir is None
        or result_path is None
        or fulltext_path is None
        or not attempt_dir.is_dir()
        or not result_path.is_file()
        or not fulltext_path.is_file()
    ):
        return False
    try:
        result_path.relative_to(attempt_dir)
        fulltext_path.relative_to(attempt_dir)
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if (
        not isinstance(result, dict)
        or result.get("task_key") != task_key
        or result.get("attempt_id") != selected
        or result.get("mode") != "review_support_document"
        or result.get("status") != "success"
        or result.get("support_doc_id") != support_doc_id
        or result.get("title") != pointer.get("title")
        or result.get("classification") != "review_support"
        or result.get("file_path") != fulltext_file
        or fulltext_path.suffix.casefold() != ".md"
        or not isinstance(selected_attempt.get("artifact_files"), list)
        or selected_attempt["artifact_files"].count(fulltext_file) != 1
    ):
        return False
    result_hash = hashlib.sha256(result_path.read_bytes()).hexdigest()
    fulltext_hash = hashlib.sha256(fulltext_path.read_bytes()).hexdigest()
    if pointer.get("result_sha256") != result_hash or pointer.get("fulltext_sha256") != fulltext_hash:
        return False
    if not SHA256_RE.fullmatch(result_hash) or not SHA256_RE.fullmatch(fulltext_hash):
        return False
    registered_hash = selected_attempt.get("result_sha256")
    return registered_hash is None or registered_hash == result_hash


def _downstream_started(
    state: dict,
    *,
    root: Path | None = None,
    ignore_superseded_feature_history: bool = False,
) -> bool:
    """Return whether changing the canonical task info would be unsafe.

    A Feature result is tied byte-for-byte to ``task_info.json``.  The only
    migration exceptions are an unselected Feature history with at least one
    explicitly superseded attempt and no active/completed attempt, plus
    selected, state-bound review-support Fetch history that does not consume
    claims.  Failed and interrupted attempts may remain as immutable terminal
    history; running, completed, late-completed, or selected Feature attempts
    remain a hard stop.
    """

    def superseded_feature_history(task_key: object, task: object) -> bool:
        if not ignore_superseded_feature_history or not isinstance(task, dict):
            return False
        # The selected amended-claims Fetch is the validated input needed to
        # rebuild task_info; it is not downstream work bound to the old claims.
        if root is not None and _ignorable_review_support_fetch(root, state, task_key, task):
            return True
        if (
            task_key == "proactive_amended_claims"
            and task.get("agent") == "fetch"
            and task.get("mode") == "proactive_amended_claims"
            and task.get("selected_attempt") is not None
        ):
            return True
        if task.get("agent") != "feature" or task.get("selected_attempt") is not None:
            return False
        attempts = task.get("attempts")
        return (
            isinstance(attempts, list)
            and bool(attempts)
            and any(isinstance(attempt, dict) and attempt.get("status") == "superseded" for attempt in attempts)
            and all(
                isinstance(attempt, dict)
                and attempt.get("status") in {"failed", "interrupted", "superseded"}
                for attempt in attempts
            )
        )

    tasks = state.get("tasks")
    return isinstance(tasks, dict) and any(
        isinstance(task, dict)
        and (
            task.get("agent") in DOWNSTREAM_AGENTS
            or (task.get("agent") == "fetch" and task_key not in {CANONICAL_TARGET_TASK_KEY, LEGACY_TARGET_TASK_KEY})
        )
        and isinstance(task.get("attempts"), list)
        and bool(task["attempts"])
        and not superseded_feature_history(task_key, task)
        for task_key, task in tasks.items()
    )


def _sync_cutoff_mirror(root: Path, state: dict, cutoff: str | None) -> None:
    state_path = root / "workflow_state.json"
    if "prior_art_cutoff_date" in state:
        if state.get("prior_art_cutoff_date") != cutoff:
            raise ValueError("workflow_state.prior_art_cutoff_date conflicts with derived cutoff")
        return
    revision = state.get("revision")
    if type(revision) is not int or revision < 0:
        raise ValueError("workflow_state.revision is required to add prior_art_cutoff_date safely")
    STATE_UPDATER.update_state(
        state_path,
        revision,
        [{"op": "add", "path": "/prior_art_cutoff_date", "value": cutoff}],
    )


def build_task_info(root: Path) -> dict:
    root = root.resolve()
    result, fulltext_path, result_rel, fulltext_rel, state = _target_files(root)
    description_raw = fulltext_path.read_bytes()
    description_text = description_raw.decode("utf-8")
    if result.get("char_count") != len(description_text):
        raise ValueError("selected target fulltext char_count mismatch")
    publication_number = result.get("doc_id")
    if not isinstance(publication_number, str) or not re.fullmatch(r"CN\d+A", publication_number):
        raise ValueError("selected target doc_id must be a CN publication number")
    existing_path = root / "task_info.json"
    if existing_path.exists():
        _load_json(existing_path, "task_info.json")
    review_basis = state.get("review_basis")
    proactive = isinstance(review_basis, dict) and review_basis.get("mode") in PROACTIVE_MODES
    amended_result = None
    amended_fulltext_path = None
    amended_result_rel = None
    amended_fulltext_rel = None
    manifest_sources: dict[str, dict] = {}
    if proactive:
        (
            amended_result,
            amended_fulltext_path,
            amended_result_rel,
            amended_fulltext_rel,
            claims,
        ) = _selected_proactive_claims(root, state)
        claims_text = amended_fulltext_path.read_text(encoding="utf-8")
        claims_raw = amended_fulltext_path.read_bytes()
        declared_claim_count = amended_result.get("claims_count")
        manifest_sources = _proactive_manifest_sources(root, review_basis)
        _assert_proactive_public_binding(root, state, result, manifest_sources["public_text"])
        expected_publication = review_basis.get("publication_number")
        if expected_publication is not None and re.sub(r"[^A-Za-z0-9]", "", str(expected_publication)).upper() != re.sub(r"[^A-Za-z0-9]", "", publication_number).upper():
            raise ValueError("selected target publication does not match proactive manifest identity")
        expected_application = review_basis.get("application_number")
        observed_application = result.get("observed_application_number") or result.get("requested_application_number")
        if expected_application is not None and observed_application is not None and _normalize_application_identity(expected_application) != _normalize_application_identity(observed_application):
            raise ValueError("selected target application does not match proactive manifest identity")
        if review_basis.get("article_33") != {"status": "not_reviewed"}:
            raise ValueError("proactive review_basis.article_33 must be exactly {'status': 'not_reviewed'}")
        if amended_result.get("source_copy_path") != manifest_sources["amended_claims"].get("copy_path") or amended_result.get("source_copy_sha256") != manifest_sources["amended_claims"].get("copy_sha256"):
            raise ValueError("selected amended claims must bind the manifest amended_claims input")
    else:
        claims_text = description_text
        claims_raw = description_raw
        declared_claim_count = result.get("claims_count")
        claims = extract_claims(
            claims_text,
            expected_claim_count=declared_claim_count if type(declared_claim_count) is int else None,
        )
    priority_dates = [date for value in result.get("priority_dates", []) if (date := _valid_date(value))]
    filing_date = _valid_date(result.get("filing_date"))
    publication_date = _valid_date(result.get("publication_date"))
    cutoff = min(priority_dates) if priority_dates else filing_date
    source_claim_count = declared_claim_count
    claims_section = amended_result.get("claims_section") if proactive else result.get("claims_section")
    if type(source_claim_count) is not int or source_claim_count <= 0:
        raise ValueError("selected target claims_count is required")
    if not isinstance(claims_section, dict):
        raise ValueError("selected target claims_section is required")
    if (
        claims_section.get("status") != "complete"
        or claims_section.get("source") not in (
            {"selected_amended_claims", "selected_fulltext"} if proactive else {"selected_fulltext"}
        )
        or claims_section.get("claim_count") != source_claim_count
        or claims_section.get("claim_numbers") != list(range(1, source_claim_count + 1))
        or claims_section.get("section_boundary") not in {"heading", "eof"}
    ):
        raise ValueError("selected target claims_section is incomplete")
    if source_claim_count != len(claims):
        raise ValueError("selected target claims count does not match source metadata")
    claims_source = claims_source_metadata(
        claims_text,
        claims,
        amended_fulltext_rel if proactive else fulltext_rel,
        hashlib.sha256(claims_raw).hexdigest(),
        expected_claim_count=source_claim_count,
    )
    description_sha256 = hashlib.sha256(description_raw).hexdigest()
    description_source = {
        "source_type": "public_text",
        "basis": "selected_public_text",
        "path": fulltext_rel,
        "sha256": description_sha256,
        "fulltext_file": fulltext_rel,
        "fulltext_sha256": description_sha256,
        "fulltext_char_count": len(description_text),
        "extraction": "selected_target_fulltext",
    }
    if proactive:
        claims_source.update({
            "source_type": "amended_claims",
            "basis": "selected_amended_claims",
            "path": amended_fulltext_rel,
            "sha256": hashlib.sha256(claims_raw).hexdigest(),
        })
    payload = {
        "task_id": publication_number,
        "publication_number": publication_number,
        "patent_title": result.get("patent_title"),
        "claims": claims,
        "abstract": "",
        "ipc_classifications": [],
        "applicant_type": "unknown",
        "priority_dates": priority_dates,
        "filing_date": filing_date,
        "publication_date": publication_date,
        "prior_art_cutoff_date": cutoff,
        "date_boundary_status": "confirmed" if cutoff else "blocked",
        "target_fetch": {
            "task_key": result.get("task_key"),
            "attempt_id": result.get("attempt_id"),
            "result_file": result_rel,
            "fulltext_file": fulltext_rel,
            "doc_id": publication_number,
        },
        "claims_source": claims_source,
    }
    if proactive:
        payload["application_number"] = (
            result.get("observed_application_number")
            or result.get("requested_application_number")
            or review_basis.get("application_number")
        )
        payload["description_source"] = description_source
        payload["review_basis"] = {
            "mode": "proactive_amendment",
            "application_number": review_basis.get("application_number"),
            "publication_number": review_basis.get("publication_number"),
            "input_manifest_file": review_basis.get("input_manifest_file"),
            "input_manifest_sha256": review_basis.get("input_manifest_sha256"),
            "public_text": {
                "path": manifest_sources["public_text"].get("copy_path"),
                "sha256": manifest_sources["public_text"].get("copy_sha256"),
            },
            "amended_claims": {
                "path": manifest_sources["amended_claims"].get("copy_path"),
                "sha256": manifest_sources["amended_claims"].get("copy_sha256"),
            },
            "article_33": {"status": "not_reviewed"},
        }
    validation_errors = validate_task_info(payload)
    if validation_errors:
        raise ValueError("task_info validation failed: " + "; ".join(validation_errors))
    if existing_path.exists() and _downstream_started(
        state,
        # The proactive branch above has already verified the content-
        # addressed manifest, selected amended-claims Fetch, and selected
        # target public-text provenance.  Ordinary mode deliberately keeps
        # the historical fail-closed behavior.
        root=root,
        ignore_superseded_feature_history=proactive,
    ):
        if existing_path.read_bytes() != serialize_task_info(payload):
            raise ValueError(
                "refusing to overwrite task_info after downstream started; "
                "archive the old run with scripts/restart_task.py before a fresh restart"
            )
    _sync_cutoff_mirror(root, state, cutoff)
    return payload


def validate_task_info(payload: object) -> list[str]:
    required = {
        "task_id", "publication_number", "patent_title", "claims", "abstract",
        "ipc_classifications", "applicant_type", "priority_dates", "filing_date",
        "publication_date", "prior_art_cutoff_date", "date_boundary_status",
        "target_fetch", "claims_source",
    }
    if not isinstance(payload, dict):
        return ["root must be a JSON object"]
    errors: list[str] = []
    review_basis = payload.get("review_basis")
    proactive = isinstance(review_basis, dict) and review_basis.get("mode") in PROACTIVE_MODES
    if proactive:
        required |= {"description_source", "review_basis"}
    missing = sorted(required - payload.keys())
    if missing:
        errors.append("missing " + ", ".join(missing))
    for field in ("task_id", "publication_number", "patent_title"):
        if not isinstance(payload.get(field), str) or not payload[field].strip():
            errors.append(f"{field} must be a non-empty string")
    if payload.get("task_id") != payload.get("publication_number"):
        errors.append("task_id must equal publication_number")
    if not isinstance(payload.get("abstract"), str):
        errors.append("abstract must be a string")
    if not isinstance(payload.get("ipc_classifications"), list):
        errors.append("ipc_classifications must be an array")
    if payload.get("applicant_type") not in APPLICANT_TYPES:
        errors.append("applicant_type is invalid")
    priority_dates = payload.get("priority_dates")
    if not isinstance(priority_dates, list) or any(not _valid_date(item) for item in priority_dates):
        errors.append("priority_dates must contain only YYYYMMDD strings")
    for field in ("filing_date", "publication_date", "prior_art_cutoff_date"):
        value = payload.get(field)
        if value is not None and not _valid_date(value):
            errors.append(f"{field} must be YYYYMMDD or null")
    if payload.get("date_boundary_status") not in {"confirmed", "blocked"}:
        errors.append("date_boundary_status must be confirmed or blocked")

    target_fetch = payload.get("target_fetch")
    if not isinstance(target_fetch, dict):
        errors.append("target_fetch must be an object")
    else:
        for field in ("task_key", "attempt_id", "result_file", "fulltext_file", "doc_id"):
            if not isinstance(target_fetch.get(field), str) or not target_fetch[field].strip():
                errors.append(f"target_fetch.{field} is required")
        if target_fetch.get("task_key") not in {CANONICAL_TARGET_TASK_KEY, LEGACY_TARGET_TASK_KEY}:
            errors.append("target_fetch.task_key is invalid")
        if target_fetch.get("doc_id") != payload.get("publication_number"):
            errors.append("target_fetch.doc_id must equal publication_number")

    claims_source = payload.get("claims_source")
    if not isinstance(claims_source, dict):
        errors.append("claims_source must be an object")
    else:
        source_fields = (
            "fulltext_file", "fulltext_sha256", "fulltext_char_count",
            "section_start_line", "section_end_line", "section_boundary",
            "claim_count", "claim_numbers", "extraction",
        )
        for field in source_fields:
            if field not in claims_source:
                errors.append(f"claims_source.{field} is required")
        if not isinstance(claims_source.get("fulltext_file"), str) or not claims_source.get("fulltext_file"):
            errors.append("claims_source.fulltext_file must be a non-empty string")
        if not isinstance(claims_source.get("fulltext_sha256"), str) or SHA256_RE.fullmatch(claims_source.get("fulltext_sha256", "")) is None:
            errors.append("claims_source.fulltext_sha256 must be SHA-256")
        if type(claims_source.get("fulltext_char_count")) is not int or claims_source.get("fulltext_char_count") < 0:
            errors.append("claims_source.fulltext_char_count must be a non-negative integer")
        for field in ("section_start_line", "section_end_line", "claim_count"):
            if type(claims_source.get(field)) is not int or claims_source.get(field) <= 0:
                errors.append(f"claims_source.{field} must be a positive integer")
        if (
            type(claims_source.get("section_start_line")) is int
            and type(claims_source.get("section_end_line")) is int
            and claims_source["section_end_line"] < claims_source["section_start_line"]
        ):
            errors.append("claims_source section bounds are invalid")
        if claims_source.get("section_boundary") not in {"heading", "eof"}:
            errors.append("claims_source.section_boundary is invalid")
        if claims_source.get("extraction") != "numbered_claim_markers_v1":
            errors.append("claims_source.extraction is invalid")
        if proactive:
            if claims_source.get("source_type") != "amended_claims":
                errors.append("claims_source.source_type must be amended_claims")
            if claims_source.get("basis") != "selected_amended_claims":
                errors.append("claims_source.basis must be selected_amended_claims")
            if claims_source.get("path") != claims_source.get("fulltext_file"):
                errors.append("claims_source.path must equal fulltext_file")
            if claims_source.get("sha256") != claims_source.get("fulltext_sha256"):
                errors.append("claims_source.sha256 must equal fulltext_sha256")

    if proactive:
        description_source = payload.get("description_source")
        if not isinstance(description_source, dict):
            errors.append("description_source must be an object")
        else:
            for field in (
                "source_type", "basis", "path", "sha256", "fulltext_file",
                "fulltext_sha256", "fulltext_char_count", "extraction",
            ):
                if field not in description_source:
                    errors.append(f"description_source.{field} is required")
            if description_source.get("source_type") != "public_text":
                errors.append("description_source.source_type must be public_text")
            if description_source.get("basis") != "selected_public_text":
                errors.append("description_source.basis must be selected_public_text")
            if description_source.get("path") != description_source.get("fulltext_file"):
                errors.append("description_source.path must equal fulltext_file")
            if description_source.get("sha256") != description_source.get("fulltext_sha256"):
                errors.append("description_source.sha256 must equal fulltext_sha256")
            if not isinstance(description_source.get("path"), str) or not description_source.get("path"):
                errors.append("description_source.path must be a non-empty string")
            if not isinstance(description_source.get("sha256"), str) or SHA256_RE.fullmatch(description_source.get("sha256", "")) is None:
                errors.append("description_source.sha256 must be SHA-256")
            if type(description_source.get("fulltext_char_count")) is not int or description_source.get("fulltext_char_count") < 0:
                errors.append("description_source.fulltext_char_count must be a non-negative integer")
            if description_source.get("extraction") != "selected_target_fulltext":
                errors.append("description_source.extraction is invalid")
        if review_basis.get("article_33") != {"status": "not_reviewed"}:
            errors.append("review_basis.article_33 must be exactly {'status': 'not_reviewed'}")
        if review_basis.get("application_number") is None and review_basis.get("publication_number") is None:
            errors.append("review_basis must carry the manifest application or publication identity")
        for field in ("input_manifest_file", "input_manifest_sha256"):
            if not isinstance(review_basis.get(field), str) or not review_basis[field].strip():
                errors.append(f"review_basis.{field} is required")
        if not isinstance(review_basis.get("input_manifest_sha256"), str) or SHA256_RE.fullmatch(review_basis.get("input_manifest_sha256", "")) is None:
            errors.append("review_basis.input_manifest_sha256 must be SHA-256")
        for role in ("public_text", "amended_claims"):
            source = review_basis.get(role)
            if not isinstance(source, dict):
                errors.append(f"review_basis.{role} is required")
                continue
            if not isinstance(source.get("path"), str) or not source["path"].strip():
                errors.append(f"review_basis.{role}.path is required")
            if not isinstance(source.get("sha256"), str) or SHA256_RE.fullmatch(source.get("sha256", "")) is None:
                errors.append(f"review_basis.{role}.sha256 must be SHA-256")

    claims = payload.get("claims")
    if not isinstance(claims, list) or not claims:
        errors.append("claims must be a non-empty array")
        return errors
    for expected, claim in enumerate(claims, 1):
        if not isinstance(claim, dict):
            errors.append(f"claim {expected} must be an object")
            continue
        if claim.get("claim_number") != expected:
            errors.append(f"claim_number must be contiguous at {expected}")
        if claim.get("type") not in {"independent", "dependent"}:
            errors.append(f"claim {expected} type is invalid")
        if not isinstance(claim.get("category"), str) or not claim["category"]:
            errors.append(f"claim {expected} category is required")
        if not isinstance(claim.get("text"), str) or not claim["text"].strip():
            errors.append(f"claim {expected} text is required")
        if "depends_on" in claim:
            depends_on = claim["depends_on"]
            if not isinstance(depends_on, list) or any(type(item) is not int or not 0 < item < expected for item in depends_on):
                errors.append(f"claim {expected} depends_on is invalid")
            elif claim.get("type") != ("dependent" if depends_on else "independent"):
                errors.append(f"claim {expected} type does not match depends_on")
    if isinstance(claims_source, dict):
        numbers = [claim.get("claim_number") for claim in claims if isinstance(claim, dict)]
        if claims_source.get("claim_count") != len(claims):
            errors.append("claims_source.claim_count must equal claims length")
        if claims_source.get("claim_numbers") != numbers:
            errors.append("claims_source.claim_numbers must equal claims order")
    return errors


def serialize_task_info(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_task_info(root: Path, payload: dict) -> Path:
    output = root.resolve() / "task_info.json"
    if output.is_symlink():
        raise ValueError("refusing to replace symlink task_info.json")
    data = serialize_task_info(payload)
    if output.exists() and output.read_bytes() == data:
        return output
    fd, temp_name = tempfile.mkstemp(prefix=".task_info.", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, output)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return output


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True, type=Path)
    args = parser.parse_args()
    try:
        payload = build_task_info(args.workspace_root)
        output = write_task_info(args.workspace_root, payload)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"TASK_INFO_BUILD_FAILED: {exc}")
        return 1
    print(f"task_info: OK claims={len(payload['claims'])} output={output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
