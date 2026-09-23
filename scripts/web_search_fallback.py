#!/usr/bin/env python3
"""Contracts for the contract-6 MiniMax WebSearch fallback.

The normal patent and paper search contracts intentionally remain in
``validate_workflow_contract.py``.  This module owns only the small third
source contract: WebSearch is a bounded, candidate-only source and its raw
receipt is provenance rather than legal evidence.

The functions accept an error list instead of raising so they can be composed
with the repository's existing fail-closed validator.  They are also kept
dependency-free for use by acceptance tests and state maintenance helpers.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping


RESULT_VERSION = 1
PROVIDER = "minimax"
TOOL = "mcp__minimax__web_search"
STATUSES = {"not_started", "running", "completed", "failed", "blocked", "not_needed"}
TERMINAL_STATUSES = {"completed", "failed", "blocked"}
SUCCESS_OUTCOMES = {"accepted", "zero_results"}
FAILURE_OUTCOMES = {"provider_failure", "transport_failure", "service_failure"}
OUTCOMES = SUCCESS_OUTCOMES | FAILURE_OUTCOMES
GOALS = {"novelty_search", "gap_search"}
ROUND_ID_RE = re.compile(r"^web_round_\d{3}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RECORDED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$")
DATE_RE = re.compile(r"^\d{8}$")
MAX_QUERIES = 6
WEB_EXTERNAL_DOC_ID_RE = re.compile(r"^web_[a-z0-9][a-z0-9_]{0,119}$")
WEB_BINDING_KEYS = {"result_file", "result_sha256", "round_id", "candidate_id", "url"}


def _error(errors: list[str], label: str, message: str) -> None:
    errors.append(f"{label}: {message}")


def _require(condition: bool, errors: list[str], label: str, message: str) -> None:
    if not condition:
        _error(errors, label, message)


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _unique_strings(value: object, *, nonempty: bool = True) -> bool:
    return (
        isinstance(value, list)
        and (not nonempty or bool(value))
        and all(_nonempty_string(item) for item in value)
        and len(value) == len(set(value))
    )


def _safe_relative(root: Path, value: object, label: str, errors: list[str]) -> Path | None:
    if not _nonempty_string(value):
        _error(errors, label, "path must be a non-empty workspace-relative string")
        return None
    relative = Path(str(value))
    if relative.is_absolute() or "\\" in str(value) or any(part in {"", ".", ".."} for part in relative.parts):
        _error(errors, label, "path must stay inside workspace_root without traversal")
        return None
    candidate = (root / relative).resolve(strict=False)
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        _error(errors, label, "path escapes workspace_root")
        return None
    return candidate


def _load_json(path: Path, label: str, errors: list[str]) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _error(errors, label, f"unreadable JSON: {exc}")
        return None


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _validate_registered_result_sha256(
    value: object,
    actual_sha256: str | None,
    label: str,
    errors: list[str],
) -> None:
    """Validate an optional state-owned hash against the active result bytes."""

    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        _error(
            errors,
            label,
            "result_sha256 must be exactly 64 lowercase hexadecimal characters; "
            "recompute it from the actual result bytes (a truncated hash is invalid)",
        )
        return
    if actual_sha256 is None:
        _error(
            errors,
            label,
            "result bytes are unreadable; recompute result_sha256 after the result file is available",
        )
        return
    if value != actual_sha256:
        _error(
            errors,
            label,
            "result_sha256 does not match result bytes; recompute SHA-256 from the exact result file "
            "(a truncated hash is invalid)",
        )


def _round_pointer(value: Mapping[str, Any]) -> str | None:
    pointer = value.get("round_id")
    return pointer if isinstance(pointer, str) and pointer else None


def _round_task_key(value: Mapping[str, Any]) -> str | None:
    task_key = value.get("web_search_task_key")
    return task_key if isinstance(task_key, str) and task_key else None


def _round_result_file(value: Mapping[str, Any]) -> str | None:
    result_file = value.get("result_file")
    return result_file if isinstance(result_file, str) and result_file else None


def _route_web_pointer(route: Mapping[str, Any]) -> str | None:
    pointer = route.get("web_round_id")
    return pointer if isinstance(pointer, str) and pointer else None


def _loop_outcome(loop: Mapping[str, Any]) -> str | None:
    value = loop.get("outcome")
    return value if isinstance(value, str) and value else None


def _loop_reason(loop: Mapping[str, Any]) -> str | None:
    value = loop.get("termination_reason")
    return value if isinstance(value, str) and value else None


def _source_terminal(value: object) -> bool:
    return isinstance(value, str) and value in TERMINAL_STATUSES


def _preceding_sources(state: Mapping[str, Any], source_order: object = None) -> tuple[str, ...]:
    """Use a frozen v7 order; contract 6 retains its original web-last gate."""
    if state.get("contract_version") != 7:
        return ("patent", "paper")
    if source_order is None:
        policy = state.get("coordination", {}).get("policy", {})
        defaults = policy.get("defaults", {}) if isinstance(policy, Mapping) else {}
        source_order = defaults.get("source_order", ["patent", "paper", "web"]) if isinstance(defaults, Mapping) else None
    if not isinstance(source_order, list) or len(source_order) != 3 or set(source_order) != {"patent", "paper", "web"}:
        return ("patent", "paper")
    return tuple(source_order[:source_order.index("web")])


def _novelty_source_loop(state: Mapping[str, Any], source: str) -> Mapping[str, Any] | None:
    field = "search_loops" if source == "patent" else "paper_search_loops"
    loops = state.get(field)
    loop = loops.get("novelty_search") if isinstance(loops, Mapping) else None
    return loop if isinstance(loop, Mapping) else None


def _raw_field(value: object, key: str) -> object | None:
    """Find a provider field in the public raw response, shallow or nested."""

    if isinstance(value, Mapping):
        if key in value:
            return value[key]
        for child in value.values():
            found = _raw_field(child, key)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _raw_field(child, key)
            if found is not None:
                return found
    return None


def _raw_organic_field(item: Mapping[str, Any], *keys: str) -> object | None:
    """Read one public provider item field using the adapter's fixed aliases."""

    for key in keys:
        if key in item:
            return item[key]
    return None


def _validate_provider_raw(
    raw: Mapping[str, Any],
    provider_status: object,
    organic: object,
    outcome: object,
    label: str,
    errors: list[str],
) -> None:
    """Bind normalized receipt status/items to the preserved provider reply."""

    # The adapter preserves the public response.  Successful responses must
    # contain the provider status and organic list; transport/service failures
    # may only carry a typed local error object and therefore have no base_resp.
    base_resp = _raw_field(raw, "base_resp")
    raw_organic = _raw_field(raw, "organic")
    if provider_status == "success":
        _require(isinstance(base_resp, Mapping), errors, label, "provider_raw.base_resp is required for success")
        if isinstance(base_resp, Mapping):
            code = base_resp.get("status_code")
            message = base_resp.get("status_msg")
            _require(code in {0, "0"}, errors, label, "provider_raw base_resp status_code must be 0 for success")
            if message is not None:
                _require(str(message).casefold() in {"success", "ok", "succeeded"}, errors, label, "provider_raw base_resp status_msg must indicate success")
        _require(isinstance(raw_organic, list), errors, label, "provider_raw organic array is required for success")
    elif outcome == "provider_failure" and isinstance(base_resp, Mapping):
        code = base_resp.get("status_code")
        message = base_resp.get("status_msg")
        _require(
            code not in {0, "0"} or str(message).casefold() not in {"success", "ok", "succeeded"},
            errors,
            label,
            "provider_raw base_resp cannot indicate success for a provider error",
        )
    # A service/transport failure may preserve a malformed provider payload
    # (for example status_code=0 with a non-array organic field).  That typed
    # failure is already explicit in the receipt; only a successful provider
    # response is eligible for item-by-item normalized projection checks.
    if provider_status != "success" or not isinstance(raw_organic, list) or not isinstance(organic, list):
        return
    _require(len(raw_organic) == len(organic), errors, label, "receipt organic count disagrees with provider_raw organic")
    for index, item in enumerate(organic):
        if index >= len(raw_organic) or not isinstance(item, Mapping) or not isinstance(raw_organic[index], Mapping):
            continue
        raw_item = raw_organic[index]
        raw_title = _raw_organic_field(raw_item, "title")
        raw_url = _raw_organic_field(raw_item, "url", "link")
        raw_snippet = _raw_organic_field(raw_item, "snippet")
        raw_published = _raw_organic_field(raw_item, "published_at", "publishedAt", "date", "published_date", "publish_date")
        item_label = f"{label}: organic[{index}]"
        _require(raw_title == item.get("title"), errors, item_label, "provider_raw title disagrees with normalized organic")
        normalized_url = raw_url.strip() if isinstance(raw_url, str) else raw_url
        normalized_snippet = "" if raw_snippet is None else raw_snippet
        _require(normalized_url == item.get("url"), errors, item_label, "provider_raw URL disagrees with normalized organic")
        _require(normalized_snippet == item.get("snippet"), errors, item_label, "provider_raw snippet disagrees with normalized organic")
        if isinstance(raw_published, str):
            normalized_published = raw_published if raw_published.strip() else None
        elif raw_published is None:
            normalized_published = None
        else:
            normalized_published = str(raw_published)
        _require(normalized_published == item.get("published_at"), errors, item_label, "provider_raw published_at disagrees with normalized organic")


def _has_final_task(tasks: object, agent: str) -> bool:
    if not isinstance(tasks, Mapping):
        return False
    for task in tasks.values():
        if not isinstance(task, Mapping) or task.get("agent") != agent:
            continue
        attempts = task.get("attempts")
        if task.get("selected_attempt") is not None or isinstance(attempts, list) and bool(attempts):
            return True
    return False


def _running_downstream_tasks(tasks: object) -> list[str]:
    """Return Fetch/Compare tasks that still have live work.

    A terminal WebSearch round may legitimately hand a candidate to Fetch and
    Compare.  That downstream work is therefore excluded from the Web round
    start barrier, but a final Judge/Report transition must wait until every
    such task and attempt is terminal.
    """

    if not isinstance(tasks, Mapping):
        return []
    running: list[str] = []
    for task_key, task in tasks.items():
        if not isinstance(task, Mapping) or task.get("agent") not in {"fetch", "compare"}:
            continue
        task_running = task.get("status") == "running"
        attempts = task.get("attempts")
        attempt_running = isinstance(attempts, list) and any(
            isinstance(item, Mapping) and item.get("status") == "running"
            for item in attempts
        )
        if task_running or attempt_running:
            running.append(str(task_key))
    return running


def _novelty_web_eligible(state: Mapping[str, Any], source_order: object = None) -> bool:
    loops = state.get("search_loops")
    paper_loops = state.get("paper_search_loops")
    web_loops = state.get("web_search_loops")
    patent = loops.get("novelty_search") if isinstance(loops, Mapping) else None
    paper = paper_loops.get("novelty_search") if isinstance(paper_loops, Mapping) else None
    web = web_loops.get("novelty_search") if isinstance(web_loops, Mapping) else None
    if not isinstance(patent, Mapping) or not isinstance(paper, Mapping) or not isinstance(web, Mapping):
        return False
    preceding = _preceding_sources(state, source_order)
    if any(not _source_terminal(source.get("status")) for source in (patent if name == "patent" else paper for name in preceding)):
        return False
    # Completed Web evidence ends this source. A v7 failed/blocked loop may
    # point to a fresh round after a recorded changed-strategy retry; the old
    # round and its receipts remain immutable. ``not_needed`` is checked
    # against actual unresolved targets below.
    if web.get("status") == "completed" or (
        state.get("contract_version") != 7 and web.get("status") in {"failed", "blocked"}
    ):
        return False
    # A completed source advertises an incomplete novelty search by its
    # controlled termination reason or explicit coverage flag.  A pending
    # business gap also means that novelty did not produce enough evidence.
    incomplete_reasons = {
        "stagnation_with_incomplete_coverage", "max_rounds_with_incomplete_coverage",
        "no_relevant_candidates", "stagnation", "max_rounds", "failed_mcp_unavailable",
        "tool_failure", "provider_failure", "transport_failure", "service_failure",
    }
    # A complete source is sufficient to close the novelty gate.  Do not let
    # a failed provider on the other source manufacture a WebSearch round
    # after a complete patent/paper result already exists.
    complete_source = any(
        source.get("coverage_complete") is True
        or source.get("termination_reason") in {"full_coverage_doc_found", "coverage_complete_no_more_direction", "coverage_confirmed"}
        for source in (patent, paper)
    )
    if complete_source:
        return False
    incomplete = any(
        source.get("termination_reason") in incomplete_reasons
        or source.get("coverage_complete") is False
        or source.get("coverage_gap_exists") is True
        for source in (patent if name == "patent" else paper for name in preceding)
    )
    if state.get("contract_version") == 7 and not preceding:
        tasks = state.get("tasks")
        selected_feature = isinstance(tasks, Mapping) and any(
            isinstance(task, Mapping) and task.get("agent") == "feature" and task.get("selected_attempt")
            for task in tasks.values()
        )
        if selected_feature:
            return True
    return bool(incomplete or state.get("coverage_gap_exists") is True or state.get("search_work_pending") is True)


def _route_remaining_feature_ids(
    route: Mapping[str, Any],
    *,
    task_dir: Path | None = None,
) -> set[str]:
    """Return the route's current unresolved target subset.

    ``remaining_feature_ids`` is an optional coordinator-owned state
    projection written after a source result is selected.  When it is absent,
    retain the frozen route target set.  Coverage is never inferred by
    scanning source_files or arbitrary result payloads.
    """

    target_ids = route.get("target_feature_ids")
    if not _unique_strings(target_ids):
        return set()
    target_set = set(target_ids)
    if "remaining_feature_ids" in route:
        remaining = route.get("remaining_feature_ids")
        if isinstance(remaining, list) and _unique_strings(remaining, nonempty=False) and set(remaining) <= target_set:
            return set(remaining)
        # An invalid explicit projection is not evidence that a target is
        # covered.  Fail closed and leave the full route eligible; the core
        # route validator reports the malformed field separately.
        return target_set
    del task_dir
    return target_set


def _gap_web_eligible(
    route: Mapping[str, Any],
    state: Mapping[str, Any] | None = None,
    *,
    task_dir: Path | None = None,
    source_order: object = None,
) -> bool:
    # The authoritative case-level flag closes every route when no actual
    # search work remains.  ``search_gap_exists`` is read only for legacy
    # states; new states use ``coverage_gap_exists``.
    if isinstance(state, Mapping):
        if state.get("coverage_gap_exists") is False or (
            "coverage_gap_exists" not in state and state.get("search_gap_exists") is False
        ):
            return False
    remaining_ids = _route_remaining_feature_ids(route, task_dir=task_dir)
    if not remaining_ids:
        return False
    progress = route.get("source_progress")
    if not isinstance(progress, Mapping):
        return False
    # As with novelty, a bare ``not_needed`` marker cannot hide a remaining
    # target. Explicit user skip is handled below; a terminal round is never
    # restarted, although v7 can register a new round after a typed failure.
    if progress.get("web") == "completed" or (
        not isinstance(state, Mapping) or state.get("contract_version") != 7
    ) and progress.get("web") in {"failed", "blocked"}:
        return False
    if route.get("completion_reason") in {"covered_by_preferred_source", "user_instruction_skip_search"}:
        return False
    return all(_source_terminal(progress.get(source)) for source in _preceding_sources(state or {}, source_order))


def _web_start_eligible(
    state: Mapping[str, Any],
    goal: object,
    route_id: object,
    *,
    task_dir: Path | None = None,
    source_order: object = None,
) -> bool:
    """Return whether a new Web round still has an actual target.

    ``_validate_source_barrier`` only answers the ordering question (whether
    the two preferred sources are terminal).  This second gate is deliberately
    applied only while a round is being started or preflighted.  A terminal
    Web result may remain valid after its downstream Fetch/Compare updates the
    current coverage projection.
    """

    if goal == "novelty_search":
        return _novelty_web_eligible(state, source_order)
    if goal != "gap_search" or not isinstance(route_id, str):
        return False
    routes = state.get("gap_source_routes")
    route = routes.get(route_id) if isinstance(routes, Mapping) else None
    return isinstance(route, Mapping) and _gap_web_eligible(route, state, task_dir=task_dir, source_order=source_order)


def web_terminal_attempt_is_round_closure(
    state: Mapping[str, Any],
    task_key: object,
    attempt: Mapping[str, Any],
) -> bool:
    """Identify the failed attempt that closes the current Web round.

    A task can retain failed historical attempts while a later attempt is
    running or selected.  Only the attempt named by the current terminal
    round's immutable ``result_file`` is required to carry a terminal Web
    result and receipts; unrelated runtime failures keep their existing
    recovery semantics.
    """

    if not isinstance(task_key, str) or attempt.get("status") not in {"failed", "blocked"}:
        return False
    output_file = attempt.get("output_file")
    if not _nonempty_string(output_file):
        return False
    rounds = state.get("web_search_rounds")
    if not isinstance(rounds, Mapping):
        return False

    def matching_round(round_id: object) -> bool:
        if not isinstance(round_id, str):
            return False
        round_state = rounds.get(round_id)
        return (
            isinstance(round_state, Mapping)
            and round_state.get("source") == "web"
            and round_state.get("web_search_task_key") == task_key
            and round_state.get("status") in {"completed", "failed", "blocked"}
            and round_state.get("result_file") == output_file
        )

    loops = state.get("web_search_loops")
    novelty = loops.get("novelty_search") if isinstance(loops, Mapping) else None
    if isinstance(novelty, Mapping) and matching_round(novelty.get("round_id")):
        return True

    routes = state.get("gap_source_routes")
    if isinstance(routes, Mapping):
        for route in routes.values():
            if not isinstance(route, Mapping):
                continue
            progress = route.get("source_progress")
            if not isinstance(progress, Mapping):
                continue
            if matching_round(route.get("web_round_id")):
                return True
    return False


def validate_web_search_state(
    state_path: Path,
    state: Mapping[str, Any],
    errors: list[str],
    *,
    final_gate: bool | None = None,
) -> None:
    """Validate contract-6 WebSearch state and all source barriers.

    This is deliberately independent of the patent/paper route validator so
    old contract-4/5 states can continue through the existing compatibility
    path without acquiring new fields.
    """

    label = str(state_path)
    contract_version = state.get("contract_version", 0)
    web_fields_present = any(key in state for key in ("web_search_loops", "web_search_rounds"))
    if contract_version < 6:
        if web_fields_present:
            # A legacy case may retain an abandoned diagnostic, but it may
            # not start a new WebSearch source under the old contract.
            rounds = state.get("web_search_rounds")
            started = isinstance(rounds, Mapping) and bool(rounds)
            loops = state.get("web_search_loops")
            if isinstance(loops, Mapping):
                started = started or any(
                    isinstance(value, Mapping)
                    and value.get("status") not in {None, "not_started", "not_needed"}
                    for value in loops.values()
                )
            _require(not started, errors, label, "contract <6 cannot start WebSearch; migrate only when new search work is required")
        return

    loops = state.get("web_search_loops")
    rounds = state.get("web_search_rounds")
    _require(isinstance(loops, Mapping), errors, label, "contract 6 requires web_search_loops")
    _require(isinstance(rounds, Mapping), errors, label, "contract 6 requires web_search_rounds")
    if not isinstance(loops, Mapping) or not isinstance(rounds, Mapping):
        return

    novelty = loops.get("novelty_search")
    _require(isinstance(novelty, Mapping), errors, label, "web_search_loops.novelty_search is required")
    if isinstance(novelty, Mapping):
        _validate_loop(label, "novelty_search", novelty, rounds, state, errors)

    for round_id, round_state in rounds.items():
        round_label = f"{label}: web_search_rounds[{round_id!r}]"
        _require(isinstance(round_id, str) and ROUND_ID_RE.fullmatch(round_id) is not None, errors, round_label, "round id must match web_round_NNN")
        if not isinstance(round_state, Mapping):
            _error(errors, round_label, "round must be an object")
            continue
        _validate_round(round_label, round_id, round_state, state, errors)

    routes = state.get("gap_source_routes")
    if isinstance(routes, Mapping):
        for route_id, route in routes.items():
            if not isinstance(route, Mapping):
                continue
            progress = route.get("source_progress")
            if not isinstance(progress, Mapping) or "web" not in progress:
                _error(errors, f"{label}: gap_source_routes[{route_id!r}]", "contract 6 route source_progress must include web")
                continue
            web_progress = progress.get("web")
            route_label = f"{label}: gap_source_routes[{route_id!r}]"
            _require(web_progress in {"not_started", "running", "completed", "failed", "blocked", "not_needed"}, errors, route_label, "web source_progress is invalid")
            if (
                route.get("status") == "completed"
                and route.get("completion_reason") == "both_sources_terminated"
                and web_progress in {"not_started", "not_needed"}
                and _gap_web_eligible(route, state, task_dir=state_path.parent)
            ):
                _error(errors, route_label, "completed gap route with remaining targets must run WebSearch or record a valid coverage/skip basis")
            pointer = _route_web_pointer(route)
            if web_progress in {"running", "completed", "failed", "blocked"}:
                _require(pointer is not None, errors, route_label, "terminal/running web progress requires web_round_id")
                if pointer is not None:
                    _require(pointer in rounds, errors, route_label, "web_round_id is not present in web_search_rounds")
                    round_state = rounds.get(pointer)
                    if isinstance(round_state, Mapping):
                        _require(round_state.get("search_goal") == "gap_search", errors, route_label, "gap web round must have search_goal=gap_search")
                        _require(round_state.get("gap_route_id") == route_id, errors, route_label, "gap web round route mismatch")
            elif pointer is not None:
                _error(errors, route_label, "web_round_id is only allowed for started web progress")

    if final_gate is None:
        final_gate = _has_final_task(state.get("tasks"), "judge") or _has_final_task(state.get("tasks"), "report")
    if not final_gate:
        return

    for task_key in _running_downstream_tasks(state.get("tasks")):
        _error(
            errors,
            label,
            f"final judge/report gate reached while downstream {task_key!r} Fetch/Compare work is still running",
        )

    if _novelty_web_eligible(state):
        _error(errors, label, "final judge/report gate reached while eligible novelty WebSearch is not started")
    if isinstance(routes, Mapping):
        for route_id, route in routes.items():
            if not isinstance(route, Mapping):
                continue
            progress = route.get("source_progress")
            web_progress = progress.get("web") if isinstance(progress, Mapping) else None
            route_label = f"{label}: gap_source_routes[{route_id!r}]"
            if web_progress == "running":
                _error(errors, route_label, "final judge/report gate reached while gap WebSearch is still running")
            elif _gap_web_eligible(route, state, task_dir=state_path.parent):
                _error(errors, route_label, "final judge/report gate reached while eligible gap WebSearch is not started")


def _validate_loop(
    label: str,
    goal: str,
    loop: Mapping[str, Any],
    rounds: Mapping[str, Any],
    state: Mapping[str, Any],
    errors: list[str],
) -> None:
    loop_label = f"{label}: web_search_loops.{goal}"
    status = loop.get("status")
    _require(status in STATUSES, errors, loop_label, "status is invalid")
    pointer = _round_pointer(loop)
    if status in {"running", "completed", "failed", "blocked"}:
        _require(pointer is not None, errors, loop_label, "started/terminal loop requires round_id")
        if pointer is not None:
            _require(pointer in rounds, errors, loop_label, "round_id is not present in web_search_rounds")
            round_state = rounds.get(pointer)
            if isinstance(round_state, Mapping):
                _require(round_state.get("search_goal") == goal, errors, loop_label, "round search_goal does not match loop")
    elif pointer is not None:
        _error(errors, loop_label, "round_id is only allowed for started loop")
    outcome = _loop_outcome(loop)
    if status == "completed":
        _require(outcome in SUCCESS_OUTCOMES or outcome is None, errors, loop_label, "completed loop must have a successful outcome")
        _require(loop.get("provider_status", "success") == "success", errors, loop_label, "completed loop provider_status must be success")
    if status in {"failed", "blocked"}:
        _require(outcome in FAILURE_OUTCOMES or status == "blocked", errors, loop_label, "failed loop requires a typed provider failure outcome")
        if status == "failed":
            _require(loop.get("provider_status") in {"error", "failed"}, errors, loop_label, "failed loop provider_status must be error")
    if status == "not_needed":
        _require(
            not _novelty_web_eligible(state),
            errors,
            loop_label,
            "novelty WebSearch cannot be not_needed while an actual target remains",
        )
    if status == "running":
        current_round = rounds.get(pointer) if isinstance(pointer, str) else None
        order = current_round.get("source_order") if isinstance(current_round, Mapping) else None
        preceding = _preceding_sources(state, order)
        source_loops = [_novelty_source_loop(state, name) for name in preceding]
        _require(
            all(isinstance(item, Mapping) and _source_terminal(item.get("status")) for item in source_loops),
            errors,
            loop_label,
            ("WebSearch started before preceding sources were terminal"
             if state.get("contract_version") == 7
             else "WebSearch started before patent and paper sources were terminal"),
        )
        _require(
            _web_start_eligible(state, goal, None, source_order=order),
            errors,
            loop_label,
            "WebSearch started without an actual unsatisfied target",
        )


def _validate_round(
    label: str,
    round_id: str,
    round_state: Mapping[str, Any],
    state: Mapping[str, Any],
    errors: list[str],
) -> None:
    _require(round_state.get("source") == "web", errors, label, "source must be web")
    _require(round_state.get("search_goal") in GOALS, errors, label, "search_goal is invalid")
    _require(round_state.get("retrieval_contract_version") == RESULT_VERSION, errors, label, "retrieval_contract_version must be 1")
    _require(_round_task_key(round_state) is not None, errors, label, "web search task key is required")
    target_ids = round_state.get("target_feature_ids")
    _require(_unique_strings(target_ids), errors, label, "target_feature_ids must be a non-empty unique string array")
    status = round_state.get("status")
    _require(status in STATUSES, errors, label, "status is invalid")
    if status == "running":
        _validate_source_barrier(
            state,
            round_state.get("search_goal"),
            round_state.get("gap_route_id"),
            label,
            errors,
            source_order=round_state.get("source_order"),
        )
        _require(
            _web_start_eligible(
                state,
                round_state.get("search_goal"),
                round_state.get("gap_route_id"),
                source_order=round_state.get("source_order"),
            ),
            errors,
            label,
            "WebSearch started without an actual unsatisfied target",
        )
    result_file = _round_result_file(round_state)
    if status in {"completed", "failed", "blocked"}:
        _require(result_file is not None, errors, label, "terminal web round requires result_file")
    if result_file is not None:
        tasks = state.get("tasks")
        task_key = _round_task_key(round_state)
        task = tasks.get(task_key) if isinstance(tasks, Mapping) and isinstance(task_key, str) else None
        _require(
            isinstance(task, Mapping)
            and task.get("agent") == "search"
            and task.get("search_source") in {"web", "web_search"},
            errors,
            label,
            "web round task must use the registered WebSearch search role",
        )
        if status in {"completed", "failed", "blocked"} and isinstance(task, Mapping):
            attempts = task.get("attempts")
            matching_attempts = [
                item
                for item in attempts
                if isinstance(item, Mapping) and item.get("output_file") == result_file
            ] if isinstance(attempts, list) else []
            _require(
                isinstance(attempts, list),
                errors,
                label,
                "terminal web round task attempts must be a registered array",
            )
            _require(
                len(matching_attempts) == 1,
                errors,
                label,
                "terminal web round result_file must identify exactly one registered attempt",
            )
            if len(matching_attempts) == 1:
                attempt_status = matching_attempts[0].get("status")
                compatible_statuses = {"completed", "late_completed"} if status == "completed" else {status}
                _require(
                    attempt_status in compatible_statuses,
                    errors,
                    label,
                    "terminal web round result_file must identify an attempt with a compatible terminal status",
                )
    if round_state.get("search_goal") == "gap_search":
        _require(_nonempty_string(round_state.get("gap_route_id")), errors, label, "gap web round requires gap_route_id")
    # A round pointer is a single-use state transition.  Its status must be
    # reflected by the owning loop/route, while work after a terminal WebSearch
    # round (exact fetch/compare) remains legal and is checked by those tasks'
    # own contracts.
    if status in {"running", "completed", "failed", "blocked"}:
        goal = round_state.get("search_goal")
        if goal == "novelty_search":
            loops = state.get("web_search_loops")
            loop = loops.get("novelty_search") if isinstance(loops, Mapping) else None
            if isinstance(loop, Mapping):
                historical_failed = (
                    state.get("contract_version") == 7 and status in {"failed", "blocked"}
                    and loop.get("round_id") != round_id
                )
                if not historical_failed:
                    _require(loop.get("round_id") == round_id, errors, label, "novelty web round is not bound to web_search_loops.novelty_search")
                    _require(loop.get("status") == status, errors, label, "novelty web round status does not match its loop")
        elif goal == "gap_search":
            routes = state.get("gap_source_routes")
            route_id = round_state.get("gap_route_id")
            route = routes.get(route_id) if isinstance(routes, Mapping) else None
            progress = route.get("source_progress") if isinstance(route, Mapping) else None
            if isinstance(progress, Mapping):
                historical_failed = (
                    state.get("contract_version") == 7 and status in {"failed", "blocked"}
                    and route.get("web_round_id") != round_id
                )
                if not historical_failed:
                    _require(progress.get("web") == status, errors, label, "gap web round status does not match route web progress")


def _selected_feature_ids(task_dir: Path, state: Mapping[str, Any], errors: list[str]) -> set[str]:
    tasks = state.get("tasks")
    if not isinstance(tasks, Mapping):
        _error(errors, str(task_dir / "workflow_state.json"), "contract 6 requires registered tasks for WebSearch")
        return set()
    feature_task = None
    for task_key, task in tasks.items():
        if isinstance(task, Mapping) and task.get("agent") == "feature" and not str(task_key).startswith("reply-"):
            feature_task = task
            break
    if not isinstance(feature_task, Mapping):
        _error(errors, str(task_dir / "workflow_state.json"), "WebSearch requires a registered selected Feature task")
        return set()
    selected = feature_task.get("selected_attempt")
    attempts = feature_task.get("attempts")
    attempt = next(
        (item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected),
        None,
    ) if isinstance(attempts, list) and isinstance(selected, str) else None
    _require(isinstance(attempt, Mapping), errors, str(task_dir / "workflow_state.json"), "WebSearch Feature task selected attempt is missing")
    if not isinstance(attempt, Mapping):
        return set()
    result_file = attempt.get("output_file")
    feature_path = _safe_relative(task_dir, result_file, "selected Feature output_file", errors)
    if feature_path is None or not feature_path.is_file():
        _error(errors, str(task_dir / "workflow_state.json"), "selected Feature result is missing")
        return set()
    feature = _load_json(feature_path, "selected Feature result", errors)
    if not isinstance(feature, Mapping):
        return set()
    _require(feature.get("retrieval_contract_version") == 3 and feature.get("feature_scope") == "claim_only", errors, str(feature_path), "WebSearch requires selected claim-only Feature v3")
    features = feature.get("atomic_features")
    ids = {
        item.get("id")
        for item in features if isinstance(item, Mapping) and _nonempty_string(item.get("id"))
    } if isinstance(features, list) else set()
    _require(bool(ids), errors, str(feature_path), "selected Feature has no atomic feature ids")
    return {str(item) for item in ids}


def _validate_source_barrier(
    state: Mapping[str, Any],
    goal: object,
    route_id: object,
    label: str,
    errors: list[str],
    *,
    source_order: object = None,
) -> None:
    """Reject WebSearch while source or downstream document work is active."""

    if goal == "gap_search":
        # Contract-6 gap routes own their paper/patent progress.  The case
        # level gap loops are legacy/aggregate slots and may remain
        # ``not_started`` while a specific route has already exhausted both
        # sources.  Keep route identity strict so a missing or unknown route
        # cannot bypass the ordering barrier.
        if not isinstance(route_id, str) or not route_id:
            _error(errors, label, "gap WebSearch requires a valid gap_route_id")
        else:
            routes = state.get("gap_source_routes")
            route = routes.get(route_id) if isinstance(routes, Mapping) else None
            progress = route.get("source_progress") if isinstance(route, Mapping) else None
            preceding = _preceding_sources(state, source_order)
            _require(
                isinstance(progress, Mapping)
                and all(_source_terminal(progress.get(source)) for source in preceding),
                errors, label, ("gap WebSearch requires terminal preceding route sources"
                                if state.get("contract_version") == 7
                                else "gap WebSearch requires terminal paper and patent route progress"),
            )
    else:
        preceding = _preceding_sources(state, source_order)
        source_loops = [_novelty_source_loop(state, source) for source in preceding]
        _require(
            all(isinstance(loop, Mapping) and _source_terminal(loop.get("status")) for loop in source_loops),
            errors, label, "WebSearch requires terminal preceding source loops",
        )
    barriers = state.get("barriers")
    manual = barriers.get("manual_fulltext") if isinstance(barriers, Mapping) else None
    if isinstance(manual, Mapping) and manual.get("status") == "blocked":
        _error(errors, label, "WebSearch cannot bypass a blocked manual_fulltext barrier")
    tasks = state.get("tasks")
    if isinstance(tasks, Mapping):
        for task_key, task in tasks.items():
            if not isinstance(task, Mapping) or task.get("agent") not in {"fetch", "compare"}:
                continue
            if task.get("status") == "running":
                _error(errors, label, f"WebSearch cannot start while {task_key!r} is running")
                continue
            attempts = task.get("attempts")
            if isinstance(attempts, list) and any(isinstance(item, Mapping) and item.get("status") == "running" for item in attempts):
                _error(errors, label, f"WebSearch cannot start while {task_key!r} has a running attempt")


def _validate_receipt(
    receipt_path: Path,
    receipt: object,
    label: str,
    errors: list[str],
) -> dict[str, Any] | None:
    if not isinstance(receipt, Mapping):
        _error(errors, label, "receipt root must be an object")
        return None
    required = {
        "schema_version", "evidence_schema_version", "provider", "tool",
        "recorded_at", "query", "query_sha256", "provider_status", "outcome",
        "organic", "provider_raw",
    }
    _require(required <= set(receipt), errors, label, "receipt fields are incomplete")
    _require(receipt.get("schema_version") == 1 and receipt.get("evidence_schema_version") == 1, errors, label, "receipt schema version must be 1")
    _require(receipt.get("provider") == PROVIDER, errors, label, "receipt provider must be minimax")
    _require(receipt.get("tool") == TOOL, errors, label, "receipt tool must be mcp__minimax__web_search")
    _require(isinstance(receipt.get("recorded_at"), str) and RECORDED_AT_RE.fullmatch(receipt.get("recorded_at", "")) is not None, errors, label, "receipt recorded_at is invalid")
    query = receipt.get("query")
    _require(_nonempty_string(query), errors, label, "receipt query is required")
    expected_query_hash = hashlib.sha256(str(query).encode("utf-8")).hexdigest() if _nonempty_string(query) else None
    _require(receipt.get("query_sha256") == expected_query_hash, errors, label, "receipt query_sha256 does not match query")
    provider_status = receipt.get("provider_status")
    outcome = receipt.get("outcome")
    organic = receipt.get("organic")
    _require(provider_status in {"success", "error"}, errors, label, "receipt provider_status is invalid")
    _require(outcome in OUTCOMES, errors, label, "receipt outcome is invalid")
    _require(isinstance(organic, list), errors, label, "receipt organic must be an array")
    _require(isinstance(receipt.get("provider_raw"), Mapping), errors, label, "receipt provider_raw must be an object")
    if not isinstance(organic, list):
        return None
    if provider_status == "success":
        _require(outcome == ("accepted" if organic else "zero_results"), errors, label, "successful receipt outcome must match organic result count")
    elif provider_status == "error":
        _require(outcome in FAILURE_OUTCOMES, errors, label, "provider error must use a typed failure outcome")
        _require(not organic, errors, label, "failed receipt cannot contain organic results")
        _require(_nonempty_string(receipt.get("error")), errors, label, "failed receipt requires a sanitized error string")
    if isinstance(receipt.get("provider_raw"), Mapping):
        _validate_provider_raw(receipt["provider_raw"], provider_status, organic, outcome, label, errors)
    for index, item in enumerate(organic):
        item_label = f"{label}: organic[{index}]"
        _require(isinstance(item, Mapping), errors, item_label, "organic item must be an object")
        if not isinstance(item, Mapping):
            continue
        url = item.get("url")
        parsed_url = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        _require(
            isinstance(url, str)
            and parsed_url is not None
            and parsed_url.scheme.lower() in {"http", "https"}
            and bool(parsed_url.netloc),
            errors,
            item_label,
            "organic URL must be an absolute HTTP(S) URL",
        )
        _require(_nonempty_string(item.get("title")), errors, item_label, "organic title is required")
        _require(isinstance(item.get("snippet"), str), errors, item_label, "organic snippet must be a string")
        if item.get("published_at") is not None:
            _require(isinstance(item.get("published_at"), str), errors, item_label, "published_at must be a string or null")
    if receipt_path.is_file():
        # The check is intentionally read-only.  The caller checks the
        # attempt artifact list and result pointer; no validator rewrites a
        # receipt to make it pass.
        pass
    return dict(receipt)


def is_local_missing_credential_result(
    task_dir: Path, attempt: Mapping[str, Any], result: Mapping[str, Any],
) -> bool:
    """Prove that the sole query failed locally before any provider call.

    This narrow compatibility path preserves the original missing-key result
    bytes, which predate v7's provider_calls_used field. Other service errors
    require an explicit counted call.
    """
    if (result.get("provider_status") != "error" or result.get("status") != "failed"
            or result.get("outcome") != "service_failure"):
        return False
    queries = result.get("queries")
    if not isinstance(queries, list) or len(queries) != 1 or not isinstance(queries[0], Mapping):
        return False
    query = queries[0]
    relative = query.get("receipt_file")
    registered = attempt.get("artifact_files")
    if (query.get("status") != "failed" or query.get("outcome") != "service_failure"
            or query.get("candidates") != [] or not isinstance(registered, list)
            or relative not in registered):
        return False
    errors: list[str] = []
    path = _safe_relative(task_dir, relative, "missing credential receipt", errors)
    attempt_dir = _safe_relative(task_dir, attempt.get("attempt_dir"), "missing credential attempt", errors)
    if errors or path is None or attempt_dir is None or path != attempt_dir / "evidence" / "q1.json":
        return False
    try:
        identity = path.lstat()
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1 or path.is_symlink():
            return False
        data = path.read_bytes()
        receipt = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return bool(
        isinstance(receipt, Mapping)
        and hashlib.sha256(data).hexdigest() == query.get("receipt_sha256")
        and receipt.get("query") == query.get("query")
        and receipt.get("provider") == PROVIDER and receipt.get("tool") == TOOL
        and receipt.get("provider_status") == "error"
        and receipt.get("outcome") == "service_failure"
        and receipt.get("organic") == []
        and receipt.get("error") == "MINIMAX_API_KEY is required"
        and receipt.get("provider_raw") == {"error_type": "service_failure"}
    )


def validate_web_search_result(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    task: Mapping[str, Any],
    attempt: Mapping[str, Any],
    state: Mapping[str, Any],
    result: Mapping[str, Any],
    errors: list[str],
    *,
    preflight: bool = False,
) -> None:
    """Validate one WebSearch result and its immutable receipts."""

    label = str(result_path)
    required = {
        "retrieval_contract_version", "task_key", "attempt_id", "round_id",
        "source", "search_goal", "gap_route_id", "retrieval_target_feature_ids",
        "prior_art_cutoff_date", "provider", "tool", "provider_status", "status",
        "outcome", "queries",
    }
    _require(required <= set(result), errors, label, "WebSearch result fields are incomplete")
    _require(result.get("retrieval_contract_version") == RESULT_VERSION, errors, label, "WebSearch retrieval_contract_version must be 1")
    _require(result.get("task_key") == task_key and result.get("attempt_id") == attempt_id, errors, label, "WebSearch result identity is invalid")
    _require(result.get("source") == "web", errors, label, "WebSearch result source must be web")
    goal = result.get("search_goal")
    _require(goal in GOALS, errors, label, "WebSearch search_goal is invalid")
    route_id = result.get("gap_route_id")
    if goal == "gap_search":
        _require(_nonempty_string(route_id), errors, label, "gap WebSearch result requires gap_route_id")
    else:
        _require(route_id is None, errors, label, "novelty WebSearch result gap_route_id must be null")
    target_ids = result.get("retrieval_target_feature_ids")
    _require(_unique_strings(target_ids), errors, label, "retrieval_target_feature_ids must be a non-empty unique string array")
    cutoff = result.get("prior_art_cutoff_date")
    _require(isinstance(cutoff, str) and DATE_RE.fullmatch(cutoff) is not None, errors, label, "prior_art_cutoff_date must use YYYYMMDD")
    _require(result.get("provider") == PROVIDER and result.get("tool") == TOOL, errors, label, "WebSearch provider/tool is invalid")
    provider_status = result.get("provider_status")
    status = result.get("status")
    outcome = result.get("outcome")
    _require(provider_status in {"success", "error"}, errors, label, "WebSearch provider_status is invalid")
    _require(status in {"completed", "failed", "blocked"}, errors, label, "WebSearch status is invalid")
    _require(outcome in OUTCOMES, errors, label, "WebSearch outcome is invalid")
    _require(task.get("agent") == "search" and task.get("search_source") in {"web", "web_search"}, errors, label, "WebSearch task must be a registered search task with search_source=web")
    attempt_status = attempt.get("status")
    _require(attempt.get("attempt_id") == attempt_id and attempt_status in {"completed", "late_completed", "failed", "blocked"}, errors, label, "WebSearch attempt is not a registered terminal attempt")
    state_tasks = state.get("tasks")
    state_task = state_tasks.get(task_key) if isinstance(state_tasks, Mapping) else None
    _require(isinstance(state_task, Mapping) and state_task.get("agent") == "search" and state_task.get("search_source") in {"web", "web_search"}, errors, label, "WebSearch task is not registered in workflow state")
    if isinstance(state_task, Mapping):
        if attempt_status in {"failed", "blocked"}:
            # A typed provider/transport/service failure is a terminal state
            # transition, not a successful result whose task happened to be
            # marked failed later.  Capability-unavailable checkpoints stay
            # running and therefore never enter this terminal alignment gate.
            _require(status == attempt_status, errors, label, "terminal WebSearch result status must match failed/blocked attempt status")
            if state_task.get("status") is not None:
                _require(state_task.get("status") == attempt_status, errors, label, "terminal WebSearch task status must match failed/blocked attempt status")
            _require(state_task.get("selected_attempt") is None, errors, label, "failed/blocked WebSearch task must not select an attempt")
        state_attempts = state_task.get("attempts")
        state_attempt = next(
            (item for item in state_attempts if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id),
            None,
        ) if isinstance(state_attempts, list) else None
        _require(isinstance(state_attempt, Mapping), errors, label, "WebSearch attempt is not registered in workflow state")
        if attempt_status in {"failed", "blocked"} and isinstance(state_attempt, Mapping):
            _require(state_attempt.get("status") == attempt_status, errors, label, "workflow state WebSearch attempt status does not match terminal failure")
        if preflight:
            _require(state_task.get("status") == "running", errors, label, "WebSearch preflight requires a running registered task")
            _require(state_task.get("selected_attempt") is None, errors, label, "WebSearch preflight task must not already be selected")
            if isinstance(state_attempt, Mapping):
                _require(state_attempt.get("status") == "running", errors, label, "WebSearch preflight requires a running registered attempt")
    registered_output = attempt.get("output_file")
    try:
        result_relative = str(result_path.resolve().relative_to(task_dir.resolve()))
    except ValueError:
        result_relative = None
    if preflight:
        expected_draft = attempt_dir / "result.preflight.json"
        _require(result_path.resolve() == expected_draft.resolve(), errors, label, "WebSearch preflight must use the attempt-local result.preflight.json")
        try:
            expected_output_relative = str(Path(str(registered_output)).as_posix())
        except (TypeError, ValueError):
            expected_output_relative = None
        _require(
            expected_output_relative is not None
            and Path(str(expected_output_relative)).name == "result.json"
            and result_relative is not None,
            errors,
            label,
            "WebSearch preflight requires a registered result.json output_file",
        )
    else:
        _require(result_relative is not None and registered_output == result_relative, errors, label, "WebSearch result path does not match registered attempt output_file")
    actual_result_sha256 = _sha256(result_path)
    if "result_sha256" in attempt:
        _validate_registered_result_sha256(
            attempt.get("result_sha256"),
            actual_result_sha256,
            f"{label}: attempt.result_sha256",
            errors,
        )
    queries = result.get("queries")
    _require(isinstance(queries, list) and bool(queries) and len(queries) <= MAX_QUERIES, errors, label, "WebSearch queries must contain 1..6 entries")
    if not isinstance(queries, list) or not queries:
        return

    # Bind the result to the state-owned round when a contract-6 state is
    # available.  A real task cannot bypass this pointer; there is no
    # standalone/empty-state acceptance path.
    _require(state.get("contract_version") in {6, 7}, errors, label, "WebSearch result requires contract_version=6 or 7")
    rounds = state.get("web_search_rounds")
    round_id = result.get("round_id")
    _require(isinstance(round_id, str) and ROUND_ID_RE.fullmatch(round_id) is not None, errors, label, "round_id must match web_round_NNN")
    round_state = rounds.get(round_id) if isinstance(rounds, Mapping) and isinstance(round_id, str) else None
    _require(isinstance(rounds, Mapping), errors, label, "contract 6 requires web_search_rounds")
    _require(isinstance(round_state, Mapping), errors, label, "result round_id is not present in web_search_rounds")
    if isinstance(round_state, Mapping):
        _require(_round_task_key(round_state) == task_key, errors, label, "result task key is not bound to web round")
        _require(round_state.get("search_goal") == goal, errors, label, "result goal is not bound to web round")
        _require(round_state.get("gap_route_id") == route_id, errors, label, "result route is not bound to web round")
        round_targets = round_state.get("target_feature_ids")
        _require(_unique_strings(round_targets), errors, label, "web round target_feature_ids are invalid")
        if _unique_strings(round_targets) and _unique_strings(target_ids):
            _require(set(target_ids) <= set(round_targets), errors, label, "result target features exceed the frozen web round targets")
        if goal == "gap_search" and isinstance(route_id, str):
            routes = state.get("gap_source_routes")
            route = routes.get(route_id) if isinstance(routes, Mapping) else None
            if isinstance(route, Mapping):
                # The round target is frozen at registration/preflight.  Once
                # the terminal Web result has fed Fetch/Compare, the
                # coordinator may consume those targets by shrinking its
                # remaining projection; that downstream state transition must
                # not retroactively invalidate the selected Web result.
                if preflight or round_state.get("status") == "running":
                    remaining_ids = _route_remaining_feature_ids(route, task_dir=task_dir)
                    _require(
                        set(target_ids) <= remaining_ids,
                        errors,
                        label,
                        "gap WebSearch targets must be the route's current remaining feature subset",
                    )
        round_result_file = _round_result_file(round_state)
        canonical_result_relative = attempt.get("output_file") if isinstance(attempt, Mapping) else None
        try:
            canonical_result_relative = str(Path(str(canonical_result_relative)).as_posix())
        except (TypeError, ValueError):
            canonical_result_relative = None
        if round_result_file is not None and canonical_result_relative is not None:
            _require(round_result_file == canonical_result_relative, errors, label, "registered result output does not match the state-owned web round result_file")
        if "result_sha256" in round_state:
            _validate_registered_result_sha256(
                round_state.get("result_sha256"),
                actual_result_sha256,
                f"{label}: web round {round_id}.result_sha256",
                errors,
            )
        if round_state.get("status") in {"completed", "failed", "blocked"}:
            _require(round_state.get("status") == status, errors, label, "result status does not match terminal web round status")
        if preflight:
            _require(round_state.get("status") == "running", errors, label, "WebSearch preflight requires a running state-owned web round")
        if (
            not preflight
            and round_state.get("status") in {"completed", "failed", "blocked"}
            and goal == "novelty_search"
            and status in {"completed", "failed", "blocked"}
        ):
            loops = state.get("web_search_loops")
            loop = loops.get("novelty_search") if isinstance(loops, Mapping) else None
            if isinstance(loop, Mapping):
                if loop.get("provider_status") is not None:
                    _require(loop.get("provider_status") == provider_status, errors, label, "result provider_status does not match novelty WebSearch loop")
                if status in {"failed", "blocked"}:
                    _require(loop.get("outcome") == outcome, errors, label, "result failure outcome does not match novelty WebSearch loop")
    # The state-level gate covers loop source ordering.  Recheck it at the
    # immutable result boundary so a hand-edited state cannot make a web
    # result look eligible after the fact.
    # Only a running WebSearch attempt is subject to the pre-start barrier.
    # Once the round has terminalized, its candidate leads may proceed through
    # the existing exact external_document fetch and compare chain.
    if preflight or status == "running":
        frozen_order = round_state.get("source_order") if isinstance(round_state, Mapping) else None
        _validate_source_barrier(state, goal, route_id, label, errors, source_order=frozen_order)
        _require(
            _web_start_eligible(state, goal, route_id, task_dir=task_dir, source_order=frozen_order),
            errors,
            label,
            "WebSearch start requires an actual unsatisfied target; completed preferred-source coverage or a closed gap cannot start WebSearch",
        )
    feature_ids = _selected_feature_ids(task_dir, state, errors)
    if _unique_strings(target_ids):
        _require(set(target_ids) <= feature_ids, errors, label, "WebSearch targets are not selected Feature ids")
    task_info_path = task_dir / "task_info.json"
    task_info = _load_json(task_info_path, "selected task_info.json", errors)
    _require(isinstance(task_info, Mapping), errors, label, "WebSearch requires selected task_info.json")
    if isinstance(task_info, Mapping):
        _require(task_info.get("prior_art_cutoff_date") == cutoff, errors, label, "WebSearch cutoff does not match selected task_info.json")
    _require(state.get("prior_art_cutoff_date") == cutoff, errors, label, "WebSearch cutoff does not match workflow state")

    artifact_files = attempt.get("artifact_files")
    registered_artifacts = set(artifact_files) if isinstance(artifact_files, list) else set()
    query_ids: set[str] = set()
    all_candidates: list[Mapping[str, Any]] = []
    query_statuses: list[str] = []
    query_outcomes: list[str] = []
    for index, query in enumerate(queries):
        qlabel = f"{label}: queries[{index}]"
        _require(isinstance(query, Mapping), errors, qlabel, "query must be an object")
        if not isinstance(query, Mapping):
            continue
        query_id = query.get("query_id")
        _require(_nonempty_string(query_id) and query_id not in query_ids, errors, qlabel, "query_id must be unique and non-empty")
        if _nonempty_string(query_id):
            query_ids.add(str(query_id))
        query_text = query.get("query")
        _require(_nonempty_string(query_text), errors, qlabel, "query text is required")
        receipt_file = query.get("receipt_file")
        receipt_sha = query.get("receipt_sha256")
        receipt_path = _safe_relative(task_dir, receipt_file, f"{qlabel}.receipt_file", errors)
        _require(isinstance(receipt_sha, str) and SHA256_RE.fullmatch(receipt_sha) is not None, errors, qlabel, "receipt_sha256 must be SHA-256")
        if receipt_path is not None:
            try:
                receipt_path.relative_to(attempt_dir.resolve())
            except ValueError:
                _error(errors, qlabel, "receipt_file must stay inside the current attempt_dir")
            if not receipt_path.is_file():
                _error(errors, qlabel, "receipt_file does not exist")
            else:
                try:
                    info = receipt_path.lstat()
                    _require(info.st_nlink == 1 and not receipt_path.is_symlink(), errors, qlabel, "receipt_file must be a unique regular file")
                except OSError as exc:
                    _error(errors, qlabel, f"receipt_file identity check failed: {exc}")
        receipt = _load_json(receipt_path, qlabel, errors) if receipt_path is not None and receipt_path.is_file() else None
        if receipt_path is not None:
            relative = str(receipt_path.relative_to(task_dir.resolve()))
            _require(relative in registered_artifacts, errors, qlabel, "receipt_file must be registered in attempt artifact_files")
        if receipt is None:
            continue
        actual_sha = _sha256(receipt_path) if receipt_path is not None else None
        _require(actual_sha == receipt_sha, errors, qlabel, "receipt_sha256 does not match receipt bytes")
        checked = _validate_receipt(receipt_path, receipt, qlabel, errors)
        if checked is None:
            continue
        _require(checked.get("query") == query_text, errors, qlabel, "query text does not match receipt")
        qstatus = query.get("status", "completed" if checked.get("provider_status") == "success" else "failed")
        qoutcome = query.get("outcome", checked.get("outcome"))
        _require(qstatus in {"completed", "failed"}, errors, qlabel, "query status is invalid")
        _require(qoutcome == checked.get("outcome"), errors, qlabel, "query outcome does not match receipt")
        if checked.get("provider_status") == "success":
            _require(qstatus == "completed", errors, qlabel, "successful receipt query must be completed")
        else:
            _require(qstatus == "failed", errors, qlabel, "failed receipt query must be failed")
        query_statuses.append(str(qstatus))
        query_outcomes.append(str(qoutcome))
        organic = checked.get("organic")
        candidates = query.get("candidates")
        _require(isinstance(candidates, list), errors, qlabel, "query candidates must be an array")
        if not isinstance(candidates, list):
            continue
        _require(isinstance(organic, list) and len(candidates) == len(organic), errors, qlabel, "query candidates must exactly project receipt organic items")
        for candidate_index, candidate in enumerate(candidates):
            candidate_label = f"{qlabel}.candidates[{candidate_index}]"
            _require(isinstance(candidate, Mapping), errors, candidate_label, "candidate must be an object")
            if not isinstance(candidate, Mapping) or not isinstance(organic, list) or candidate_index >= len(organic) or not isinstance(organic[candidate_index], Mapping):
                continue
            organic_item = organic[candidate_index]
            _require(_nonempty_string(candidate.get("candidate_id")), errors, candidate_label, "candidate_id is required")
            for field in ("title", "url", "snippet"):
                _require(candidate.get(field) == organic_item.get(field), errors, candidate_label, f"candidate {field} disagrees with receipt organic")
            if "published_at" in candidate:
                _require(candidate.get("published_at") == organic_item.get("published_at"), errors, candidate_label, "candidate published_at disagrees with receipt organic")
            all_candidates.append(candidate)

    _require(len(query_statuses) == len(queries), errors, label, "every WebSearch query must have a readable receipt")
    _require(len(query_outcomes) == len(queries), errors, label, "every WebSearch query must have a validated outcome")
    accepted_positions = [index for index, outcome_value in enumerate(query_outcomes) if outcome_value == "accepted"]
    if accepted_positions:
        first_accepted = accepted_positions[0]
        _require(
            len(accepted_positions) == 1 and first_accepted == len(query_outcomes) - 1,
            errors,
            label,
            "WebSearch must stop the round after the first accepted query",
        )
    successful_candidates = [item for item in all_candidates if isinstance(item, Mapping)]
    candidate_ids = [item.get("candidate_id") for item in successful_candidates]
    _require(len(candidate_ids) == len(set(candidate_ids)), errors, label, "WebSearch candidate_id values must be unique")
    query_failures = {item for item in query_outcomes if item in FAILURE_OUTCOMES}
    if provider_status == "success":
        _require(status == "completed", errors, label, "successful WebSearch must be completed")
        _require(outcome == ("accepted" if successful_candidates else "zero_results"), errors, label, "successful WebSearch outcome must match candidate count")
        _require(not query_failures and all(qstatus == "completed" for qstatus in query_statuses), errors, label, "successful WebSearch cannot contain failed queries")
    else:
        _require(status in {"failed", "blocked"}, errors, label, "provider error must be failed or blocked")
        _require(query_failures and outcome in query_failures, errors, label, "provider error outcome must match a typed receipt failure")
        _require(not successful_candidates, errors, label, "provider error cannot expose candidates")
    if outcome == "zero_results":
        _require(provider_status == "success", errors, label, "zero_results is valid only for successful provider response")
        _require(not successful_candidates, errors, label, "zero_results cannot contain candidates")
    if outcome == "accepted":
        _require(provider_status == "success" and bool(successful_candidates), errors, label, "accepted WebSearch requires successful candidates")

    # Candidate-only guard.  These fields are intentionally rejected even if
    # an agent tries to hide them under a candidate object.
    forbidden_result_keys = {
        "claim_results", "feature_matrix", "novelty_destroyed", "inventive_step_concern",
        "d1_candidate_strength", "evidence_type", "verified_evidence", "npl_evidence",
    }
    _require(not forbidden_result_keys.intersection(result), errors, label, "WebSearch result cannot carry legal/evidence fields")
    for index, candidate in enumerate(successful_candidates):
        candidate_label = f"{label}: candidate[{index}]"
        classification = candidate.get("classification")
        evidence_level = candidate.get("evidence_level")
        _require(classification in {None, "candidate_lead", "abstract_only"}, errors, candidate_label, "candidate classification must remain candidate_lead")
        _require(evidence_level in {None, "abstract_only", "candidate_only"}, errors, candidate_label, "candidate evidence_level cannot be verified")
        _require(candidate.get("verified") is not True, errors, candidate_label, "WebSearch candidate cannot be marked verified")


def validate_web_bound_fetch(
    task_dir: Path,
    state: Mapping[str, Any],
    result_path: Path,
    task_key: str,
    result: Mapping[str, Any],
    errors: list[str],
) -> None:
    """Validate an exact-URL Fetch that was created from one Web candidate.

    ``external_document`` remains unchanged for historical/manual inputs.  A
    web-bound result opts into this contract with one nested binding object;
    the binding is the only bridge from candidate metadata to the existing
    NPL Fetch/Compare namespace.
    """

    label = str(result_path)
    _require(result.get("mode") == "external_document", errors, label, "Web-bound Fetch must use mode=external_document")
    binding = result.get("web_search_binding")
    _require(isinstance(binding, Mapping), errors, label, "Web-bound external_document requires web_search_binding")
    if not isinstance(binding, Mapping):
        return
    _require(set(binding) == WEB_BINDING_KEYS, errors, label, "web_search_binding fields are incomplete or non-canonical")
    binding_result_file = binding.get("result_file")
    binding_path = _safe_relative(task_dir, binding_result_file, f"{label}: web_search_binding.result_file", errors)
    binding_sha = binding.get("result_sha256")
    _require(isinstance(binding_sha, str) and SHA256_RE.fullmatch(binding_sha) is not None, errors, label, "web_search_binding.result_sha256 must be SHA-256")
    round_id = binding.get("round_id")
    _require(isinstance(round_id, str) and ROUND_ID_RE.fullmatch(round_id) is not None, errors, label, "web_search_binding.round_id is invalid")
    candidate_id = binding.get("candidate_id")
    _require(_nonempty_string(candidate_id), errors, label, "web_search_binding.candidate_id is required")
    url = binding.get("url")
    parsed_url = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    _require(
        isinstance(url, str)
        and parsed_url is not None
        and parsed_url.scheme.lower() in {"http", "https"}
        and bool(parsed_url.netloc),
        errors,
        label,
        "web_search_binding.url must be an absolute HTTP(S) URL",
    )
    _require(result.get("source_type") == "web_search", errors, label, "web-bound external_document source_type must be web_search")
    _require(result.get("external_doc_id") is not None and WEB_EXTERNAL_DOC_ID_RE.fullmatch(str(result.get("external_doc_id"))) is not None, errors, label, "web-bound external_doc_id must be a canonical web slug")
    external_doc_id = result.get("external_doc_id")
    if isinstance(external_doc_id, str):
        _require(result.get("doc_id") == f"NPL:{external_doc_id}", errors, label, "web-bound Fetch doc_id must use the NPL namespace")
        _require(task_key == f"fetch_NPL_{external_doc_id}", errors, label, "web-bound Fetch task_key must use fetch_NPL namespace")
    history_evidence = result.get("archive_evidence")
    history_selected = (
        result.get("web_history_contract_version") == 1
        and isinstance(history_evidence, Mapping)
        and history_evidence.get("selected_snapshot_id") is not None
    )
    _require(
        result.get("method") in {"exact_url", "exact_url_pdf_ocr", "archive_snapshot", "archive_snapshot_pdf_ocr"},
        errors,
        label,
        "web-bound Fetch must use an exact URL or archive method",
    )
    _require(result.get("source_path") == url, errors, label, "web-bound Fetch source_path must equal the candidate URL")

    if binding_path is None or not binding_path.is_file():
        _error(errors, label, "bound WebSearch result file does not exist")
        return
    try:
        info = binding_path.lstat()
        _require(info.st_nlink == 1 and not binding_path.is_symlink(), errors, label, "bound WebSearch result file must be a unique regular file")
    except OSError as exc:
        _error(errors, label, f"bound WebSearch result identity check failed: {exc}")
        return
    actual_sha = _sha256(binding_path)
    _require(actual_sha == binding_sha, errors, label, "web_search_binding.result_sha256 does not match result bytes")
    web_result = _load_json(binding_path, f"{label}: bound WebSearch result", errors)
    if not isinstance(web_result, Mapping):
        return
    _require(web_result.get("source") == "web", errors, label, "bound source result must be a WebSearch result")
    _require(web_result.get("round_id") == round_id, errors, label, "bound WebSearch round_id does not match result")
    _require(web_result.get("provider_status") == "success" and web_result.get("outcome") == "accepted", errors, label, "only accepted WebSearch results may feed Fetch")
    web_task_key = web_result.get("task_key")
    tasks = state.get("tasks")
    web_task = tasks.get(web_task_key) if isinstance(tasks, Mapping) and isinstance(web_task_key, str) else None
    _require(isinstance(web_task, Mapping) and web_task.get("agent") == "search" and web_task.get("search_source") in {"web", "web_search"}, errors, label, "bound WebSearch task is not registered")
    if isinstance(web_task, Mapping):
        selected = web_task.get("selected_attempt")
        web_attempts = web_task.get("attempts")
        web_attempt = next((item for item in web_attempts if isinstance(item, Mapping) and item.get("attempt_id") == web_result.get("attempt_id")), None) if isinstance(web_attempts, list) else None
        _require(selected == web_result.get("attempt_id") and isinstance(web_attempt, Mapping), errors, label, "bound WebSearch result must be the selected attempt")
        if isinstance(web_attempt, Mapping):
            _require(web_attempt.get("output_file") == binding_result_file and web_attempt.get("status") in {"completed", "late_completed"}, errors, label, "bound WebSearch attempt pointer is not frozen")

    candidate_matches: list[Mapping[str, Any]] = []
    queries = web_result.get("queries")
    for query in queries if isinstance(queries, list) else []:
        if not isinstance(query, Mapping):
            continue
        for candidate in query.get("candidates", []) if isinstance(query.get("candidates"), list) else []:
            if isinstance(candidate, Mapping) and candidate.get("candidate_id") == candidate_id and candidate.get("url") == url:
                candidate_matches.append(candidate)
    _require(len(candidate_matches) == 1, errors, label, "web_search_binding must identify exactly one candidate with the exact URL")
    if candidate_matches:
        candidate = candidate_matches[0]
        _require(candidate.get("verified") is not True, errors, label, "WebSearch candidate cannot be marked verified before Fetch/Compare")
        _require(candidate.get("classification") in {None, "candidate_lead", "abstract_only"}, errors, label, "WebSearch candidate classification is invalid")

    # A successful external Fetch must produce its normal attempt-local
    # artifact.  The generic Fetch validator performs the path and byte checks;
    # this branch only adds the web source identity binding.
    if result.get("status") == "success":
        file_path = result.get("file_path")
        fulltext = _safe_relative(task_dir, file_path, f"{label}: web-bound fulltext", errors)
        _require(fulltext is not None and fulltext.is_file(), errors, label, "web-bound Fetch fulltext is missing")
        if fulltext is None or not fulltext.is_file():
            return
        try:
            fulltext_text = fulltext.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            _error(errors, label, f"web-bound Fetch fulltext is unreadable: {exc}")
            return

        # Candidate metadata is only a lead.  A Web-bound Fetch must record
        # the title/identity and publication-date checks made against the
        # fetched document itself before Compare can consume its text.
        identity = result.get("identity_check")
        _require(isinstance(identity, Mapping), errors, label, "web-bound Fetch identity_check is required")
        if isinstance(identity, Mapping):
            _require(
                set(identity) == {
                    "status", "expected_title", "observed_title", "title_match",
                    "evidence_location", "evidence_quote",
                },
                errors,
                label,
                "web-bound Fetch identity_check fields are non-canonical",
            )
            expected_title = candidate_matches[0].get("title") if candidate_matches else None
            _require(identity.get("status") == "passed", errors, label, "web-bound Fetch identity_check.status must be passed")
            _require(_nonempty_string(expected_title) and identity.get("expected_title") == expected_title, errors, label, "web-bound Fetch identity_check.expected_title must match the selected Web candidate title")
            _require(_nonempty_string(identity.get("observed_title")), errors, label, "web-bound Fetch identity_check.observed_title is required")
            _require(
                identity.get("title_match") is True or (history_selected and identity.get("title_match") is False),
                errors,
                label,
                "web-bound Fetch identity_check.title_match must be true unless the selected archive title differs",
            )
            _require(_nonempty_string(identity.get("evidence_location")), errors, label, "web-bound Fetch identity evidence_location is required")
            evidence_quote = identity.get("evidence_quote")
            _require(_nonempty_string(evidence_quote), errors, label, "web-bound Fetch identity evidence_quote is required")
            if isinstance(evidence_quote, str):
                _require(evidence_quote in fulltext_text, errors, label, "web-bound Fetch identity evidence_quote is not present in fetched fulltext")
                if _nonempty_string(identity.get("observed_title")):
                    _require(identity.get("observed_title") in evidence_quote, errors, label, "web-bound Fetch identity evidence_quote must contain observed_title")

        publication_date = result.get("publication_date")
        if history_selected and publication_date is None:
            # A historical body can legitimately omit page publication
            # metadata.  The archived timestamp remains separate evidence;
            # Judge decides its temporal admissibility.
            date_evidence = result.get("publication_date_evidence")
            _require(date_evidence is None, errors, label, "missing historical publication_date requires null publication_date_evidence")
            return
        _require(isinstance(publication_date, str) and DATE_RE.fullmatch(publication_date) is not None, errors, label, "web-bound Fetch publication_date must use YYYYMMDD")
        cutoff = state.get("prior_art_cutoff_date")
        if isinstance(publication_date, str) and DATE_RE.fullmatch(publication_date) is not None:
            try:
                publication_day = datetime.strptime(publication_date, "%Y%m%d").date()
            except ValueError:
                publication_day = None
            _require(publication_day is not None, errors, label, "web-bound Fetch publication_date is not a real calendar date")
            if publication_day is not None and isinstance(cutoff, str) and DATE_RE.fullmatch(cutoff) is not None:
                try:
                    cutoff_day = datetime.strptime(cutoff, "%Y%m%d").date()
                except ValueError:
                    cutoff_day = None
                _require(cutoff_day is not None, errors, label, "web-bound Fetch prior_art_cutoff_date is not a real calendar date")
                if cutoff_day is not None and not history_selected:
                    _require(publication_day < cutoff_day, errors, label, "web-bound Fetch publication_date must be earlier than prior_art_cutoff_date")
        date_evidence = result.get("publication_date_evidence")
        _require(isinstance(date_evidence, Mapping), errors, label, "web-bound Fetch publication_date_evidence is required")
        if isinstance(date_evidence, Mapping):
            _require(
                set(date_evidence) == {"source", "location", "quote"},
                errors,
                label,
                "web-bound Fetch publication_date_evidence fields are non-canonical",
            )
            _require(date_evidence.get("source") == "selected_fulltext", errors, label, "web-bound Fetch publication-date evidence must come from selected_fulltext")
            _require(_nonempty_string(date_evidence.get("location")), errors, label, "web-bound Fetch publication_date_evidence.location is required")
            date_quote = date_evidence.get("quote")
            _require(_nonempty_string(date_quote), errors, label, "web-bound Fetch publication_date_evidence.quote is required")
            if isinstance(date_quote, str):
                _require(date_quote in fulltext_text, errors, label, "web-bound Fetch publication-date evidence quote is not present in fetched fulltext")
                if isinstance(publication_date, str) and DATE_RE.fullmatch(publication_date) is not None:
                    year, month, day = publication_date[:4], publication_date[4:6], publication_date[6:]
                    date_forms = {
                        publication_date,
                        f"{year}-{month}-{day}",
                        f"{year}/{month}/{day}",
                    }
                    _require(any(form in date_quote for form in date_forms), errors, label, "web-bound Fetch publication-date evidence quote must contain publication_date in YYYYMMDD, ISO, or YYYY/MM/DD form")


def web_task_is_candidate_source(task: Mapping[str, Any] | None, result: Mapping[str, Any] | None = None) -> bool:
    """Return true for a search task/result using the WebSearch source."""

    if isinstance(task, Mapping) and task.get("search_source") in {"web", "web_search"}:
        return True
    if isinstance(task, Mapping) and task.get("source") == "web":
        return True
    return isinstance(result, Mapping) and result.get("source") == "web"
