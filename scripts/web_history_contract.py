#!/usr/bin/env python3
"""Validation helpers for the v1 web-history Fetch integration.

The history service owns provider calls and archive parsing.  This module
owns the workflow side of the contract: an immutable receipt must be bound to
the exact WebSearch candidate and case cutoff, and a selected snapshot must
be backed by the raw/content/normalization artifacts that produced the Fetch
body.  It deliberately does not decide relevance or legal effect.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CONTRACT_VERSION = 1
TOOL = "mcp__web_history__check_web_history"
MODES = {"corroborate_claimed_date", "find_pre_cutoff_version"}
ARCHIVE_STATUSES = {"found_content", "index_only", "no_match", "incomplete", "error"}
HISTORY_METHODS = {"archive_snapshot", "archive_snapshot_pdf_ocr"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{8}$")
TIMESTAMP_RE = re.compile(r"^\d{14}$")
UTC_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$"
)
DEFAULT_TIMEZONE = "Asia/Shanghai"
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_REPLAY_HOST = "web.archive.org"
CC_INDEX_HOST = "index.commoncrawl.org"
CC_DATA_PREFIX = "https://data.commoncrawl.org/"
RECEIPT_KEYS = {
    "schema_version",
    "tool",
    "query",
    "archive_status",
    "provider_results",
    "snapshots",
    "selected_snapshot",
    "coverage",
    "artifacts",
    "next_cursor",
}
SNAPSHOT_REQUIRED = {
    "snapshot_id",
    "provider",
    "original_url",
    "timestamp",
    "captured_at",
    "archive_url",
    "mime_type",
    "http_status",
    "locator",
    "raw_file",
    "raw_sha256",
    "content_file",
    "content_sha256",
}
ARCHIVE_EVIDENCE_KEYS = {"result_file", "result_sha256", "selected_snapshot_id"}
QUERY_KEYS = {
    "url",
    "prior_art_cutoff_date",
    "mode",
    "cutoff_timezone",
    "claimed_publication_date",
    "claimed_date_evidence",
    "derived_utc_bounds",
}
BOUNDS_KEYS = {
    "start_utc",
    "end_utc_exclusive",
    "start_local",
    "end_local_exclusive",
    "exclusive_end",
}
ARTIFACT_REQUIRED = {"kind", "provider", "file", "sha256", "source_url"}
ARTIFACT_PROVIDERS = {"wayback", "common_crawl"}
OCR_BRIDGE_KEYS = {
    "status",
    "provider",
    "fallback_used",
    "input_file",
    "output_file",
    "file_type",
    "char_count",
    "attempts",
}
OCR_PROVENANCE = {
    "mcp__PaddleOCR-VL__paddleocr_vl",
    "mcp__DeepSeek-OCR-2__paddleocr_vl",
}


def _error(errors: list[str], label: str, message: str) -> None:
    errors.append(f"{label}: {message}")


def _require(condition: bool, errors: list[str], label: str, message: str) -> None:
    if not condition:
        _error(errors, label, message)


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _load_json(path: Path, errors: list[str], label: str) -> Mapping[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _error(errors, label, f"unreadable JSON: {exc}")
        return None
    if not isinstance(value, Mapping):
        _error(errors, label, "JSON root must be an object")
        return None
    return value


def _safe_relative(root: Path, value: object, label: str, errors: list[str]) -> Path | None:
    if not _nonempty(value):
        _error(errors, label, "path must be a non-empty task-relative path")
        return None
    raw = str(value)
    path = Path(raw)
    if path.is_absolute() or "\\" in raw or any(part in {"", ".", ".."} for part in path.parts):
        _error(errors, label, "path must stay inside the case workspace without traversal")
        return None
    # Check the lexical path before resolving it.  Resolving first would turn
    # a symlink into its target and could make an explicitly forbidden link
    # appear to be an ordinary in-root artifact.
    resolved_root = root.resolve(strict=True)
    cursor = root
    for part in path.parts:
        cursor = cursor / part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            # A missing component is reported by the regular-file check.  It
            # is still safe to continue checking later existing components.
            continue
        except OSError as exc:
            _error(errors, label, f"path identity read failed: {exc}")
            return None
        if stat.S_ISLNK(info.st_mode):
            _error(errors, label, "path must not contain a symlink")
            return None
    candidate = (root / path).resolve(strict=False)
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        _error(errors, label, "path escapes the case workspace")
        return None
    return candidate


def _regular_file(path: Path | None, label: str, errors: list[str]) -> bool:
    if path is None:
        return False
    try:
        info = path.lstat()
    except OSError as exc:
        _error(errors, label, f"file identity read failed: {exc}")
        return False
    valid = stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and info.st_nlink == 1
    _require(valid, errors, label, "artifact must be a unique regular non-symlink file")
    return valid


def _validate_file_pointer(
    task_dir: Path,
    attempt_dir: Path,
    pointer: object,
    expected_sha: object,
    label: str,
    errors: list[str],
    *,
    registered_artifacts: set[str] | None = None,
) -> Path | None:
    path = _safe_relative(task_dir, pointer, label, errors)
    if path is None:
        return None
    try:
        path.relative_to(attempt_dir.resolve())
    except ValueError:
        _error(errors, label, "artifact must stay inside the registered Fetch attempt")
    relative = None
    try:
        relative = str(path.relative_to(task_dir.resolve()))
    except ValueError:
        pass
    if registered_artifacts is not None and relative is not None:
        _require(relative in registered_artifacts, errors, label, "artifact is not registered in attempt artifact_files")
    if not _regular_file(path, label, errors):
        return path
    _require(isinstance(expected_sha, str) and SHA256_RE.fullmatch(expected_sha) is not None, errors, label, "artifact SHA-256 is invalid")
    if isinstance(expected_sha, str) and SHA256_RE.fullmatch(expected_sha) is not None:
        _require(_sha256(path) == expected_sha, errors, label, "artifact SHA-256 does not match bytes")
    return path


def _parse_day(value: object, label: str, errors: list[str]) -> date | None:
    if not isinstance(value, str) or DATE_RE.fullmatch(value) is None:
        _error(errors, label, "date must use YYYYMMDD")
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        _error(errors, label, "date is not a real calendar date")
        return None


def _parse_utc_iso(value: object, label: str, errors: list[str]) -> datetime | None:
    if not isinstance(value, str) or UTC_ISO_RE.fullmatch(value) is None:
        _error(errors, label, "timestamp must be an ISO UTC value ending in Z")
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _error(errors, label, "timestamp is not a valid ISO UTC value")
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        _error(errors, label, "timestamp must use UTC")
        return None
    return parsed.astimezone(timezone.utc)


def _url_equivalent(first: object, second: object) -> bool:
    """Match the service's archive identity normalization."""

    if not isinstance(first, str) or not isinstance(second, str):
        return False
    try:
        left = urllib.parse.urlsplit(first)
        right = urllib.parse.urlsplit(second)
        left_host = (left.hostname or "").lower().rstrip(".")
        right_host = (right.hostname or "").lower().rstrip(".")
        if left_host.startswith("www."):
            left_host = left_host[4:]
        if right_host.startswith("www."):
            right_host = right_host[4:]
        left_port = left.port
        right_port = right.port
        if left_port in {80, 443} and left.scheme.lower() in {"http", "https"}:
            left_port = None
        if right_port in {80, 443} and right.scheme.lower() in {"http", "https"}:
            right_port = None
        left_path = left.path or "/"
        right_path = right.path or "/"
        if left_path != "/":
            left_path = left_path.rstrip("/") or "/"
        if right_path != "/":
            right_path = right_path.rstrip("/") or "/"
        return (
            left.scheme.lower() in {"http", "https"}
            and right.scheme.lower() in {"http", "https"}
            and left_host == right_host
            and left_port == right_port
            and left_path == right_path
            and left.query == right.query
        )
    except ValueError:
        return first == second


def _validate_query(
    query: object,
    *,
    expected_url: str,
    expected_cutoff: str | None,
    label: str,
    errors: list[str],
) -> tuple[str | None, datetime | None, datetime | None]:
    """Validate the exact receipt query and recompute its UTC interval."""

    _require(isinstance(query, Mapping), errors, label, "receipt query must be an object")
    if not isinstance(query, Mapping):
        return None, None, None
    _require(set(query) == QUERY_KEYS, errors, label, "receipt query fields are incomplete or non-canonical")
    url = query.get("url")
    # The query keeps the exact candidate spelling.  Archive identity
    # canonicalization is applied to captured snapshots separately.
    _require(url == expected_url, errors, label, "receipt query URL must equal the selected candidate URL")
    mode = query.get("mode")
    _require(mode in MODES, errors, label, "receipt query mode is invalid")
    cutoff = query.get("prior_art_cutoff_date")
    _require(cutoff == expected_cutoff, errors, label, "receipt cutoff must equal task_info prior_art_cutoff_date")
    cutoff_day = _parse_day(cutoff, f"{label}.prior_art_cutoff_date", errors) if isinstance(cutoff, str) else None

    timezone_name = query.get("cutoff_timezone")
    _require(isinstance(timezone_name, str) and bool(timezone_name.strip()), errors, label, "receipt cutoff_timezone is required")
    try:
        zone = ZoneInfo(timezone_name) if isinstance(timezone_name, str) else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
        _error(errors, label, "receipt cutoff_timezone must be a valid IANA timezone")
    claimed = query.get("claimed_publication_date")
    claimed_day = None
    if mode == "corroborate_claimed_date":
        claimed_day = _parse_day(claimed, f"{label}.claimed_publication_date", errors)
        if claimed_day is not None and cutoff_day is not None:
            _require(claimed_day < cutoff_day, errors, label, "claimed publication date must precede cutoff")
    elif claimed is not None:
        # Wider historical lookup may preserve a late page claim as a hint;
        # it still must be a canonical compact date.
        claimed_day = _parse_day(claimed, f"{label}.claimed_publication_date", errors)
    hint = query.get("claimed_date_evidence")
    _require(hint is None or isinstance(hint, Mapping), errors, label, "claimed_date_evidence must be an object or null")

    bounds = query.get("derived_utc_bounds")
    _require(isinstance(bounds, Mapping), errors, label, "receipt must record derived UTC bounds")
    if not isinstance(bounds, Mapping) or cutoff_day is None or zone is None or not isinstance(mode, str):
        return mode if isinstance(mode, str) else None, None, None
    _require(
        {"start_utc", "end_utc_exclusive"} <= set(bounds) and set(bounds) <= BOUNDS_KEYS,
        errors,
        f"{label}.derived_utc_bounds",
        "bounds fields are incomplete or non-canonical",
    )
    expected_end = datetime.combine(cutoff_day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    expected_start = (
        datetime.combine(claimed_day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
        if mode == "corroborate_claimed_date" and claimed_day is not None
        else None
    )
    actual_start_value = bounds.get("start_utc")
    actual_end_value = bounds.get("end_utc_exclusive")
    actual_start = None if actual_start_value is None else _parse_utc_iso(actual_start_value, f"{label}.derived_utc_bounds.start_utc", errors)
    actual_end = _parse_utc_iso(actual_end_value, f"{label}.derived_utc_bounds.end_utc_exclusive", errors)
    _require(actual_start == expected_start, errors, label, "derived start_utc does not match the claimed date and timezone")
    _require(actual_end == expected_end, errors, label, "derived end_utc_exclusive does not match the cutoff and timezone")
    if "start_local" in bounds:
        _require(bounds.get("start_local") == (expected_start.astimezone(zone).isoformat() if expected_start else None), errors, label, "derived start_local does not match the claimed date and timezone")
    if "end_local_exclusive" in bounds:
        _require(bounds.get("end_local_exclusive") == expected_end.astimezone(zone).isoformat(), errors, label, "derived end_local_exclusive does not match the cutoff and timezone")
    if "exclusive_end" in bounds:
        _require(bounds.get("exclusive_end") is True, errors, label, "derived UTC bounds must mark the end as exclusive")
    _require(expected_start is None or expected_start < expected_end, errors, label, "derived UTC bounds must be an increasing interval")
    return mode, expected_start, expected_end


def _validate_snapshot(
    snapshot: object,
    *,
    task_dir: Path,
    attempt_dir: Path,
    label: str,
    errors: list[str],
    registered_artifacts: set[str] | None,
    artifact_records: Mapping[str, Mapping[str, Any]],
    expected_url: str,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> Mapping[str, Any] | None:
    _require(isinstance(snapshot, Mapping), errors, label, "snapshot must be an object")
    if not isinstance(snapshot, Mapping):
        return None
    _require(SNAPSHOT_REQUIRED <= set(snapshot), errors, label, "snapshot is missing required provenance fields")
    _require(
        {"fetched_url", "indexed_url", "indexed_timestamp", "actual_replay_timestamp",
         "identity_verified", "timestamp_verified", "identity_discrepancies", "content_kind"} <= set(snapshot),
        errors,
        label,
        "snapshot is missing verified replay/index provenance fields",
    )
    _require(_nonempty(snapshot.get("snapshot_id")), errors, label, "snapshot_id is required")
    _require(snapshot.get("provider") in {"wayback", "common_crawl"}, errors, label, "snapshot provider is invalid")
    original_url = snapshot.get("original_url")
    _require(_nonempty(original_url), errors, label, "snapshot original_url is required")
    _require(_url_equivalent(original_url, expected_url), errors, label, "snapshot original_url does not identify the selected candidate URL")
    timestamp = snapshot.get("timestamp")
    _require(isinstance(timestamp, str) and TIMESTAMP_RE.fullmatch(timestamp) is not None, errors, label, "snapshot timestamp must be 14 digits")
    timestamp_dt = None
    if isinstance(timestamp, str) and TIMESTAMP_RE.fullmatch(timestamp) is not None:
        try:
            timestamp_dt = datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            _error(errors, label, "snapshot timestamp is not a real UTC capture time")
    if timestamp_dt is not None and end_utc is not None:
        _require(timestamp_dt < end_utc, errors, label, "snapshot timestamp must precede the exclusive cutoff")
        _require(start_utc is None or timestamp_dt >= start_utc, errors, label, "snapshot timestamp is before the requested lower bound")
    captured_at = snapshot.get("captured_at")
    _require(isinstance(captured_at, str) and UTC_ISO_RE.fullmatch(captured_at) is not None, errors, label, "snapshot captured_at must be a UTC ISO timestamp")
    captured_dt = _parse_utc_iso(captured_at, f"{label}.captured_at", errors) if isinstance(captured_at, str) else None
    if timestamp_dt is not None and captured_dt is not None:
        _require(captured_dt == timestamp_dt, errors, label, "captured_at must equal the archived capture timestamp")
    _require(snapshot.get("archive_url") is None or _nonempty(snapshot.get("archive_url")), errors, label, "archive_url must be null or a non-empty URL")
    _require(_nonempty(snapshot.get("mime_type")), errors, label, "snapshot mime_type is required")
    _require(type(snapshot.get("http_status")) is int and 100 <= snapshot.get("http_status") <= 599, errors, label, "snapshot http_status is invalid")
    locator = snapshot.get("locator")
    _require(isinstance(locator, Mapping) and bool(locator), errors, label, "snapshot locator must be a non-empty object")
    if isinstance(locator, Mapping):
        locator_url = locator.get("indexed_url", locator.get("original_url", locator.get("url")))
        if locator_url is not None:
            _require(_url_equivalent(locator_url, expected_url), errors, label, "snapshot locator URL does not identify the selected candidate")
        if snapshot.get("provider") == "wayback":
            _require(locator.get("cdx_url") == WAYBACK_CDX_URL, errors, label, "Wayback locator must preserve the canonical CDX URL")
            replay_url = locator.get("replay_url")
            _require(_nonempty(replay_url), errors, label, "Wayback locator must preserve replay_url")
            if isinstance(replay_url, str) and isinstance(timestamp, str):
                _require(f"/web/{timestamp}" in replay_url, errors, label, "Wayback replay_url must preserve the captured timestamp")
            _require(snapshot.get("archive_url") == replay_url, errors, label, "Wayback archive_url must equal locator.replay_url")
            fetched_url = snapshot.get("fetched_url")
            _require(_nonempty(fetched_url), errors, label, "Wayback snapshot must preserve the actual replay URL")
            if isinstance(fetched_url, str) and isinstance(timestamp, str):
                parsed_fetched = urllib.parse.urlsplit(fetched_url)
                _require(
                    parsed_fetched.hostname == WAYBACK_REPLAY_HOST
                    and f"/web/{timestamp}" in parsed_fetched.path,
                    errors,
                    label,
                    "Wayback fetched_url must identify the timestamped replay",
                )
        elif snapshot.get("provider") == "common_crawl":
            _require(snapshot.get("archive_url") is None, errors, label, "Common Crawl archive_url must be null")
            _require(_nonempty(locator.get("filename")), errors, label, "Common Crawl locator must preserve filename")
            _require(type(locator.get("offset")) is int and locator.get("offset") >= 0, errors, label, "Common Crawl locator offset is invalid")
            _require(type(locator.get("length")) is int and locator.get("length") > 0, errors, label, "Common Crawl locator length is invalid")
            data_url = locator.get("data_url")
            filename = locator.get("filename")
            expected_data_url = f"{CC_DATA_PREFIX}{str(filename).lstrip('/')}" if isinstance(filename, str) else None
            _require(data_url == expected_data_url, errors, label, "Common Crawl locator data_url must match filename")
            index_url = locator.get("index_url")
            _require(
                isinstance(index_url, str)
                and urllib.parse.urlsplit(index_url).hostname == CC_INDEX_HOST,
                errors,
                label,
                "Common Crawl locator index_url must identify the Common Crawl index",
            )
            _require(snapshot.get("fetched_url") == data_url, errors, label, "Common Crawl fetched_url must equal locator.data_url")
    for key in ("indexed_timestamp", "actual_replay_timestamp"):
        _require(snapshot.get(key) == timestamp, errors, label, f"snapshot {key} must equal timestamp after replay verification")
    value = snapshot.get("indexed_url")
    _require(_url_equivalent(value, expected_url), errors, label, "snapshot indexed_url does not identify the selected candidate")
    _require(snapshot.get("identity_verified") is True, errors, label, "snapshot identity_verified must be true")
    _require(snapshot.get("timestamp_verified") is True, errors, label, "snapshot timestamp_verified must be true")
    _require(snapshot.get("identity_discrepancies") == [], errors, label, "selected snapshot cannot retain unresolved identity discrepancies")
    content_kind = snapshot.get("content_kind")
    _require(content_kind in {"html", "text", "pdf"}, errors, label, "snapshot content_kind is invalid")
    if "pdf" in str(snapshot.get("mime_type", "")).casefold():
        _require(content_kind == "pdf", errors, label, "PDF snapshot content_kind must be pdf")
    elif content_kind == "pdf":
        _error(errors, label, "non-PDF snapshot cannot declare content_kind=pdf")
    for file_key, sha_key in (("raw_file", "raw_sha256"), ("content_file", "content_sha256")):
        path = _validate_file_pointer(
            task_dir,
            attempt_dir,
            snapshot.get(file_key),
            snapshot.get(sha_key),
            f"{label}.{file_key}",
            errors,
            registered_artifacts=registered_artifacts,
        )
        record = artifact_records.get(str(snapshot.get(file_key)))
        if path is not None:
            _require(record is not None, errors, f"{label}.{file_key}", "snapshot artifact is absent from receipt artifacts")
            if record is not None:
                _require(record.get("sha256") == snapshot.get(sha_key), errors, f"{label}.{file_key}", "snapshot artifact hash disagrees with receipt artifact")
                _require(record.get("provider") == snapshot.get("provider"), errors, f"{label}.{file_key}", "snapshot artifact provider disagrees with snapshot")
                if file_key == "raw_file":
                    _require(record.get("kind") == "raw_capture", errors, f"{label}.{file_key}", "snapshot raw artifact must be a raw_capture record")
                    if snapshot.get("provider") == "wayback":
                        _require(record.get("source_url") == expected_url, errors, f"{label}.{file_key}", "Wayback raw capture must retain the requested page URL")
                    else:
                        data_url = snapshot.get("locator", {}).get("data_url") if isinstance(snapshot.get("locator"), Mapping) else None
                        _require(record.get("source_url") == data_url, errors, f"{label}.{file_key}", "Common Crawl raw capture must retain the WARC data URL")
                    if "accepted" in record:
                        _require(record.get("accepted") is True, errors, f"{label}.{file_key}", "selected raw capture must be marked accepted")
                elif file_key == "content_file":
                    _require(record.get("kind") == "decoded_content", errors, f"{label}.{file_key}", "snapshot content artifact must be a decoded_content record")
                    _require(record.get("source_url") == expected_url, errors, f"{label}.{file_key}", "decoded content must retain the requested page URL")
    markdown_file = snapshot.get("markdown_file")
    markdown_sha = snapshot.get("markdown_sha256")
    if markdown_file is not None or markdown_sha is not None:
        _require(markdown_file is not None and markdown_sha is not None, errors, label, "markdown_file and markdown_sha256 must be supplied together")
        _validate_file_pointer(
            task_dir,
            attempt_dir,
            markdown_file,
            markdown_sha,
            f"{label}.markdown_file",
            errors,
            registered_artifacts=registered_artifacts,
        )
        record = artifact_records.get(str(markdown_file))
        _require(record is not None, errors, f"{label}.markdown_file", "snapshot Markdown artifact is absent from receipt artifacts")
        if record is not None:
            _require(record.get("sha256") == markdown_sha, errors, f"{label}.markdown_file", "snapshot Markdown hash disagrees with receipt artifact")
            _require(record.get("provider") == snapshot.get("provider"), errors, f"{label}.markdown_file", "snapshot Markdown provider disagrees with snapshot")
            _require(record.get("kind") == "markdown", errors, f"{label}.markdown_file", "snapshot Markdown artifact must be a markdown record")
            _require(record.get("source_url") == expected_url, errors, f"{label}.markdown_file", "snapshot Markdown must retain the requested page URL")
    return snapshot


def _selected_snapshot(
    receipt: Mapping[str, Any],
    *,
    task_dir: Path,
    attempt_dir: Path,
    label: str,
    errors: list[str],
    registered_artifacts: set[str] | None,
    artifact_records: Mapping[str, Mapping[str, Any]],
    expected_url: str,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> Mapping[str, Any] | None:
    snapshots = receipt.get("snapshots")
    _require(isinstance(snapshots, list), errors, label, "receipt snapshots must be an array")
    validated: list[Mapping[str, Any]] = []
    if isinstance(snapshots, list):
        for index, snapshot in enumerate(snapshots):
            checked = _validate_snapshot(
                snapshot,
                task_dir=task_dir,
                attempt_dir=attempt_dir,
                label=f"{label}.snapshots[{index}]",
                errors=errors,
                registered_artifacts=registered_artifacts,
                artifact_records=artifact_records,
                expected_url=expected_url,
                start_utc=start_utc,
                end_utc=end_utc,
            )
            if checked is not None:
                validated.append(checked)
    selected = receipt.get("selected_snapshot")
    if selected is None:
        return None
    checked_selected = _validate_snapshot(
        selected,
        task_dir=task_dir,
        attempt_dir=attempt_dir,
        label=f"{label}.selected_snapshot",
        errors=errors,
        registered_artifacts=registered_artifacts,
        artifact_records=artifact_records,
        expected_url=expected_url,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    if checked_selected is None:
        return None
    selected_id = checked_selected.get("snapshot_id")
    matches = [item for item in validated if item.get("snapshot_id") == selected_id]
    _require(len(matches) == 1, errors, label, "selected_snapshot must match exactly one snapshots entry")
    return checked_selected


def _validate_receipt_artifacts(
    task_dir: Path,
    attempt_dir: Path,
    artifacts: object,
    *,
    registered_artifacts: set[str] | None,
    errors: list[str],
) -> dict[str, Mapping[str, Any]]:
    """Validate every receipt artifact and index it by its task-relative path."""

    _require(isinstance(artifacts, list), errors, str(attempt_dir / "web_history"), "artifacts must be an array")
    records: dict[str, Mapping[str, Any]] = {}
    if not isinstance(artifacts, list):
        return records
    for index, item in enumerate(artifacts):
        label = f"{attempt_dir / 'web_history'}.artifacts[{index}]"
        _require(isinstance(item, Mapping), errors, label, "artifact record must be an object")
        if not isinstance(item, Mapping):
            continue
        _require(ARTIFACT_REQUIRED <= set(item), errors, label, "artifact record is missing provenance fields")
        path_value = item.get("file")
        digest = item.get("sha256")
        provider = item.get("provider")
        _require(provider in ARTIFACT_PROVIDERS, errors, label, "artifact provider is invalid")
        _require(_nonempty(item.get("kind")), errors, label, "artifact kind is required")
        _require(_nonempty(item.get("source_url")), errors, label, "artifact source_url is required")
        path = _validate_file_pointer(
            task_dir,
            attempt_dir,
            path_value,
            digest,
            label,
            errors,
            registered_artifacts=registered_artifacts,
        )
        if path is None:
            continue
        try:
            relative = path.relative_to(task_dir.resolve()).as_posix()
        except ValueError:
            continue
        _require(relative not in records, errors, label, "artifact path is duplicated")
        records[relative] = item
    return records


def _validate_pdf_ocr_chain(
    task_dir: Path,
    attempt_dir: Path,
    result: Mapping[str, Any],
    attempt: Mapping[str, Any] | None,
    selected: Mapping[str, Any],
    expected_body_file: str,
    expected_body_sha256: str,
    *,
    registered_artifacts: set[str] | None,
    errors: list[str],
) -> None:
    """Bind the archived PDF bytes to the existing Fetch OCR bridge.

    The Fetch preserves the exact JSON summary returned by
    ``ocr_cli_bridge.run_bridge`` under ``ocr_bridge``.  That summary records
    task-relative ``input_file``/``output_file`` paths and the provider
    attempts.  The archive content hash is checked against the bridge input
    bytes; the final Fetch Markdown may be copied after the bridge, so its
    hash is checked against the bridge output bytes rather than the PDF.
    """

    label = str(attempt_dir / "web_history.pdf_ocr")
    content_file = selected.get("content_file")
    content_sha = selected.get("content_sha256")
    _require(isinstance(content_file, str) and isinstance(content_sha, str), errors, label, "selected PDF content pointer is incomplete")
    if not isinstance(content_file, str) or not isinstance(content_sha, str):
        return
    content_path = _safe_relative(task_dir, content_file, f"{label}.archive_pdf", errors)
    content_is_file = _regular_file(content_path, f"{label}.archive_pdf", errors)
    content_magic = False
    if content_is_file and content_path is not None:
        try:
            content_magic = content_path.read_bytes()[:5] == b"%PDF-"
        except OSError as exc:
            _error(errors, f"{label}.archive_pdf", f"cannot read selected archive content: {exc}")
    _require(content_magic, errors, label, "selected archive content is not a PDF payload")
    bridge = result.get("ocr_bridge")
    _require(isinstance(bridge, Mapping), errors, label, "PDF history Fetch must preserve the OCR bridge summary under ocr_bridge")
    if not isinstance(bridge, Mapping):
        return
    _require(set(bridge) == OCR_BRIDGE_KEYS, errors, label, "ocr_bridge fields are non-canonical")
    _require(bridge.get("status") == "success", errors, label, "ocr_bridge status must be success")
    _require(bridge.get("provider") in OCR_PROVENANCE, errors, label, "ocr_bridge provider is invalid")
    _require(type(bridge.get("fallback_used")) is bool, errors, label, "ocr_bridge fallback_used must be boolean")
    _require(bridge.get("file_type") == "pdf", errors, label, "ocr_bridge file_type must be pdf")
    _require(type(bridge.get("char_count")) is int and bridge.get("char_count") > 0, errors, label, "ocr_bridge char_count is invalid")
    bridge_input = bridge.get("input_file")
    bridge_output = bridge.get("output_file")
    input_path = _safe_relative(task_dir, bridge_input, f"{label}.input_file", errors)
    output_path = _safe_relative(task_dir, bridge_output, f"{label}.output_file", errors)
    for path, path_label in ((input_path, f"{label}.input_file"), (output_path, f"{label}.output_file")):
        if path is not None:
            try:
                path.relative_to(attempt_dir.resolve())
            except ValueError:
                _error(errors, path_label, "OCR bridge path must stay inside the Fetch attempt")
            _regular_file(path, path_label, errors)
    input_hash = _sha256(input_path) if input_path is not None else None
    output_hash = _sha256(output_path) if output_path is not None else None
    _require(input_hash == content_sha, errors, label, "archived PDF bytes are not bound to the OCR bridge input")
    _require(output_hash == expected_body_sha256, errors, label, "Fetch Markdown hash is not bound to the OCR bridge output")
    if registered_artifacts is not None:
        _require(isinstance(bridge_input, str) and bridge_input in registered_artifacts, errors, label, "OCR bridge input is not registered in attempt artifact_files")
        _require(isinstance(bridge_output, str) and bridge_output in registered_artifacts, errors, label, "OCR bridge output is not registered in attempt artifact_files")
        _require(expected_body_file in registered_artifacts, errors, label, "Fetch Markdown is not registered in attempt artifact_files")
    if output_path is not None:
        try:
            text = output_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            _error(errors, f"{label}.output_file", f"OCR bridge output is not readable text: {exc}")
        else:
            _require(len(text) == bridge.get("char_count"), errors, label, "ocr_bridge char_count does not match output bytes")

    bridge_attempts = bridge.get("attempts")
    _require(isinstance(bridge_attempts, list) and bool(bridge_attempts), errors, label, "ocr_bridge attempts must be a non-empty array")
    if not isinstance(bridge_attempts, list):
        return
    for index, item in enumerate(bridge_attempts):
        attempt_label = f"{label}.attempts[{index}]"
        _require(isinstance(item, Mapping), errors, attempt_label, "OCR bridge attempt must be an object")
        if isinstance(item, Mapping):
            _require(set(item) >= {"source", "status"}, errors, attempt_label, "OCR bridge attempt requires source and status")
            _require(item.get("source") in OCR_PROVENANCE, errors, attempt_label, "OCR bridge attempt source is invalid")
            _require(item.get("status") in {"success", "failed"}, errors, attempt_label, "OCR bridge attempt status is invalid")
    successful = [item for item in bridge_attempts if isinstance(item, Mapping) and item.get("status") == "success" and item.get("source") == bridge.get("provider")]
    _require(len(successful) == 1, errors, label, "ocr_bridge must contain exactly one successful final provider attempt")
    if bridge.get("fallback_used") is False:
        _require(len(bridge_attempts) == 1, errors, label, "ocr_bridge without fallback must contain one provider attempt")
    else:
        _require(len(bridge_attempts) == 2, errors, label, "ocr_bridge fallback must contain exactly two provider attempts")
        if len(bridge_attempts) == 2 and all(isinstance(item, Mapping) for item in bridge_attempts):
            _require(bridge_attempts[0].get("status") == "failed", errors, label, "ocr_bridge fallback first provider attempt must fail")
            _require(bridge_attempts[1].get("status") == "success", errors, label, "ocr_bridge fallback final provider attempt must succeed")


def validate_archive_receipt(
    task_dir: Path,
    attempt_dir: Path,
    evidence: Mapping[str, Any],
    *,
    expected_url: str,
    expected_cutoff: str | None,
    expected_body_file: str | None = None,
    expected_body_sha256: str | None = None,
    method: str | None = None,
    result: Mapping[str, Any] | None = None,
    attempt: Mapping[str, Any] | None = None,
    errors: list[str],
) -> Mapping[str, Any] | None:
    """Validate one immutable receipt and return its selected snapshot."""

    label = str(attempt_dir / "web_history")
    _require(set(evidence) == ARCHIVE_EVIDENCE_KEYS, errors, label, "archive_evidence fields are non-canonical")
    receipt_file = _safe_relative(task_dir, evidence.get("result_file"), f"{label}.result_file", errors)
    try:
        if receipt_file is not None:
            receipt_file.relative_to(attempt_dir.resolve())
    except ValueError:
        _error(errors, f"{label}.result_file", "receipt must stay inside the Fetch attempt")
    _require(isinstance(evidence.get("result_sha256"), str) and SHA256_RE.fullmatch(evidence.get("result_sha256", "")) is not None, errors, label, "archive receipt SHA-256 is invalid")
    if receipt_file is None or not _regular_file(receipt_file, f"{label}.result_file", errors):
        return None
    expected_receipt_sha = evidence.get("result_sha256")
    _require(_sha256(receipt_file) == expected_receipt_sha, errors, label, "archive receipt SHA-256 does not match bytes")
    receipt = _load_json(receipt_file, errors, f"{label}.result_file")
    if receipt is None:
        return None
    _require(set(receipt) == RECEIPT_KEYS, errors, label, "archive receipt fields are incomplete or non-canonical")
    _require(receipt.get("schema_version") == CONTRACT_VERSION, errors, label, "archive receipt schema_version must be 1")
    _require(receipt.get("tool") == TOOL, errors, label, "archive receipt tool must be mcp__web_history__check_web_history")
    archive_status = receipt.get("archive_status")
    _require(archive_status in ARCHIVE_STATUSES, errors, label, "archive_status is invalid")
    mode, start_utc, end_utc = _validate_query(
        receipt.get("query"),
        expected_url=expected_url,
        expected_cutoff=expected_cutoff,
        label=f"{label}.query",
        errors=errors,
    )
    provider_results = receipt.get("provider_results")
    _require(isinstance(provider_results, list) and bool(provider_results), errors, label, "provider_results must be a non-empty array")
    _require(isinstance(receipt.get("coverage"), Mapping), errors, label, "coverage must be an object")
    coverage = receipt.get("coverage")
    if isinstance(coverage, Mapping):
        _require(coverage.get("cc_batch_limit") == 12, errors, label, "coverage.cc_batch_limit must be 12")
        for key in ("cc_batches_queried", "wayback_capture_attempts", "common_crawl_capture_attempts"):
            if key in coverage:
                _require(type(coverage.get(key)) is int and coverage.get(key) >= 0, errors, label, f"coverage.{key} must be a non-negative integer")
        _require(type(coverage.get("complete")) is bool, errors, label, "coverage.complete must be boolean")
        _require(_nonempty(coverage.get("stop_reason")), errors, label, "coverage.stop_reason is required")
    registered_artifacts: set[str] | None = None
    if isinstance(attempt, Mapping):
        _require(isinstance(attempt.get("artifact_files"), list), errors, label, "history Fetch attempt must register artifact_files")
        if isinstance(attempt.get("artifact_files"), list):
            registered_artifacts = {item for item in attempt.get("artifact_files", []) if isinstance(item, str)}
    artifact_records = _validate_receipt_artifacts(
        task_dir,
        attempt_dir,
        receipt.get("artifacts"),
        registered_artifacts=registered_artifacts,
        errors=errors,
    )
    if isinstance(provider_results, list):
        for index, provider_result in enumerate(provider_results):
            provider_label = f"{label}.provider_results[{index}]"
            _require(isinstance(provider_result, Mapping), errors, provider_label, "provider result must be an object")
            if not isinstance(provider_result, Mapping):
                continue
            provider = provider_result.get("provider")
            _require(provider in ARTIFACT_PROVIDERS, errors, provider_label, "provider result provider is invalid")
            _require(_nonempty(provider_result.get("status")), errors, provider_label, "provider result status is required")
            index_file = provider_result.get("index_file")
            index_sha = provider_result.get("index_sha256")
            if index_file is not None or index_sha is not None:
                index_path = _validate_file_pointer(
                    task_dir,
                    attempt_dir,
                    index_file,
                    index_sha,
                    f"{provider_label}.index_file",
                    errors,
                    registered_artifacts=registered_artifacts,
                )
                if index_path is not None:
                    try:
                        index_rel = index_path.relative_to(task_dir.resolve()).as_posix()
                    except ValueError:
                        index_rel = ""
                    record = artifact_records.get(index_rel)
                    _require(record is not None, errors, provider_label, "provider index is absent from receipt artifacts")
                    if record is not None:
                        _require(record.get("provider") == provider, errors, provider_label, "provider index artifact provider mismatch")
                        _require("index" in str(record.get("kind", "")).lower(), errors, provider_label, "provider index artifact kind must identify an index response")
            elif provider_result.get("status") not in {"error", "incomplete", "not_queried", "skipped"}:
                _error(errors, provider_label, "successful provider result must preserve its raw index artifact")
    selected = _selected_snapshot(
        receipt,
        task_dir=task_dir,
        attempt_dir=attempt_dir,
        label=label,
        errors=errors,
        registered_artifacts=registered_artifacts,
        artifact_records=artifact_records,
        expected_url=expected_url,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    selected_id = evidence.get("selected_snapshot_id")
    if selected_id is None:
        _require(receipt.get("selected_snapshot") is None, errors, label, "null selected_snapshot_id requires null receipt selected_snapshot")
        _require(archive_status in {"index_only", "no_match", "incomplete", "error"}, errors, label, "receipt with no selected snapshot cannot claim found_content")
    else:
        _require(_nonempty(selected_id), errors, label, "selected_snapshot_id must be a non-empty string or null")
        _require(selected is not None, errors, label, "selected_snapshot_id requires a validated selected_snapshot")
        if selected is not None:
            _require(selected.get("snapshot_id") == selected_id, errors, label, "selected_snapshot_id does not match receipt selected_snapshot")
        _require(archive_status == "found_content", errors, label, "selected snapshot requires archive_status=found_content")
        if isinstance(expected_body_file, str) and isinstance(expected_body_sha256, str) and selected is not None:
            mime = str(selected.get("mime_type", "")).casefold()
            if method == "archive_snapshot_pdf_ocr":
                _require("pdf" in mime, errors, label, "archive_snapshot_pdf_ocr requires a PDF selected snapshot")
                _validate_pdf_ocr_chain(
                    task_dir,
                    attempt_dir,
                    result=result or {},
                    attempt=attempt,
                    selected=selected,
                    expected_body_file=expected_body_file,
                    expected_body_sha256=expected_body_sha256,
                    registered_artifacts=registered_artifacts,
                    errors=errors,
                )
            elif method == "archive_snapshot":
                if "html" in mime:
                    normalized_hash = selected.get("markdown_sha256")
                    _require(isinstance(normalized_hash, str) and SHA256_RE.fullmatch(normalized_hash), errors, label, "HTML historical snapshot requires markdown_sha256")
                else:
                    normalized_hash = selected.get("content_sha256")
                _require(expected_body_sha256 == normalized_hash, errors, label, "selected Fetch body hash must bind to the selected normalized/content artifact")
                _require(expected_body_file != selected.get("raw_file"), errors, label, "selected Fetch body cannot point to raw archive bytes")
    if selected is not None and mode == "corroborate_claimed_date":
        claimed = receipt.get("query", {}).get("claimed_publication_date") if isinstance(receipt.get("query"), Mapping) else None
        _require(isinstance(claimed, str) and DATE_RE.fullmatch(claimed) is not None, errors, label, "corroboration receipt must preserve claimed_publication_date")
    return selected


def history_enabled(result: Mapping[str, Any] | None) -> bool:
    if not isinstance(result, Mapping):
        return False
    # The external-document template exposes these fields as nullable
    # optional slots.  Presence of a null slot is therefore legacy/manual
    # Fetch output, not a request to validate an archive receipt.  A non-null
    # contract marker/evidence pointer, or an archive method, is the semantic
    # opt-in used by the workflow.
    return (
        result.get("web_history_contract_version") is not None
        or result.get("archive_evidence") is not None
        or result.get("method") in HISTORY_METHODS
    )


def validate_history_fetch(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    result: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    attempt: Mapping[str, Any] | None = None,
    errors: list[str],
) -> Mapping[str, Any] | None:
    """Validate history fields on one Fetch result.

    Returns the selected snapshot, or ``None`` when the archive lookup has no
    usable historical body.  Legacy Fetch results simply pass through.
    """

    label = str(result_path)
    if not history_enabled(result):
        return None
    _require(result.get("web_history_contract_version") == CONTRACT_VERSION, errors, label, "web_history_contract_version must be 1")
    evidence = result.get("archive_evidence")
    _require(isinstance(evidence, Mapping), errors, label, "history-enabled Fetch requires archive_evidence")
    method = result.get("method")
    if method in HISTORY_METHODS:
        _require(result.get("source_type") == "web_search", errors, label, "archive Fetch must use source_type=web_search")
        _require(result.get("status") == "success", errors, label, "selected archive Fetch must be successful")
    if not isinstance(evidence, Mapping):
        return None
    binding = result.get("web_search_binding")
    expected_url = binding.get("url") if isinstance(binding, Mapping) else result.get("source_path")
    _require(_nonempty(expected_url), errors, label, "history-enabled Fetch requires an exact candidate URL")
    cutoff = state.get("prior_art_cutoff_date")
    fulltext_file = result.get("file_path") if isinstance(result.get("file_path"), str) else None
    fulltext_sha = _sha256(task_dir / fulltext_file) if fulltext_file else None
    selected = validate_archive_receipt(
        task_dir,
        attempt_dir,
        evidence,
        expected_url=str(expected_url),
        expected_cutoff=cutoff if isinstance(cutoff, str) else None,
        expected_body_file=fulltext_file,
        expected_body_sha256=fulltext_sha,
        method=method if isinstance(method, str) else None,
        result=result,
        attempt=attempt,
        errors=errors,
    )
    selected_id = evidence.get("selected_snapshot_id")
    if selected_id is not None:
        _require(method in HISTORY_METHODS, errors, label, "a selected archive snapshot requires an archive Fetch method")
        _require(result.get("status") == "success", errors, label, "a selected archive snapshot requires successful Fetch")
    elif method in HISTORY_METHODS:
        _error(errors, label, "archive Fetch method requires selected historical content")
    # `find_pre_cutoff_version` with no body is a lead.  It may carry no
    # formal body, while corroboration can keep the exact current-page body.
    return selected


def history_compare_metadata(fetch_result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return compact archive provenance for Compare/Judge/Report payloads."""

    if not history_enabled(fetch_result):
        return None
    evidence = fetch_result.get("archive_evidence")
    if not isinstance(evidence, Mapping):
        return None
    return {
        "web_history_contract_version": fetch_result.get("web_history_contract_version"),
        "archive_evidence": {
            "result_file": evidence.get("result_file"),
            "result_sha256": evidence.get("result_sha256"),
            "selected_snapshot_id": evidence.get("selected_snapshot_id"),
        },
    }
