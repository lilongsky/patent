#!/usr/bin/env python3
"""Contract-7 coordinator bridge for the independent WebSearch source.

WebSearch keeps its source contract 1, web_search_rounds and web_search_loops.
The coordinator owns attempt execution; this module owns Web-specific round
transitions, frozen Search inputs, result checks, and candidate provenance.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]


def _module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STATE = _module("workflow_v7_web_state", "update_workflow_state.py")
V7 = _module("workflow_v7_web_contract", "workflow_v7.py")
WEB = _module("workflow_v7_web_fallback", "web_search_fallback.py")
VALIDATOR = _module("workflow_v7_web_validator", "validate_workflow_contract.py")
GAP = _module("workflow_v7_web_gap", "workflow_v7_gap.py")
WEB_TASK_KEY = "web_search:novelty_search"


def _read(state_path: Path) -> dict[str, Any]:
    payload, _mode = STATE.read_state_readonly(state_path)
    state = json.loads(payload.decode("utf-8"))
    if not isinstance(state, dict) or state.get("contract_version") != 7 or state.get("schema_version") != 3:
        raise ValueError("Web round requires a schema-3 contract-7 state")
    return state


def _policy(state: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    coordination = state.get("coordination")
    policy = coordination.get("policy") if isinstance(coordination, Mapping) else None
    if not isinstance(policy, Mapping):
        raise ValueError("Web round requires coordinator policy")
    hard = policy.get("hard")
    defaults = policy.get("defaults")
    if not isinstance(hard, Mapping) or not isinstance(defaults, Mapping):
        raise ValueError("Web round requires hard and default policy")
    return hard, defaults


def _web_task_key(goal: str, route_id: str | None) -> str:
    return WEB_TASK_KEY if goal == "novelty_search" else f"web_search:gap_search:{route_id}"


def _feature_context(root: Path, state: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    binding = V7._selected_task(root, state, "feature", task_key="feature")
    feature = json.loads((root / binding["path"]).read_text(encoding="utf-8"))
    if not isinstance(feature, dict) or feature.get("retrieval_contract_version") != 3 or feature.get("feature_scope") != "claim_only":
        raise ValueError("WebSearch requires the selected claim-only Feature v3")
    atomic = feature.get("atomic_features")
    if not isinstance(atomic, list) or not atomic:
        raise ValueError("selected Feature has no atomic feature IDs")
    ids = [item.get("id") for item in atomic if isinstance(item, dict)]
    if len(ids) != len(atomic) or any(not isinstance(item, str) or not item for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("selected Feature IDs are invalid")
    return binding, ids


def _task_info(root: Path, state: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    path, _full, digest = V7._regular_case_file(root, "task_info.json", "WebSearch task_info")
    info = json.loads((root / path).read_text(encoding="utf-8"))
    if not isinstance(info, dict) or not isinstance(info.get("prior_art_cutoff_date"), str):
        raise ValueError("WebSearch requires task_info prior-art cutoff")
    if state.get("prior_art_cutoff_date") not in {None, info["prior_art_cutoff_date"]}:
        raise ValueError("WebSearch cutoff differs from workflow state")
    if info.get("publication_number") != state.get("task_id"):
        raise ValueError("WebSearch task identity differs from task_info")
    return {"kind": "task_info", "path": path, "sha256": digest}, info


def _targets(state: Mapping[str, Any], goal: str, route_id: str | None, feature_ids: list[str]) -> list[str]:
    if goal == "novelty_search":
        return list(feature_ids)
    routes = state.get("gap_source_routes")
    route = routes.get(route_id) if isinstance(routes, Mapping) else None
    if not isinstance(route, Mapping) or route.get("status") not in {"running", "resolved"}:
        raise ValueError("gap WebSearch requires an active registered route")
    target = route.get("target_feature_ids")
    remaining = route.get("remaining_feature_ids", target)
    if not isinstance(target, list) or not isinstance(remaining, list) or not remaining:
        raise ValueError("gap WebSearch has no current unresolved target")
    if len(set(remaining)) != len(remaining) or not set(remaining) <= set(target) or not set(remaining) <= set(feature_ids):
        raise ValueError("gap WebSearch targets differ from selected Feature or route")
    return list(remaining)


def _eligibility(root: Path, state: Mapping[str, Any], goal: str, route_id: str | None, order: list[str]) -> None:
    errors: list[str] = []
    WEB._validate_source_barrier(state, goal, route_id, "WebSearch", errors, source_order=order)
    if not WEB._web_start_eligible(state, goal, route_id, task_dir=root, source_order=order):
        errors.append("WebSearch has no eligible unsatisfied target after source coverage")
    if errors:
        raise ValueError("; ".join(errors))


def _round_context(root: Path, state: Mapping[str, Any], goal: str, route_id: str | None, order: list[str]) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    feature, feature_ids = _feature_context(root, state)
    task_info, _info = _task_info(root, state)
    target_ids = _targets(state, goal, route_id, feature_ids)
    _eligibility(root, state, goal, route_id, order)
    return feature, task_info, target_ids


def open_round(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Register one eligible Web round through the locked state writer."""
    state_path = Path(state_path)
    state = _read(state_path)
    goal, round_id, route_id = payload.get("search_goal"), payload.get("round_id"), payload.get("gap_route_id")
    reason = payload.get("reason")
    if payload.get("source", "web") != "web" or goal not in WEB.GOALS:
        raise ValueError("open_web_round requires source=web and a novelty/gap goal")
    if not isinstance(round_id, str) or WEB.ROUND_ID_RE.fullmatch(round_id) is None:
        raise ValueError("open_web_round round_id must match web_round_NNN")
    if goal == "gap_search":
        if not isinstance(route_id, str) or not route_id:
            raise ValueError("gap WebSearch requires gap_route_id")
    elif route_id is not None:
        raise ValueError("novelty WebSearch gap_route_id must be null")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("open_web_round requires a recorded reason")
    hard, defaults = _policy(state)
    gap_route: Mapping[str, Any] | None = None
    ordered_gap_route = False
    resume_policy_block = False
    if goal == "gap_search":
        routes = state.get("gap_source_routes")
        candidate_route = routes.get(route_id) if isinstance(routes, Mapping) else None
        if not isinstance(candidate_route, Mapping) or candidate_route.get("status") not in {"resolved", "running"}:
            raise ValueError("gap WebSearch requires an active evidence-bound route")
        gap_route = candidate_route
        ordered_gap_route = isinstance(gap_route.get("source_order"), list)
        if ordered_gap_route:
            progress = gap_route.get("source_progress")
            route_order = gap_route.get("source_order")
            if not isinstance(progress, Mapping) or len(route_order) != 3 or set(route_order) != {"patent", "paper", "web"}:
                raise ValueError("gap route source-order metadata is invalid")
            resume_policy_block = (
                progress.get("web") == "blocked"
                and isinstance(gap_route.get("policy_block"), Mapping)
                and gap_route["policy_block"].get("source") == "web"
                and GAP._next_source_block(state, "web") is None
            )
            if progress.get("web") != "running" and not resume_policy_block:
                raise ValueError("gap route has not authorized WebSearch")
            if any(progress.get(source) not in {"completed", "failed", "blocked", "not_needed"}
                   for source in route_order[:route_order.index("web")]):
                raise ValueError("WebSearch is not next in the frozen gap source_order")
            block_reason = GAP._next_source_block(state, "web")
            if block_reason is not None:
                raise ValueError(block_reason)
    if not ordered_gap_route:
        if hard.get("stop") is True or "web" in hard.get("forbidden_sources", []):
            raise ValueError("user hard policy blocks WebSearch")
        attempt_budget = hard.get("attempt_budget")
        if type(attempt_budget) is int and state.get("attempts_used", 0) >= attempt_budget:
            raise ValueError("user attempt budget is exhausted")
        budget = hard.get("provider_call_budget")
        if type(budget) is int and state.get("provider_calls_used", 0) >= budget:
            raise ValueError("user provider-call budget is exhausted")
    round_limit = defaults.get("round_limit", 3)
    if type(round_limit) is not int or round_limit < 1:
        raise ValueError("registered WebSearch round limit is invalid")
    count = sum(
        1 for item in state.get("web_search_rounds", {}).values()
        if isinstance(item, Mapping) and item.get("search_goal") == goal
        and (goal == "novelty_search" or item.get("gap_route_id") == route_id)
    )
    if count >= round_limit:
        raise ValueError("WebSearch round limit reached")
    if round_id in state.get("web_search_rounds", {}):
        raise ValueError("WebSearch round_id is already registered")
    order = list(gap_route.get("source_order")) if ordered_gap_route and isinstance(gap_route, Mapping) else defaults.get("source_order", ["patent", "paper", "web"])
    if not isinstance(order, list) or len(order) != 3 or set(order) != {"patent", "paper", "web"}:
        raise ValueError("registered source order is invalid")
    feature, task_info, targets = _round_context(state_path.parent, state, goal, route_id, order)
    info = json.loads((state_path.parent / "task_info.json").read_text(encoding="utf-8"))
    cutoff = info["prior_art_cutoff_date"]
    requested = payload.get("target_feature_ids")
    if requested is not None and requested != targets:
        raise ValueError("WebSearch requested targets differ from current selected target IDs")
    task_key = _web_task_key(goal, route_id)
    existing_task = state.get("tasks", {}).get(task_key)
    if isinstance(existing_task, Mapping) and (existing_task.get("selected_attempt") or existing_task.get("status") == "running"):
        raise ValueError("WebSearch task is already running or selected")
    strategy = payload.get("strategy", {})
    if not isinstance(strategy, dict):
        raise ValueError("WebSearch strategy must be an object")
    prior_round_id: str | None = None
    if isinstance(existing_task, Mapping):
        if existing_task.get("status") not in {"failed", "blocked"} or existing_task.get("selected_attempt") is not None:
            raise ValueError("WebSearch task is not retryable")
        retry_limit = defaults.get("retry_limit", 3)
        attempts = existing_task.get("attempts")
        if type(retry_limit) is not int or retry_limit < 1 or not isinstance(attempts, list) or len(attempts) >= retry_limit:
            raise ValueError("WebSearch retry limit reached")
        if not strategy or any(isinstance(item, Mapping) and item.get("strategy") == strategy for item in attempts):
            raise ValueError("WebSearch retry requires a changed recorded strategy")
        owner = (state.get("web_search_loops", {}).get("novelty_search") if goal == "novelty_search"
                 else state.get("gap_source_routes", {}).get(route_id, {}))
        prior_round_id = (owner.get("round_id") if goal == "novelty_search" else owner.get("web_round_id")) if isinstance(owner, Mapping) else None
        prior_round = state.get("web_search_rounds", {}).get(prior_round_id)
        if (not isinstance(prior_round_id, str) or not isinstance(prior_round, Mapping)
                or prior_round.get("status") not in {"failed", "blocked"}
                or prior_round.get("web_search_task_key") != task_key
                or not any(isinstance(item, Mapping) and item.get("round_id") == prior_round_id
                               and item.get("status") in {"failed", "blocked"} for item in attempts)):
            raise ValueError("WebSearch retry requires the current exact failed round")
    record = {
        "round_id": round_id, "source": "web", "search_goal": goal,
        "retrieval_contract_version": 1, "web_search_task_key": task_key,
        "gap_route_id": route_id, "target_feature_ids": targets, "status": "registered",
        "feature_result_file": feature["path"], "feature_result_sha256": feature["sha256"],
        "task_info_file": task_info["path"], "task_info_sha256": task_info["sha256"],
        "source_order": list(order), "source_priority_index": order.index("web"),
        "reason": reason.strip(), "strategy": dict(strategy),
        "retry_of_round_id": prior_round_id,
    }

    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        if current.get("revision") != state.get("revision") or round_id in current.get("web_search_rounds", {}):
            raise ValueError("WebSearch round registration changed")
        fresh_feature, fresh_info, fresh_targets = _round_context(state_path.parent, current, goal, route_id, order)
        if fresh_feature != feature or fresh_info != task_info or fresh_targets != targets:
            raise ValueError("WebSearch selected inputs changed before registration")
        ops = [
            {"op": "add", "path": f"/web_search_rounds/{STATE.json_pointer_token(round_id)}", "value": record},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "open_web_round", "round_id": round_id, "search_goal": goal,
                "gap_route_id": route_id, "reason": reason.strip(),
            }},
        ]
        if goal == "gap_search" and ordered_gap_route and resume_policy_block:
            fresh_route = current.get("gap_source_routes", {}).get(route_id)
            if fresh_route != gap_route:
                raise ValueError("gap route changed before policy-block resume")
            resumed_route = dict(fresh_route)
            resumed_progress = dict(resumed_route.get("source_progress", {}))
            resumed_progress["web"] = "running"
            resumed_route["source_progress"] = resumed_progress
            resumed_route.pop("policy_block", None)
            ops.append({
                "op": "replace",
                "path": f"/gap_source_routes/{STATE.json_pointer_token(route_id)}",
                "value": resumed_route,
            })
        if current.get("prior_art_cutoff_date") is None:
            ops.append({"op": "add", "path": "/prior_art_cutoff_date", "value": cutoff})
        return ops

    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {"status": "web_round_opened", "revision": revision, "round_id": round_id, "task_key": task_key, "target_feature_ids": targets}


def _validate_prelaunch_round_retry(
    state_path: Path, state: Mapping[str, Any], round_state: Mapping[str, Any], payload: Mapping[str, Any],
) -> None:
    """Permit only uninvoked work to retry under its original Web round."""
    round_id, goal, route_id = round_state.get("round_id"), round_state.get("search_goal"), round_state.get("gap_route_id")
    task_key = round_state.get("web_search_task_key")
    task = state.get("tasks", {}).get(task_key)
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    latest = attempts[-1] if isinstance(attempts, list) and attempts else None
    if (round_state.get("source") != "web" or goal not in WEB.GOALS
            or round_state.get("retrieval_contract_version") != 1
            or task_key != _web_task_key(goal, route_id)
            or not isinstance(task, Mapping) or task.get("agent") != "search"
            or task.get("search_source") not in {"web", "web_search"}
            or task.get("status") != "interrupted" or task.get("selected_attempt") is not None
            or task.get("round_id") != round_id or task.get("web_search_round_id") != round_id
            or not isinstance(latest, Mapping) or latest.get("status") != "interrupted"
            or latest.get("round_id") != round_id or latest.get("search_goal") != goal
            or latest.get("search_source") != "web" or latest.get("retrieval_contract_version") != 1
            or latest.get("prelaunch_failure") is None):
        raise ValueError("WebSearch running-round retry requires its exact checked prelaunch interruption")
    failure = STATE.validate_prelaunch_v7_failure(state_path, state, task_key, task, latest)
    V7.validate_frozen_io(Path(state_path).parent, state, latest)
    executor = payload.get("executor", {})
    if isinstance(executor, Mapping) and executor.get("execution_id") == failure["execution_id"]:
        raise ValueError("pre-launch retry requires a fresh execution_id")
    _hard, defaults = _policy(state)
    retry_limit = defaults.get("retry_limit", 3)
    if type(retry_limit) is not int or retry_limit < 1 or len(attempts) >= retry_limit:
        raise ValueError("WebSearch retry limit reached")
    owner = (state.get("web_search_loops", {}).get("novelty_search") if goal == "novelty_search"
             else state.get("gap_source_routes", {}).get(route_id))
    if (not isinstance(owner, Mapping)
            or (goal == "novelty_search" and (owner.get("status") != "running" or owner.get("round_id") != round_id))
            or (goal == "gap_search" and (
                owner.get("web_round_id") != round_id or owner.get("source_progress", {}).get("web") != "running"))
            or any(round_state.get(field) is not None for field in ("result_file", "result_sha256", "outcome"))
            or any(isinstance(candidate, Mapping) and candidate.get("source_round_id") == round_id
                   for candidate in state.get("coordination", {}).get("candidates", {}).values())):
        raise ValueError("WebSearch prelaunch retry differs from its active business round or downstream evidence")


def derive_start(state_path: Path, state: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Freeze Web Search IO and return the atomic round-start operations."""
    root = Path(state_path).parent
    round_id = payload.get("round_id")
    rounds = state.get("web_search_rounds")
    round_state = rounds.get(round_id) if isinstance(rounds, Mapping) else None
    if not isinstance(round_state, Mapping) or round_state.get("status") not in {"registered", "running"}:
        raise ValueError("WebSearch start requires a registered unstarted Web round")
    goal, route_id = round_state.get("search_goal"), round_state.get("gap_route_id")
    task_key = round_state.get("web_search_task_key")
    if payload.get("agent") != "search" or payload.get("task_key", task_key) != task_key:
        raise ValueError("WebSearch start task_key/role differs from registered round")
    if round_state.get("status") == "running":
        _validate_prelaunch_round_retry(state_path, state, round_state, payload)
    hard, _defaults = _policy(state)
    order = round_state.get("source_order")
    if not isinstance(order, list) or len(order) != 3 or set(order) != {"patent", "paper", "web"}:
        raise ValueError("WebSearch frozen source order is invalid")
    provider_budget = hard.get("provider_call_budget")
    if goal == "gap_search":
        route = state.get("gap_source_routes", {}).get(route_id)
        progress = route.get("source_progress") if isinstance(route, Mapping) else None
        if not isinstance(route, Mapping) or not isinstance(progress, Mapping):
            raise ValueError("WebSearch gap route is missing")
        if isinstance(route.get("source_order"), list):
            if route.get("source_order") != order or progress.get("web") != "running":
                raise ValueError("WebSearch start is not authorized by the frozen gap route")
            block_reason = GAP._next_source_block(state, "web")
            if block_reason is not None:
                raise ValueError(block_reason)
        else:
            if hard.get("stop") is True or "web" in hard.get("forbidden_sources", []):
                raise ValueError("user hard policy blocks WebSearch")
            attempt_budget = hard.get("attempt_budget")
            if type(attempt_budget) is int and state.get("attempts_used", 0) >= attempt_budget:
                raise ValueError("user attempt budget is exhausted")
            if type(provider_budget) is int and state.get("provider_calls_used", 0) >= provider_budget:
                raise ValueError("user provider-call budget is exhausted")
    else:
        if hard.get("stop") is True or "web" in hard.get("forbidden_sources", []):
            raise ValueError("user hard policy blocks WebSearch")
        attempt_budget = hard.get("attempt_budget")
        if type(attempt_budget) is int and state.get("attempts_used", 0) >= attempt_budget:
            raise ValueError("user attempt budget is exhausted")
        if type(provider_budget) is int and state.get("provider_calls_used", 0) >= provider_budget:
            raise ValueError("user provider-call budget is exhausted")
    if payload.get("strategy", {}) != round_state.get("strategy", {}):
        raise ValueError("WebSearch start strategy differs from recorded round strategy")
    feature, task_info, targets = _round_context(root, state, goal, route_id, order)
    if (feature["path"] != round_state.get("feature_result_file") or feature["sha256"] != round_state.get("feature_result_sha256")
            or task_info["path"] != round_state.get("task_info_file") or task_info["sha256"] != round_state.get("task_info_sha256")
            or targets != round_state.get("target_feature_ids")):
        raise ValueError("WebSearch selected inputs or targets changed after round registration")
    attempt_number = 1
    task = state.get("tasks", {}).get(task_key)
    if isinstance(task, Mapping):
        attempts = task.get("attempts")
        if not isinstance(attempts, list):
            raise ValueError("WebSearch task attempts are malformed")
        attempt_number = len(attempts) + 1
    if attempt_number > 999:
        raise ValueError("WebSearch has no safe next attempt ID")
    attempt_id = f"attempt_{attempt_number:03d}"
    attempt_dir = f"attempts/{task_key.replace(':', '_')}/{attempt_id}"
    info = json.loads((root / "task_info.json").read_text(encoding="utf-8"))
    selected_inputs = [task_info, feature]
    role_io = {
        "input_files": [item["path"] for item in selected_inputs],
        "selected_inputs": selected_inputs,
        "task_id": state.get("task_id"), "publication_number": info["publication_number"],
        "task_info_file": "task_info.json", "feature_result_file": feature["path"],
        "feature_result_sha256": feature["sha256"],
        "round_id": round_id, "search_goal": goal, "search_source": "web",
        "retrieval_contract_version": 1, "gap_route_id": route_id,
        "retrieval_target_feature_ids": targets,
        "target_features": targets, "prior_art_cutoff_date": info["prior_art_cutoff_date"],
        "purpose": goal, "source_order": round_state["source_order"],
        "source_priority_index": round_state["source_priority_index"],
        "provider": WEB.PROVIDER, "tool": WEB.TOOL,
        "web_receipt_dir": f"{attempt_dir}/evidence",
        "web_receipt_file_pattern": f"{attempt_dir}/evidence/q{{n}}.json",
        "web_receipt_limit": WEB.MAX_QUERIES,
    }
    if type(provider_budget) is int:
        role_io["provider_calls_remaining"] = provider_budget - state.get("provider_calls_used", 0)
    round_path = f"/web_search_rounds/{STATE.json_pointer_token(round_id)}"
    round_ops = [{"op": "replace", "path": f"{round_path}/status", "value": "running"}]
    if goal == "novelty_search":
        loop_path = "/web_search_loops/novelty_search"
        round_ops.extend([
            {"op": "replace", "path": f"{loop_path}/status", "value": "running"},
            {"op": "replace", "path": f"{loop_path}/round_id", "value": round_id},
        ])
    else:
        route_path = f"/gap_source_routes/{STATE.json_pointer_token(route_id)}"
        round_ops.extend([
            {"op": "replace", "path": f"{route_path}/source_progress/web", "value": "running"},
            {"op": "add", "path": f"{route_path}/web_round_id", "value": round_id},
        ])
    return {
        "task_key": task_key, "role_io": role_io,
        "attempt_metadata": {
            "round_id": round_id, "search_goal": goal, "search_source": "web",
            "retrieval_contract_version": 1, "source_name": "web",
        },
        "round_ops": round_ops,
    }


def register_raw_receipts(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Register exact attempt-local Web receipt bytes under the state lock."""
    state_path = Path(state_path)
    state = _read(state_path)
    task_key, attempt_id = payload.get("task_key"), payload.get("attempt_id")
    entries = payload.get("artifacts")
    if not isinstance(task_key, str) or not isinstance(attempt_id, str) or not isinstance(entries, list) or not entries:
        raise ValueError("record_web_artifacts requires task_key, attempt_id, and receipts")
    task = state.get("tasks", {}).get(task_key)
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [(index, item) for index, item in enumerate(attempts) if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if (len(matches) != 1 or task.get("agent") != "search" or task.get("search_source") not in {"web", "web_search"}
            or task.get("status") != "running"):
        raise ValueError("Web receipt registration requires one running WebSearch task")
    attempt_index, attempt = matches[0]
    if attempt.get("status") != "running" or attempt.get("contract_version") != 7:
        raise ValueError("Web receipt registration requires a running v7 attempt")
    round_id = attempt.get("round_id") or task.get("round_id")
    round_state = state.get("web_search_rounds", {}).get(round_id)
    if not isinstance(round_state, Mapping) or round_state.get("status") != "running" or round_state.get("web_search_task_key") != task_key:
        raise ValueError("Web receipts are not bound to a running Web round")
    prior = attempt.get("retrieval_artifacts", [])
    artifacts = attempt.get("artifact_files", [])
    if not isinstance(prior, list) or not isinstance(artifacts, list) or artifacts != [item.get("path") for item in prior if isinstance(item, Mapping)]:
        raise ValueError("existing Web receipt registration is inconsistent")
    if len(prior) + len(entries) > WEB.MAX_QUERIES:
        raise ValueError("WebSearch receipt count exceeds bounded query limit")
    seen = {item.get("path") for item in prior if isinstance(item, Mapping)}
    new_items: list[dict[str, str]] = []
    for item in entries:
        if not isinstance(item, Mapping) or set(item) != {"path", "sha256"}:
            raise ValueError("Web receipt registration needs exact path and sha256")
        path, expected = item.get("path"), item.get("sha256")
        if (not isinstance(path, str) or not re.fullmatch(
                re.escape(str(attempt["attempt_dir"])) + r"/evidence/q[1-6]\.json", path)
                or not isinstance(expected, str) or WEB.SHA256_RE.fullmatch(expected) is None
                or path in seen):
            raise ValueError("Web receipt must be unique q1..q6 JSON in this attempt")
        _relative, full, digest = V7._regular_case_file(state_path.parent, path, "Web raw receipt")
        if digest != expected:
            raise ValueError("Web receipt hash differs from registered bytes")
        try:
            receipt = json.loads(full.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Web raw receipt is not readable JSON") from exc
        errors: list[str] = []
        WEB._validate_receipt(full, receipt, path, errors)
        if errors:
            raise ValueError("Web raw receipt rejected: " + "; ".join(errors[:8]))
        new_items.append({"path": path, "sha256": digest})
        seen.add(path)
    combined = [*prior, *new_items]
    token = STATE.json_pointer_token(task_key)
    base = f"/tasks/{token}/attempts/{attempt_index}"
    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        current_task = current.get("tasks", {}).get(task_key)
        current_attempts = current_task.get("attempts") if isinstance(current_task, Mapping) else None
        current_attempt = current_attempts[attempt_index] if isinstance(current_attempts, list) and len(current_attempts) > attempt_index else None
        if current_task != task or current_attempt != attempt:
            raise ValueError("Web receipt registration changed before state update")
        for item in new_items:
            _path, _full, digest = V7._regular_case_file(state_path.parent, item["path"], "Web raw receipt")
            if digest != item["sha256"]:
                raise ValueError("Web receipt changed before registration")
        return [
            {"op": "replace", "path": f"{base}/artifact_files", "value": [item["path"] for item in combined]},
            {"op": "add" if "retrieval_artifacts" not in attempt else "replace", "path": f"{base}/retrieval_artifacts", "value": combined},
        ]
    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {"status": "web_artifacts_registered", "revision": revision,
            "task_key": task_key, "attempt_id": attempt_id, "artifacts": combined}


def validate_result(
    root: Path, state: Mapping[str, Any], task: Mapping[str, Any],
    attempt: Mapping[str, Any], result: Mapping[str, Any],
) -> list[str]:
    """Check official bytes against a terminal projection of the Web round."""
    root = Path(root)
    task_key, attempt_id, round_id = result.get("task_key"), result.get("attempt_id"), result.get("round_id")
    if not all(isinstance(value, str) and value for value in (task_key, attempt_id, round_id)):
        return ["WebSearch result lacks task/attempt/round identity"]
    registered_task = state.get("tasks", {}).get(task_key)
    round_state = state.get("web_search_rounds", {}).get(round_id)
    if not isinstance(registered_task, Mapping) or not isinstance(round_state, Mapping):
        return ["WebSearch result has no registered task or round"]
    if registered_task.get("agent") != "search" or registered_task.get("search_source") not in {"web", "web_search"}:
        return ["WebSearch result task has wrong role or source"]
    if registered_task.get("web_search_round_id", round_id) != round_id or round_state.get("web_search_task_key") != task_key:
        return ["WebSearch task is not bound to result round"]
    if attempt.get("attempt_id") != attempt_id or attempt.get("output_file") is None:
        return ["WebSearch result attempt identity is invalid"]
    if result.get("retrieval_target_feature_ids") != round_state.get("target_feature_ids"):
        return ["WebSearch result targets differ from frozen round targets"]
    if result.get("search_goal") != round_state.get("search_goal") or result.get("gap_route_id") != round_state.get("gap_route_id"):
        return ["WebSearch result goal/route differs from frozen round"]
    status = result.get("status")
    if status not in {"completed", "failed", "blocked"}:
        return ["WebSearch result has no terminal status"]
    relative = attempt["output_file"]
    try:
        _path, result_path, digest = V7._regular_case_file(root, relative, "WebSearch official result")
    except (OSError, ValueError) as exc:
        return [str(exc)]
    if attempt.get("result_sha256") not in {None, digest} or round_state.get("result_sha256") not in {None, digest}:
        return ["WebSearch registered result hash differs from official bytes"]
    if result_path != root / attempt["attempt_dir"] / "result.json":
        return ["WebSearch official result differs from registered attempt directory"]
    try:
        _draft, draft_path, draft_digest = V7._regular_case_file(
            root, f"{attempt['attempt_dir']}/result.preflight.json", "WebSearch preflight draft"
        )
    except (OSError, ValueError) as exc:
        return [str(exc)]
    if draft_path.parent != result_path.parent or draft_digest != digest:
        return ["WebSearch official result differs from its validated preflight draft"]
    projected = copy.deepcopy(state)
    projected_task = projected["tasks"][task_key]
    projected_attempts = projected_task.get("attempts", [])
    matches = [item for item in projected_attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id]
    if len(matches) != 1:
        return ["WebSearch attempt is not uniquely registered"]
    projected_attempt = matches[0]
    if status == "completed":
        if projected_task.get("selected_attempt") not in {None, attempt_id}:
            return ["WebSearch selected attempt changed"]
        projected_task["selected_attempt"] = attempt_id
    elif projected_task.get("selected_attempt") is not None:
        return ["failed WebSearch cannot select an attempt"]
    projected_task["status"] = status
    projected_attempt["status"] = status
    projected_attempt["result_sha256"] = digest
    projected_round = projected["web_search_rounds"][round_id]
    projected_round.update(status=status, result_file=relative, result_sha256=digest)
    if result.get("search_goal") == "novelty_search":
        loop = projected["web_search_loops"]["novelty_search"]
        loop.update(status=status, round_id=round_id, provider_status=result.get("provider_status"), outcome=result.get("outcome"))
    else:
        route = projected["gap_source_routes"].get(result.get("gap_route_id"))
        if not isinstance(route, dict):
            return ["gap WebSearch route is missing"]
        route.setdefault("source_progress", {})["web"] = status
        route["web_round_id"] = round_id
    errors: list[str] = []
    WEB.validate_web_search_result(
        root, root / attempt["attempt_dir"], result_path, task_key, attempt_id,
        projected_task, projected_attempt, projected, result, errors, preflight=False,
    )
    calls = result.get("provider_calls_used")
    queries = result.get("queries")
    local_zero = WEB.is_local_missing_credential_result(root, projected_attempt, result)
    if local_zero:
        if calls is not None and (type(calls) is not int or calls != 0):
            errors.append("local missing-credential WebSearch must record zero provider calls")
    elif type(calls) is not int or not isinstance(queries, list) or calls != len(queries):
        errors.append("WebSearch nonlocal query calls need an explicit count equal to receipt count")
    return errors


def verify_published_result(
    state_path: Path, task_key: str, attempt_id: str,
    *, state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify the no-replace official file still equals its preflight draft."""
    state_path = Path(state_path)
    current = state if state is not None else _read(state_path)
    task = current.get("tasks", {}).get(task_key)
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if len(matches) != 1 or task.get("agent") != "search" or task.get("search_source") not in {"web", "web_search"}:
        raise ValueError("WebSearch publication requires one registered Web attempt")
    attempt = matches[0]
    round_id = attempt.get("round_id") or task.get("round_id")
    round_state = current.get("web_search_rounds", {}).get(round_id)
    if not isinstance(round_state, Mapping) or round_state.get("web_search_task_key") != task_key:
        raise ValueError("WebSearch publication has no registered source round")
    root = state_path.parent
    output, _official, official_sha = V7._regular_case_file(root, attempt.get("output_file"), "WebSearch official result")
    draft_relative = f"{attempt['attempt_dir']}/result.preflight.json"
    _draft, _draft_file, draft_sha = V7._regular_case_file(root, draft_relative, "WebSearch preflight draft")
    if output != f"{attempt['attempt_dir']}/result.json" or official_sha != draft_sha:
        raise ValueError("WebSearch official result differs from its preflight draft")
    if task.get("status") == "running" and attempt.get("status") == "running":
        draft_errors = VALIDATOR._validate_search_attempt_draft_loaded(root, root / draft_relative, dict(current), json.loads((root / draft_relative).read_text(encoding="utf-8")))
        if draft_errors:
            raise ValueError("WebSearch preflight draft rejected: " + "; ".join(draft_errors[:8]))
    return {"status": "published", "task_key": task_key, "attempt_id": attempt_id,
            "result_file": output, "result_sha256": official_sha,
            "draft_file": draft_relative, "draft_sha256": draft_sha}


def publish_result(state_path: Path, task_key: str, attempt_id: str) -> dict[str, Any]:
    """Run the real Web preflight publisher and install official bytes once."""
    state_path = Path(state_path)
    state = _read(state_path)
    task = state.get("tasks", {}).get(task_key)
    attempts = task.get("attempts") if isinstance(task, Mapping) else None
    matches = [item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == attempt_id] if isinstance(attempts, list) else []
    if len(matches) != 1 or task.get("agent") != "search" or task.get("search_source") not in {"web", "web_search"}:
        raise ValueError("WebSearch publish requires one registered Search attempt")
    attempt = matches[0]
    if task.get("status") != "running" or attempt.get("status") != "running":
        raise ValueError("WebSearch publish requires a running attempt")
    draft = state_path.parent / attempt["attempt_dir"] / "result.preflight.json"
    output = state_path.parent / attempt["output_file"]
    if not output.exists():
        if not draft.is_file():
            raise ValueError("WebSearch result.preflight.json is missing")
        errors = VALIDATOR.publish_search_attempt_draft(state_path.parent, draft)
        if errors:
            raise ValueError("WebSearch publisher rejected draft: " + "; ".join(errors[:8]))
    return verify_published_result(state_path, task_key, attempt_id)


def close_round(state_path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Close an accepted or typed failed Web round without rewriting artifacts."""
    state_path = Path(state_path)
    state = _read(state_path)
    round_id = payload.get("round_id")
    reason = payload.get("reason")
    if not isinstance(round_id, str) or WEB.ROUND_ID_RE.fullmatch(round_id) is None:
        raise ValueError("close_web_round requires a registered round_id")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("close_web_round requires a recorded reason")
    round_state = state.get("web_search_rounds", {}).get(round_id)
    if not isinstance(round_state, Mapping) or round_state.get("status") != "running":
        raise ValueError("WebSearch round must be running before closure")
    task_key = round_state.get("web_search_task_key")
    task = state.get("tasks", {}).get(task_key)
    if not isinstance(task, Mapping) or task.get("search_source") not in {"web", "web_search"}:
        raise ValueError("WebSearch closure task is missing")
    attempts = task.get("attempts")
    terminal = [
        item for item in attempts
        if isinstance(item, Mapping) and item.get("round_id") == round_id
        and item.get("status") in {"completed", "failed", "blocked"}
    ] if isinstance(attempts, list) else []
    if len(terminal) != 1:
        raise ValueError("WebSearch closure requires one terminal attempt for the current round")
    attempt = terminal[0]
    _path, full, digest = V7._regular_case_file(state_path.parent, attempt.get("output_file"), "WebSearch closing result")
    if attempt.get("result_sha256") != digest:
        raise ValueError("WebSearch terminal attempt result hash differs from official bytes")
    result = json.loads(full.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("WebSearch terminal result must be an object")
    status = result.get("status")
    if status not in {"completed", "failed", "blocked"} or status != task.get("status") or status != attempt.get("status"):
        raise ValueError("WebSearch result/task/attempt terminal status differs")
    if status == "completed" and task.get("selected_attempt") != attempt.get("attempt_id"):
        raise ValueError("successful WebSearch result must be accepted before closure")
    if status != "completed" and task.get("selected_attempt") is not None:
        raise ValueError("failed WebSearch result cannot be selected")
    issues = validate_result(state_path.parent, state, task, attempt, result)
    if issues:
        raise ValueError("WebSearch closing result rejected: " + "; ".join(issues[:8]))
    goal, route_id = round_state.get("search_goal"), round_state.get("gap_route_id")
    gap_route: Mapping[str, Any] | None = None
    ordered_gap_route = False
    if goal == "gap_search":
        routes = state.get("gap_source_routes")
        route = routes.get(route_id) if isinstance(routes, Mapping) else None
        if not isinstance(route_id, str) or not isinstance(route, Mapping):
            raise ValueError("WebSearch gap round has no registered route")
        gap_route = route
        ordered_gap_route = isinstance(route.get("source_order"), list)
        progress = route.get("source_progress")
        if not isinstance(progress, Mapping) or (ordered_gap_route and progress.get("web") not in {"running", status}):
            raise ValueError("WebSearch gap route has not authorized or terminalized this source")
    round_path = f"/web_search_rounds/{STATE.json_pointer_token(round_id)}"
    transition_result: dict[str, Any] = {}
    def build(current: dict[str, Any]) -> list[dict[str, Any]]:
        fresh_round = current.get("web_search_rounds", {}).get(round_id)
        fresh_task = current.get("tasks", {}).get(task_key)
        if fresh_round != round_state or fresh_task != task:
            raise ValueError("WebSearch closure source changed before state update")
        ops: list[dict[str, Any]] = [
            {"op": "replace", "path": f"{round_path}/status", "value": status},
            {"op": "add", "path": f"{round_path}/result_file", "value": attempt["output_file"]},
            {"op": "add", "path": f"{round_path}/result_sha256", "value": digest},
            {"op": "add", "path": f"{round_path}/outcome", "value": result["outcome"]},
            {"op": "add", "path": "/coordination/decisions/-", "value": {
                "kind": "close_web_round", "round_id": round_id, "search_goal": goal,
                "status": status, "outcome": result["outcome"], "reason": reason.strip(),
            }},
        ]
        if goal == "novelty_search":
            base = "/web_search_loops/novelty_search"
            ops.extend([
                {"op": "replace", "path": f"{base}/status", "value": status},
                {"op": "replace", "path": f"{base}/provider_status", "value": result["provider_status"]},
                {"op": "replace", "path": f"{base}/outcome", "value": result["outcome"]},
                {"op": "replace", "path": f"{base}/termination_reason", "value": result["outcome"]},
            ])
        elif ordered_gap_route:
            transition = GAP.prepare_source_transition(
                state_path, current, route_id, "web", round_id, status, reason,
                terminal_receipt=(
                    {"task_key": task_key, "attempt_id": attempt["attempt_id"],
                     "result_file": attempt["output_file"], "result_sha256": digest}
                    if status in {"failed", "blocked"} else None
                ),
            )
            transition_result.update(transition)
            route_token = STATE.json_pointer_token(route_id)
            ops.extend([
                {"op": "replace", "path": f"/gap_source_routes/{route_token}", "value": transition["route"]},
                {"op": "replace", "path": "/coverage_gap_exists", "value": transition["coverage_gap_exists"]},
                {"op": "replace", "path": "/search_work_pending", "value": transition["search_work_pending"]},
                {"op": "add", "path": "/coordination/decisions/-", "value": {
                    "kind": "advance_gap_route", "gap_route_id": route_id,
                    "source": "web", "round_id": round_id,
                    "outcome": transition["outcome"], "next_source": transition["next_source"],
                    "remaining_feature_ids": transition["route"]["remaining_feature_ids"],
                    "reason": reason.strip(),
                }},
            ])
        else:
            base = f"/gap_source_routes/{STATE.json_pointer_token(route_id)}/source_progress/web"
            ops.append({"op": "replace", "path": base, "value": status})
        return ops
    revision = STATE.update_state_checked(state_path, state["revision"], build)
    return {"status": "web_round_closed", "revision": revision, "round_id": round_id,
            "outcome": result["outcome"], "source_status": status,
            **({"gap_route_outcome": transition_result["outcome"], "next_source": transition_result["next_source"]} if transition_result else {})}


def bind_retrieval_candidate(
    root: Path, state: Mapping[str, Any], round_id: str, doc_id: str, identity_kind: str,
) -> list[dict[str, Any]]:
    """Bind an exact URL to one selected successful Web result and hash."""
    if identity_kind != "url" or not isinstance(doc_id, str):
        raise ValueError("WebSearch retrieval candidate requires an exact URL identity")
    parsed = urlsplit(doc_id)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("WebSearch retrieval candidate URL is invalid")
    round_state = state.get("web_search_rounds", {}).get(round_id)
    if not isinstance(round_state, Mapping) or round_state.get("status") != "completed" or round_state.get("source") != "web":
        raise ValueError("WebSearch retrieval candidate requires a completed real Web round")
    task_key = round_state.get("web_search_task_key")
    selected = V7._selected_task(Path(root), state, "search", task_key=task_key)
    task = state["tasks"][task_key]
    if task.get("search_source") not in {"web", "web_search"}:
        raise ValueError("WebSearch source task is not registered as web")
    if selected["path"] != round_state.get("result_file") or selected["sha256"] != round_state.get("result_sha256"):
        raise ValueError("WebSearch round result pointer or hash is stale")
    result = json.loads((Path(root) / selected["path"]).read_text(encoding="utf-8"))
    if (not isinstance(result, dict) or result.get("retrieval_contract_version") != 1
            or result.get("round_id") != round_id or result.get("task_key") != task_key
            or result.get("attempt_id") != selected["attempt_id"]
            or result.get("provider_status") != "success" or result.get("status") != "completed"
            or result.get("outcome") != "accepted"):
        raise ValueError("only the selected accepted WebSearch result may supply a candidate")
    selected_attempt = next(
        (item for item in task.get("attempts", [])
         if isinstance(item, Mapping) and item.get("attempt_id") == selected["attempt_id"]),
        None,
    )
    if not isinstance(selected_attempt, Mapping):
        raise ValueError("selected WebSearch attempt is missing")
    errors: list[str] = []
    WEB.validate_web_search_result(
        Path(root), Path(root) / selected_attempt["attempt_dir"],
        Path(root) / selected["path"], task_key, selected["attempt_id"],
        task, selected_attempt, state, result, errors, preflight=False,
    )
    if errors:
        raise ValueError("selected WebSearch result is invalid: " + "; ".join(errors[:8]))
    matches = [
        candidate for query in result.get("queries", []) if isinstance(query, Mapping)
        for candidate in query.get("candidates", []) if isinstance(candidate, Mapping) and candidate.get("url") == doc_id
    ]
    if len(matches) != 1 or not isinstance(matches[0].get("candidate_id"), str):
        raise ValueError("WebSearch URL must match exactly one selected result candidate")
    candidate = matches[0]
    if candidate.get("verified") is True or candidate.get("classification") not in {None, "candidate_lead", "abstract_only"}:
        raise ValueError("WebSearch candidate is not a valid unverified lead")
    binding = {
        "result_file": selected["path"], "result_sha256": selected["sha256"],
        "round_id": round_id, "candidate_id": candidate["candidate_id"], "url": doc_id,
    }
    return [{**selected, "round_id": round_id, "candidate_id": candidate["candidate_id"],
             "url": doc_id, "web_search_binding": binding}]
