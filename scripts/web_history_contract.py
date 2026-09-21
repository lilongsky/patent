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

# A history request is a workflow decision made before the Fetch agent runs.
# Keep this decision separate from the MCP receipt (whose v1 shape is frozen)
# and from the Fetch result's nullable history fields.  The case contract
# enables the new workflow, while the attempt marker below identifies the
# attempts that must carry this decision; old completed artifacts remain
# readable without a fabricated trigger.
HISTORY_WORKFLOW_MIN_VERSION = 6
HISTORY_DISPATCH_VERSION = 1
HISTORY_TRIGGER_REQUIRED_KEYS = {
    "page_claim_before_cutoff",
    "high_relevance",
    "claimed_publication_date",
    "claimed_date_evidence",
    "relevance_basis",
}
HISTORY_TRIGGER_OPTIONAL_KEYS = {
    # These are handoff assertions, not independent evidence.  When present
    # they are checked against the exact WebSearch binding/candidate.
    "candidate_id",
    "url",
    "target_feature_ids",
}
HISTORY_TRIGGER_KEYS = HISTORY_TRIGGER_REQUIRED_KEYS | HISTORY_TRIGGER_OPTIONAL_KEYS
HISTORY_RELEVANCE_BASIS_KEYS = {
    "source",
    "reason",
    "result_file",
    "result_sha256",
    "candidate_id",
    "feature_ids",
}
HISTORY_CLAIM_EVIDENCE_KEYS = {"source", "location", "quote"}
HISTORY_METADATA_KEYS = {
    "web_history_contract_version",
    "archive_evidence",
    "historical_query",
    "historical_snapshot",
    "historical_coverage",
    "archive_status",
    "selected_body_publication_date",
    "current_page_publication_date",
    "current_page_publication_date_evidence",
}

# A checked runtime terminalization can leave a history-dispatched Fetch with
# no result bytes at all.  This is a state disclosure, not a provider/service
# failure claim: no registered result hash is available, and no receipt or
# body is verified/selected by this projection.
STATE_RUNTIME_FAILURE_SOURCE = "workflow_state/runtime_record"
STATE_RUNTIME_FAILURE_REASON = "runtime_terminated_without_result"

# The state updater records this only after it has preserved an immutable Web
# Fetch result and captured the validator's hard errors.  It is a failure
# disclosure marker, never a replacement for a verified history receipt.
FETCH_VALIDATION_REJECTION_SOURCE = "workflow_state/fetch_validation_rejection"
FETCH_VALIDATION_REJECTION_REASON = "fetch_result_rejected_by_validator"

# These fields identify the query itself.  ``derived_utc_bounds`` may also
# carry service-generated local display fields; those are checked for validity
# by ``_validate_query`` but are deliberately excluded from the binding key.
HISTORY_QUERY_BINDING_KEYS = {
    "url",
    "prior_art_cutoff_date",
    "mode",
    "cutoff_timezone",
    "claimed_publication_date",
    "claimed_date_evidence",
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


def history_workflow_enabled(state: Mapping[str, Any] | None) -> bool:
    """Return whether the explicit contract-6 history dispatch applies.

    The check intentionally uses an authoritative case marker rather than
    looking at result fields.  A result may be a legacy artifact, and a
    nullable ``archive_evidence`` slot must never opt an old case into a new
    dispatch contract.
    """

    return (
        isinstance(state, Mapping)
        and type(state.get("contract_version")) is int
        and state.get("contract_version") >= HISTORY_WORKFLOW_MIN_VERSION
    )


def web_fetch_registration(
    task: Mapping[str, Any] | None,
    attempt: Mapping[str, Any] | None = None,
) -> bool:
    """Identify a Fetch registration whose source is a WebSearch candidate.

    This reads registration metadata only.  It does not infer a Web source
    from an optional result field, which is important for the new dispatch
    gate and for legacy result compatibility.
    """

    values = [value for value in (task, attempt) if isinstance(value, Mapping)]
    for value in values:
        if value.get("source_web_search_task_key") is not None:
            return True
        if value.get("source_type") == "web_search":
            return True
        if isinstance(value.get("web_search_binding"), Mapping):
            return True
    return False


def history_dispatch_required(
    state: Mapping[str, Any] | None,
    task: Mapping[str, Any] | None,
    attempt: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a running Fetch must carry the history dispatch decision."""

    return (
        history_workflow_enabled(state)
        and web_fetch_registration(task, attempt)
        and isinstance(attempt, Mapping)
        and attempt.get("status") == "running"
    )


def _validate_claim_evidence(
    value: object,
    *,
    label: str,
    errors: list[str],
    required: bool,
) -> Mapping[str, Any] | None:
    if value is None:
        _require(not required, errors, label, "claimed-date evidence is required")
        return None
    _require(isinstance(value, Mapping), errors, label, "claimed-date evidence must be an object")
    if not isinstance(value, Mapping):
        return None
    _require(set(value) == HISTORY_CLAIM_EVIDENCE_KEYS, errors, label, "claimed-date evidence fields are non-canonical")
    for field in ("source", "location", "quote"):
        _require(_nonempty(value.get(field)), errors, label, f"claimed-date evidence {field} is required")
    return value


def validate_current_page_observation(
    result: Mapping[str, Any],
    *,
    label: str,
    errors: list[str],
    required: bool,
) -> tuple[str | None, Mapping[str, Any] | None]:
    """Validate the separately recorded date observation from the live page.

    ``publication_date`` describes whichever body the Fetch returns and may
    therefore be absent or historical.  The two ``current_page_*`` fields
    identify the page read before an archive lookup and are the only fields
    post-Fetch trigger derivation may use.
    """

    if required:
        _require("current_page_publication_date" in result, errors, label, "current_page_publication_date is required")
        _require(
            "current_page_publication_date_evidence" in result,
            errors,
            label,
            "current_page_publication_date_evidence is required",
        )
    publication = result.get("current_page_publication_date")
    evidence = result.get("current_page_publication_date_evidence")
    if publication is not None:
        _parse_day(publication, f"{label}.publication_date", errors)
        normalized_evidence = _validate_claim_evidence(
            evidence,
            label=f"{label}.publication_date_evidence",
            errors=errors,
            required=True,
        )
    else:
        _require(evidence is None, errors, label, "null current page publication date requires null evidence")
        normalized_evidence = None

    method = result.get("method")
    if method in {"exact_url", "exact_url_pdf_ocr"}:
        _require(
            publication == result.get("publication_date"),
            errors,
            label,
            "current page publication date must equal exact-URL publication_date",
        )
        _require(
            evidence == result.get("publication_date_evidence"),
            errors,
            label,
            "current page publication-date evidence must equal exact-URL publication_date_evidence",
        )
    return publication if isinstance(publication, str) else None, normalized_evidence


def _validate_relevance_basis(
    value: object,
    *,
    label: str,
    errors: list[str],
    required: bool,
) -> Mapping[str, Any] | None:
    if value is None:
        _require(not required, errors, label, "high_relevance requires relevance_basis")
        return None
    _require(isinstance(value, Mapping), errors, label, "relevance_basis must be an object")
    if not isinstance(value, Mapping):
        return None
    _require(set(value) == HISTORY_RELEVANCE_BASIS_KEYS, errors, label, "relevance_basis fields are non-canonical")
    _require(value.get("source") in {"search", "coordinator"}, errors, label, "relevance_basis.source must be search or coordinator")
    _require(_nonempty(value.get("reason")), errors, label, "relevance_basis.reason is required")
    _require(_nonempty(value.get("result_file")), errors, label, "relevance_basis.result_file is required")
    result_sha = value.get("result_sha256")
    _require(isinstance(result_sha, str) and SHA256_RE.fullmatch(result_sha) is not None, errors, label, "relevance_basis.result_sha256 must be SHA-256")
    _require(_nonempty(value.get("candidate_id")), errors, label, "relevance_basis.candidate_id is required")
    features = value.get("feature_ids")
    _require(isinstance(features, list) and bool(features), errors, label, "relevance_basis.feature_ids must be a non-empty array")
    if isinstance(features, list):
        _require(all(_nonempty(item) for item in features), errors, label, "relevance_basis.feature_ids must contain non-empty strings")
        _require(len(features) == len(set(features)), errors, label, "relevance_basis.feature_ids must not contain duplicates")
    return value


def validate_historical_trigger(
    trigger: object,
    *,
    expected_cutoff: str | None,
    label: str,
    errors: list[str],
) -> dict[str, Any] | None:
    """Validate and normalize the coordinator's pre-Fetch history decision."""

    _require(isinstance(trigger, Mapping), errors, label, "historical_trigger must be an object")
    if not isinstance(trigger, Mapping):
        return None
    _require(
        set(trigger) <= HISTORY_TRIGGER_KEYS and HISTORY_TRIGGER_REQUIRED_KEYS <= set(trigger),
        errors,
        label,
        "historical_trigger fields are incomplete or non-canonical",
    )
    page_claim = trigger.get("page_claim_before_cutoff")
    high_relevance = trigger.get("high_relevance")
    _require(page_claim is None or type(page_claim) is bool, errors, label, "page_claim_before_cutoff must be boolean or null")
    _require(type(high_relevance) is bool, errors, label, "high_relevance must be boolean")
    if (page_claim is not None and type(page_claim) is not bool) or type(high_relevance) is not bool:
        return None

    cutoff_day = _parse_day(expected_cutoff, f"{label}.prior_art_cutoff_date", errors) if expected_cutoff is not None else None
    claimed = trigger.get("claimed_publication_date")
    claimed_day: date | None = None
    if claimed is not None:
        claimed_day = _parse_day(claimed, f"{label}.claimed_publication_date", errors)
    if page_claim is True:
        _require(claimed_day is not None, errors, label, "page_claim_before_cutoff requires claimed_publication_date")
        _require(cutoff_day is not None, errors, label, "page_claim_before_cutoff requires a valid prior-art cutoff")
        if claimed_day is not None and cutoff_day is not None:
            _require(claimed_day < cutoff_day, errors, label, "claimed_publication_date must precede prior-art cutoff")
    _validate_claim_evidence(
        trigger.get("claimed_date_evidence"),
        label=f"{label}.claimed_date_evidence",
        errors=errors,
        required=page_claim is True,
    )
    _validate_relevance_basis(
        trigger.get("relevance_basis"),
        label=f"{label}.relevance_basis",
        errors=errors,
        # Every new Web candidate records a Search/coordinator source and
        # reason, including the explicit high_relevance=false decision.
        required=True,
    )

    if "candidate_id" in trigger:
        _require(_nonempty(trigger.get("candidate_id")), errors, label, "historical_trigger.candidate_id must be non-empty")
    if "url" in trigger:
        parsed = urllib.parse.urlsplit(trigger.get("url")) if isinstance(trigger.get("url"), str) else None
        _require(
            isinstance(trigger.get("url"), str)
            and parsed is not None
            and parsed.scheme.lower() in {"http", "https"}
            and bool(parsed.netloc),
            errors,
            label,
            "historical_trigger.url must be an absolute HTTP(S) URL",
        )
    if "target_feature_ids" in trigger:
        features = trigger.get("target_feature_ids")
        _require(isinstance(features, list), errors, label, "historical_trigger.target_feature_ids must be an array")
        if isinstance(features, list):
            _require(all(_nonempty(item) for item in features), errors, label, "historical_trigger.target_feature_ids must contain non-empty strings")
            _require(len(features) == len(set(features)), errors, label, "historical_trigger.target_feature_ids must not contain duplicates")
    return dict(trigger)


def history_mode_for_trigger(trigger: Mapping[str, Any]) -> str:
    """Derive the sole MCP mode from a validated trigger."""

    if trigger.get("high_relevance") is True:
        return "find_pre_cutoff_version"
    if trigger.get("page_claim_before_cutoff") is True:
        return "corroborate_claimed_date"
    raise ValueError("historical_trigger must enable page claim or high relevance")


def derive_history_query(
    trigger: Mapping[str, Any],
    *,
    url: str,
    prior_art_cutoff_date: str,
    cutoff_timezone: str = DEFAULT_TIMEZONE,
) -> dict[str, Any]:
    """Build the exact service query shape from a validated trigger."""

    mode = history_mode_for_trigger(trigger)
    cutoff_errors: list[str] = []
    cutoff_day = _parse_day(
        prior_art_cutoff_date,
        "historical_query.prior_art_cutoff_date",
        cutoff_errors,
    )
    try:
        zone = ZoneInfo(cutoff_timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("historical_query.cutoff_timezone must be a valid IANA timezone") from exc
    if cutoff_day is None:
        raise ValueError("historical_query.prior_art_cutoff_date must use YYYYMMDD")
    end_utc = datetime.combine(cutoff_day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    start_utc = None
    if trigger.get("high_relevance") is not True:
        claimed_value = trigger.get("claimed_publication_date")
        if not isinstance(claimed_value, str):
            raise ValueError("corroboration requires claimed_publication_date")
        claimed_date = datetime.strptime(claimed_value, "%Y%m%d").date()
        start_utc = datetime.combine(claimed_date, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    query: dict[str, Any] = {
        "url": url,
        "prior_art_cutoff_date": prior_art_cutoff_date,
        "mode": mode,
        "cutoff_timezone": cutoff_timezone,
        "claimed_publication_date": trigger.get("claimed_publication_date"),
        "claimed_date_evidence": trigger.get("claimed_date_evidence"),
        "derived_utc_bounds": {
            "start_utc": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ") if start_utc is not None else None,
            "end_utc_exclusive": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    check_errors: list[str] = []
    _validate_query(
        query,
        expected_url=url,
        expected_cutoff=prior_art_cutoff_date,
        label="historical_query",
        errors=check_errors,
    )
    if check_errors:
        raise ValueError("; ".join(check_errors))
    return query


def validate_history_query_dispatch(
    query: object,
    trigger: Mapping[str, Any],
    *,
    expected_url: str,
    expected_cutoff: str,
    label: str,
    errors: list[str],
) -> dict[str, Any] | None:
    """Check a registered/returned query against its trigger and binding."""

    mode, _start, _end = _validate_query(
        query,
        expected_url=expected_url,
        expected_cutoff=expected_cutoff,
        label=label,
        errors=errors,
    )
    expected_mode = None
    try:
        expected_mode = history_mode_for_trigger(trigger)
    except ValueError as exc:
        _error(errors, label, str(exc))
    if expected_mode is not None:
        _require(mode == expected_mode, errors, label, "query mode does not match historical_trigger")
    if isinstance(query, Mapping):
        _require(query.get("claimed_publication_date") == trigger.get("claimed_publication_date"), errors, label, "query claimed_publication_date does not match historical_trigger")
        _require(query.get("claimed_date_evidence") == trigger.get("claimed_date_evidence"), errors, label, "query claimed_date_evidence does not match historical_trigger")
        try:
            expected_query = derive_history_query(
                trigger,
                url=expected_url,
                prior_art_cutoff_date=expected_cutoff,
            )
        except (TypeError, ValueError) as exc:
            _error(errors, label, f"cannot derive canonical history query: {exc}")
        else:
            history_query_binding_matches(
                query,
                expected_query,
                label=label,
                errors=errors,
            )
        return dict(query)
    return None


def derive_post_fetch_history_dispatch(
    projection: Mapping[str, Any] | None,
    result: Mapping[str, Any],
    *,
    prior_art_cutoff_date: str,
    label: str,
    errors: list[str],
) -> dict[str, Any] | None:
    """Apply the one post-Fetch history upgrade allowed by the dispatch.

    A coordinator may leave ``page_claim_before_cutoff`` unknown while the
    Fetch agent reads the current page.  If that body supplies a canonical
    publication date before the cutoff, the same dispatch becomes a claimed
    date corroboration query.  All callers use this helper so the Fetch,
    Compare, and Report paths cannot derive different receipts.
    """

    if not isinstance(projection, Mapping):
        return None
    current_date, current_evidence = validate_current_page_observation(
        result,
        label=f"{label}.current_page",
        errors=errors,
        required=True,
    )
    trigger = projection.get("historical_trigger")
    if not isinstance(trigger, Mapping):
        return dict(projection)
    effective_projection = dict(projection)
    effective_projection["historical_trigger"] = dict(trigger)
    if trigger.get("page_claim_before_cutoff") is True:
        _require(
            current_date == trigger.get("claimed_publication_date"),
            errors,
            label,
            "current page publication date does not match the pre-registered early claim",
        )
        _require(
            current_evidence == trigger.get("claimed_date_evidence"),
            errors,
            label,
            "current page publication evidence does not match the pre-registered early claim",
        )
        return effective_projection

    cutoff_errors: list[str] = []
    cutoff_day = _parse_day(prior_art_cutoff_date, f"{label}.prior_art_cutoff_date", cutoff_errors)
    publication_day = _parse_day(current_date, f"{label}.current_page_publication_date", cutoff_errors) if current_date is not None else None
    if cutoff_errors:
        errors.extend(cutoff_errors)
        return effective_projection
    effective = dict(trigger)
    effective["page_claim_before_cutoff"] = (
        None
        if publication_day is None or cutoff_day is None
        else publication_day < cutoff_day
    )
    if current_date is not None:
        effective["claimed_publication_date"] = current_date
        effective["claimed_date_evidence"] = current_evidence
    normalized_errors: list[str] = []
    normalized = validate_historical_trigger(
        effective,
        expected_cutoff=prior_art_cutoff_date,
        label=f"{label}.historical_trigger",
        errors=normalized_errors,
    )
    if normalized is None or normalized_errors:
        errors.extend(normalized_errors)
        return effective_projection
    candidate = projection.get("candidate")
    candidate_url = candidate.get("url") if isinstance(candidate, Mapping) else None
    if not _nonempty(candidate_url):
        _error(errors, label, "post-Fetch early page claim has no exact candidate URL")
        return effective_projection
    effective_projection["historical_trigger"] = normalized
    if normalized.get("high_relevance") is True or normalized.get("page_claim_before_cutoff") is True:
        try:
            effective_projection["historical_query"] = derive_history_query(
                normalized,
                url=str(candidate_url),
                prior_art_cutoff_date=prior_art_cutoff_date,
            )
        except (TypeError, ValueError) as exc:
            _error(errors, label, f"cannot derive post-Fetch history query: {exc}")
    else:
        effective_projection["historical_query"] = None
    return effective_projection


def _validate_relevance_basis_binding(
    task_dir: Path,
    state: Mapping[str, Any],
    basis: Mapping[str, Any],
    *,
    expected_url: str | None,
    trigger: Mapping[str, Any],
    label: str,
    errors: list[str],
) -> Mapping[str, Any] | None:
    """Bind Search/coordinator relevance evidence to one selected Web result."""

    result_file = basis.get("result_file")
    result_path = _safe_relative(task_dir, result_file, f"{label}.result_file", errors)
    if result_path is None or not _regular_file(result_path, f"{label}.result_file", errors):
        return None
    result_sha = basis.get("result_sha256")
    _require(_sha256(result_path) == result_sha, errors, label, "relevance_basis.result_sha256 does not match result bytes")
    web_result = _load_json(result_path, errors, f"{label}.result_file")
    if web_result is None:
        return None
    _require(web_result.get("source") == "web", errors, label, "relevance_basis must point to a WebSearch result")
    _require(web_result.get("provider_status") == "success" and web_result.get("outcome") == "accepted", errors, label, "relevance_basis must point to an accepted WebSearch result")
    task_key = web_result.get("task_key")
    tasks = state.get("tasks")
    web_task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
    _require(isinstance(web_task, Mapping) and web_task.get("agent") == "search", errors, label, "relevance_basis WebSearch task is not registered")
    if isinstance(web_task, Mapping):
        _require(web_task.get("selected_attempt") == web_result.get("attempt_id"), errors, label, "relevance_basis must point to the selected WebSearch attempt")
        attempts = web_task.get("attempts")
        selected_attempt = next((item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == web_result.get("attempt_id")), None) if isinstance(attempts, list) else None
        _require(isinstance(selected_attempt, Mapping), errors, label, "relevance_basis selected WebSearch attempt is missing")
        if isinstance(selected_attempt, Mapping):
            _require(selected_attempt.get("output_file") == str(result_path.relative_to(task_dir.resolve())), errors, label, "relevance_basis result_file does not match selected WebSearch attempt")

    candidate_id = basis.get("candidate_id")
    candidates: list[Mapping[str, Any]] = []
    queries = web_result.get("queries")
    for query in queries if isinstance(queries, list) else []:
        if not isinstance(query, Mapping):
            continue
        for candidate in query.get("candidates", []) if isinstance(query.get("candidates"), list) else []:
            if isinstance(candidate, Mapping) and candidate.get("candidate_id") == candidate_id:
                candidates.append(candidate)
    _require(len(candidates) == 1, errors, label, "relevance_basis must identify exactly one WebSearch candidate")
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    if expected_url is not None:
        _require(candidate.get("url") == expected_url, errors, label, "relevance_basis candidate URL does not match the Fetch candidate")
    trigger_candidate = trigger.get("candidate_id")
    if trigger_candidate is not None:
        _require(trigger_candidate == candidate_id, errors, label, "historical_trigger.candidate_id does not match relevance_basis")
    trigger_url = trigger.get("url")
    if trigger_url is not None:
        _require(candidate.get("url") == trigger_url, errors, label, "historical_trigger.url does not match relevance_basis candidate")
    target_features = trigger.get("target_feature_ids")
    basis_features = basis.get("feature_ids")
    if isinstance(target_features, list):
        _require(basis_features == target_features, errors, label, "relevance_basis.feature_ids does not match historical_trigger.target_feature_ids")
    return candidate


def validate_history_dispatch(
    task_dir: Path,
    state: Mapping[str, Any],
    task: Mapping[str, Any] | None,
    attempt: Mapping[str, Any] | None,
    *,
    result: Mapping[str, Any] | None = None,
    errors: list[str],
) -> dict[str, Any] | None:
    """Validate one contract-6 Fetch history dispatch and return its projection.

    The projection is suitable for a dispatch envelope or downstream
    metadata.  It is derived from the registered trigger and selected
    WebSearch candidate; no result-only marker can satisfy this gate.
    """

    label = str(task_dir / "historical_dispatch")
    if not isinstance(attempt, Mapping):
        _error(errors, label, "new Web Fetch requires a registered attempt")
        return None
    _require(
        attempt.get("history_dispatch_version") == HISTORY_DISPATCH_VERSION,
        errors,
        label,
        "new Web Fetch requires history_dispatch_version=1",
    )
    _require(
        "historical_trigger" in attempt,
        errors,
        label,
        "new Web Fetch attempt must register historical_trigger",
    )
    # The attempt is the immutable unit.  A task-level copy may describe an
    # earlier attempt and must not freeze the decision for a later retry.
    source_values = [attempt] if "historical_trigger" in attempt else []
    _require(bool(source_values), errors, label, "new Web Fetch requires a registered historical_trigger")
    if not source_values:
        return None
    trigger = validate_historical_trigger(
        source_values[0].get("historical_trigger"),
        expected_cutoff=state.get("prior_art_cutoff_date") if isinstance(state.get("prior_art_cutoff_date"), str) else None,
        label=f"{label}.historical_trigger",
        errors=errors,
    )
    if trigger is None:
        return None
    cutoff = state.get("prior_art_cutoff_date")
    _require(isinstance(cutoff, str), errors, label, "history dispatch requires prior_art_cutoff_date")
    if not isinstance(cutoff, str):
        return None
    bindings = [value.get("web_search_binding") for value in (task, attempt, result) if isinstance(value, Mapping) and isinstance(value.get("web_search_binding"), Mapping)]
    urls = [binding.get("url") for binding in bindings if isinstance(binding, Mapping) and _nonempty(binding.get("url"))]
    trigger_url = trigger.get("url")
    expected_url = str(urls[0]) if urls else (str(trigger_url) if _nonempty(trigger_url) else None)
    if urls:
        _require(len(set(urls)) == 1, errors, label, "registered WebSearch binding URLs differ")
    basis = trigger.get("relevance_basis")
    candidate = None
    if isinstance(basis, Mapping):
        candidate = _validate_relevance_basis_binding(
            task_dir,
            state,
            basis,
            expected_url=expected_url,
            trigger=trigger,
            label=f"{label}.relevance_basis",
            errors=errors,
        )
        if candidate is not None and expected_url is None:
            expected_url = candidate.get("url") if isinstance(candidate.get("url"), str) else None
    _require(_nonempty(expected_url), errors, label, "history dispatch requires an exact WebSearch candidate URL")
    if not _nonempty(expected_url):
        return None
    if trigger_url is not None:
        _require(trigger_url == expected_url, errors, label, "historical_trigger.url does not match the selected candidate URL")
    query: dict[str, Any] | None = None
    if trigger.get("page_claim_before_cutoff") is True or trigger.get("high_relevance") is True:
        try:
            query = derive_history_query(
                trigger,
                url=str(expected_url),
                prior_art_cutoff_date=cutoff,
            )
        except (TypeError, ValueError) as exc:
            _error(errors, label, str(exc))
            return None
    _require("historical_query" in attempt, errors, label, "new Web Fetch attempt must register historical_query")
    if "historical_query" in attempt:
        registered_query = attempt.get("historical_query")
        if isinstance(query, Mapping) and isinstance(registered_query, Mapping):
            validate_history_query_dispatch(
                registered_query,
                trigger,
                expected_url=str(expected_url),
                expected_cutoff=cutoff,
                label=f"{label}.historical_query",
                errors=errors,
            )
        else:
            _require(registered_query == query, errors, label, "registered historical_query is not the machine-derived query")
    if isinstance(result, Mapping) and trigger.get("page_claim_before_cutoff") is True:
        _require(
            result.get("current_page_publication_date") == trigger.get("claimed_publication_date"),
            errors,
            label,
            "Fetch current page publication date does not match the registered early page claim",
        )
    return {
        "historical_trigger": trigger,
        "historical_query": query,
        "candidate": {
            "candidate_id": candidate.get("candidate_id") if isinstance(candidate, Mapping) else trigger.get("candidate_id"),
            "url": str(expected_url),
        },
    }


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


def history_query_binding_matches(
    actual: object,
    expected: Mapping[str, Any],
    *,
    label: str,
    errors: list[str],
) -> bool:
    """Compare a receipt query with a machine-derived dispatch query.

    The history service may add local display values under
    ``derived_utc_bounds``.  The binding therefore compares the fixed query
    fields and the two authoritative UTC bounds only; callers still run
    ``_validate_query`` first so any supplied display values are checked.
    """

    _require(isinstance(actual, Mapping), errors, label, "query binding must be an object")
    if not isinstance(actual, Mapping):
        return False
    valid = True
    for key in HISTORY_QUERY_BINDING_KEYS:
        matches = actual.get(key) == expected.get(key)
        _require(matches, errors, label, f"query {key} does not match the machine-derived dispatch")
        valid = valid and matches
    actual_bounds = actual.get("derived_utc_bounds")
    expected_bounds = expected.get("derived_utc_bounds")
    _require(isinstance(actual_bounds, Mapping), errors, label, "query derived_utc_bounds must be an object")
    _require(isinstance(expected_bounds, Mapping), errors, label, "machine-derived query bounds are missing")
    if not isinstance(actual_bounds, Mapping) or not isinstance(expected_bounds, Mapping):
        return False
    for key in ("start_utc", "end_utc_exclusive"):
        matches = actual_bounds.get(key) == expected_bounds.get(key)
        _require(matches, errors, label, f"query derived_utc_bounds.{key} does not match the machine-derived dispatch")
        valid = valid and matches
    return valid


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
    if isinstance(result, Mapping) and method in HISTORY_METHODS:
        result_attempts = result.get("attempts")
        history_attempts = [
            item
            for item in result_attempts
            if isinstance(item, Mapping) and item.get("source") == TOOL
        ] if isinstance(result_attempts, list) else []
        _require(
            len(history_attempts) == 1,
            errors,
            label,
            "archive Fetch must record exactly one web-history attempt",
        )
        if len(history_attempts) == 1:
            history_attempt = history_attempts[0]
            _require(
                history_attempt.get("status") == result.get("status"),
                errors,
                label,
                "archive attempt status must match Fetch result status",
            )
            _require(
                history_attempt.get("archive_status") == archive_status,
                errors,
                label,
                "archive attempt archive_status must match receipt archive_status",
            )
            _require(
                history_attempt.get("error_code") == result.get("error_code"),
                errors,
                label,
                "archive attempt error_code must match Fetch result error_code",
            )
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


def _is_legacy_failed_history_result(
    task_key: str,
    attempt_id: str,
    task: Mapping[str, Any],
    attempt: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    result_sha256: str,
) -> bool:
    """Recognize the one pre-receipt failure shape kept readable for Reports.

    A failed Web-history Fetch that predates the receipt fields cannot be
    upgraded into a receipt.  It may still be disclosed when the immutable
    state registration and result identify the same terminal attempt.  This
    predicate is deliberately exact so missing fields on a successful or
    partial Fetch never become a legacy escape hatch.
    """

    if attempt.get("status") != "failed" or result.get("status") != "failed":
        return False
    if task.get("selected_attempt") == attempt_id:
        return False
    if attempt.get("task_key") != task_key:
        return False
    if result.get("task_key") != task_key or result.get("attempt_id") != attempt_id:
        return False
    if attempt.get("attempt_id") != attempt_id:
        return False
    if attempt.get("result_sha256") != result_sha256:
        return False
    if attempt.get("method") not in HISTORY_METHODS or result.get("method") != attempt.get("method"):
        return False
    if attempt.get("source_type") != "web_search" or result.get("source_type") != "web_search":
        return False
    if result.get("error_code") != "web_history_service_failure":
        return False
    # This compatibility branch is only for the old service-failure payload;
    # a malformed v1 receipt must continue through strict receipt validation.
    if result.get("web_history_contract_version") is not None or result.get("archive_evidence") is not None:
        return False
    if result.get("file_path") is not None or result.get("publication_date") is not None:
        return False
    if any(result.get(field) is not None for field in ("selected_snapshot", "selected_snapshot_id", "content_file", "content_sha256")):
        return False
    attempts = result.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != 1:
        return False
    history_attempt = attempts[0]
    return (
        isinstance(history_attempt, Mapping)
        and history_attempt.get("source") == TOOL
        and history_attempt.get("status") == "failed"
        and history_attempt.get("archive_status") == "error"
        and history_attempt.get("error_code") == "web_history_service_failure"
    )


def _legacy_failed_history_metadata(
    result: Mapping[str, Any],
    projection: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return safe report metadata for a failed Fetch with no receipt."""

    query = projection.get("historical_query") if isinstance(projection, Mapping) else None
    if not isinstance(query, Mapping):
        query = result.get("historical_query") if isinstance(result.get("historical_query"), Mapping) else None
    return {
        "web_history_contract_version": None,
        "archive_evidence": None,
        "historical_query": dict(query) if isinstance(query, Mapping) else None,
        "historical_snapshot": None,
        "historical_coverage": {
            "complete": False,
            "stop_reason": "web_history_service_failure",
        },
        "archive_status": "error",
        "selected_body_publication_date": None,
        "current_page_publication_date": result.get("current_page_publication_date"),
        "current_page_publication_date_evidence": result.get("current_page_publication_date_evidence"),
    }


def _fetch_validation_rejection_record(
    task_key: str,
    attempt_id: str,
    task: Mapping[str, Any],
    attempt: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    """Return a checked machine rejection for one unselected Web Fetch.

    The updater writes this marker only after preserving the result bytes and
    running the ordinary Fetch validator.  Report history may disclose that
    terminal failure, but must never use its receipt, page date, or snapshot as
    accepted historical evidence.
    """

    if (
        task.get("agent") != "fetch"
        or task.get("mode") != "external_document"
        or task.get("source_type") != "web_search"
        or task.get("status") != "failed"
        or task.get("selected_attempt") is not None
        or attempt.get("status") != "failed"
        or attempt.get("history_dispatch_version") != HISTORY_DISPATCH_VERSION
        or result.get("status") not in {"partial", "unverified"}
        or result.get("task_key") != task_key
        or result.get("attempt_id") != attempt_id
        or result.get("mode") != "external_document"
        or result.get("source_type") != "web_search"
        or any(
            result.get(field) is not None
            for field in ("file_path", "fulltext_file", "selected_fulltext_file", "content_file")
        )
    ):
        return None
    rejection = attempt.get("fetch_validation_rejection")
    if not isinstance(rejection, Mapping):
        return None
    if (
        rejection.get("validator") != "validate_fetch_attempt"
        or rejection.get("classification") != "hard_validation_errors"
    ):
        return None
    errors = rejection.get("errors")
    hard_errors = rejection.get("hard_errors")
    if (
        not isinstance(errors, list)
        or not errors
        or any(not isinstance(item, str) or not item.strip() for item in errors)
        or not isinstance(hard_errors, list)
        or not hard_errors
        or any(not isinstance(item, str) or not item.strip() for item in hard_errors)
        or any(item not in errors for item in hard_errors)
    ):
        return None
    return rejection


def _fetch_validation_rejection_metadata(
    projection: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return history metadata that cannot be mistaken for verified content."""

    query = projection.get("historical_query") if isinstance(projection, Mapping) else None
    return {
        "web_history_contract_version": None,
        "archive_evidence": None,
        "historical_query": dict(query) if isinstance(query, Mapping) else None,
        "historical_snapshot": None,
        "historical_coverage": {
            "complete": False,
            "stop_reason": FETCH_VALIDATION_REJECTION_REASON,
        },
        "archive_status": "validation_rejected",
        "selected_body_publication_date": None,
        "current_page_publication_date": None,
        "current_page_publication_date_evidence": None,
    }


def _checked_runtime_no_output_history_failure(
    task_dir: Path,
    task_key: str,
    attempt_id: str,
    task: Mapping[str, Any],
    attempt: Mapping[str, Any],
    attempt_dir: Path,
    result_path: Path,
    state: Mapping[str, Any],
) -> bool:
    """Recognize one checked terminal Fetch with no output bytes.

    This branch is intentionally derived from the registered workflow-state
    runtime record.  It requires the exact runtime binding and recovery marker
    preserved by checked terminalization, and it never treats the missing
    result as a readable Fetch or archive receipt.  A malformed or partially
    registered state falls through to the ordinary result/receipt errors.
    """

    if task.get("agent") != "fetch":
        return False
    if attempt.get("status") not in {"failed", "interrupted"}:
        return False
    if attempt.get("history_dispatch_version") != HISTORY_DISPATCH_VERSION:
        return False
    if not web_fetch_registration(task, attempt):
        return False
    if task.get("selected_attempt") == attempt_id:
        return False
    if attempt.get("attempt_id") != attempt_id:
        return False
    # A checked no-output terminalization must not carry a result hash.  Any
    # pre-existing artifact registration is preserved in state but is never
    # promoted to evidence by this projection.
    if attempt.get("result_sha256") is not None:
        return False

    marker = attempt.get("recovery_marker")
    if not isinstance(marker, Mapping):
        return False
    runtime_id = attempt.get("runtime_task_id")
    runtime_generation = attempt.get("runtime_generation")
    if (
        not isinstance(runtime_id, str)
        or not runtime_id.strip()
        or type(runtime_generation) is not int
        or runtime_generation < 1
    ):
        return False
    if (
        marker.get("task_key") != task_key
        or marker.get("agent") != "fetch"
        or marker.get("attempt_id") != attempt_id
        or marker.get("attempt_dir") != attempt.get("attempt_dir")
        or marker.get("output_file") != attempt.get("output_file")
        or marker.get("input_files") != attempt.get("input_files")
        or marker.get("status") != "running"
        or marker.get("runtime_task_id") != runtime_id
        or marker.get("runtime_generation") != runtime_generation
    ):
        return False

    running = state.get("running_tasks")
    if not isinstance(running, list):
        return False
    if any(
        isinstance(item, Mapping)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
        for item in running
    ):
        return False

    # The registered output pointer must be a valid attempt-local path whose
    # leaf is genuinely absent.  Existing files, symlinks, directories, and
    # unreadable paths are handled by the ordinary strict result branch.
    try:
        attempt_dir_info = attempt_dir.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(attempt_dir_info.st_mode) or stat.S_ISLNK(attempt_dir_info.st_mode):
        return False
    try:
        result_path.relative_to(task_dir.resolve())
        attempt_dir.resolve().relative_to(task_dir.resolve())
        result_path.relative_to(attempt_dir.resolve())
        result_path.lstat()
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return False


def _state_runtime_failure_metadata(
    projection: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return report metadata without inventing a Fetch result or receipt."""

    query = projection.get("historical_query") if isinstance(projection, Mapping) else None
    return {
        "web_history_contract_version": None,
        "archive_evidence": None,
        "historical_query": dict(query) if isinstance(query, Mapping) else None,
        "historical_snapshot": None,
        "historical_coverage": {
            "complete": False,
            "stop_reason": STATE_RUNTIME_FAILURE_REASON,
        },
        "archive_status": "runtime_no_result",
        "selected_body_publication_date": None,
        "current_page_publication_date": None,
        "current_page_publication_date_evidence": None,
    }


def validate_history_fetch(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    result: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    attempt: Mapping[str, Any] | None = None,
    expected_query: Mapping[str, Any] | None = None,
    require_receipt: bool = False,
    require_selected: bool = False,
    errors: list[str],
) -> Mapping[str, Any] | None:
    """Validate history fields on one Fetch result.

    Returns the selected snapshot, or ``None`` when the archive lookup has no
    usable historical body.  Legacy Fetch results simply pass through.
    """

    label = str(result_path)
    if not history_enabled(result):
        if require_receipt:
            _error(errors, label, "history dispatch requires a validated archive receipt")
        return None
    _require(result.get("web_history_contract_version") == CONTRACT_VERSION, errors, label, "web_history_contract_version must be 1")
    evidence = result.get("archive_evidence")
    _require(isinstance(evidence, Mapping), errors, label, "history-enabled Fetch requires archive_evidence")
    method = result.get("method")
    if method in HISTORY_METHODS:
        _require(result.get("source_type") == "web_search", errors, label, "archive Fetch must use source_type=web_search")
        _require(
            result.get("status") in {"success", "partial", "failed"},
            errors,
            label,
            "archive Fetch must be success, partial, or failed",
        )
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
    if expected_query is not None:
        receipt_path = _safe_relative(
            task_dir,
            evidence.get("result_file"),
            f"{label}.archive_evidence.result_file",
            errors,
        )
        receipt = _load_json(receipt_path, errors, f"{label}.archive_evidence.result_file") if receipt_path is not None else None
        if isinstance(receipt, Mapping):
            history_query_binding_matches(
                receipt.get("query"),
                expected_query,
                label=f"{label}.archive receipt query",
                errors=errors,
            )
        else:
            _error(errors, label, "archive receipt query cannot be bound to the registered history dispatch")
    selected_id = evidence.get("selected_snapshot_id")
    if selected_id is not None:
        _require(method in HISTORY_METHODS, errors, label, "a selected archive snapshot requires an archive Fetch method")
        _require(result.get("status") == "success", errors, label, "a selected archive snapshot requires successful Fetch")
    elif method in HISTORY_METHODS:
        _require(
            result.get("status") in {"partial", "failed"},
            errors,
            label,
            "archive Fetch without selected historical content must be partial or failed",
        )
    if require_selected:
        _require(selected_id is not None and selected is not None, errors, label, "history dispatch requires selected historical content")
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


def history_downstream_metadata(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    fetch_result: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    attempt: Mapping[str, Any] | None,
    errors: list[str],
) -> dict[str, Any] | None:
    """Return the canonical selected Fetch history facts for downstream roles.

    The receipt is validated before any fields are returned.  Compare, Judge,
    and Report callers can therefore copy this object into their own payloads
    and validators can compare it byte-for-byte with the selected Fetch chain.
    """

    if not history_enabled(fetch_result):
        return None
    before = len(errors)
    selected = validate_history_fetch(
        task_dir,
        attempt_dir,
        result_path,
        fetch_result,
        state,
        attempt=attempt,
        errors=errors,
    )
    if len(errors) != before:
        return None
    evidence = fetch_result.get("archive_evidence")
    if not isinstance(evidence, Mapping):
        return None
    receipt_path = _safe_relative(
        task_dir,
        evidence.get("result_file"),
        f"{result_path}.archive_evidence.result_file",
        errors,
    )
    receipt = _load_json(receipt_path, errors, f"{result_path}.archive_evidence.result_file") if receipt_path is not None else None
    if receipt is None:
        return None
    return {
        "web_history_contract_version": fetch_result.get("web_history_contract_version"),
        "archive_evidence": {
            "result_file": evidence.get("result_file"),
            "result_sha256": evidence.get("result_sha256"),
            "selected_snapshot_id": evidence.get("selected_snapshot_id"),
        },
        "historical_query": receipt.get("query"),
        "historical_snapshot": dict(selected) if isinstance(selected, Mapping) else None,
        "historical_coverage": receipt.get("coverage"),
        "archive_status": receipt.get("archive_status"),
        "selected_body_publication_date": fetch_result.get("publication_date"),
        "current_page_publication_date": fetch_result.get("current_page_publication_date"),
        "current_page_publication_date_evidence": fetch_result.get("current_page_publication_date_evidence"),
    }


def history_metadata_equal(
    value: object,
    expected: Mapping[str, Any] | None,
    *,
    label: str,
    errors: list[str],
) -> None:
    """Require a downstream payload to carry exactly the selected history facts."""

    if expected is None:
        return
    _require(isinstance(value, Mapping), errors, label, "selected history metadata is required")
    if not isinstance(value, Mapping):
        return
    for key in HISTORY_METADATA_KEYS:
        _require(key in value, errors, label, f"selected history metadata is missing {key}")
        if key in value:
            _require(value.get(key) == expected.get(key), errors, label, f"selected history metadata {key} does not match Fetch")


def collect_history_evidence(
    task_dir: Path,
    state: Mapping[str, Any],
    *,
    errors: list[str],
) -> list[dict[str, Any]]:
    """Derive report history entries from registered terminal Fetch attempts.

    This is a read-only projection of state and selected receipt artifacts. It
    includes failed or finite-coverage archive attempts so a report cannot
    silently describe only the successful Compare inputs.
    """

    entries: list[dict[str, Any]] = []
    tasks = state.get("tasks") if isinstance(state, Mapping) else None
    if not isinstance(tasks, Mapping):
        return entries
    terminal = {"completed", "failed", "interrupted", "late_completed", "superseded"}
    for task_key in sorted(tasks):
        task = tasks.get(task_key)
        if not isinstance(task_key, str) or not isinstance(task, Mapping) or task.get("agent") != "fetch":
            continue
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            continue
        for attempt in attempts:
            if not isinstance(attempt, Mapping) or attempt.get("status") not in terminal:
                continue
            marker = attempt.get("history_dispatch_version") == HISTORY_DISPATCH_VERSION
            output_label = f"{task_key}/{attempt.get('attempt_id')}.output_file"
            # Only an explicit v1 dispatch marker opts a new attempt into the
            # strict report projection.  A completed legacy Fetch may carry
            # nullable/older history fields, but it must not silently create a
            # new Report obligation.
            if not marker:
                continue
            result_path = _safe_relative(task_dir, attempt.get("output_file"), output_label, errors)
            attempt_dir = _safe_relative(
                task_dir,
                attempt.get("attempt_dir"),
                f"{task_key}/{attempt.get('attempt_id')}.attempt_dir",
                errors,
            )

            # A checked runtime terminalization may have no result bytes.  It
            # is disclosed from the registered workflow state only; no result
            # path/hash is emitted and no receipt validator reads a file.
            state_only_before = len(errors)
            if (
                result_path is not None
                and attempt_dir is not None
                and _checked_runtime_no_output_history_failure(
                    task_dir,
                    task_key,
                    str(attempt.get("attempt_id")),
                    task,
                    attempt,
                    attempt_dir,
                    result_path,
                    state,
                )
            ):
                projection = validate_history_dispatch(
                    task_dir,
                    state,
                    task,
                    attempt,
                    result=None,
                    errors=errors,
                )
                if len(errors) != state_only_before:
                    continue
                entries.append({
                    "task_key": task_key,
                    "attempt_id": attempt.get("attempt_id"),
                    "status": attempt.get("status"),
                    "history_metadata": _state_runtime_failure_metadata(projection),
                    "history_failure": {
                        "source": STATE_RUNTIME_FAILURE_SOURCE,
                        "status": attempt.get("status"),
                        "reason_code": STATE_RUNTIME_FAILURE_REASON,
                        "result_available": False,
                        "receipt_verified": False,
                        "body_selected": False,
                    },
                    **({
                        "historical_trigger": projection.get("historical_trigger"),
                        "historical_query": projection.get("historical_query"),
                    } if isinstance(projection, Mapping) else {}),
                })
                continue

            result = _load_json(result_path, errors, f"{task_key}/{attempt.get('attempt_id')}.result") if result_path is not None and _regular_file(result_path, f"{task_key}/{attempt.get('attempt_id')}.result", errors) else None
            if result_path is None or result is None:
                _error(errors, f"{task_key}/{attempt.get('attempt_id')}", "history Fetch terminal attempt has no readable result")
                continue
            result_sha = _sha256(result_path)
            registered_sha = attempt.get("result_sha256")
            _require(registered_sha == result_sha, errors, f"{task_key}/{attempt.get('attempt_id')}", "result_sha256 does not match terminal result")
            if attempt_dir is None:
                continue
            before = len(errors)
            projection: dict[str, Any] | None = None
            legacy_failure = False
            validation_rejection = _fetch_validation_rejection_record(
                task_key,
                str(attempt.get("attempt_id")),
                task,
                attempt,
                result,
            )
            if marker:
                projection = validate_history_dispatch(
                    task_dir,
                    state,
                    task,
                    attempt,
                    result=result,
                    errors=errors,
                )
                if (
                    validation_rejection is None
                    and isinstance(projection, Mapping)
                    and isinstance(state.get("prior_art_cutoff_date"), str)
                ):
                    projection = derive_post_fetch_history_dispatch(
                        projection,
                        result,
                        prior_art_cutoff_date=state["prior_art_cutoff_date"],
                        label=f"{task_key}/{attempt.get('attempt_id')}.postFetch",
                        errors=errors,
                    )
                expected_query = projection.get("historical_query") if isinstance(projection, Mapping) else None
                trigger = projection.get("historical_trigger") if isinstance(projection, Mapping) else None
                high_only = (
                    isinstance(trigger, Mapping)
                    and trigger.get("high_relevance") is True
                    and trigger.get("page_claim_before_cutoff") is not True
                )
                legacy_failure = _is_legacy_failed_history_result(
                    task_key,
                    str(attempt.get("attempt_id")),
                    task,
                    attempt,
                    result,
                    result_sha256=result_sha,
                )
                if not legacy_failure and validation_rejection is None:
                    validate_history_fetch(
                        task_dir,
                        attempt_dir,
                        result_path,
                        result,
                        state,
                        attempt=attempt,
                        expected_query=expected_query if isinstance(expected_query, Mapping) else None,
                        require_receipt=isinstance(expected_query, Mapping),
                        require_selected=high_only and result.get("status") == "success",
                        errors=errors,
                    )
            if validation_rejection is not None:
                if len(errors) != before:
                    continue
                rejection_errors = list(validation_rejection.get("errors", []))
                hard_errors = list(validation_rejection.get("hard_errors", []))
                entry = {
                    "task_key": task_key,
                    "attempt_id": attempt.get("attempt_id"),
                    "status": attempt.get("status"),
                    "result_file": str(result_path.relative_to(task_dir.resolve())),
                    "result_sha256": result_sha,
                    "history_metadata": _fetch_validation_rejection_metadata(projection),
                    "history_failure": {
                        "source": FETCH_VALIDATION_REJECTION_SOURCE,
                        "status": "failed",
                        "reason_code": FETCH_VALIDATION_REJECTION_REASON,
                        "result_preserved": True,
                        "receipt_present": (
                            isinstance(result.get("archive_evidence"), Mapping)
                            and _nonempty(result["archive_evidence"].get("result_file"))
                        ),
                        "receipt_verified": False,
                        "body_selected": False,
                        "validation_errors": rejection_errors,
                        "hard_errors": hard_errors,
                    },
                }
                if isinstance(projection, Mapping):
                    entry["historical_trigger"] = projection.get("historical_trigger")
                    entry["historical_query"] = projection.get("historical_query")
                    candidate = projection.get("candidate")
                    if isinstance(candidate, Mapping) and _nonempty(candidate.get("url")):
                        entry["candidate_url"] = candidate.get("url")
                entries.append(entry)
                continue
            metadata = (
                _legacy_failed_history_metadata(result, projection)
                if legacy_failure
                else history_downstream_metadata(
                    task_dir,
                    attempt_dir,
                    result_path,
                    result,
                    state,
                    attempt=attempt,
                    errors=errors,
                )
            )
            if len(errors) != before:
                continue
            entry: dict[str, Any] = {
                "task_key": task_key,
                "attempt_id": attempt.get("attempt_id"),
                "status": attempt.get("status"),
                "result_file": str(result_path.relative_to(task_dir.resolve())),
                "result_sha256": result_sha,
                "history_metadata": metadata,
            }
            if legacy_failure:
                entry["history_failure"] = {
                    "source": TOOL,
                    "status": "failed",
                    "error_code": "web_history_service_failure",
                    "receipt_created": False,
                }
            if isinstance(projection, Mapping):
                entry["historical_trigger"] = projection.get("historical_trigger")
                entry["historical_query"] = projection.get("historical_query")
                candidate = projection.get("candidate")
                if isinstance(candidate, Mapping) and _nonempty(candidate.get("url")):
                    entry["candidate_url"] = candidate.get("url")
            entries.append(entry)
    return entries


def history_markdown_disclosure(entries: list[Mapping[str, Any]]) -> str:
    """Render the short, stable history table required in a published Report."""

    def cell(value: object, fallback: str) -> str:
        if value is None or value == "":
            value = fallback
        return str(value).replace("|", "\\|").replace("\n", " ").strip()

    lines = [
        "### Web history evidence",
        "",
        "| Fetch attempt | Candidate URL | Query mode | Cutoff | Current page publication date | Selected body publication date | Archive status | Archive capture time | Coverage complete | Coverage stop reason |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    failure_disclosures: list[str] = []
    for entry in entries:
        metadata = entry.get("history_metadata") if isinstance(entry, Mapping) else None
        metadata = metadata if isinstance(metadata, Mapping) else {}
        query = metadata.get("historical_query")
        if not isinstance(query, Mapping):
            query = entry.get("historical_query") if isinstance(entry, Mapping) else None
        query = query if isinstance(query, Mapping) else {}
        trigger = entry.get("historical_trigger") if isinstance(entry, Mapping) else None
        trigger = trigger if isinstance(trigger, Mapping) else {}
        snapshot = metadata.get("historical_snapshot")
        snapshot = snapshot if isinstance(snapshot, Mapping) else {}
        coverage = metadata.get("historical_coverage")
        coverage = coverage if isinstance(coverage, Mapping) else {}
        url = query.get("url") or trigger.get("url") or entry.get("candidate_url")
        mode = query.get("mode")
        cutoff = query.get("prior_art_cutoff_date")
        current_date = metadata.get("current_page_publication_date")
        selected_date = metadata.get("selected_body_publication_date")
        archive_status = metadata.get("archive_status")
        capture_time = snapshot.get("captured_at") or snapshot.get("timestamp")
        complete = coverage.get("complete")
        stop_reason = coverage.get("stop_reason")
        if not query:
            mode, cutoff, archive_status, complete, stop_reason = (
                "not_requested",
                "not_applicable",
                "not_requested",
                "not_applicable",
                "not_applicable",
            )
        lines.append(
            "| "
            + " | ".join(
                (
                    cell(f"{entry.get('task_key')}/{entry.get('attempt_id')}", "unknown"),
                    cell(url, "unknown"),
                    cell(mode, "unknown"),
                    cell(cutoff, "unknown"),
                    cell(current_date, "unknown"),
                    cell(selected_date, "unknown"),
                    cell(archive_status, "unknown"),
                    cell(capture_time, "none"),
                    cell(complete, "unknown"),
                    cell(stop_reason, "unknown"),
                )
            )
            + " |"
        )
        failure = entry.get("history_failure") if isinstance(entry, Mapping) else None
        if isinstance(failure, Mapping):
            source = failure.get("source")
            reason = failure.get("reason_code") or failure.get("error_code")
            if source == STATE_RUNTIME_FAILURE_SOURCE:
                failure_disclosures.append(
                    "- `"
                    + cell(f"{entry.get('task_key')}/{entry.get('attempt_id')}", "unknown")
                    + "`: workflow state records a terminal runtime with no Fetch result or verified archive receipt (`"
                    + cell(source, "unknown")
                    + "`, `"
                    + cell(reason, "unknown")
                    + "`; result_available=false, receipt_verified=false, body_selected=false)."
                )
            elif source == FETCH_VALIDATION_REJECTION_SOURCE:
                result_preserved = str(failure.get("result_preserved", False)).lower()
                receipt_present = str(failure.get("receipt_present", False)).lower()
                receipt_verified = str(failure.get("receipt_verified", False)).lower()
                body_selected = str(failure.get("body_selected", False)).lower()
                reasons = failure.get("hard_errors")
                if not isinstance(reasons, list) or not reasons:
                    reasons = failure.get("validation_errors")
                reason_text = (
                    "; ".join(cell(item, "unknown") for item in reasons if isinstance(item, str))
                    if isinstance(reasons, list)
                    else "unknown"
                )
                failure_disclosures.append(
                    "- `"
                    + cell(f"{entry.get('task_key')}/{entry.get('attempt_id')}", "unknown")
                    + "`: terminal Fetch result was preserved but excluded from historical evidence "
                    + "because Fetch validation rejected it (`"
                    + cell(source, "unknown")
                    + "`, `"
                    + cell(reason, "unknown")
                    + "`; result_preserved="
                    + result_preserved
                    + ", receipt_present="
                    + receipt_present
                    + ", receipt_verified="
                    + receipt_verified
                    + ", body_selected="
                    + body_selected
                    + "). Validation rejection: "
                    + reason_text
                    + "."
                )
            else:
                failure_disclosures.append(
                    "- `"
                    + cell(f"{entry.get('task_key')}/{entry.get('attempt_id')}", "unknown")
                    + "`: failed before a verified archive receipt was created (`"
                    + cell(source, "unknown")
                    + "`, `"
                    + cell(reason, "unknown")
                    + "`)."
                )
    lines.extend(
        (
            "",
            "Archive coverage note: `no_match` means no match in the searched scope; `incomplete` means the archive search was limited and does not prove that no historical version exists.",
        )
    )
    if failure_disclosures:
        lines.extend(("", "Failure disclosures:", *failure_disclosures))
    return "\n".join(lines)
