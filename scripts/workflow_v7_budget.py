"""Small, attempt-bound provider budget rules for contract-7 execution."""

from __future__ import annotations

from typing import Any, Mapping


PROVIDER_ROLES = frozenset({"fetch", "search", "paper"})
LOCAL_FETCH_SOURCES = frozenset({
    "local_text", "local_html", "local_pdf", "existing_file", "pypdf",
    "local_public_pdf",
})


def can_call_provider(agent: object, role_io: object) -> bool:
    if agent not in PROVIDER_ROLES:
        return False
    if agent == "fetch" and isinstance(role_io, Mapping):
        return not (isinstance(role_io.get("local_pdf_source"), Mapping)
                    and role_io.get("local_parse_only") is True)
    return True


def unresolved_reservations(state: Mapping[str, Any]) -> int:
    total = 0
    for task in state.get("tasks", {}).values():
        if not isinstance(task, Mapping):
            continue
        for attempt in task.get("attempts", []):
            if not isinstance(attempt, Mapping):
                continue
            value = attempt.get("provider_calls_unresolved", 0)
            if type(value) is not int or value < 0:
                raise ValueError("provider_calls_unresolved must be a nonnegative integer")
            total += value
    return total


def active_provider_attempt(state: Mapping[str, Any]) -> bool:
    for task in state.get("tasks", {}).values():
        if not isinstance(task, Mapping) or task.get("agent") not in PROVIDER_ROLES:
            continue
        for attempt in task.get("attempts", []):
            if (isinstance(attempt, Mapping) and attempt.get("status") == "running"
                    and can_call_provider(task.get("agent"), attempt.get("role_io"))):
                return True
    return False


def verified_fetch_calls(result: Mapping[str, Any]) -> int:
    attempts = result.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("validated Fetch result lacks acquisition attempts")
    return sum(1 for item in attempts if isinstance(item, Mapping) and item.get("source") not in LOCAL_FETCH_SOURCES)


def settlement_operations(
    state: Mapping[str, Any], attempt: Mapping[str, Any], attempt_base: str,
    calls: int, *, prior_accounted_default: int = 0,
) -> list[dict[str, Any]]:
    """Charge only the part of one validated ledger not already charged."""
    if type(calls) is not int or calls < 0:
        raise ValueError("verified provider-call count must be nonnegative")
    role_io = attempt.get("role_io")
    if isinstance(role_io, Mapping) and role_io.get("local_parse_only") is True and calls:
        raise ValueError("local_parse_only execution cannot report remote provider acquisitions")
    accounted = attempt.get("provider_calls_accounted", prior_accounted_default)
    if type(accounted) is not int or accounted < 0 or calls < accounted:
        raise ValueError("verified provider-call ledger cannot decrease its already accounted calls")
    allowance = attempt.get("provider_calls_remaining")
    if type(allowance) is int and calls > allowance:
        raise ValueError("verified provider result exceeds its authorized provider-call allowance")
    used = state.get("provider_calls_used", 0)
    if type(used) is not int or used < 0:
        raise ValueError("global provider-call count is invalid")
    delta = calls - accounted
    hard = state.get("coordination", {}).get("policy", {}).get("hard", {})
    budget = hard.get("provider_call_budget") if isinstance(hard, Mapping) else None
    if type(budget) is int and used + unresolved_reservations(state) + delta > budget:
        raise ValueError("verified provider result exceeds current user provider-call budget")
    return [
        {"op": "replace", "path": f"{attempt_base}/provider_calls_used", "value": calls},
        {"op": "add", "path": f"{attempt_base}/provider_calls_accounted", "value": calls},
        {"op": "replace", "path": "/provider_calls_used", "value": used + delta},
    ]


def unresolved_operations(
    attempt: Mapping[str, Any], attempt_base: str, *, no_call_proven: bool,
    fallback_allowance: int | None = None,
) -> list[dict[str, Any]]:
    """Retain the unverified authorized balance after an execution ends."""
    allowance = attempt.get("provider_calls_remaining")
    accounted = attempt.get("provider_calls_accounted", 0)
    if type(allowance) is not int:
        allowance = fallback_allowance
    if type(allowance) is not int or no_call_proven:
        return []
    if type(accounted) is not int or accounted < 0 or accounted > allowance:
        raise ValueError("provider-call accounting is invalid")
    return [{"op": "add", "path": f"{attempt_base}/provider_calls_unresolved", "value": allowance - accounted}]
