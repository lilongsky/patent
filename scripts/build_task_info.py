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
CANONICAL_TARGET_TASK_KEY = "target_patent"
LEGACY_TARGET_TASK_KEY = "fetch:target"
DOWNSTREAM_AGENTS = {"feature", "search", "screen", "paper", "pscreen", "compare", "judge", "report"}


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
    path = (root / relative).resolve()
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


def _valid_date(value: object) -> str | None:
    return value if isinstance(value, str) and DATE_RE.fullmatch(value) else None


def _downstream_started(state: dict) -> bool:
    tasks = state.get("tasks")
    return isinstance(tasks, dict) and any(
        isinstance(task, dict)
        and (
            task.get("agent") in DOWNSTREAM_AGENTS
            or (task.get("agent") == "fetch" and task_key not in {CANONICAL_TARGET_TASK_KEY, LEGACY_TARGET_TASK_KEY})
        )
        and isinstance(task.get("attempts"), list)
        and bool(task["attempts"])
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
    raw = fulltext_path.read_bytes()
    text = raw.decode("utf-8")
    if result.get("char_count") != len(text):
        raise ValueError("selected target fulltext char_count mismatch")
    publication_number = result.get("doc_id")
    if not isinstance(publication_number, str) or not re.fullmatch(r"CN\d+A", publication_number):
        raise ValueError("selected target doc_id must be a CN publication number")
    existing_path = root / "task_info.json"
    if existing_path.exists():
        _load_json(existing_path, "task_info.json")
    declared_claim_count = result.get("claims_count")
    claims = extract_claims(
        text,
        expected_claim_count=declared_claim_count if type(declared_claim_count) is int else None,
    )
    priority_dates = [date for value in result.get("priority_dates", []) if (date := _valid_date(value))]
    filing_date = _valid_date(result.get("filing_date"))
    publication_date = _valid_date(result.get("publication_date"))
    cutoff = min(priority_dates) if priority_dates else filing_date
    source_claim_count = declared_claim_count
    claims_section = result.get("claims_section")
    if type(source_claim_count) is not int or source_claim_count <= 0:
        raise ValueError("selected target claims_count is required")
    if not isinstance(claims_section, dict):
        raise ValueError("selected target claims_section is required")
    if (
        claims_section.get("status") != "complete"
        or claims_section.get("source") != "selected_fulltext"
        or claims_section.get("claim_count") != source_claim_count
        or claims_section.get("claim_numbers") != list(range(1, source_claim_count + 1))
        or claims_section.get("section_boundary") not in {"heading", "eof"}
    ):
        raise ValueError("selected target claims_section is incomplete")
    if source_claim_count != len(claims):
        raise ValueError("selected target claims count does not match source metadata")
    claims_source = claims_source_metadata(
        text,
        claims,
        fulltext_rel,
        hashlib.sha256(raw).hexdigest(),
        expected_claim_count=source_claim_count,
    )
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
    validation_errors = validate_task_info(payload)
    if validation_errors:
        raise ValueError("task_info validation failed: " + "; ".join(validation_errors))
    if existing_path.exists() and _downstream_started(state):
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
