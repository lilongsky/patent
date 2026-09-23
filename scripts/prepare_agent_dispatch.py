#!/usr/bin/env python3
"""Preflight one registered agent attempt before dispatch.

The coordinator is deliberately given a small, checked hand-off object rather
than accepting paths from a task message at face value.  This module reads the
current workflow state, finds the one registered running attempt, and derives
the case root, attempt directory, output path and input list from that record.
It does not create attempts, bind runtimes, or write result files.

When a required tool is absent, the optional capability checkpoint is written
through :mod:`update_workflow_state`.  The attempt remains running and its
marker remains in place; callers must not turn this condition into a no-result
search or a case restart.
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
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence


ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT_PREFIX = "result.preflight."
ATTEMPT_ID_RE = re.compile(r"^attempt_[0-9]{3}$")
# Keep this aligned with the repository's canonical two-letter jurisdiction /
# numeric body / kind-code validation.  Dispatch must not narrow an existing
# target registration to CN merely because the fresh-case initializer does.
TARGET_PUBLICATION_RE = re.compile(r"^[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?$")
JPWO_REPUBLICATION_RE = re.compile(r"^JP(?P<canonical>WO(?:[0-9]{8}|[0-9]{10})A1)$")
TARGET_FETCH_TASK_KEY = "target_patent"
COMPARATIVE_FETCH_TASK_RE = re.compile(r"^fetch_(?!NPL_).+$")
SUPPORT_FETCH_TASK_RE = re.compile(r"^fetch_support_(?P<support_doc_id>[a-z0-9][a-z0-9-]{0,63})$")
SUPPORT_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
STAGED_SUPPORT_SOURCE_RE = re.compile(
    r"^manual_inputs/review_support_document/(?P<sha256>[0-9a-f]{64})\.[a-z0-9]{1,10}$"
)
FETCH_INPUT_ORIGINS = frozenset({
    "screen_selected", "user_publication_id", "user_local_pdf",
})
FETCH_CANDIDATE_LEAF = "candidate.md"
FETCH_FULLTEXT_LEAF = "fulltext.md"
FETCH_METADATA_FIELDS = ("mode", "publication_number", "doc_id", "candidate_file", "fulltext_output_file")
# Codex can expose an MCP server/tool as ``namespace.tool`` at runtime while
# workflow contracts use the stable ``namespace__tool`` identifier.  Keep this
# compatibility surface deliberately finite: accepting every dotted name would
# let an unrelated or misspelled tool satisfy a capability gate.
VISIBLE_TOOL_CONTRACT_IDS = {
    "mcp__minimax.web_search": "mcp__minimax__web_search",
    "mcp__web_history.check_web_history": "mcp__web_history__check_web_history",
}
_STATE_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_dispatch_workflow_state", ROOT / "scripts" / "update_workflow_state.py"
)
assert _STATE_SPEC and _STATE_SPEC.loader
STATE = importlib.util.module_from_spec(_STATE_SPEC)
_STATE_SPEC.loader.exec_module(STATE)
_HISTORY_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_dispatch_web_history", ROOT / "scripts" / "web_history_contract.py"
)
assert _HISTORY_SPEC and _HISTORY_SPEC.loader
WEB_HISTORY = importlib.util.module_from_spec(_HISTORY_SPEC)
_HISTORY_SPEC.loader.exec_module(WEB_HISTORY)
_V7_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_dispatch_v7", ROOT / "scripts" / "workflow_v7.py"
)
assert _V7_SPEC and _V7_SPEC.loader
WORKFLOW_V7 = importlib.util.module_from_spec(_V7_SPEC)
_V7_SPEC.loader.exec_module(WORKFLOW_V7)


class DispatchError(ValueError):
    """The requested dispatch does not match a registered attempt."""


def _clean_nonempty(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DispatchError(f"{label} must be a non-empty string")
    return value.strip()


def _normalise_tools(values: Iterable[str] | None, label: str) -> list[str] | None:
    if values is None:
        return None
    if isinstance(values, (str, bytes)):
        raise DispatchError(f"{label} must be a collection of tool names")
    result: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise DispatchError(f"{label} must contain non-empty tool names")
        result.add(value.strip())
    return sorted(result)


def _canonical_available_tools(values: Iterable[str] | None) -> set[str] | None:
    """Return contract IDs for raw runtime-visible tool names.

    ``available_tools`` itself remains the stripped runtime spelling so the
    dispatch envelope preserves what the agent actually saw.  Only the two
    known MCP display spellings above are translated for capability matching;
    all other names remain unchanged and therefore cannot pass a different
    contract by merely containing a dot.
    """
    if values is None:
        return None
    return {VISIBLE_TOOL_CONTRACT_IDS.get(value, value) for value in values}


def _assert_regular_file(path: Path, label: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise DispatchError(f"{label} does not exist") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DispatchError(f"{label} must be a unique regular file")


def _assert_case_root(path: Path, *, state_path: Path) -> Path:
    """Validate the explicit case root and reject repository roots."""
    if not path.is_absolute():
        raise DispatchError("workspace_root must be absolute")
    if path.is_symlink():
        raise DispatchError("workspace_root must not be a symlink")
    try:
        root = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise DispatchError("workspace_root does not exist") from exc
    if root.is_symlink() or not root.is_dir():
        raise DispatchError("workspace_root must be a regular directory")
    try:
        state_resolved = state_path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise DispatchError("workflow state does not exist") from exc
    if root != state_resolved.parent:
        raise DispatchError("workspace_root does not match workflow_state.json parent")

    # A case directory may live below the repository's workspace directory,
    # but the repository itself is never a valid agent workspace.  The marker
    # checks also cover a checkout passed through a temporary symlink.
    repo_root = ROOT.resolve()
    if root in {repo_root, repo_root / "workspace"}:
        raise DispatchError("workspace_root must be a case directory, not the repository root")
    if (root / ".git").exists() or ((root / "scripts").is_dir() and (root / ".codex").is_dir()):
        raise DispatchError("workspace_root must be a case directory, not the repository root")
    return root


def _assert_state_path(state_path: Path) -> Path:
    if not state_path.is_absolute() or state_path.name != "workflow_state.json":
        raise DispatchError("state must be an absolute workflow_state.json path")
    _assert_regular_file(state_path, "workflow state")
    return state_path


def _relative_path(root: Path, value: object, label: str) -> tuple[str, Path]:
    """Return the registered relative spelling and its safe absolute path."""
    relative = _clean_nonempty(value, label)
    candidate = Path(relative)
    if candidate.is_absolute() or "\\" in relative:
        raise DispatchError(f"{label} must be a workspace-relative path")
    if not candidate.parts or any(part in {"", ".", ".."} for part in candidate.parts):
        raise DispatchError(f"{label} must not contain path traversal")
    # Resolve existing symlinks and make sure the target remains in this case.
    absolute = (root / candidate).resolve(strict=False)
    try:
        absolute.relative_to(root)
    except ValueError as exc:
        raise DispatchError(f"{label} escapes workspace_root") from exc
    return relative, absolute


def _is_preflight_path(relative: str) -> bool:
    return any(part.startswith(PREFLIGHT_PREFIX) for part in Path(relative).parts)


def _registered_fetch_value(
    records: Sequence[tuple[str, dict[str, Any]]],
    fields: Sequence[str],
    label: str,
    *,
    normalize: Callable[[str], str] | None = None,
) -> str:
    """Read one explicitly registered Fetch value and reject ambiguity.

    Task and attempt metadata are both registration records.  They may repeat
    an identity for auditability, but they must not disagree.  In particular,
    this helper never derives publication identity from ``task_id``, a task
    key, a directory name, or an old file.
    """
    values: list[tuple[str, str]] = []
    for record_label, record in records:
        for field in fields:
            if field in record:
                value = _clean_nonempty(record[field], f"{record_label}.{field}")
                values.append((record_label, normalize(value) if normalize is not None else value))
    if not values:
        raise DispatchError(f"target Fetch requires explicitly registered {label}")
    distinct = {value for _source, value in values}
    if len(distinct) != 1:
        rendered = ", ".join(f"{source}={value!r}" for source, value in values)
        raise DispatchError(f"target Fetch {label} registration is ambiguous: {rendered}")
    return values[0][1]


def _registered_optional_fetch_value(
    records: Sequence[tuple[str, dict[str, Any]]],
    fields: Sequence[str],
    label: str,
    *,
    normalize: Callable[[str], str] | None = None,
) -> str | None:
    """Read an explicitly registered optional Fetch value.

    Comparative Fetch registrations use JSON ``null`` for source pointers
    that do not apply to the selected input origin.  The required-value
    helper intentionally rejects null, so keep this small companion helper
    for those fields while retaining the same ambiguity check.
    """
    values: list[tuple[str, str | None]] = []
    for record_label, record in records:
        for field in fields:
            if field not in record:
                continue
            raw = record[field]
            if raw is None:
                value = None
            else:
                value = _clean_nonempty(raw, f"{record_label}.{field}")
                if normalize is not None:
                    value = normalize(value)
            values.append((record_label, value))
    if not values:
        return None
    distinct = {value for _source, value in values}
    if len(distinct) != 1:
        rendered = ", ".join(f"{source}={value!r}" for source, value in values)
        raise DispatchError(f"{label} registration is ambiguous: {rendered}")
    return values[0][1]


def _has_registered_fetch_field(
    records: Sequence[tuple[str, dict[str, Any]]],
    fields: Sequence[str],
) -> bool:
    return any(field in record for _record_label, record in records for field in fields)


def _normalize_publication_identity(value: str) -> str:
    """Normalize one explicit canonical publication identity.

    This mirrors the repository's existing publication-number normalization:
    case, Unicode width, and harmless separators are normalized, while an
    arbitrary task id or free-form text is rejected.  No identity is inferred
    from the case id, task key, or path.
    """
    if any(ord(char) < 32 for char in value):
        raise DispatchError("target Fetch publication identity contains a control character")
    normalized = re.sub(r"[\s.\-]+", "", unicodedata.normalize("NFKC", value).upper())
    alias = JPWO_REPUBLICATION_RE.fullmatch(normalized)
    if alias is not None:
        normalized = alias.group("canonical")
    if TARGET_PUBLICATION_RE.fullmatch(normalized) is None:
        raise DispatchError("target Fetch publication identity is not a canonical publication number")
    return normalized


def _registered_attempt_local_fetch_path(
    root: Path,
    context: dict[str, Any],
    records: Sequence[tuple[str, dict[str, Any]]],
    field: str,
    default_leaf: str,
) -> tuple[str, Path]:
    """Return an explicit or canonical path below this registered attempt.

    The canonical fallback is a direct child of the registered attempt.  It
    is a deterministic projection, not a directory scan or a search for an
    existing historical file.
    """
    raw_value = None
    if _has_registered_fetch_field(records, (field,)):
        raw_value = _registered_fetch_value(records, (field,), field)
    if raw_value is None:
        raw_value = str(Path(context["attempt_dir"]) / default_leaf)
    relative, absolute = _relative_path(root, raw_value, field)
    attempt_dir = Path(context["attempt_dir_path"])
    try:
        absolute.relative_to(attempt_dir)
    except ValueError as exc:
        raise DispatchError(f"{field} must stay inside the registered attempt_dir") from exc
    if absolute == attempt_dir:
        raise DispatchError(f"{field} must name a file inside the registered attempt_dir")
    if _is_preflight_path(relative):
        raise DispatchError(f"preflight file cannot be registered as {field}")
    return relative, absolute


def _target_fetch_projection(
    root: Path,
    state: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Build the complete structured envelope for a new target Fetch.

    This projection does not apply to other agents or legacy task keys.
    A ``target_patent`` Fetch opts into the projection only
    when its new identity/path metadata is explicitly registered; otherwise
    its legacy envelope remains unchanged.
    """
    if context["agent"] != "fetch" or context["task_key"] != TARGET_FETCH_TASK_KEY:
        return None

    pointer = state.get(TARGET_FETCH_TASK_KEY)
    records: list[tuple[str, dict[str, Any]]] = [("task", context["task"]), ("attempt", context["attempt"])]
    if isinstance(pointer, dict):
        records.append(("target_patent", pointer))

    # Existing target registrations did not carry this enrichment metadata;
    # keep their generic envelope intact.  The presence of any new field is
    # the explicit opt-in to the stricter target Fetch projection.
    if not _has_registered_fetch_field(records, FETCH_METADATA_FIELDS):
        return None

    mode = _registered_fetch_value(records, ("mode",), "mode")
    if mode != "target_patent":
        raise DispatchError("target Fetch mode must be explicitly registered as target_patent")
    publication_number = _registered_fetch_value(
        records,
        ("publication_number", "doc_id"),
        "publication identity",
        normalize=_normalize_publication_identity,
    )
    task_id = _clean_nonempty(state.get("task_id"), "state task_id")
    path_records = [("task", context["task"]), ("attempt", context["attempt"])]

    candidate_file, candidate_path = _registered_attempt_local_fetch_path(
        root,
        context,
        path_records,
        "candidate_file",
        FETCH_CANDIDATE_LEAF,
    )
    fulltext_output_file, fulltext_output_path = _registered_attempt_local_fetch_path(
        root,
        context,
        path_records,
        "fulltext_output_file",
        FETCH_FULLTEXT_LEAF,
    )
    if candidate_path == fulltext_output_path:
        raise DispatchError("candidate_file and fulltext_output_file must be distinct")

    reserved_paths = {
        Path(context["output_file_path"]),
        *(Path(path) for path in context["input_file_paths"]),
    }
    for field, path in (
        ("candidate_file", candidate_path),
        ("fulltext_output_file", fulltext_output_path),
    ):
        if path in reserved_paths:
            raise DispatchError(f"{field} cannot conflict with result or input files")

    local_pdf_path = _registered_optional_fetch_value(
        records, ("local_pdf_path",), "target local_pdf_path"
    )
    if local_pdf_path is not None:
        local_relative, local_absolute = _relative_path(root, local_pdf_path, "local_pdf_path")
        if context["input_files"].count(local_relative) != 1:
            raise DispatchError("target local_pdf_path must occur exactly once in input_files")
        _assert_regular_file(local_absolute, "target local_pdf_path")
        if local_absolute.suffix.casefold() != ".pdf":
            raise DispatchError("target local_pdf_path must be a PDF")
        try:
            if local_absolute.read_bytes()[:5] != b"%PDF-":
                raise DispatchError("target local_pdf_path must contain a real PDF")
        except OSError as exc:
            raise DispatchError("target local_pdf_path is unreadable") from exc

    projection = {
        "task_id": task_id,
        "mode": mode,
        "publication_number": publication_number,
        # Fetch's target contract names the same identity doc_id; retaining
        # the alias avoids asking the coordinator or agent to reconstruct it.
        "doc_id": publication_number,
        "candidate_file": candidate_file,
        "candidate_file_path": str(candidate_path),
        "fulltext_output_file": fulltext_output_file,
        "fulltext_output_file_path": str(fulltext_output_path),
    }
    if local_pdf_path is not None:
        projection["local_pdf_path"] = local_pdf_path
    return projection


def _review_support_fetch_projection(
    root: Path,
    state: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Build the complete envelope for one local review-support Fetch.

    Review support is a Fetch namespace of its own.  It must remain outside
    ``documents`` and does not participate in comparative Fetch projection.
    All source identity comes from the immutable task/attempt registration.
    """
    if context["agent"] != "fetch":
        return None
    match = SUPPORT_FETCH_TASK_RE.fullmatch(context["task_key"])
    if match is None:
        return None
    records: list[tuple[str, dict[str, Any]]] = [
        ("task", context["task"]),
        ("attempt", context["attempt"]),
    ]
    mode = _registered_fetch_value(records, ("mode",), "mode")
    if mode != "review_support_document":
        raise DispatchError("review-support Fetch mode must be explicitly registered as review_support_document")
    support_doc_id = _registered_fetch_value(records, ("support_doc_id",), "support_doc_id")
    if SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is None or support_doc_id != match.group("support_doc_id"):
        raise DispatchError("review-support support_doc_id is invalid or does not match task_key")
    title = _registered_fetch_value(records, ("title",), "title")
    source_type = _registered_fetch_value(records, ("source_type",), "source_type")
    if source_type != "user_provided":
        raise DispatchError("review-support source_type must be user_provided")
    classification = _registered_fetch_value(records, ("classification",), "classification")
    if classification != "review_support":
        raise DispatchError("review-support classification must be review_support")
    source_path = _registered_fetch_value(records, ("source_path",), "source_path")
    source_relative, source_absolute = _relative_path(root, source_path, "source_path")
    staged_match = STAGED_SUPPORT_SOURCE_RE.fullmatch(source_relative)
    if staged_match is None:
        raise DispatchError(
            "review-support source_path must be the exact content-addressed "
            "manual_inputs/review_support_document path"
        )
    if context["input_files"].count(source_relative) != 1:
        raise DispatchError("review-support source_path must occur exactly once in input_files")
    _assert_regular_file(source_absolute, "review-support source_path")
    source_sha256 = _registered_fetch_value(records, ("source_sha256",), "source_sha256")
    if re.fullmatch(r"[0-9a-f]{64}", source_sha256) is None:
        raise DispatchError("review-support source_sha256 must be a SHA-256")
    try:
        actual_sha256 = hashlib.sha256(source_absolute.read_bytes()).hexdigest()
    except OSError as exc:
        raise DispatchError("review-support source_path is unreadable") from exc
    if actual_sha256 != source_sha256:
        raise DispatchError("review-support source_sha256 does not match source_path")
    if staged_match.group("sha256") != source_sha256:
        raise DispatchError("review-support source_path name does not match source_sha256")

    candidate_file, candidate_path = _registered_attempt_local_fetch_path(
        root, context, records, "candidate_file", FETCH_CANDIDATE_LEAF
    )
    fulltext_output_file, fulltext_output_path = _registered_attempt_local_fetch_path(
        root, context, records, "fulltext_output_file", FETCH_FULLTEXT_LEAF
    )
    if candidate_path == fulltext_output_path:
        raise DispatchError("candidate_file and fulltext_output_file must be distinct")
    reserved_paths = {
        Path(context["output_file_path"]),
        *(Path(path) for path in context["input_file_paths"]),
    }
    for field, path in (("candidate_file", candidate_path), ("fulltext_output_file", fulltext_output_path)):
        if path in reserved_paths:
            raise DispatchError(f"{field} cannot conflict with result or input files")

    review_support_task = {
        "support_doc_id": support_doc_id,
        "title": title,
        "source_type": source_type,
        "source_path": source_relative,
        "source_sha256": source_sha256,
        "classification": classification,
    }
    return {
        "task_id": _clean_nonempty(state.get("task_id"), "state task_id"),
        "mode": mode,
        "support_doc_id": support_doc_id,
        "title": title,
        "classification": classification,
        "source_type": source_type,
        "source_path": source_relative,
        "source_sha256": source_sha256,
        "review_support_task": review_support_task,
        "candidate_file": candidate_file,
        "candidate_file_path": str(candidate_path),
        "fulltext_output_file": fulltext_output_file,
        "fulltext_output_file_path": str(fulltext_output_path),
    }


def _case_publication_number(
    root: Path,
    context: dict[str, Any],
) -> str:
    """Read the target publication identity used by comparative Fetch.

    The Fetch result contract binds comparative ``task_id`` to
    ``task_info.json.publication_number``.  The task-info file is an explicit
    registered input and must occur exactly once before it is read.  State's
    task_id is only a workflow label and is not used as the result identity.
    """
    task_info_relative, task_info = _relative_path(root, "task_info.json", "task_info.json")
    if context["input_files"].count(task_info_relative) != 1:
        raise DispatchError("comparative Fetch task_info.json must occur exactly once in input_files")
    _assert_regular_file(task_info, "task_info.json")
    try:
        payload = json.loads(task_info.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DispatchError("comparative Fetch requires readable task_info.json") from exc
    if not isinstance(payload, dict):
        raise DispatchError("comparative Fetch task_info.json must be a JSON object")
    publication_number = _clean_nonempty(
        payload.get("publication_number"),
        "task_info.json publication_number",
    )
    publication_number = _normalize_publication_identity(publication_number)
    return publication_number


def _registered_comparative_input(
    root: Path,
    context: dict[str, Any],
    *,
    input_origin: str,
    batch_id: str | None,
    d_result_file: str | None,
    local_pdf_path: str | None,
) -> dict[str, Any]:
    """Validate source-specific comparative input registration.

    The state contract requires screen-selected and user-local inputs to be
    registered in the attempt input list exactly once.  User-publication
    inputs carry null source pointers and need no additional input file.
    """
    input_files = context["input_files"]
    if input_origin == "screen_selected":
        if not batch_id:
            raise DispatchError("comparative_docs screen_selected requires batch_id")
        if not d_result_file:
            raise DispatchError("comparative_docs screen_selected requires d_result_file")
        if local_pdf_path is not None:
            raise DispatchError("comparative_docs screen_selected cannot register local_pdf_path")
        d_result_relative, _d_result_absolute = _relative_path(
            root, d_result_file, "d_result_file"
        )
        if input_files.count(d_result_relative) != 1:
            raise DispatchError(
                "comparative_docs screen_selected d_result_file must occur exactly once in input_files"
            )
    elif input_origin == "user_publication_id":
        if batch_id is not None or d_result_file is not None or local_pdf_path is not None:
            raise DispatchError(
                "comparative_docs user_publication_id requires null source pointers"
            )
    elif input_origin == "user_local_pdf":
        if batch_id is not None or d_result_file is not None:
            raise DispatchError(
                "comparative_docs user_local_pdf requires null batch_id and d_result_file"
            )
        if not local_pdf_path:
            raise DispatchError("comparative_docs user_local_pdf requires local_pdf_path")
        local_relative, _local_absolute = _relative_path(
            root, local_pdf_path, "local_pdf_path"
        )
        if input_files.count(local_relative) != 1:
            raise DispatchError(
                "comparative_docs user_local_pdf local_pdf_path must occur exactly once in input_files"
            )
    else:
        raise DispatchError("comparative_docs input_origin is invalid")
    return {
        "batch_id": batch_id,
        "d_result_file": d_result_file,
        **({"local_pdf_path": local_pdf_path} if local_pdf_path is not None else {}),
    }


def _comparative_fetch_projection(
    root: Path,
    state: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any] | None:
    """Build the complete structured envelope for a comparative patent Fetch.

    Legacy attempts without comparative metadata keep the generic envelope.
    Any registration that opts into ``comparative_docs`` is validated before
    dispatch so the coordinator cannot omit the nested ``doc_task`` or the
    attempt-local candidate/fulltext paths.
    """
    if (
        context["agent"] != "fetch"
        or context["task_key"] == TARGET_FETCH_TASK_KEY
        or COMPARATIVE_FETCH_TASK_RE.fullmatch(context["task_key"]) is None
    ):
        return None

    task = context["task"]
    attempt = context["attempt"]
    records: list[tuple[str, dict[str, Any]]] = [("task", task), ("attempt", attempt)]

    mode = _registered_optional_fetch_value(records, ("mode",), "comparative Fetch mode")
    # A mode-less historical fetch remains on the pre-existing generic path.
    if mode is None:
        return None
    if mode != "comparative_docs":
        return None

    doc_id = _registered_fetch_value(
        records,
        ("doc_id", "publication_number"),
        "comparative publication identity",
        normalize=_normalize_publication_identity,
    )
    if context["task_key"] != f"fetch_{doc_id}":
        raise DispatchError("comparative Fetch task_key must equal fetch_{doc_id}")

    doc_type = _registered_fetch_value(records, ("doc_type",), "comparative doc_type")
    if doc_type != "patent":
        raise DispatchError("comparative_docs doc_type must be patent")
    source_round_id = _registered_fetch_value(
        records, ("source_round_id",), "comparative source_round_id"
    )
    search_goal = _registered_fetch_value(
        records, ("search_goal",), "comparative search_goal"
    )
    input_origin = _registered_fetch_value(
        records, ("input_origin",), "comparative input_origin"
    )
    if input_origin not in FETCH_INPUT_ORIGINS:
        raise DispatchError("comparative_docs input_origin is invalid")
    batch_id = _registered_optional_fetch_value(records, ("batch_id",), "comparative batch_id")
    d_result_file = _registered_optional_fetch_value(
        records, ("d_result_file",), "comparative d_result_file"
    )
    local_pdf_path = _registered_optional_fetch_value(
        records, ("local_pdf_path",), "comparative local_pdf_path"
    )
    source = _registered_comparative_input(
        root,
        context,
        input_origin=input_origin,
        batch_id=batch_id,
        d_result_file=d_result_file,
        local_pdf_path=local_pdf_path,
    )
    task_id = _case_publication_number(root, context)

    path_records = [("task", task), ("attempt", attempt)]
    candidate_file, candidate_path = _registered_attempt_local_fetch_path(
        root,
        context,
        path_records,
        "candidate_file",
        FETCH_CANDIDATE_LEAF,
    )
    fulltext_output_file, fulltext_output_path = _registered_attempt_local_fetch_path(
        root,
        context,
        path_records,
        "fulltext_output_file",
        FETCH_FULLTEXT_LEAF,
    )
    if candidate_path == fulltext_output_path:
        raise DispatchError("candidate_file and fulltext_output_file must be distinct")

    reserved_paths = {
        Path(context["output_file_path"]),
        *(Path(path) for path in context["input_file_paths"]),
    }
    for field, path in (
        ("candidate_file", candidate_path),
        ("fulltext_output_file", fulltext_output_path),
    ):
        if path in reserved_paths:
            raise DispatchError(f"{field} cannot conflict with result or input files")

    doc_task = {
        "doc_id": doc_id,
        "doc_type": doc_type,
        "source_round_id": source_round_id,
        "search_goal": search_goal,
        "input_origin": input_origin,
        "batch_id": source["batch_id"],
        "d_result_file": source["d_result_file"],
    }
    if "local_pdf_path" in source:
        doc_task["local_pdf_path"] = source["local_pdf_path"]

    return {
        "task_id": task_id,
        "mode": "comparative_docs",
        "doc_id": doc_id,
        "doc_task": doc_task,
        "candidate_file": candidate_file,
        "candidate_file_path": str(candidate_path),
        "fulltext_output_file": fulltext_output_file,
        "fulltext_output_file_path": str(fulltext_output_path),
    }


def _search_v2_projection(
    root: Path, state: dict[str, Any], context: dict[str, Any],
) -> dict[str, Any] | None:
    """Project explicit modern v2 handoff metadata without guessing inputs.

    Historical generic dispatches remain readable. Modern v2 registrations
    must supply their handoff and input pointers before returning ``ready``.
    Semantic interpretation and final selected-evidence checks remain with
    Search and its existing assembler/validator.
    """
    if context["agent"] != "search":
        return None
    task, attempt = context["task"], context["attempt"]
    rounds = state.get("rounds", {})
    matches = [
        (key, value) for key, value in rounds.items()
        if isinstance(value, dict) and value.get("search_task_key") == context["task_key"]
    ] if isinstance(rounds, dict) else []
    modern_v2 = any(
        value.get("retrieval_contract_version") == 2
        and value.get("epo_candidate_policy") == "screen_batches_320_v1"
        for _, value in matches
    )
    explicit_handoff = any("semantic_handoff_file" in record for record in (task, attempt))
    if not modern_v2 and not explicit_handoff:
        return None
    # v4 has a different registration/assembly contract; do not reinterpret it.
    if len(matches) == 1 and matches[0][1].get("retrieval_contract_version") != 2:
        return None
    if len(matches) != 1:
        raise DispatchError("Search v2 must bind exactly one authoritative round")
    round_id, round_state = matches[0]
    records = [("task", task), ("attempt", attempt)]

    def registered(field: str, *, required: bool = True) -> Any:
        values = [record[field] for _, record in records if field in record]
        if not values:
            if required:
                raise DispatchError(f"Search v2 requires explicitly registered {field}")
            return None
        if any(value != values[0] for value in values[1:]):
            raise DispatchError(f"Search v2 {field} registration is ambiguous")
        return values[0]

    for record in (task, attempt):
        if "round_id" in record and record["round_id"] != round_id:
            raise DispatchError("Search v2 round_id does not match authoritative round")
    goal = _clean_nonempty(registered("search_goal"), "search_goal")
    if goal not in {"novelty_search", "common_knowledge_evidence"} or goal != round_state.get("search_goal"):
        raise DispatchError("Search v2 search_goal does not match authoritative novelty/common-knowledge round")
    result = {
        "task_id": _clean_nonempty(state.get("task_id"), "state task_id"),
        "round_id": round_id,
        "search_goal": goal,
    }

    def input_path(value: Any, field: str) -> str:
        relative, absolute = _relative_path(root, value, field)
        if relative not in context["input_files"]:
            raise DispatchError(f"{field} must be registered in input_files")
        _assert_regular_file(absolute, field)
        return str(absolute)

    for field in ("feature_result_file", "task_info_file"):
        result[field] = input_path(registered(field), field)
    relative, handoff = _relative_path(root, registered("semantic_handoff_file"), "semantic_handoff_file")
    attempt_dir = Path(context["attempt_dir_path"])
    if handoff == attempt_dir or attempt_dir not in handoff.parents:
        raise DispatchError("semantic_handoff_file must stay inside the registered attempt_dir")
    if _is_preflight_path(relative) or handoff == Path(context["output_file_path"]) or str(handoff) in context["input_file_paths"]:
        raise DispatchError("semantic_handoff_file conflicts with result, preflight or input files")
    if handoff.exists():
        _assert_regular_file(handoff, "semantic_handoff_file")
    result["semantic_handoff_file"] = str(handoff)
    try:
        info = json.loads(Path(result["task_info_file"]).read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise DispatchError("Search task_info_file must contain a JSON object") from exc
    if not isinstance(info, dict):
        raise DispatchError("Search task_info_file must contain a JSON object")
    for field in ("publication_number", "prior_art_cutoff_date"):
        value = _clean_nonempty(info.get(field), f"task_info.{field}")
        for record in (state, task, attempt):
            if field in record and record[field] != value:
                raise DispatchError(f"Search v2 {field} disagrees with task_info_file")
        result[field] = value
    if re.fullmatch(r"[0-9]{8}", result["prior_art_cutoff_date"]) is None:
        raise DispatchError("prior_art_cutoff_date must be YYYYMMDD")
    known = registered("known_doc_ids")
    if not isinstance(known, list) or any(not isinstance(item, str) or not item.strip() for item in known):
        raise DispatchError("known_doc_ids must be an array of document IDs")
    result["known_doc_ids"] = known

    previous = registered("previous_round_id", required=False)
    if previous is not None:
        result["previous_round_id"] = _clean_nonempty(previous, "previous_round_id")
        # Preserve feedback, including a legitimate empty comparison list.
        for field in ("previous_a_result_files", "previous_a_confirmation"):
            result[field] = registered(field)
            if result[field] is None:
                raise DispatchError(f"{field} must not be null for a subsequent round")
        screens = registered("previous_d_result_files", required=False)
        if screens is None:
            screens = [registered("previous_d_result_file")]
        if not isinstance(screens, list):
            raise DispatchError("previous_d_result_files must be an array of registered input paths")
        result["previous_d_result_files"] = [input_path(item, "previous_d_result_files") for item in screens]
    for field in ("previous_d_result_file", "judge_result_file"):
        required = field == "judge_result_file" and goal == "common_knowledge_evidence"
        value = registered(field, required=required)
        if value is not None or required:
            result[field] = input_path(value, field)
    for field in ("previous_d_result_files", "previous_a_result_files"):
        value = registered(field, required=False)
        if value is not None:
            if not isinstance(value, list):
                raise DispatchError(f"{field} must be an array of registered input paths")
            result[field] = [input_path(item, field) for item in value]
    for field in ("previous_a_confirmation", "target_features", "base_docs", "exclude_doc_ids", "search_focus"):
        value = registered(field, required=False)
        if value is not None:
            result[field] = value
    # A legacy log_dir is forwarded only when explicitly registered. New raw
    # evidence uses attempt_dir/evidence as specified by the Search role.
    log_dir = registered("log_dir", required=False)
    if log_dir is not None:
        result["log_dir"] = str(_relative_path(root, log_dir, "log_dir")[1])
    return result


def _v7_projection(root: Path, state: dict[str, Any], context: dict[str, Any]) -> dict[str, Any] | None:
    """Return the registered business-role IO after rechecking selected bytes."""
    attempt = context["attempt"]
    if attempt.get("contract_version") != 7:
        return None
    if context["marker"].get("contract_version") != 7 or context["marker"].get("executor") != attempt.get("executor"):
        raise DispatchError("v7 attempt/marker executor identity mismatch")
    try:
        WORKFLOW_V7.validate_frozen_io(root, state, attempt)
    except (ValueError, OSError) as exc:
        raise DispatchError(str(exc)) from exc
    io = attempt.get("role_io")
    if not isinstance(io, dict) or io.get("input_files") != context["input_files"] or io.get("selected_inputs") != attempt.get("selected_inputs"):
        raise DispatchError("v7 authoritative role_io is missing or differs from registration")
    projection = {
        "contract_version": 7,
        "executor": attempt["executor"],
        "business_role": context["agent"],
        "role_io": io,
        "selected_inputs": attempt["selected_inputs"],
    }
    for field in (
        "task_id", "mode", "publication_number", "target_patent_task", "fetch_contract_version", "source",
        "purpose", "doc_type", "doc_id", "identity_kind",
        "round_id", "search_goal", "gap_route_id", "retrieval_target_feature_ids",
        "provider", "tool", "web_receipt_dir", "web_receipt_file_pattern", "web_receipt_limit",
        "candidate_file", "candidate_file_path",
        "fulltext_output_file", "fulltext_output_file_path",
        "search_source", "retrieval_contract_version", "known_doc_ids",
        "source_order", "source_priority_index",
        "publication_number", "prior_art_cutoff_date", "target_features", "base_docs",
        "exclude_doc_ids", "search_focus", "previous_a_result_files", "previous_a_confirmation",
        "candidate_id", "feature_result_sha256", "selected_fulltext_sha256",
        "paper_search_goal", "paper_call_ledger_version", "paper_call_capture_version",
        "known_paper_ids", "known_dois", "log_dir", "paper_round_id",
        "previous_a_confirmation",
        "source_result_file", "source_result_sha256", "report_context", "selected_evidence_results",
        "candidate_count", "batch_index", "batch_count",
    ):
        if field in io:
            projection[field] = io[field]
    for field in (
        "feature_result_file", "task_info_file", "semantic_handoff_file",
        "judge_result_file", "candidate_input_file", "search_result_file",
        "target_fetch_result_file", "f_result_file", "selected_fulltext_file",
        "c_result_file", "paper_result_file", "g_result_file", "previous_h_result_file",
    ):
        if field in io:
            relative, absolute = _relative_path(root, io[field], field)
            if field not in {"semantic_handoff_file"}:
                _assert_regular_file(absolute, field)
            projection[field] = str(absolute)
            projection[f"{field}_relative"] = relative
    if "log_dir" in io:
        relative, absolute = _relative_path(root, io["log_dir"], "Paper log_dir")
        if not relative.startswith(context["attempt_dir"].rstrip("/") + "/"):
            raise DispatchError("Paper log_dir must stay inside the registered attempt_dir")
        projection["log_dir"] = str(absolute)
        projection["log_dir_relative"] = relative
    if "previous_d_result_files" in io:
        if not isinstance(io["previous_d_result_files"], list):
            raise DispatchError("previous_d_result_files must be an array")
        projection["previous_d_result_files"] = [str(_relative_path(root, item, "previous_d_result_files")[1]) for item in io["previous_d_result_files"]]
    for field in ("compare_result_files", "a_result_files", "selected_fulltext_files", "previous_a_result_files"):
        if field in io:
            if not isinstance(io[field], list):
                raise DispatchError(f"{field} must be an array")
            projection[field] = [str(_relative_path(root, item, field)[1]) for item in io[field]]
    return projection


def _registration_context(
    root: Path,
    state: dict[str, Any],
    *,
    task_key: str,
    attempt_id: str,
    supplied_agent: str | None,
    supplied_attempt_dir: str | None,
    supplied_output_file: str | None,
    supplied_input_files: Sequence[str] | None,
) -> dict[str, Any]:
    task_key = _clean_nonempty(task_key, "task_key")
    if "/" in task_key or "\\" in task_key or task_key in {".", ".."}:
        raise DispatchError("task_key must be a logical key, not a path")
    attempt_id = _clean_nonempty(attempt_id, "attempt_id")
    if ATTEMPT_ID_RE.fullmatch(attempt_id) is None:
        raise DispatchError("attempt_id must match attempt_NNN")

    tasks = state.get("tasks")
    running = state.get("running_tasks")
    if not isinstance(tasks, dict) or not isinstance(running, list):
        raise DispatchError("workflow state must contain tasks and running_tasks")
    task = tasks.get(task_key)
    if not isinstance(task, dict):
        raise DispatchError("task is not registered")
    agent = _clean_nonempty(task.get("agent"), "registered agent")
    if supplied_agent is not None and _clean_nonempty(supplied_agent, "agent") != agent:
        raise DispatchError("agent does not match registered task")
    if task.get("status") != "running":
        raise DispatchError("task is not running")
    if task.get("selected_attempt") is not None:
        raise DispatchError("task already has a selected attempt")

    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise DispatchError("registered task attempts must be an array")
    attempt_matches = [
        (index, item)
        for index, item in enumerate(attempts)
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ]
    if len(attempt_matches) != 1:
        raise DispatchError("attempt is not uniquely registered")
    attempt_index, attempt = attempt_matches[0]
    if attempt.get("status") != "running":
        raise DispatchError("attempt is not running")
    running_attempts = [item for item in attempts if isinstance(item, dict) and item.get("status") == "running"]
    if len(running_attempts) != 1 or running_attempts[0] is not attempt:
        raise DispatchError("task must have exactly one running attempt")
    if "agent" in attempt and attempt.get("agent") != agent:
        raise DispatchError("attempt agent does not match registered task")

    marker_matches = [
        (index, item)
        for index, item in enumerate(running)
        if isinstance(item, dict)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
    ]
    if len(marker_matches) != 1:
        raise DispatchError("running marker is not unique")
    marker_index, marker = marker_matches[0]
    if marker.get("status") != "running":
        raise DispatchError("running marker is not running")
    for field in ("agent", "attempt_dir", "output_file", "input_files"):
        expected = agent if field == "agent" else attempt.get(field)
        if marker.get(field) != expected:
            raise DispatchError(f"running marker {field} does not match attempt")

    inputs = attempt.get("input_files")
    if not isinstance(inputs, list) or any(not isinstance(item, str) or not item for item in inputs):
        raise DispatchError("registered input_files must be an array of paths")
    if len(inputs) != len(set(inputs)):
        raise DispatchError("registered input_files must be unique")
    if supplied_input_files is not None and list(supplied_input_files) != inputs:
        raise DispatchError("input_files do not match the registered attempt")

    attempt_dir_rel, attempt_dir = _relative_path(root, attempt.get("attempt_dir"), "attempt_dir")
    output_rel, output_path = _relative_path(root, attempt.get("output_file"), "output_file")
    if Path(attempt_dir_rel).parts[0] != "attempts" or Path(attempt_dir_rel).name != attempt_id:
        raise DispatchError("attempt_dir is not the registered attempts/{task}/{attempt} directory")
    try:
        output_path.relative_to(attempt_dir)
    except ValueError as exc:
        raise DispatchError("output_file belongs to a different attempt") from exc
    if output_path.parent != attempt_dir:
        raise DispatchError("output_file must be directly inside attempt_dir")
    if _is_preflight_path(output_rel):
        raise DispatchError("preflight file cannot be the official output_file")
    if _is_preflight_path(attempt_dir_rel):
        raise DispatchError("attempt_dir cannot be a preflight directory")
    if output_rel in inputs:
        raise DispatchError("output_file cannot also be an input")

    input_paths: list[Path] = []
    for index, relative in enumerate(inputs):
        input_rel, input_path = _relative_path(root, relative, f"input_files[{index}]")
        if _is_preflight_path(input_rel):
            raise DispatchError("preflight file cannot be registered as input")
        input_paths.append(input_path)
    artifacts = attempt.get("artifact_files", [])
    if artifacts is None:
        artifacts = []
    if not isinstance(artifacts, list) or any(not isinstance(item, str) or not item for item in artifacts):
        raise DispatchError("registered artifact_files must be an array of paths")
    artifact_paths: list[Path] = []
    for index, relative in enumerate(artifacts):
        artifact_rel, artifact_path = _relative_path(root, relative, f"artifact_files[{index}]")
        if _is_preflight_path(artifact_rel):
            raise DispatchError("preflight file cannot be registered as artifact")
        artifact_paths.append(artifact_path)

    bindings: dict[str, Any] = {}
    for label, record in (("attempt", attempt), ("running marker", marker)):
        present = [field in record for field in ("runtime_task_id", "runtime_generation")]
        if any(present) and not all(present):
            raise DispatchError(f"{label} runtime binding is incomplete")
        if all(present):
            runtime_id = record.get("runtime_task_id")
            generation = record.get("runtime_generation")
            if not isinstance(runtime_id, str) or not runtime_id.strip() or type(generation) is not int or generation < 1:
                raise DispatchError(f"{label} runtime binding is invalid")
            bindings[label] = (runtime_id, generation)
    if bindings.get("attempt") != bindings.get("running marker"):
        raise DispatchError("attempt and running marker runtime bindings differ")

    return {
        "task": task,
        "attempt": attempt,
        "marker": marker,
        "task_index": None,
        "attempt_index": attempt_index,
        "marker_index": marker_index,
        "task_key": task_key,
        "attempt_id": attempt_id,
        "agent": agent,
        "attempt_dir": attempt_dir_rel,
        "attempt_dir_path": str(attempt_dir),
        "output_file": output_rel,
        "output_file_path": str(output_path),
        "input_files": list(inputs),
        "input_file_paths": [str(path) for path in input_paths],
        "artifact_files": list(artifacts),
        "artifact_file_paths": [str(path) for path in artifact_paths],
        "runtime_task_id": next(iter(bindings.values()))[0] if bindings else None,
        "runtime_generation": next(iter(bindings.values()))[1] if bindings else None,
    }


def prepare_dispatch(
    state_path: Path,
    *,
    workspace_root: Path,
    task_key: str,
    attempt_id: str,
    agent: str | None = None,
    attempt_dir: str | None = None,
    output_file: str | None = None,
    input_files: Sequence[str] | None = None,
    required_tools: Iterable[str] | None = None,
    available_tools: Iterable[str] | None = None,
    branch: str | None = None,
    record_capability: bool = True,
) -> dict[str, Any]:
    """Return a checked dispatch envelope for one registered attempt.

    With no required tools, ``available_tools=None`` means that no capability
    check is needed.  Once a required tool is named, the caller must provide
    an explicit available-tool collection; omitting it leaves the capability
    unverified and therefore blocks dispatch.  Supplying an empty collection
    is meaningful and reports every required tool as missing.  On a capability
    miss, a barrier is recorded by default and the returned status is
    ``capability_unavailable``.
    """
    state_path = _assert_state_path(Path(state_path))
    root = _assert_case_root(Path(workspace_root), state_path=state_path)
    payload, _mode = STATE.read_state_readonly(state_path)
    try:
        state = json.loads(payload.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise DispatchError("workflow state is not valid UTF-8 JSON") from exc
    if not isinstance(state, dict):
        raise DispatchError("workflow state must be a JSON object")
    context = _registration_context(
        root,
        state,
        task_key=task_key,
        attempt_id=attempt_id,
        supplied_agent=agent,
        supplied_attempt_dir=attempt_dir,
        supplied_output_file=output_file,
        supplied_input_files=input_files,
    )
    # Optional path arguments are assertions only.  Never use them to derive
    # the envelope; that data comes from the immutable registration record.
    if attempt_dir is not None and attempt_dir != context["attempt_dir"]:
        raise DispatchError("attempt_dir does not match the registered attempt")
    if output_file is not None and output_file != context["output_file"]:
        raise DispatchError("output_file does not match the registered attempt")

    v7_projection = _v7_projection(root, state, context)
    fetch_projection = None
    search_projection = None
    if v7_projection is None:
        fetch_projection = _target_fetch_projection(root, state, context)
        if fetch_projection is None:
            fetch_projection = _review_support_fetch_projection(root, state, context)
        if fetch_projection is None:
            fetch_projection = _comparative_fetch_projection(root, state, context)
        search_projection = _search_v2_projection(root, state, context)
    required = _normalise_tools(required_tools, "required_tools") or []
    history_projection: dict[str, Any] | None = None
    if WEB_HISTORY.history_dispatch_required(
        state,
        context["task"],
        context["attempt"],
    ):
        history_errors: list[str] = []
        history_projection = WEB_HISTORY.validate_history_dispatch(
            root,
            state,
            context["task"],
            context["attempt"],
            errors=history_errors,
        )
        if history_errors or history_projection is None:
            details = "; ".join(history_errors) or "history dispatch decision is invalid"
            raise DispatchError(details)
        if history_projection.get("historical_query") is not None:
            required.append(WEB_HISTORY.TOOL)
        required = sorted(set(required))
    available = _normalise_tools(available_tools, "available_tools")
    available_contract_ids = _canonical_available_tools(available)
    missing = (
        sorted(set(required) - available_contract_ids)
        if available_contract_ids is not None
        else list(required)
    )
    result: dict[str, Any] = {
        "status": "ready" if not missing else "capability_unavailable",
        "revision": state.get("revision"),
        "workspace_root": str(root),
        "state_file": str(state_path),
        "task_key": context["task_key"],
        "attempt_id": context["attempt_id"],
        "agent": context["agent"],
        "attempt_dir": context["attempt_dir"],
        "attempt_dir_path": context["attempt_dir_path"],
        "output_file": context["output_file"],
        "output_file_path": context["output_file_path"],
        "input_files": context["input_files"],
        "input_file_paths": context["input_file_paths"],
        "artifact_files": context["artifact_files"],
        "runtime_task_id": context["runtime_task_id"],
        "runtime_generation": context["runtime_generation"],
        "required_tools": required,
        "available_tools": available,
        "missing_tools": missing,
    }
    if fetch_projection is not None:
        result.update(fetch_projection)
    if search_projection is not None:
        result.update(search_projection)
    if v7_projection is not None:
        result.update(v7_projection)
    if history_projection is not None:
        result.update({
            "history_dispatch_version": WEB_HISTORY.HISTORY_DISPATCH_VERSION,
            "historical_trigger": history_projection["historical_trigger"],
            "historical_query": history_projection["historical_query"],
            "historical_candidate": history_projection["candidate"],
        })
    if missing and record_capability:
        revision = STATE.record_capability_unavailable(
            state_path,
            state.get("revision"),
            context["task_key"],
            context["attempt_id"],
            missing,
            branch=branch,
        )
        result["revision"] = revision
        result["checkpoint"] = {
            "status": "blocked",
            "reason": "capability_unavailable",
            "task_key": context["task_key"],
            "attempt_id": context["attempt_id"],
            "branch": branch,
            "missing_tools": missing,
        }
    elif required and available is not None and record_capability:
        # A previously blocked attempt may be retried in place once the same
        # required tools are visible again.  Remove only its exact checkpoint;
        # task/attempt/marker identity is revalidated by the state helper.
        revision = STATE.clear_capability_unavailable(
            state_path,
            state.get("revision"),
            context["task_key"],
            context["attempt_id"],
        )
        result["revision"] = revision
        result["capability_checkpoint_cleared"] = revision != state.get("revision")
    return result


# Names used by callers that describe this step as a preflight rather than a
# preparation operation.  Keeping both avoids reimplementing the state checks.
preflight_dispatch = prepare_dispatch
build_dispatch = prepare_dispatch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--agent")
    parser.add_argument("--attempt-dir")
    parser.add_argument("--output-file")
    parser.add_argument("--input-file", action="append", dest="input_files")
    parser.add_argument("--required-tool", action="append", dest="required_tools")
    parser.add_argument("--available-tool", action="append", dest="available_tools")
    parser.add_argument("--branch")
    parser.add_argument(
        "--no-record-capability",
        action="store_true",
        help="report missing tools without writing the capability checkpoint",
    )
    try:
        args = parser.parse_args(argv)
        result = prepare_dispatch(
            args.state,
            workspace_root=args.workspace_root,
            task_key=args.task_key,
            attempt_id=args.attempt_id,
            agent=args.agent,
            attempt_dir=args.attempt_dir,
            output_file=args.output_file,
            input_files=args.input_files,
            required_tools=args.required_tools,
            available_tools=args.available_tools,
            branch=args.branch,
            record_capability=not args.no_record_capability,
        )
    except (DispatchError, OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
