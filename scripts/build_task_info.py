#!/usr/bin/env python3
"""Build canonical task_info.json from the selected target Fetch artifact."""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path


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
IPC_RE = re.compile(r"\b[A-HY]\d{2}[A-Z]\s*\d+(?:/\d+)?\b")
APPLICANT_TYPES = {"university", "research_institute", "enterprise", "individual", "unknown"}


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


def extract_claims(text: str) -> list[dict]:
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
            raise ValueError(f"non-contiguous claim marker: expected {expected}, got {candidate}")
        elif number is not None:
            body.append(stripped)
    finish()

    numbers = [item[0] for item in claims]
    if not numbers or numbers != list(range(1, len(numbers) + 1)):
        raise ValueError(f"claims must be a contiguous sequence from 1, got {numbers}")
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


def _section(text: str, name: str, stop_at: int | None = None) -> str:
    lines = text.splitlines()
    heading = re.compile(rf"^#{{1,6}}\s*(?:[（(][^）)]*[）)]\s*)?{name}\s*$", re.IGNORECASE)
    for index, line in enumerate(lines):
        if heading.fullmatch(line.strip()):
            end = next(
                (cursor for cursor in range(index + 1, len(lines)) if HEADING_RE.match(lines[cursor].strip())),
                len(lines),
            )
            if stop_at is not None:
                end = min(end, stop_at)
            content = [
                item for item in lines[index + 1:end]
                if not item.strip().startswith(("<div", "!["))
            ]
            return normalize_text(" ".join(content))
    return ""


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


def _target_files(root: Path) -> tuple[dict, Path, str]:
    state = _load_json(root / "workflow_state.json", "workflow_state.json")
    target = state.get("target_patent")
    if not isinstance(target, dict):
        raise ValueError("workflow_state.target_patent is missing")
    result_rel = target.get("selected_result_file") or target.get("result_file")
    fulltext_rel = target.get("selected_fulltext_file") or target.get("fulltext_file")
    result_path = _safe_file(root, result_rel, "selected target result")
    fulltext_path = _safe_file(root, fulltext_rel, "selected target fulltext")
    result = _load_json(result_path, "selected target result")
    if result.get("task_key") != "fetch:target" or result.get("mode") != "target_patent" or result.get("status") != "success":
        raise ValueError("selected target result is not a successful target Fetch")
    if result.get("attempt_id") != target.get("selected_f_attempt"):
        raise ValueError("selected target attempt mismatch")
    if result.get("file_path") != fulltext_rel:
        raise ValueError("selected target fulltext pointer mismatch")
    return result, fulltext_path, str(fulltext_rel)


def _valid_date(value: object) -> str | None:
    return value if isinstance(value, str) and DATE_RE.fullmatch(value) else None


def _applicant_type(existing: dict, text: str) -> str:
    value = existing.get("applicant_type")
    if value == "company":
        return "enterprise"
    if value in APPLICANT_TYPES:
        return value
    front = text[:4000]
    if re.search(r"大学|学院", front):
        return "university"
    if re.search(r"研究院|研究所", front):
        return "research_institute"
    if re.search(r"公司|corporation|company|limited", front, re.IGNORECASE):
        return "enterprise"
    return "unknown"


def build_task_info(root: Path) -> dict:
    root = root.resolve()
    result, fulltext_path, _fulltext_rel = _target_files(root)
    text = fulltext_path.read_text(encoding="utf-8")
    if result.get("char_count") != len(text):
        raise ValueError("selected target fulltext char_count mismatch")
    existing_path = root / "task_info.json"
    existing = _load_json(existing_path, "task_info.json") if existing_path.exists() else {}
    claims = extract_claims(text)
    priority_dates = [date for value in result.get("priority_dates", []) if (date := _valid_date(value))]
    filing_date = _valid_date(result.get("filing_date"))
    publication_date = _valid_date(result.get("publication_date"))
    cutoff = min(priority_dates) if priority_dates else filing_date
    first_claim_line, _ = _claims_bounds(text.splitlines())
    abstract = existing.get("abstract") or existing.get("abstract_cn") or _section(text, "(?:abstract|摘要)", first_claim_line)
    ipc = existing.get("ipc_classifications") or existing.get("ipc") or IPC_RE.findall(text[:12000])
    if isinstance(ipc, str):
        ipc = [ipc]
    ipc = list(dict.fromkeys(re.sub(r"\s+", "", item) for item in ipc if isinstance(item, str) and item.strip()))

    payload = dict(existing)
    payload.update({
        "task_id": result.get("task_id") or result.get("doc_id"),
        "publication_number": result.get("doc_id"),
        "patent_title": existing.get("patent_title") or existing.get("title") or result.get("patent_title"),
        "claims": claims,
        "abstract": abstract or "",
        "ipc_classifications": ipc,
        "applicant_type": _applicant_type(existing, text),
        "priority_dates": priority_dates,
        "filing_date": filing_date,
        "publication_date": publication_date,
        "prior_art_cutoff_date": cutoff,
        "date_boundary_status": "confirmed" if cutoff else "blocked",
    })
    validation_errors = validate_task_info(payload)
    if validation_errors:
        raise ValueError("task_info validation failed: " + "; ".join(validation_errors))
    return payload


def validate_task_info(payload: object) -> list[str]:
    required = {
        "task_id", "publication_number", "patent_title", "claims", "abstract",
        "ipc_classifications", "applicant_type", "priority_dates", "filing_date",
        "publication_date", "prior_art_cutoff_date", "date_boundary_status",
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
    return errors


def write_task_info(root: Path, payload: dict) -> Path:
    output = root.resolve() / "task_info.json"
    if output.is_symlink():
        raise ValueError("refusing to replace symlink task_info.json")
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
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
