#!/usr/bin/env python3
"""Pure helpers for the optional report follow-up search section.

The coordinator owns the suggested search wording.  This module only derives
the gate from selected Judge/Compare/workflow facts and validates the supplied
payload.  It deliberately does not start a search or invent terms.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence


FOLLOW_UP_REASONS = {
    "case_level_final_rejection",
    "common_knowledge_only",
    "no_usable_comparison",
    "unresolved_retrieval_gap",
    "no_follow_up_needed",
}
PROVISIONAL_STATUSES = {"provisional", "indeterminate", "insufficient_coverage"}
ROUTE_COMPLETION_REASONS = {
    "covered_by_preferred_source",
    "both_sources_terminated",
    "user_instruction_skip_search",
}
INCOMPLETE_LOOP_REASONS = {
    "no_relevant_candidates",
    "stagnation",
    "max_rounds",
    "stagnation_with_incomplete_coverage",
    "max_rounds_with_incomplete_coverage",
    "max_rounds_with_search_direction_remaining",
    "failed_mcp_unavailable",
    "tool_failure",
    "manual_fulltext_abandoned",
}
PROXIMITY_OPERATORS = {"S", "P"}
PATENT_FIELDS = {
    "TA",
    "TAC",
    "TACD",
    "TTL",
    "ABST",
    "CL",
    "CLMS",
    "ICLMS",
    "DESC",
}


class SearchExpressionError(ValueError):
    """Raised when a follow-up search expression is not interpretable."""


class _ExpressionNode:
    __slots__ = ("kind", "children", "grouped", "term")

    def __init__(
        self,
        kind: str,
        children: tuple["_ExpressionNode", ...] = (),
        grouped: bool = False,
        term: str | None = None,
    ) -> None:
        self.kind = kind
        self.children = children
        self.grouped = grouped
        self.term = term


_TERM_CHARS = r"A-Za-z0-9_\u3400-\u9fff"
# Wildcards may occur anywhere in a term.  Keep the complete contiguous
# atom on each side of a hyphen so an infix/prefix wildcard cannot be left
# outside the rewritten proximity operand.
_TERM_ATOM_RE = rf"[{_TERM_CHARS}?#\+]+"
_HYPHEN_RUN_RE = re.compile(rf"{_TERM_ATOM_RE}(?:-{_TERM_ATOM_RE})+")
_FIELD_PREFIX_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)$", re.DOTALL)
_DISTANCE_RE = re.compile(r"([1-9][0-9]*)([WD])", re.IGNORECASE)


def _hyphen_replacement(match: re.Match[str]) -> str:
    pieces = match.group(0).split("-")
    value = f"({pieces[0]} 1W {pieces[1]})"
    for piece in pieces[2:]:
        value = f"({value} 1W {piece})"
    return value


def _rewrite_unquoted_segment(segment: str) -> str:
    return _HYPHEN_RUN_RE.sub(_hyphen_replacement, segment)


def rewrite_hyphenated_terms(expression: str) -> str:
    """Rewrite every unquoted ``a-b`` term as ``(a 1W b)``.

    Wildcards belong to the atom they qualify, so ``lithium-ion+`` becomes
    ``(lithium 1W ion+)``.  Quoted terms are left literal; rewriting inside a
    quote would turn one search token into grouping syntax embedded in that
    token.  Field prefixes and ordinary punctuation are preserved.
    """

    if not isinstance(expression, str):
        raise SearchExpressionError("expression must be a string")
    pieces: list[str] = []
    segment_start = 0
    index = 0
    quote: str | None = None
    while index < len(expression):
        char = expression[index]
        if quote is None and char in {'"', "'"}:
            pieces.append(_rewrite_unquoted_segment(expression[segment_start:index]))
            quote = char
            quote_start = index
            index += 1
            while index < len(expression) and expression[index] != quote:
                index += 1
            if index >= len(expression):
                # Leave the quote handling to the expression tokenizer, but
                # do not rewrite the incomplete quoted token on the way.
                pieces.append(expression[quote_start:])
                return "".join(pieces)
            pieces.append(expression[quote_start : index + 1])
            index += 1
            segment_start = index
            quote = None
            continue
        index += 1
    pieces.append(_rewrite_unquoted_segment(expression[segment_start:]))
    return "".join(pieces)


def _tokenize(value: str) -> list[str]:
    tokens: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char.isspace():
            index += 1
            continue
        if char in "()":
            tokens.append(char)
            index += 1
            continue
        if char in {'"', "'"}:
            quote = char
            end = index + 1
            while end < length and value[end] != quote:
                end += 1
            if end >= length:
                raise SearchExpressionError("unclosed quoted term")
            tokens.append(value[index : end + 1])
            index = end + 1
            continue
        end = index
        while end < length and not value[end].isspace() and value[end] not in "()":
            end += 1
        tokens.append(value[index:end])
        index = end
    return tokens


def _operator(token: str) -> str | None:
    upper = token.upper()
    if upper in {"AND", "OR", "S", "P"}:
        return upper
    match = _DISTANCE_RE.fullmatch(token)
    if match:
        distance, direction = match.groups()
        return f"{distance}{direction.upper()}"
    return None


class _ExpressionParser:
    def __init__(self, tokens: Sequence[str], language: str) -> None:
        self.tokens = list(tokens)
        self.language = language
        self.position = 0

    def _peek(self) -> str | None:
        return self.tokens[self.position] if self.position < len(self.tokens) else None

    def _take(self) -> str:
        token = self._peek()
        if token is None:
            raise SearchExpressionError("expression ends before an operand")
        self.position += 1
        return token

    def parse(self) -> _ExpressionNode:
        if not self.tokens:
            raise SearchExpressionError("expression must contain an operand")
        result = self._parse_or()
        if self._peek() is not None:
            raise SearchExpressionError(f"unexpected token {self._peek()!r}; use an explicit operator")
        return result

    def _parse_or(self) -> _ExpressionNode:
        left = self._parse_and()
        while self._peek() is not None and _operator(self._peek() or "") == "OR":
            self._take()
            right = self._parse_and()
            left = _ExpressionNode("OR", (left, right))
        return left

    def _parse_and(self) -> _ExpressionNode:
        left = self._parse_proximity()
        while self._peek() is not None and _operator(self._peek() or "") == "AND":
            self._take()
            right = self._parse_proximity()
            left = _ExpressionNode("AND", (left, right))
        return left

    def _parse_proximity(self) -> _ExpressionNode:
        left = self._parse_primary()
        while self._peek() is not None:
            operation = _operator(self._peek() or "")
            if operation is None or operation in {"AND", "OR"}:
                break
            self._take()
            right = self._parse_primary()
            left = _ExpressionNode(operation, (left, right))
        return left

    def _parse_primary(self) -> _ExpressionNode:
        token = self._take()
        if token == "(":
            if self._peek() == ")":
                raise SearchExpressionError("empty parentheses are not an operand")
            value = self._parse_or()
            if self._take() != ")":
                raise SearchExpressionError("unclosed parentheses")
            return _ExpressionNode(value.kind, value.children, grouped=True, term=value.term)
        if token == ")":
            raise SearchExpressionError("unmatched closing parenthesis")
        if _operator(token) is not None:
            raise SearchExpressionError(f"operator {token!r} needs an operand")
        self._validate_term(token)
        return _ExpressionNode("TERM", term=token)

    def _validate_term(self, token: str) -> None:
        value = token
        if len(value) >= 2 and value[0] in {'"', "'"} and value[-1] == value[0]:
            value = value[1:-1]
        if not value or ":" in value:
            raise SearchExpressionError(f"term {token!r} is empty or contains a field separator")
        if any(char in value for char in "()"):
            raise SearchExpressionError(f"term {token!r} contains grouping punctuation")
        if "*" in value:
            raise SearchExpressionError("Follow-up expressions use ?, #, and + wildcards; '*' is not allowed")
        if self.language == "zh" and any(char in value for char in "?#*+"):
            # A Chinese expression can still contain a Latin patent term
            # whose wildcard follows the English word (for example
            # ``(激光 AND laser+)``).  Reject wildcards attached only to a
            # Chinese term while retaining the same wildcard characters for
            # the Latin term itself.
            if not re.search(r"[A-Za-z]", value):
                raise SearchExpressionError(
                    "Chinese terms do not accept English wildcards without a Latin patent term"
                )
        # Language-specific script checks happen once for the complete
        # expression.  Patent terms frequently mix Chinese with DNA/ML
        # acronyms or English with numeric parameters such as 5G and 100.
        if not re.search(r"[A-Za-z0-9\u3400-\u9fff]", value):
            raise SearchExpressionError(f"term {token!r} has no patent-domain characters")


def _contains_kind(node: _ExpressionNode, kinds: set[str]) -> bool:
    return node.kind in kinds or any(_contains_kind(child, kinds) for child in node.children)


def _expression_terms(node: _ExpressionNode) -> list[str]:
    if node.kind == "TERM":
        value = node.term or ""
        if len(value) >= 2 and value[0] in {'"', "'"} and value[-1] == value[0]:
            value = value[1:-1]
        return [value]
    terms: list[str] = []
    for child in node.children:
        terms.extend(_expression_terms(child))
    return terms


def _validate_grouping(node: _ExpressionNode, *, root: bool = True) -> None:
    """Reject ambiguous proximity/boolean combinations.

    Proximity operands may be a term or an OR group, but an operand containing
    AND would hide a different relation.  A proximity expression used as one
    side of another boolean expression must itself be explicitly parenthesized.
    The same requirement makes mixed AND/OR precedence visible to a reader.
    """

    if node.kind in PROXIMITY_OPERATORS or _DISTANCE_RE.fullmatch(node.kind or ""):
        if any(_contains_kind(child, {"AND"}) for child in node.children):
            raise SearchExpressionError(
                f"{node.kind} cannot take an AND-containing operand; expand each relation explicitly"
            )
        if not root and not node.grouped:
            raise SearchExpressionError(
                f"{node.kind} relation must be parenthesized when combined with another operator"
            )
    if node.kind == "OR":
        for child in node.children:
            if child.kind == "AND" and not child.grouped:
                raise SearchExpressionError("mixed AND/OR precedence requires explicit parentheses")
    for child in node.children:
        _validate_grouping(child, root=False)


def _strip_field_prefix(expression: str) -> tuple[str, str | None]:
    match = _FIELD_PREFIX_RE.match(expression)
    if match is None:
        return expression, None
    field, body = match.groups()
    if field.upper() not in PATENT_FIELDS:
        raise SearchExpressionError(f"unknown patent search field {field!r}")
    if not body.strip():
        raise SearchExpressionError("field-qualified expression has no body")
    return body, field


def validate_search_expression(expression: str, language: str) -> str:
    """Validate and return a canonical follow-up expression.

    ``language`` is ``zh`` or ``en``.  Canonicalization currently consists of
    the required hyphen rewrite; all other characters and spacing are retained
    so the coordinator's expression reaches the report unchanged.
    """

    if language not in {"zh", "en"}:
        raise SearchExpressionError("expression language must be 'zh' or 'en'")
    if not isinstance(expression, str) or not expression.strip():
        raise SearchExpressionError("expression must be a non-empty string")
    canonical = rewrite_hyphenated_terms(expression)
    body, _field = _strip_field_prefix(canonical)
    tokens = _tokenize(body)
    tree = _ExpressionParser(tokens, language).parse()
    _validate_grouping(tree)
    terms = _expression_terms(tree)
    if language == "zh" and not any(re.search(r"[\u3400-\u9fff]", term) for term in terms):
        raise SearchExpressionError("Chinese expression must contain at least one Chinese-domain term")
    if language == "en" and not any(re.search(r"[A-Za-z]", term) for term in terms):
        raise SearchExpressionError("English expression must contain at least one Latin-domain term")
    return canonical


def expression_is_valid(expression: object, language: str) -> bool:
    try:
        validate_search_expression(expression, language)  # type: ignore[arg-type]
    except (SearchExpressionError, TypeError, ValueError):
        return False
    return True


def _ids(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _compare_doc_id(compare: Mapping[str, Any]) -> str | None:
    value = compare.get("doc_id")
    return value if isinstance(value, str) and value else None


def _judge_compare_ids(judge: Mapping[str, Any], selected_ids: set[str]) -> set[str]:
    claim_results = judge.get("claim_results")
    if isinstance(claim_results, list):
        values: set[str] = set()
        for claim in claim_results:
            if isinstance(claim, Mapping):
                values.update(item for item in _ids(claim.get("compare_doc_ids")) if item in selected_ids)
        return values
    # A few legacy Judge results carried a case-level list.  It is still more
    # authoritative than raw Compare count when present.
    return set(item for item in _ids(judge.get("compare_doc_ids")) if item in selected_ids)


def usable_comparison_ids(judge: Mapping[str, Any], compares: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return selected Compare documents actually adopted by Judge.

    ``no_prior_art`` is deliberately treated as no usable document even when
    low-confidence Compare artifacts exist.  New Judge results use per-claim
    ``compare_doc_ids``; only legacy results without that field fall back to a
    confidence threshold.
    """

    selected_ids = {doc_id for compare in compares if (doc_id := _compare_doc_id(compare))}
    if judge.get("rejection_type") == "no_prior_art" or judge.get("no_prior_art") is True:
        return set()
    claim_results = judge.get("claim_results")
    if isinstance(claim_results, list):
        return _judge_compare_ids(judge, selected_ids)
    declared = _judge_compare_ids(judge, selected_ids)
    if declared:
        return declared
    usable: set[str] = set()
    saw_confidence = False
    for compare in compares:
        doc_id = _compare_doc_id(compare)
        confidence = compare.get("confidence")
        saw_confidence = saw_confidence or "confidence" in compare
        if doc_id and isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and confidence >= 0.7:
            usable.add(doc_id)
    if not saw_confidence:
        # Legacy Judge/Compare artifacts predate per-claim adoption and may
        # have no confidence field.  Keep those reports readable while still
        # honoring explicit ``no_prior_art`` and an explicit empty
        # claim_results list above.
        return selected_ids
    return usable


def common_knowledge_feature_ids(judge: Mapping[str, Any]) -> set[str]:
    values: set[str] = set()
    evidence = judge.get("common_knowledge_evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if isinstance(item, Mapping) and isinstance(item.get("feature_id"), str) and item["feature_id"]:
                values.add(item["feature_id"])
    request = judge.get("evidence_search_request")
    if isinstance(request, Mapping) and request.get("needed") is True:
        requested = request.get("features")
        if isinstance(requested, list):
            for item in requested:
                if isinstance(item, str) and item:
                    values.add(item)
                elif isinstance(item, Mapping) and isinstance(item.get("feature_id"), str) and item["feature_id"]:
                    values.add(item["feature_id"])
    return values


def ordinary_missing_feature_ids(judge: Mapping[str, Any]) -> list[str]:
    """Derive ordinary unresolved F IDs from Judge's claim-level facts."""

    values: list[str] = []
    top_level = _ids(judge.get("missing_features"))
    if top_level:
        values.extend(top_level)
    else:
        claim_results = judge.get("claim_results")
        if isinstance(claim_results, list):
            for claim in claim_results:
                if isinstance(claim, Mapping):
                    for value in _ids(claim.get("missing_features")):
                        if value not in values:
                            values.append(value)
    common = common_knowledge_feature_ids(judge)
    return [value for value in values if value not in common]


def _route_has_actual_attempt(state: Mapping[str, Any], route_id: str) -> bool:
    for field in ("rounds", "paper_rounds"):
        rounds = state.get(field)
        if not isinstance(rounds, Mapping):
            continue
        for round_state in rounds.values():
            if not isinstance(round_state, Mapping):
                continue
            if round_state.get("gap_route_id") != route_id or round_state.get("search_goal") != "gap_search":
                continue
            if round_state.get("status") not in {None, "not_started", "not_needed"}:
                return True
            if any(
                isinstance(round_state.get(counter), int) and round_state.get(counter, 0) > 0
                for counter in ("provider_calls_used", "attempts_used", "completed_substantive_rounds")
            ):
                return True
    return False


def _route_leaves_ordinary_gap(
    route: Mapping[str, Any],
    state: Mapping[str, Any],
    ordinary_missing: set[str],
) -> bool:
    status = route.get("status")
    completion_reason = route.get("completion_reason")
    if status != "completed" or completion_reason not in ROUTE_COMPLETION_REASONS:
        return False
    if completion_reason == "covered_by_preferred_source":
        return False
    targets = set(_ids(route.get("target_feature_ids")))
    if completion_reason == "user_instruction_skip_search" and not _route_has_actual_attempt(
        state, str(route.get("route_id") or "")
    ):
        # A user skip is a routing decision, not evidence that retrieval ran.
        # The caller supplies the route id in the loop below; this branch is
        # retained for malformed standalone route values.
        return False
    # A completed route is historical evidence of a search path.  It is not
    # itself an unresolved gap after Judge has no ordinary missing F IDs.
    return bool(targets & ordinary_missing)


def _has_unresolved_retrieval_gap(
    judge: Mapping[str, Any],
    state: Mapping[str, Any] | None,
) -> bool:
    if not isinstance(state, Mapping):
        return False
    ordinary_missing = set(ordinary_missing_feature_ids(judge))
    routes = state.get("gap_source_routes")
    if isinstance(routes, Mapping):
        for route_id, raw_route in routes.items():
            if not isinstance(raw_route, Mapping):
                continue
            route = dict(raw_route)
            route["route_id"] = route_id
            if route.get("completion_reason") == "user_instruction_skip_search" and not _route_has_actual_attempt(state, str(route_id)):
                continue
            if _route_leaves_ordinary_gap(route, state, ordinary_missing):
                return True

    # Contract-4 and early contract-5 states have loop summaries rather than
    # per-route completion records.  Use only terminal, explicit incomplete
    # outcomes; a bare coverage_gap_exists flag is not sufficient.
    for loops_field in ("search_loops", "paper_search_loops"):
        loops = state.get(loops_field)
        if not isinstance(loops, Mapping):
            continue
        loop = loops.get("gap_search")
        if not isinstance(loop, Mapping):
            continue
        if loop.get("status") in {"completed", "failed", "blocked"} and (
            loop.get("termination_reason") in INCOMPLETE_LOOP_REASONS
            or loop.get("reason") in INCOMPLETE_LOOP_REASONS
        ):
            if ordinary_missing:
                return True
    return False


def _feature_scope(
    feature_ids: Iterable[str],
    feature_records: Iterable[Mapping[str, Any]] | None,
) -> tuple[list[str], list[Mapping[str, Any]], set[str] | None]:
    """Return ordered selected IDs and the eligible retrieval scope.

    ``None`` means the caller supplied no Feature records, so legacy callers
    that only know an ID list retain their previous behavior.  When records
    are available, their IDs are authoritative and carrier candidates are
    removed before the gate is finalized.
    """

    ordered_ids = [value for value in feature_ids if isinstance(value, str) and value]
    records = [record for record in (feature_records or ()) if isinstance(record, Mapping)]
    if not records:
        return ordered_ids, records, set(ordered_ids) if ordered_ids else None
    record_ids = [
        record["id"]
        for record in records
        if isinstance(record.get("id"), str) and record["id"]
    ]
    carrier_ids = {
        record["id"]
        for record in records
        if record.get("retrieval_role_hint") == "carrier_candidate"
        and isinstance(record.get("id"), str)
    }
    eligible = set(record_ids) - carrier_ids
    return ordered_ids or record_ids, records, eligible


def _route_target_candidates(
    judge: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    *,
    eligible_ids: set[str] | None,
) -> list[str]:
    """Return targets belonging to completed unresolved source routes."""

    if not isinstance(state, Mapping):
        return []
    ordinary_missing = set(ordinary_missing_feature_ids(judge))
    routes = state.get("gap_source_routes")
    if not isinstance(routes, Mapping):
        return []
    values: list[str] = []
    for route_id, raw_route in routes.items():
        if not isinstance(raw_route, Mapping):
            continue
        route = dict(raw_route)
        route["route_id"] = route_id
        if not _route_leaves_ordinary_gap(route, state, ordinary_missing):
            continue
        for value in _ids(route.get("target_feature_ids")):
            if value not in ordinary_missing or (eligible_ids is not None and value not in eligible_ids):
                continue
            if value not in values:
                values.append(value)
    return values


def _eligible_follow_up_candidates(
    judge: Mapping[str, Any],
    state: Mapping[str, Any] | None,
    reason: str,
    *,
    ordered_ids: Sequence[str],
    records: Sequence[Mapping[str, Any]],
    eligible_ids: set[str] | None,
) -> list[str]:
    """Compute coordinator target IDs for a required gate."""

    common = common_knowledge_feature_ids(judge)
    ordinary = ordinary_missing_feature_ids(judge)

    def in_scope(value: str) -> bool:
        return value not in common and (eligible_ids is None or value in eligible_ids)

    missing_candidates = [value for value in ordinary if in_scope(value)]
    if reason == "unresolved_retrieval_gap":
        routes = state.get("gap_source_routes") if isinstance(state, Mapping) else None
        if isinstance(routes, Mapping) and routes:
            # A route map is authoritative.  Do not broaden a route-specific
            # gap to unrelated missing features when its own target is not
            # eligible (for example, a carrier candidate).
            return _route_target_candidates(judge, state, eligible_ids=eligible_ids)
        # Older loop summaries have no route target list; retain ordinary
        # Feature IDs for their explicit terminal gap outcome.
        return missing_candidates

    if missing_candidates:
        return missing_candidates
    if reason == "no_usable_comparison":
        # A no-document Judge may not have copied missing_features.  Use
        # stable semantic claim features as the coordinator's target scope.
        semantic = [
            record["id"]
            for record in records
            if isinstance(record.get("id"), str)
            and in_scope(record["id"])
        ]
        essential = [
            record["id"]
            for record in records
            if isinstance(record.get("id"), str)
            and record.get("is_essential") is True
            and in_scope(record["id"])
        ]
        if essential:
            return essential
        if semantic:
            return semantic
        return [value for value in ordered_ids if in_scope(value)]
    return []


def derive_follow_up_search_gate(
    judge: Mapping[str, Any],
    compares: Sequence[Mapping[str, Any]] = (),
    state: Mapping[str, Any] | None = None,
    *,
    feature_records: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derive the fixed ``required``/``reason`` gate from authoritative data."""

    if not isinstance(judge, Mapping):
        return {"required": False, "reason": "no_follow_up_needed"}
    provisional = (
        judge.get("legal_conclusion_ready") is False
        or judge.get("conclusion_status") in PROVISIONAL_STATUSES
        or judge.get("claims_allowable") is None
    )
    if (
        not provisional
        and judge.get("claims_allowable") is False
        and judge.get("rejection_type") in {"novelty", "inventive_step"}
    ):
        return {"required": False, "reason": "case_level_final_rejection"}

    request = judge.get("evidence_search_request")
    request_needed = isinstance(request, Mapping) and request.get("needed") is True
    ordinary_missing = ordinary_missing_feature_ids(judge)
    if (request_needed or common_knowledge_feature_ids(judge)) and not ordinary_missing:
        return {"required": False, "reason": "common_knowledge_only"}

    usable = usable_comparison_ids(judge, compares)
    reason = "no_usable_comparison" if not usable else None
    if reason is None and _has_unresolved_retrieval_gap(judge, state):
        reason = "unresolved_retrieval_gap"
    if reason is not None:
        if feature_records is not None:
            _ordered, records, eligible_ids = _feature_scope((), feature_records)
            candidates = _eligible_follow_up_candidates(
                judge,
                state,
                reason,
                ordered_ids=_ordered,
                records=records,
                eligible_ids=eligible_ids,
            )
            if not candidates:
                return {"required": False, "reason": "no_follow_up_needed"}
        return {"required": True, "reason": reason}
    return {"required": False, "reason": "no_follow_up_needed"}


def derive_follow_up_target_features(
    judge: Mapping[str, Any],
    feature_ids: Iterable[str] = (),
    state: Mapping[str, Any] | None = None,
    compares: Sequence[Mapping[str, Any]] = (),
    feature_records: Iterable[Mapping[str, Any]] = (),
) -> list[str]:
    """Return stable ordinary F IDs the coordinator may target in suggestions."""

    ordered_ids, records, eligible_ids = _feature_scope(feature_ids, feature_records)
    gate = derive_follow_up_search_gate(
        judge,
        compares,
        state,
        feature_records=records if records else None,
    )
    if gate["required"] is not True:
        return []
    return _eligible_follow_up_candidates(
        judge,
        state,
        str(gate["reason"]),
        ordered_ids=ordered_ids,
        records=records,
        eligible_ids=eligible_ids,
    )


def _copy_suggestion(item: Mapping[str, Any], canonical_zh: str, canonical_en: str) -> dict[str, Any]:
    return {
        "target_features": list(item.get("target_features", [])),
        "search_purpose": item.get("search_purpose"),
        "query_zh": canonical_zh,
        "query_en": canonical_en,
    }


def normalize_and_validate_follow_up_search(
    value: object,
    *,
    expected_gate: Mapping[str, Any] | None = None,
    expected_targets: Iterable[str] = (),
    selected_feature_ids: Iterable[str] = (),
    label: str = "follow_up_search",
) -> dict[str, Any]:
    """Validate supplied suggestions and return a canonical copy.

    Suggestions are coordinator-authored.  This function checks their shape,
    authoritative F IDs, one-item-per-purpose rule, and both language
    expressions, but never creates missing suggestions.
    """

    if not isinstance(value, Mapping):
        raise SearchExpressionError(f"{label} must be an object")
    if set(value) != {"required", "reason", "suggestions"}:
        raise SearchExpressionError(f"{label} must contain exactly required, reason, and suggestions")
    required = value.get("required")
    reason = value.get("reason")
    suggestions = value.get("suggestions")
    if type(required) is not bool:
        raise SearchExpressionError(f"{label}.required must be boolean")
    if not isinstance(reason, str) or reason not in FOLLOW_UP_REASONS:
        raise SearchExpressionError(f"{label}.reason is invalid")
    if expected_gate is not None:
        if required is not expected_gate.get("required") or reason != expected_gate.get("reason"):
            raise SearchExpressionError(f"{label} disagrees with the recomputed gate")
    if not isinstance(suggestions, list):
        raise SearchExpressionError(f"{label}.suggestions must be an array")
    if not required and suggestions:
        raise SearchExpressionError(f"{label}.suggestions must be empty when required=false")
    if required and not suggestions:
        raise SearchExpressionError(f"{label}.suggestions is required when required=true")

    selected = {item for item in selected_feature_ids if isinstance(item, str) and item}
    expected = {item for item in expected_targets if isinstance(item, str) and item}
    if required and not expected:
        raise SearchExpressionError(
            f"{label}.suggestions cannot be validated without a recomputed target Feature set"
        )
    seen_purposes: set[str] = set()
    union_targets: set[str] = set()
    normalized: list[dict[str, Any]] = []
    suggestion_keys = {"target_features", "search_purpose", "query_zh", "query_en"}
    for index, item in enumerate(suggestions):
        item_label = f"{label}.suggestions[{index}]"
        if not isinstance(item, Mapping) or set(item) != suggestion_keys:
            raise SearchExpressionError(f"{item_label} must contain exactly target_features, search_purpose, query_zh, query_en")
        targets = item.get("target_features")
        purpose = item.get("search_purpose")
        query_zh = item.get("query_zh")
        query_en = item.get("query_en")
        if not isinstance(targets, list) or not targets or any(not isinstance(target, str) or not target for target in targets):
            raise SearchExpressionError(f"{item_label}.target_features must be a non-empty string array")
        if len(targets) != len(set(targets)):
            raise SearchExpressionError(f"{item_label}.target_features must be unique")
        if selected and not set(targets) <= selected:
            raise SearchExpressionError(f"{item_label}.target_features contains an unselected Feature ID")
        if expected and not set(targets) <= expected:
            raise SearchExpressionError(f"{item_label}.target_features contains an F outside the recomputed gap")
        if not isinstance(purpose, str) or not purpose.strip() or purpose in seen_purposes:
            raise SearchExpressionError(f"{item_label}.search_purpose must be non-empty and unique")
        if not isinstance(query_zh, str) or not query_zh.strip() or not isinstance(query_en, str) or not query_en.strip():
            raise SearchExpressionError(f"{item_label} queries must be non-empty strings")
        try:
            canonical_zh = validate_search_expression(query_zh, "zh")
            canonical_en = validate_search_expression(query_en, "en")
        except SearchExpressionError as exc:
            raise SearchExpressionError(f"{item_label} expression is invalid: {exc}") from exc
        seen_purposes.add(purpose)
        union_targets.update(targets)
        normalized.append(_copy_suggestion(item, canonical_zh, canonical_en))
    if required and union_targets != expected:
        raise SearchExpressionError(f"{label}.suggestions must cover every recomputed ordinary target Feature")
    return {"required": required, "reason": reason, "suggestions": normalized}


def validate_follow_up_search(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Compatibility alias for callers that prefer a shorter validator name."""

    return normalize_and_validate_follow_up_search(*args, **kwargs)
