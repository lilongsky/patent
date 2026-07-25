#!/usr/bin/env python3
"""Convert patent review report.json files into readable Markdown."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any


STRICT_REPORT_VERSION = 2
CORRESPONDENCE_CONTRACT_VERSION = 1
COVERAGE_STATUSES = {"direct", "partial", "missing", "equivalent"}
CONTENT_TYPES = {"direct_quote", "faithful_summary"}
UNIT_ROLES = {"technical_feature", "technical_relation", "technical_effect", "preamble"}
UNIT_DISCLOSURE_STATUSES = {"fully_disclosed", "partially_disclosed", "not_disclosed"}
FAMILY_RELATIONSHIP_TYPES = {
    "dependent",
    "method_to_apparatus",
    "processor_executes_method",
    "vehicle_carries_method",
    "storage_medium_stores_method",
}
COMMON_KNOWLEDGE_SOURCES = {
    "textbook",
    "manual",
    "standard",
    "technical_dictionary",
    "independent_evidence",
}
TRANSITION_TEMPLATES = {
    "standard_five_part": "以下按五段式结构列明经校验的对应事实。",
    "family_reuse_with_extras": "以下引用已确认的同族对应，并单列本权利要求的新增限定。",
    "independent_claim_analysis": "以下独立列明本权利要求的对应事实。",
}


TITLE_MAP = {
    "a_comparison_summary": "A组比对摘要",
    "a_feature_comparison": "A组特征比对",
    "a_group_summary": "A组摘要",
    "allowable": "是否建议授权",
    "applicant": "申请人",
    "applicant_type": "申请人类型",
    "application_date": "申请日",
    "b_final_judgment": "B组最终判断",
    "b_group_summary": "B组终审摘要",
    "b_judgment_corrected": "B组修正判断",
    "c_group_summary": "C组检索摘要",
    "c_search_strategy": "C组检索策略",
    "c_search_summary": "C组检索摘要",
    "cd_loop_count": "C-D循环次数",
    "cd_loop_statistics": "C-D循环统计",
    "claim_1_decomposition": "权利要求1拆解",
    "claim_analysis": "权利要求分析",
    "claim_by_claim_conclusion": "逐项权利要求结论",
    "claims_analysis": "权利要求分析",
    "claims_allowable": "权利要求是否可授权",
    "closest_prior_art": "最接近现有技术",
    "closest_prior_art_id": "最接近现有技术",
    "common_knowledge": "公知常识",
    "confidence": "置信度",
    "critical_analysis": "关键分析",
    "d_group_summary": "D组筛选摘要",
    "d_screening_results": "D组筛选结果",
    "d_screening_summary": "D组筛选摘要",
    "d1_analysis": "D1分析",
    "e_decomposition_summary": "E组拆解摘要",
    "e_group_summary": "E组摘要",
    "e_result_summary": "E组结果摘要",
    "examination_conclusion": "审查结论",
    "examination_date": "审查日期",
    "f_group_summary": "F组摘要",
    "failed_paper_fulltexts": "论文全文获取失败清单",
    "filing_date": "申请日",
    "final_conclusion": "最终结论",
    "final_recommendation": "最终建议",
    "formula_count": "公式数量",
    "inventive_step": "创造性",
    "inventive_step_conclusion": "创造性结论",
    "inventive_step_reasoning": "创造性论证",
    "ipc_classifications": "IPC分类",
    "ipc_classification_suggestion": "IPC分类建议",
    "key_differences": "关键区别",
    "key_finding": "关键发现",
    "limitations": "局限性",
    "matched_features": "匹配特征",
    "missing_features": "缺失特征",
    "novelty": "新颖性",
    "novelty_conclusion": "新颖性结论",
    "paper_search_results": "论文检索结果",
    "patent_date": "专利日期",
    "patent_title": "专利名称",
    "publication_number": "公开号",
    "re_examination": "复审查",
    "re_examination_reason": "复审查原因",
    "rejection_type": "驳回类型",
    "reasoning": "理由",
    "report_date": "报告日期",
    "report_metadata": "报告元数据",
    "review_status": "审查状态",
    "rigorous_inventive_step_analysis": "严格创造性分析",
    "risk_assessment": "风险评估",
    "risk": "风险",
    "risk_mitigation": "风险应对",
    "search_exhaustion": "检索穷尽性",
    "task_id": "任务编号",
    "summary": "摘要",
    "supporting_docs": "支持文献",
    "technical_problem": "技术问题",
    "technical_problem_en": "技术问题（英文）",
    "total_rounds": "总轮次",
    "unexpected_technical_effect": "预料不到的技术效果",
    "unmatched_features": "未匹配特征",
    "workflow_efficiency": "流程效率",
    "workflow_summary": "流程摘要",
}

TOP_ORDER = [
    "final_conclusion",
    "examination_conclusion",
    "final_recommendation",
    "b_judgment_corrected",
    "b_final_judgment",
    "b_group_summary",
    "e_decomposition_summary",
    "e_group_summary",
    "c_search_summary",
    "c_group_summary",
    "c_search_strategy",
    "d_screening_summary",
    "d_group_summary",
    "d_screening_results",
    "a_comparison_summary",
    "a_group_summary",
    "a_feature_comparison",
    "claims_analysis",
    "claim_analysis",
    "claim_by_claim_conclusion",
    "claim_1_decomposition",
    "rigorous_inventive_step_analysis",
    "inventive_step_reasoning",
    "novelty_assessment",
    "risk_mitigation",
    "paper_search_results",
    "search_exhaustion",
    "workflow_summary",
    "cd_loop_statistics",
    "workflow_efficiency",
    "limitations",
]

META_KEYS = [
    "task_id",
    "publication_number",
    "patent_title",
    "applicant",
    "application_date",
    "filing_date",
    "patent_date",
    "examination_date",
    "report_date",
    "review_status",
]


def first_present(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, "", [], {}):
            return data[key]
    return None


def nested_first(data: dict[str, Any], paths: list[tuple[str, ...]]) -> Any:
    for path in paths:
        current: Any = data
        for key in path:
            if not isinstance(current, dict) or key not in current:
                current = None
                break
            current = current[key]
        if current not in (None, "", [], {}):
            return current
    return None


def claims_by_number(task_info: dict[str, Any]) -> dict[int, dict[str, Any]]:
    claims: dict[int, dict[str, Any]] = {}
    for claim in task_info.get("claims", []):
        if isinstance(claim, dict) and isinstance(claim.get("claim_number"), int):
            claims[claim["claim_number"]] = claim
    return claims


def validate_ordered_parts(parts: object, claim_text: str, label: str, errors: list[str]) -> None:
    if not isinstance(parts, list) or not parts:
        errors.append(f"{label}: claim_excerpt_parts must be a non-empty array")
        return
    offset = 0
    for part in parts:
        if not isinstance(part, str) or not part:
            errors.append(f"{label}: claim excerpt must be a non-empty string")
            continue
        position = claim_text.find(part, offset)
        if position < 0:
            if part in claim_text:
                errors.append(f"{label}: claim excerpt parts are out of source-claim order")
            else:
                errors.append(f"{label}: claim excerpt is not verbatim source-claim text: {part!r}")
            continue
        offset = position + len(part)


def validate_claim_units(
    feature_result: dict[str, Any],
    task_info: dict[str, Any],
    label: str = "feature result",
) -> list[str]:
    errors: list[str] = []
    claims = claims_by_number(task_info)
    units = feature_result.get("claim_units")
    if not isinstance(units, list) or not units:
        return [f"{label}: claim_units must be a non-empty array"]
    seen_ids: set[str] = set()
    seen_claims: set[int] = set()
    last_sequence: dict[int, int] = {}
    last_end: dict[int, int] = {}
    for index, unit in enumerate(units):
        unit_label = f"{label}: claim_units[{index}]"
        if not isinstance(unit, dict):
            errors.append(f"{unit_label} must be an object")
            continue
        claim_number = unit.get("claim_number")
        claim = claims.get(claim_number)
        if claim is None:
            errors.append(f"{unit_label}: unknown claim_number {claim_number!r}")
            continue
        seen_claims.add(claim_number)
        unit_id = unit.get("unit_id")
        if not isinstance(unit_id, str) or not unit_id or unit_id in seen_ids:
            errors.append(f"{unit_label}: unit_id must be non-empty and unique")
        else:
            seen_ids.add(unit_id)
        sequence = unit.get("sequence")
        expected_sequence = last_sequence.get(claim_number, 0) + 1
        if not isinstance(sequence, int) or sequence != expected_sequence:
            errors.append(f"{unit_label}: sequence must be contiguous within claim {claim_number}")
        elif isinstance(claim_number, int):
            last_sequence[claim_number] = sequence
        text_exact = unit.get("exact_text")
        claim_text = claim.get("text")
        start = unit.get("start_char")
        end = unit.get("end_char")
        expected_start = last_end.get(claim_number, 0)
        if (
            not isinstance(text_exact, str)
            or not text_exact
            or not isinstance(claim_text, str)
            or not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
        ):
            errors.append(f"{unit_label}: exact_text/start_char/end_char are required")
        elif start != expected_start:
            errors.append(
                f"{unit_label}: claim units must cover claim {claim_number} without gaps or overlaps; "
                f"expected start_char {expected_start}, got {start}"
            )
        elif end <= start or end > len(claim_text):
            errors.append(f"{unit_label}: invalid claim-unit character range")
        elif text_exact != claim_text[start:end]:
            errors.append(f"{unit_label}: exact_text differs from claim[start_char:end_char]")
        else:
            last_end[claim_number] = end
        if unit.get("source_claim_type") != claim.get("type"):
            errors.append(f"{unit_label}: source_claim_type differs from task_info.json")
        if unit.get("unit_role") not in UNIT_ROLES:
            errors.append(f"{unit_label}: invalid unit_role")
        parents = unit.get("parent_claim_numbers")
        if not isinstance(parents, list) or any(not isinstance(value, int) for value in parents):
            errors.append(f"{unit_label}: parent_claim_numbers must be an integer array")
    for claim_number in sorted(set(claims) - seen_claims):
        errors.append(f"{label}: claim {claim_number} has no claim_units")
    for claim_number in sorted(seen_claims):
        claim_text = claims[claim_number].get("text")
        if isinstance(claim_text, str) and last_end.get(claim_number, 0) != len(claim_text):
            errors.append(
                f"{label}: claim {claim_number} claim_units do not cover the complete claim text"
            )
    return errors


def validate_claim_families(
    feature_result: dict[str, Any],
    task_info: dict[str, Any],
    label: str = "feature result",
) -> list[str]:
    errors: list[str] = []
    claims = claims_by_number(task_info)
    units = _unit_index(feature_result)
    families = feature_result.get("claim_families")
    if not isinstance(families, list):
        return [f"{label}: claim_families must be an array"]
    seen_ids: set[str] = set()
    for index, family in enumerate(families):
        family_label = f"{label}: claim_families[{index}]"
        if not isinstance(family, dict):
            errors.append(f"{family_label}: family must be an object")
            continue
        family_id = family.get("family_id")
        if not isinstance(family_id, str) or not family_id or family_id in seen_ids:
            errors.append(f"{family_label}: family_id must be non-empty and unique")
        else:
            seen_ids.add(family_id)
        primary = family.get("primary_claim_number")
        member = family.get("member_claim_number")
        if primary not in claims or member not in claims or primary == member:
            errors.append(f"{family_label}: primary/member claim numbers are invalid")
        if family.get("relationship_type") not in FAMILY_RELATIONSHIP_TYPES:
            errors.append(f"{family_label}: invalid relationship_type")
        mappings = family.get("unit_mappings")
        if not isinstance(mappings, list) or not mappings:
            errors.append(f"{family_label}: unit_mappings must be non-empty")
            mappings = []
        mapping_ids: set[str] = set()
        mapped_member_ids: set[str] = set()
        for mapping_index, mapping in enumerate(mappings):
            mapping_label = f"{family_label}.unit_mappings[{mapping_index}]"
            if not isinstance(mapping, dict):
                errors.append(f"{mapping_label}: mapping must be an object")
                continue
            mapping_id = mapping.get("mapping_id")
            if (
                not isinstance(mapping_id, str)
                or not mapping_id
                or mapping_id in mapping_ids
            ):
                errors.append(f"{mapping_label}: mapping_id is required")
            else:
                mapping_ids.add(mapping_id)
            primary_unit_id = mapping.get("primary_unit_id")
            member_unit_id = mapping.get("member_unit_id")
            primary_unit = units.get(primary_unit_id) if isinstance(primary_unit_id, str) else None
            member_unit = units.get(member_unit_id) if isinstance(member_unit_id, str) else None
            if not primary_unit or primary_unit.get("claim_number") != primary:
                errors.append(f"{mapping_label}: primary_unit_id is invalid")
            if not member_unit or member_unit.get("claim_number") != member:
                errors.append(f"{mapping_label}: member_unit_id is invalid")
            elif member_unit_id in mapped_member_ids:
                errors.append(f"{mapping_label}: member_unit_id may be mapped only once")
            else:
                mapped_member_ids.add(member_unit_id)
            if mapping.get("relationship") != "same_substantive_limitation":
                errors.append(f"{mapping_label}: unsupported mapping relationship")
        extras = family.get("member_extra_unit_ids")
        if not isinstance(extras, list):
            errors.append(f"{family_label}: member_extra_unit_ids must be an array")
            extras = []
        else:
            if any(not isinstance(unit_id, str) for unit_id in extras):
                errors.append(f"{family_label}: member_extra_unit_ids must contain strings")
                extras = [unit_id for unit_id in extras if isinstance(unit_id, str)]
            if len(extras) != len(set(extras)):
                errors.append(f"{family_label}: member_extra_unit_ids must not contain duplicates")
            if any(
                unit_id not in units or units[unit_id].get("claim_number") != member
                for unit_id in extras
            ):
                errors.append(f"{family_label}: member_extra_unit_ids must belong to the member claim")
        extra_ids = set(extras)
        if mapped_member_ids & extra_ids:
            errors.append(f"{family_label}: mapped member units and member extras must be disjoint")
        member_unit_ids = {
            unit_id
            for unit_id, unit_value in units.items()
            if unit_value.get("claim_number") == member
        }
        if mapped_member_ids | extra_ids != member_unit_ids:
            errors.append(
                f"{family_label}: mapped member units and member extras must cover every member unit exactly once"
            )
        if not isinstance(family.get("needs_independent_comparison"), bool):
            errors.append(f"{family_label}: needs_independent_comparison must be boolean")
    return errors


def _unit_index(feature_result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(feature_result, dict):
        return {}
    return {
        unit["unit_id"]: unit
        for unit in feature_result.get("claim_units", [])
        if isinstance(unit, dict) and isinstance(unit.get("unit_id"), str)
    }


def _locatable_quote(quote: str, fulltext: str) -> bool:
    if quote in fulltext:
        return True
    collapse = lambda value: re.sub(r"\s+", " ", value).strip()
    return collapse(quote) in collapse(fulltext)


def _claim_order(values: list[str], claim_text: str) -> list[str]:
    return sorted(values, key=lambda value: claim_text.find(value))


def validate_text_partition(
    disclosed: object,
    undisclosed: object,
    source_text: str,
    label: str,
    errors: list[str],
) -> None:
    if not isinstance(disclosed, list) or not isinstance(undisclosed, list):
        errors.append(f"{label}: partial text parts must be arrays")
        return
    invalid_part = False
    for part in [*disclosed, *undisclosed]:
        if not isinstance(part, str) or not part:
            errors.append(f"{label}: partial text part must be non-empty")
            invalid_part = True
        elif part not in source_text:
            errors.append(f"{label}: partial text part is not verbatim source text")
            invalid_part = True
    if invalid_part:
        return

    memo: set[tuple[int, int, int]] = set()

    def restores(cursor: int, disclosed_index: int, undisclosed_index: int) -> bool:
        state = (cursor, disclosed_index, undisclosed_index)
        if state in memo:
            return False
        if (
            cursor == len(source_text)
            and disclosed_index == len(disclosed)
            and undisclosed_index == len(undisclosed)
        ):
            return True
        memo.add(state)
        if disclosed_index < len(disclosed):
            part = disclosed[disclosed_index]
            if source_text.startswith(part, cursor) and restores(
                cursor + len(part), disclosed_index + 1, undisclosed_index
            ):
                return True
        if undisclosed_index < len(undisclosed):
            part = undisclosed[undisclosed_index]
            if source_text.startswith(part, cursor) and restores(
                cursor + len(part), disclosed_index, undisclosed_index + 1
            ):
                return True
        return False

    if not restores(0, 0, 0):
        errors.append(f"{label}: disclosed and undisclosed text must restore the complete source span")


def _claim_units_for(
    feature_result: dict[str, Any] | None, claim_number: int
) -> list[dict[str, Any]]:
    if not isinstance(feature_result, dict):
        return []
    return sorted(
        (
            unit
            for unit in feature_result.get("claim_units", [])
            if isinstance(unit, dict) and unit.get("claim_number") == claim_number
        ),
        key=lambda unit: unit.get("start_char", -1),
    )


def _validate_span(
    span: object,
    claim_text: str,
    unit: dict[str, Any],
    label: str,
    errors: list[str],
) -> tuple[int, int, str, str] | None:
    if not isinstance(span, dict):
        errors.append(f"{label}: span must be an object")
        return None
    span_id = span.get("span_id")
    start = span.get("start_char")
    end = span.get("end_char")
    text = span.get("exact_text")
    if (
        not isinstance(span_id, str)
        or not span_id
        or not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or not isinstance(text, str)
        or not text
    ):
        errors.append(f"{label}: span_id/start_char/end_char/exact_text are required")
        return None
    if start < unit.get("start_char", -1) or end > unit.get("end_char", -1) or end <= start:
        errors.append(f"{label}: span range must stay inside its claim unit")
        return None
    if text != claim_text[start:end]:
        errors.append(f"{label}: exact_text differs from claim[start_char:end_char]")
        return None
    return start, end, text, span_id


def validate_d1_unit_ledger(
    ledger: object,
    claim_text: str,
    claim_units: list[dict[str, Any]],
    label: str,
) -> tuple[list[str], dict[str, dict[str, Any]], list[str]]:
    """Validate one exhaustive D1 status per claim unit and return missing texts."""
    errors: list[str] = []
    if not isinstance(ledger, list):
        return [], {}, [f"{label}: d1_unit_ledger must be an array"]
    units_by_id = {unit.get("unit_id"): unit for unit in claim_units}
    seen_units: set[str] = set()
    seen_spans: set[str] = set()
    span_index: dict[str, dict[str, Any]] = {}
    missing: list[tuple[int, str]] = []
    for index, entry in enumerate(ledger):
        entry_label = f"{label}[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{entry_label}: ledger entry must be an object")
            continue
        unit_id = entry.get("unit_id")
        unit = units_by_id.get(unit_id)
        if unit is None:
            errors.append(f"{entry_label}: unknown unit_id {unit_id!r}")
            continue
        if unit_id in seen_units:
            errors.append(f"{entry_label}: duplicate D1 status for unit {unit_id!r}")
            continue
        seen_units.add(unit_id)
        status = entry.get("status")
        if status not in UNIT_DISCLOSURE_STATUSES:
            errors.append(f"{entry_label}: invalid D1 unit status")
        parsed: list[tuple[int, int, str, str, str]] = []
        for field, kind in (("disclosed_spans", "disclosed"), ("undisclosed_spans", "undisclosed")):
            spans = entry.get(field)
            if not isinstance(spans, list):
                errors.append(f"{entry_label}: {field} must be an array")
                continue
            for span_index_in_entry, span in enumerate(spans):
                parsed_span = _validate_span(
                    span,
                    claim_text,
                    unit,
                    f"{entry_label}.{field}[{span_index_in_entry}]",
                    errors,
                )
                if parsed_span is None:
                    continue
                start, end, text, span_id = parsed_span
                if span_id in seen_spans:
                    errors.append(f"{entry_label}: duplicate span_id {span_id!r}")
                seen_spans.add(span_id)
                span_index[span_id] = {
                    "span_id": span_id,
                    "unit_id": unit_id,
                    "start_char": start,
                    "end_char": end,
                    "exact_text": text,
                    "kind": kind,
                }
                parsed.append((start, end, text, span_id, kind))
                if kind == "undisclosed":
                    missing.append((start, text))
        parsed.sort(key=lambda value: value[0])
        cursor = unit.get("start_char")
        for start, end, _text, _span_id, _kind in parsed:
            if start != cursor:
                errors.append(f"{entry_label}: disclosed and undisclosed spans must exactly partition the unit")
                break
            cursor = end
        if cursor != unit.get("end_char"):
            errors.append(f"{entry_label}: disclosed and undisclosed spans do not restore the full unit")
        kinds = [value[4] for value in parsed]
        if status == "fully_disclosed" and (not kinds or set(kinds) != {"disclosed"}):
            errors.append(f"{entry_label}: fully_disclosed requires only disclosed spans")
        if status == "not_disclosed" and (not kinds or set(kinds) != {"undisclosed"}):
            errors.append(f"{entry_label}: not_disclosed requires only undisclosed spans")
        if status == "partially_disclosed" and set(kinds) != {"disclosed", "undisclosed"}:
            errors.append(f"{entry_label}: partially_disclosed requires both span kinds")
    missing_units = sorted(set(units_by_id) - seen_units)
    if missing_units:
        errors.append(f"{label}: missing D1 unit statuses for {missing_units}")
    return [text for _start, text in sorted(missing)], span_index, errors


def validate_disclosure(
    disclosure: object,
    claim_text: str,
    label: str,
    errors: list[str],
    *,
    expected_basis: str,
    fulltext: str | None,
    units: dict[str, dict[str, Any]],
    spans: dict[str, dict[str, Any]] | None = None,
) -> None:
    if not isinstance(disclosure, dict):
        errors.append(f"{label}: disclosure must be an object")
        return
    status = disclosure.get("coverage_status")
    if status not in COVERAGE_STATUSES:
        errors.append(f"{label}: invalid coverage_status")
    parts = disclosure.get("claim_excerpt_parts")
    validate_ordered_parts(parts, claim_text, label, errors)
    excluded = disclosure.get("excluded_limitations", [])
    if not isinstance(excluded, list):
        errors.append(f"{label}: excluded_limitations must be an array")
        excluded = []
    elif excluded:
        validate_ordered_parts(excluded, claim_text, f"{label}.excluded_limitations", errors)
    for limitation in excluded:
        if isinstance(limitation, str) and any(
            isinstance(part, str) and limitation in part for part in parts if isinstance(parts, list)
        ):
            errors.append(f"{label}: excluded limitation remains in claim_excerpt_parts: {limitation!r}")
    if status == "partial" and not excluded:
        errors.append(f"{label}: partial coverage requires excluded_limitations")
    if excluded and status != "partial":
        errors.append(f"{label}: excluded_limitations require partial coverage")

    basis = disclosure.get("basis_type")
    if basis != expected_basis:
        errors.append(f"{label}: basis_type must be {expected_basis!r}, not {basis!r}")
    unit_ids = disclosure.get("claim_unit_ids")
    if not isinstance(unit_ids, list) or not unit_ids:
        errors.append(f"{label}: claim_unit_ids must be a non-empty array")
    else:
        referenced = [units.get(unit_id) for unit_id in unit_ids]
        if units and any(unit is None for unit in referenced):
            errors.append(f"{label}: claim_unit_ids reference unknown claim units")
        if units and isinstance(parts, list):
            unit_texts = [unit.get("exact_text", "") for unit in referenced if unit]
            for part in parts:
                if isinstance(part, str) and not any(part in unit_text for unit_text in unit_texts):
                    errors.append(f"{label}: claim excerpt is outside referenced claim units")
    if spans is not None:
        span_ids = disclosure.get("claim_span_ids")
        if not isinstance(span_ids, list) or not span_ids:
            errors.append(f"{label}: claim_span_ids must be a non-empty array")
        else:
            referenced_spans = [spans.get(span_id) for span_id in span_ids]
            if any(span is None for span in referenced_spans):
                errors.append(f"{label}: claim_span_ids reference unknown D1 ledger spans")
            expected_parts = [
                span["exact_text"] for span in referenced_spans if isinstance(span, dict)
            ]
            if parts != expected_parts:
                errors.append(f"{label}: claim_excerpt_parts must exactly copy claim_span_ids")
            status_kind = "undisclosed" if status == "equivalent" else "disclosed"
            if any(
                isinstance(span, dict) and span.get("kind") != status_kind
                for span in referenced_spans
            ):
                errors.append(f"{label}: claim_span_ids do not match the disclosure status")

    if status == "missing":
        return
    evidence_id = disclosure.get("evidence_id")
    if not isinstance(evidence_id, str) or not evidence_id:
        errors.append(f"{label}: evidence_id is required")
    content = disclosure.get("prior_art_content")
    content_type = disclosure.get("content_type")
    location = disclosure.get("disclosure_location")
    if not isinstance(content, str) or not content:
        errors.append(f"{label}: disclosed item requires prior_art_content")
    if content_type not in CONTENT_TYPES:
        errors.append(f"{label}: content_type must be direct_quote or faithful_summary")
    if not isinstance(location, str) or not location:
        errors.append(f"{label}: disclosed item requires disclosure_location")
    if content_type == "direct_quote" and isinstance(content, str):
        if fulltext is None:
            errors.append(f"{label}: direct_quote lacks selected fulltext")
        elif not _locatable_quote(content, fulltext):
            errors.append(f"{label}: direct_quote is not locatable in selected fulltext")


def _expected_missing(disclosures: list[dict[str, Any]], claim_text: str) -> list[str]:
    missing: list[str] = []
    for disclosure in disclosures:
        status = disclosure.get("coverage_status")
        if status in {"missing", "equivalent"}:
            missing.extend(disclosure.get("claim_excerpt_parts", []))
        missing.extend(disclosure.get("excluded_limitations", []))
    return _claim_order(list(dict.fromkeys(missing)), claim_text)


def validate_compare_result(
    result: dict[str, Any],
    task_info: dict[str, Any],
    fulltext: str | None,
    feature_result: dict[str, Any] | None = None,
    label: str = "compare result",
) -> list[str]:
    errors: list[str] = []
    if result.get("claim_correspondence_contract_version") != CORRESPONDENCE_CONTRACT_VERSION:
        errors.append(f"{label}: claim_correspondence_contract_version 1 required")
    claims = claims_by_number(task_info)
    units = _unit_index(feature_result)
    correspondence = result.get("claim_correspondence")
    if not isinstance(correspondence, list) or not correspondence:
        return [*errors, f"{label}: claim_correspondence must be a non-empty array"]
    seen_claim_numbers: set[int] = set()
    for index, item in enumerate(correspondence):
        item_label = f"{label}: claim_correspondence[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{item_label} must be an object")
            continue
        claim_number = item.get("claim_number")
        if isinstance(claim_number, int):
            if claim_number in seen_claim_numbers:
                errors.append(f"{item_label}: duplicate claim_number {claim_number}")
            seen_claim_numbers.add(claim_number)
        claim = claims.get(claim_number)
        if claim is None:
            errors.append(f"{item_label}: unknown claim_number")
            continue
        claim_text = claim.get("text")
        if item.get("claim_text_exact") != claim_text:
            errors.append(f"{item_label}: claim_text_exact differs from task_info.json")
        expected_missing, span_index, ledger_errors = validate_d1_unit_ledger(
            item.get("unit_coverage"),
            claim_text,
            _claim_units_for(feature_result, item.get("claim_number")),
            f"{item_label}.unit_coverage",
        )
        errors.extend(ledger_errors)
        disclosures = item.get("disclosures")
        if not isinstance(disclosures, list):
            errors.append(f"{item_label}: disclosures must be an array")
            disclosures = []
        for disclosure_index, disclosure in enumerate(disclosures):
            validate_disclosure(
                disclosure,
                claim_text,
                f"{item_label}.disclosures[{disclosure_index}]",
                errors,
                expected_basis="single_document",
                fulltext=fulltext,
                units=units,
                spans=span_index,
            )
        missing = item.get("missing_claim_parts")
        if not isinstance(missing, list):
            errors.append(f"{item_label}: missing_claim_parts must be an array")
        else:
            validate_ordered_parts(missing, claim_text, f"{item_label}.missing_claim_parts", errors) if missing else None
            if missing != expected_missing:
                errors.append(f"{item_label}: missing_claim_parts must be derived from unit_coverage")
    if seen_claim_numbers != set(claims):
        errors.append(f"{label}: claim_correspondence must cover every claim exactly once")
    proposals = {
        family.get("family_id"): family
        for family in (feature_result or {}).get("claim_families", [])
        if isinstance(family, dict)
    }
    assessments = result.get("family_reuse_assessments")
    if not isinstance(assessments, list):
        errors.append(f"{label}: family_reuse_assessments must be an array")
    else:
        seen_families: set[str] = set()
        for index, assessment in enumerate(assessments):
            assessment_label = f"{label}: family_reuse_assessments[{index}]"
            if not isinstance(assessment, dict):
                errors.append(f"{assessment_label}: assessment must be an object")
                continue
            family_id = assessment.get("family_id")
            proposal = proposals.get(family_id)
            if proposal is None or family_id in seen_families:
                errors.append(f"{assessment_label}: family_id is unknown or duplicated")
                continue
            seen_families.add(family_id)
            if assessment.get("status") not in {"confirmed", "rejected"}:
                errors.append(f"{assessment_label}: status must be confirmed or rejected")
            mapping_ids = {
                mapping.get("mapping_id")
                for mapping in proposal.get("unit_mappings", [])
                if isinstance(mapping, dict)
            }
            reusable = assessment.get("reusable_mapping_ids")
            if (
                not isinstance(reusable, list)
                or any(not isinstance(value, str) for value in reusable)
                or len(reusable) != len(set(reusable))
                or not set(reusable).issubset(mapping_ids)
            ):
                errors.append(f"{assessment_label}: reusable_mapping_ids exceed the feature proposal")
            if assessment.get("member_extra_unit_ids") != proposal.get("member_extra_unit_ids"):
                errors.append(f"{assessment_label}: member extra units differ from the feature proposal")
        if seen_families != set(proposals):
            errors.append(f"{label}: every claim-family proposal requires one compare assessment")
    return errors


def validate_claim_analysis(
    analysis: object,
    task_info: dict[str, Any],
    fulltexts: dict[str, str],
    feature_result: dict[str, Any] | None,
    label: str,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(analysis, dict):
        return [f"{label}: analysis must be an object"]
    claims = claims_by_number(task_info)
    claim = claims.get(analysis.get("claim_number"))
    if claim is None:
        return [f"{label}: unknown claim_number"]
    claim_text = claim.get("text")
    if analysis.get("claim_text_exact") != claim_text:
        errors.append(f"{label}: claim_text_exact differs from task_info.json")
    units = _unit_index(feature_result)
    claim_units = _claim_units_for(feature_result, analysis.get("claim_number"))
    expected_d1_missing, d1_spans, ledger_errors = validate_d1_unit_ledger(
        analysis.get("d1_unit_ledger"),
        claim_text,
        claim_units,
        f"{label}.d1_unit_ledger",
    )
    errors.extend(ledger_errors)
    d1_doc_id = analysis.get("d1_doc_id")
    d1_disclosures = analysis.get("d1_disclosures")
    if not isinstance(d1_disclosures, list):
        errors.append(f"{label}: d1_disclosures must be an array")
        d1_disclosures = []
    for index, disclosure in enumerate(d1_disclosures):
        validate_disclosure(
            disclosure,
            claim_text,
            f"{label}.d1_disclosures[{index}]",
            errors,
            expected_basis="d1_document",
            fulltext=fulltexts.get(d1_doc_id),
            units=units,
            spans=d1_spans,
        )
    d1_missing = analysis.get("d1_missing_claim_texts")
    if not isinstance(d1_missing, list):
        errors.append(f"{label}: d1_missing_claim_texts must be an array")
        d1_missing = []
    elif d1_missing:
        validate_ordered_parts(d1_missing, claim_text, f"{label}.d1_missing_claim_texts", errors)
    if d1_missing != expected_d1_missing:
        errors.append(f"{label}: d1_missing_claim_texts must be derived from the complete D1 unit ledger")

    referenced_d1_span_ids = {
        span_id
        for disclosure in d1_disclosures
        if isinstance(disclosure, dict)
        and disclosure.get("coverage_status") in {"direct", "partial"}
        for span_id in disclosure.get("claim_span_ids", [])
        if isinstance(span_id, str)
    }
    disclosed_d1_span_ids = {
        span_id for span_id, span in d1_spans.items() if span.get("kind") == "disclosed"
    }
    if referenced_d1_span_ids != disclosed_d1_span_ids:
        errors.append(f"{label}: every disclosed D1 ledger span must have exactly one evidence mapping")
    if len(referenced_d1_span_ids) != sum(
        len(disclosure.get("claim_span_ids", []))
        for disclosure in d1_disclosures
        if isinstance(disclosure, dict)
        and disclosure.get("coverage_status") in {"direct", "partial"}
    ):
        errors.append(f"{label}: a D1 disclosed span may be mapped only once")

    novelty_status = analysis.get("novelty_status")
    if novelty_status not in {"all_directly_disclosed", "not_all_directly_disclosed"}:
        errors.append(f"{label}: invalid novelty_status")
    if novelty_status == "all_directly_disclosed" and (
        not d1_disclosures
        or d1_missing
        or any(item.get("coverage_status") != "direct" for item in d1_disclosures if isinstance(item, dict))
    ):
        errors.append(f"{label}: partial/equivalent/missing D1 coverage cannot be summarized as all directly disclosed")

    d2_doc_id = analysis.get("d2_doc_id")
    d2_review = analysis.get("d2_review_of_d1_gaps")
    if not isinstance(d2_review, list):
        errors.append(f"{label}: d2_review_of_d1_gaps must be an array")
        d2_review = []
    missing_span_ids = [
        span_id
        for span_id, span in sorted(
            d1_spans.items(), key=lambda item: item[1].get("start_char", -1)
        )
        if span.get("kind") == "undisclosed"
    ]
    reviewed: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(d2_review):
        item_label = f"{label}.d2_review_of_d1_gaps[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{item_label}: item must be an object")
            continue
        gap = item.get("claim_text_exact")
        if gap not in d1_missing:
            errors.append(f"{item_label}: D2 may review only a D1 gap")
        gap_span_id = item.get("claim_span_id")
        gap_span = d1_spans.get(gap_span_id) if isinstance(gap_span_id, str) else None
        if not isinstance(gap_span, dict) or gap_span.get("kind") != "undisclosed":
            errors.append(f"{item_label}: claim_span_id must reference a D1 undisclosed ledger span")
        elif gap != gap_span.get("exact_text"):
            errors.append(f"{item_label}: claim_text_exact must exactly copy claim_span_id")
        if gap_span_id in reviewed:
            errors.append(f"{item_label}: duplicate D2 review for D1 gap span")
        if isinstance(gap_span_id, str):
            reviewed[gap_span_id] = item
        disclosure = dict(item)
        disclosure.setdefault("claim_excerpt_parts", [gap] if isinstance(gap, str) else [])
        disclosure.setdefault("excluded_limitations", [])
        if item.get("coverage_status") == "partial" and isinstance(gap, str):
            validate_text_partition(
                disclosure.get("claim_excerpt_parts"),
                disclosure.get("excluded_limitations"),
                gap,
                item_label,
                errors,
            )
        validate_disclosure(
            disclosure,
            claim_text,
            item_label,
            errors,
            expected_basis="d2_document",
            fulltext=fulltexts.get(d2_doc_id),
            units=units,
        )
    if d2_doc_id:
        if set(reviewed) != set(missing_span_ids):
            errors.append(f"{label}: D2 must review every and only D1 missing claim span")
    elif d2_review:
        errors.append(f"{label}: d2_review_of_d1_gaps requires d2_doc_id")

    remaining = analysis.get("remaining_distinguishing_claim_texts")
    if not isinstance(remaining, list):
        errors.append(f"{label}: remaining_distinguishing_claim_texts must be an array")
        remaining = []
    elif remaining:
        validate_ordered_parts(remaining, claim_text, f"{label}.remaining_distinguishing_claim_texts", errors)
    expected_remaining: list[str] = []
    if d2_doc_id:
        for span_id in missing_span_ids:
            review = reviewed.get(span_id, {})
            status = review.get("coverage_status")
            if status == "missing":
                expected_remaining.append(d1_spans[span_id]["exact_text"])
            elif status == "partial":
                excluded = review.get("excluded_limitations")
                if isinstance(excluded, list):
                    expected_remaining.extend(excluded)
    else:
        expected_remaining = list(d1_missing)
    if remaining != expected_remaining:
        errors.append(f"{label}: remaining_distinguishing_claim_texts is inconsistent with D1/D2 coverage")
    combination_status = analysis.get("combination_coverage_status")
    expected_combination = "all_covered" if not remaining else "remaining"
    if combination_status != expected_combination:
        errors.append(f"{label}: combination_coverage_status is inconsistent with remaining distinctions")

    common = analysis.get("common_knowledge_analysis")
    if not isinstance(common, list):
        errors.append(f"{label}: common_knowledge_analysis must be an array")
        common = []
    common_by_text: dict[str, str] = {}
    for index, item in enumerate(common):
        item_label = f"{label}.common_knowledge_analysis[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{item_label}: item must be an object")
            continue
        text = item.get("claim_text_exact")
        if text not in remaining:
            errors.append(f"{item_label}: common knowledge may address only a remaining distinction")
        status = item.get("status")
        if status not in {"established", "insufficient", "not_asserted"}:
            errors.append(f"{item_label}: invalid status")
        common_by_text[text] = status
        sources = item.get("evidence_sources")
        if not isinstance(sources, list):
            errors.append(f"{item_label}: evidence_sources must be an array")
            sources = []
        if status == "established" and not sources:
            errors.append(f"{item_label}: established common knowledge requires evidence sources")
        for source in sources:
            if (
                not isinstance(source, dict)
                or source.get("source_type") not in COMMON_KNOWLEDGE_SOURCES
                or not isinstance(source.get("citation"), str)
                or not source.get("citation")
            ):
                errors.append(f"{item_label}: invalid common-knowledge evidence source")
                continue
            if source.get("source_type") == "independent_evidence":
                if not source.get("doc_id"):
                    errors.append(f"{item_label}: independent evidence requires doc_id")
                if source.get("doc_id") in {d1_doc_id, d2_doc_id}:
                    errors.append(f"{item_label}: D1/D2 cannot be reused as common-knowledge evidence")
    established_for_all = bool(remaining) and all(
        common_by_text.get(text) == "established" for text in remaining
    )
    expected_common_status = "established_for_all" if established_for_all else "insufficient_or_not_asserted"
    if analysis.get("common_knowledge_status") != expected_common_status:
        errors.append(f"{label}: common_knowledge_status is inconsistent with evidence")
    insufficient = any(status == "insufficient" for status in common_by_text.values())
    request = analysis.get("evidence_search_request")
    if insufficient and not (isinstance(request, dict) and request.get("needed") is True):
        errors.append(f"{label}: insufficient common-knowledge evidence requires evidence_search_request")
    rechecks = analysis.get("compare_recheck_requests")
    if not isinstance(rechecks, list):
        errors.append(f"{label}: compare_recheck_requests must be an array")
    else:
        for index, recheck in enumerate(rechecks):
            recheck_label = f"{label}.compare_recheck_requests[{index}]"
            if not isinstance(recheck, dict):
                errors.append(f"{recheck_label}: item must be an object")
                continue
            for field in (
                "compare_result_file",
                "doc_id",
                "unit_id",
                "evidence_id",
                "question",
                "suggested_recheck_scope",
            ):
                if not recheck.get(field):
                    errors.append(f"{recheck_label}: {field} is required")
    return errors


def validate_judge_result(
    result: dict[str, Any],
    task_info: dict[str, Any],
    fulltexts: dict[str, str],
    feature_result: dict[str, Any] | None = None,
    label: str = "judge result",
) -> list[str]:
    errors: list[str] = []
    if result.get("claim_correspondence_contract_version") != CORRESPONDENCE_CONTRACT_VERSION:
        errors.append(f"{label}: claim_correspondence_contract_version 1 required")
    if (
        not isinstance(result.get("judge_packet_file"), str)
        or not result["judge_packet_file"].strip()
        or not isinstance(result.get("judge_packet_sha256"), str)
        or not result["judge_packet_sha256"].strip()
    ):
        errors.append(
            f"{label}: strict judge requires non-empty judge_packet_file and judge_packet_sha256"
        )
    analyses = result.get("claim_correspondence_analysis")
    if not isinstance(analyses, list) or not analyses:
        return [*errors, f"{label}: claim_correspondence_analysis must be a non-empty array"]
    seen: set[int] = set()
    for index, analysis in enumerate(analyses):
        if isinstance(analysis, dict) and isinstance(analysis.get("claim_number"), int):
            if analysis["claim_number"] in seen:
                errors.append(f"{label}: duplicate claim_number {analysis['claim_number']}")
            seen.add(analysis["claim_number"])
        errors.extend(
            validate_claim_analysis(
                analysis,
                task_info,
                fulltexts,
                feature_result,
                f"{label}: claim_correspondence_analysis[{index}]",
            )
        )
    expected_claims = set(claims_by_number(task_info))
    if seen != expected_claims:
        errors.append(f"{label}: claim_correspondence_analysis must cover every claim exactly once")
    analyses_by_claim = {
        analysis.get("claim_number"): analysis
        for analysis in analyses
        if isinstance(analysis, dict) and isinstance(analysis.get("claim_number"), int)
    }
    provenance = result.get("targeted_context_provenance")
    if not isinstance(provenance, list):
        errors.append(f"{label}: targeted_context_provenance must be an array")
    else:
        selected_fulltexts = (
            result.get("selected_fulltext_files")
            if isinstance(result.get("selected_fulltext_files"), dict)
            else {}
        )
        allowed_paths = set(selected_fulltexts.values())
        for index, item in enumerate(provenance):
            item_label = f"{label}: targeted_context_provenance[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{item_label}: item must be an object")
                continue
            for field in (
                "source_id",
                "path",
                "query",
                "match_offset",
                "match_end_offset",
                "context_start_offset",
                "context_end_offset",
                "context_before",
                "context_after",
                "context_unit",
                "expanded",
                "reason",
            ):
                if field not in item:
                    errors.append(f"{item_label}: {field} is required")
            if item.get("path") not in allowed_paths:
                errors.append(f"{item_label}: path is not a selected standardized fulltext")
            source_id = item.get("source_id")
            if (
                not isinstance(source_id, str)
                or selected_fulltexts.get(source_id) != item.get("path")
                or source_id not in fulltexts
            ):
                errors.append(f"{item_label}: source_id/path do not identify one selected fulltext")
            integer_fields = (
                "match_offset",
                "match_end_offset",
                "context_start_offset",
                "context_end_offset",
                "context_before",
                "context_after",
            )
            if any(
                not isinstance(item.get(field), int)
                or isinstance(item.get(field), bool)
                or item.get(field) < 0
                for field in integer_fields
            ):
                errors.append(f"{item_label}: offsets and context sizes must be non-negative integers")
                continue
            match_offset = item["match_offset"]
            match_end = item["match_end_offset"]
            context_start = item["context_start_offset"]
            context_end = item["context_end_offset"]
            source_text = fulltexts.get(source_id, "")
            query = item.get("query")
            if (
                not isinstance(query, str)
                or not query
                or not (
                    context_start
                    <= match_offset
                    < match_end
                    <= context_end
                    <= len(source_text)
                )
                or source_text[match_offset:match_end] != query
            ):
                errors.append(f"{item_label}: query and offsets do not match the selected fulltext")
            if item.get("text") is not None and item.get("text") != source_text[context_start:context_end]:
                errors.append(f"{item_label}: text does not match the selected context slice")
            unit = item.get("context_unit")
            if unit not in {"unicode_char", "word"}:
                errors.append(f"{item_label}: context_unit must be unicode_char or word")
            elif unit == "unicode_char" and (
                item["context_before"] != match_offset - context_start
                or item["context_after"] != context_end - match_end
            ):
                errors.append(f"{item_label}: Unicode context sizes do not match offsets")
            elif unit == "word":
                words = list(re.finditer(r"\S+", source_text))
                first = next(
                    (word_index for word_index, word in enumerate(words) if word.end() > match_offset),
                    0,
                )
                last = next(
                    (
                        word_index
                        for word_index, word in enumerate(words[first:], first)
                        if word.start() >= match_end
                    ),
                    len(words),
                )
                start_word = next(
                    (
                        word_index
                        for word_index, word in enumerate(words)
                        if word.start() == context_start
                    ),
                    None,
                )
                end_word = next(
                    (
                        word_index + 1
                        for word_index, word in enumerate(words)
                        if word.end() == context_end
                    ),
                    None,
                )
                if (
                    start_word is None
                    or end_word is None
                    or item["context_before"] != first - start_word
                    or item["context_after"] != end_word - last
                ):
                    errors.append(f"{item_label}: word context sizes do not match offsets")
            if not isinstance(item.get("expanded"), bool):
                errors.append(f"{item_label}: expanded must be boolean")
            elif item.get("expanded") is False and (
                item.get("context_before") > 100 or item.get("context_after") > 100
            ):
                errors.append(f"{item_label}: default targeted context exceeds 100 units")
            if not isinstance(item.get("reason"), str) or not item.get("reason").strip():
                errors.append(f"{item_label}: targeted context requires a reason")
    family_decisions = result.get("confirmed_family_reuse")
    if not isinstance(family_decisions, list):
        errors.append(f"{label}: confirmed_family_reuse must be an array")
    else:
        feature_families = {
            family.get("family_id"): family
            for family in (feature_result or {}).get("claim_families", [])
            if isinstance(family, dict) and isinstance(family.get("family_id"), str)
        }
        seen_families: set[str] = set()
        for index, decision in enumerate(family_decisions):
            decision_label = f"{label}: confirmed_family_reuse[{index}]"
            if not isinstance(decision, dict):
                errors.append(f"{decision_label}: decision must be an object")
                continue
            family_id = decision.get("family_id")
            family = feature_families.get(family_id)
            if family is None or family_id in seen_families:
                errors.append(f"{decision_label}: family_id is unknown or duplicated")
                continue
            seen_families.add(family_id)
            if decision.get("status") not in {"accepted", "rejected"}:
                errors.append(f"{decision_label}: status must be accepted or rejected")
            if decision.get("primary_claim_number") != family.get("primary_claim_number"):
                errors.append(f"{decision_label}: primary claim differs from feature proposal")
            if decision.get("member_claim_number") != family.get("member_claim_number"):
                errors.append(f"{decision_label}: member claim differs from feature proposal")
            if decision.get("member_extra_unit_ids") != family.get("member_extra_unit_ids"):
                errors.append(f"{decision_label}: member extra units differ from feature proposal")
            mapping_ids = {
                mapping.get("mapping_id")
                for mapping in family.get("unit_mappings", [])
                if isinstance(mapping, dict)
            }
            confirmed_ids = decision.get("confirmed_unit_mapping_ids")
            if (
                not isinstance(confirmed_ids, list)
                or any(not isinstance(value, str) for value in confirmed_ids)
                or len(confirmed_ids) != len(set(confirmed_ids))
                or not set(confirmed_ids).issubset(mapping_ids)
            ):
                errors.append(f"{decision_label}: confirmed_unit_mapping_ids exceed the feature proposal")
            if decision.get("status") == "accepted" and not confirmed_ids:
                errors.append(
                    f"{decision_label}: accepted reuse requires non-empty confirmed_unit_mapping_ids"
                )
            confirmation_files = decision.get("compare_confirmation_files")
            if not isinstance(confirmation_files, list):
                errors.append(f"{decision_label}: compare_confirmation_files must be an array")
                confirmation_files = []
            if decision.get("status") == "accepted":
                selected_compare_files = result.get("selected_compare_result_files")
                if (
                    not confirmation_files
                    or not isinstance(selected_compare_files, list)
                    or any(path not in selected_compare_files for path in confirmation_files)
                ):
                    errors.append(
                        f"{decision_label}: accepted reuse requires selected compare confirmations"
                    )
                member_analysis = analyses_by_claim.get(family.get("member_claim_number"))
                analyzed_unit_ids = {
                    entry.get("unit_id")
                    for entry in (
                        member_analysis.get("d1_unit_ledger", [])
                        if isinstance(member_analysis, dict)
                        else []
                    )
                    if isinstance(entry, dict)
                }
                if not set(family.get("member_extra_unit_ids", [])).issubset(analyzed_unit_ids):
                    errors.append(
                        f"{decision_label}: member extra units require independent member analysis"
                    )
        if seen_families != set(feature_families):
            errors.append(f"{label}: every claim family requires exactly one accepted/rejected decision")
    return errors


def resolve_under_workspace(root: Path, relative: object) -> Path:
    if (
        not isinstance(relative, str)
        or not relative
        or Path(relative).is_absolute()
        or ".." in Path(relative).parts
    ):
        raise ValueError("path must be a non-empty workspace-relative path without '..'")
    resolved_root = root.resolve()
    path = (resolved_root / relative).resolve()
    try:
        path.relative_to(resolved_root)
    except ValueError:
        raise ValueError("path escapes task workspace") from None
    return path


def _resolve_under(root: Path, relative: object, label: str, errors: list[str]) -> Path | None:
    try:
        return resolve_under_workspace(root, relative)
    except ValueError as exc:
        errors.append(f"{label}: {exc}")
        return None


def selected_output_files(state: dict[str, Any], agent: str) -> list[str]:
    outputs: list[str] = []
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return outputs
    for task in tasks.values():
        if not isinstance(task, dict) or task.get("agent") != agent:
            continue
        selected_id = task.get("selected_attempt")
        for attempt in task.get("attempts", []):
            if (
                isinstance(attempt, dict)
                and attempt.get("attempt_id") == selected_id
                and attempt.get("status") in {"completed", "late_completed"}
                and isinstance(attempt.get("output_file"), str)
            ):
                outputs.append(attempt["output_file"])
    return sorted(outputs)


def selected_fetch_artifacts(
    root: Path, state: dict[str, Any], errors: list[str]
) -> set[str]:
    artifacts: set[str] = set()
    for relative in selected_output_files(state, "fetch"):
        result_path = _resolve_under(root, relative, "workflow_state selected fetch result", errors)
        if result_path is None:
            continue
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"workflow_state selected fetch result is unreadable: {exc}")
            continue
        file_path = result.get("file_path") if isinstance(result, dict) else None
        if isinstance(file_path, str):
            artifact_path = _resolve_under(
                root, file_path, "workflow_state selected fetch artifact", errors
            )
            if artifact_path is not None:
                artifacts.add(file_path)
    return artifacts


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def packet_content_sha256(packet: dict[str, Any]) -> str:
    payload = dict(packet)
    payload.pop("packet_sha256", None)
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def selected_pointer_sha256(selected_pointers: object) -> str:
    encoded = json.dumps(
        selected_pointers, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def packet_source_files(packet: dict[str, Any]) -> list[str]:
    pointers = packet.get("selected_pointers")
    if not isinstance(pointers, dict):
        return []
    sources: list[str] = []
    for field in ("task_info_file", "selected_feature_result_file"):
        value = pointers.get(field)
        if isinstance(value, str):
            sources.append(value)
    compares = pointers.get("selected_compare_result_files")
    if isinstance(compares, list):
        sources.extend(value for value in compares if isinstance(value, str))
    if packet.get("packet_type") == "report":
        judge = pointers.get("selected_judge_result_file")
        if isinstance(judge, str):
            sources.append(judge)
    fulltexts = pointers.get("selected_fulltext_files")
    if isinstance(fulltexts, dict):
        sources.extend(value for value in fulltexts.values() if isinstance(value, str))
    return list(dict.fromkeys(sources))


def validate_packet_source_hashes(
    root: Path, packet: dict[str, Any], label: str = "packet"
) -> list[str]:
    errors: list[str] = []
    pointers = packet.get("selected_pointers")
    if not isinstance(pointers, dict):
        return [f"{label}: selected_pointers must be an object"]
    if packet.get("selected_pointer_sha256") != selected_pointer_sha256(pointers):
        errors.append(f"{label}: selected pointer snapshot hash is invalid")
    source_hashes = packet.get("source_sha256")
    expected_sources = packet_source_files(packet)
    if not isinstance(source_hashes, dict) or set(source_hashes) != set(expected_sources):
        errors.append(f"{label}: source_sha256 must cover exactly all selected source files")
        return errors
    for relative in expected_sources:
        try:
            source_path = resolve_under_workspace(root, relative)
            current_hash = file_sha256(source_path)
        except (OSError, ValueError) as exc:
            errors.append(f"{label}: unreadable selected source {relative!r}: {exc}")
            continue
        if source_hashes.get(relative) != current_hash:
            errors.append(f"{label}: selected source changed after packet creation: {relative}")
    return errors


def validate_report_plan(
    plan: object,
    packet: dict[str, Any],
    label: str = "report plan",
) -> list[str]:
    errors: list[str] = []
    if not isinstance(plan, dict):
        return [f"{label}: root must be an object"]
    allowed_top = {
        "report_plan_contract_version",
        "task_key",
        "attempt_id",
        "report_packet_sha256",
        "claim_order",
        "claim_sections",
    }
    unexpected = sorted(set(plan) - allowed_top)
    if unexpected:
        errors.append(f"{label}: protected or unknown top-level fields are forbidden: {unexpected}")
    if plan.get("report_plan_contract_version") != 1:
        errors.append(f"{label}: report_plan_contract_version 1 required")
    expected_hash = packet.get("packet_sha256")
    if plan.get("report_packet_sha256") != expected_hash:
        errors.append(f"{label}: report_packet_sha256 mismatch")
    claims = packet.get("claims")
    claim_numbers = (
        [
            claim.get("claim_number")
            for claim in claims
            if isinstance(claim, dict) and isinstance(claim.get("claim_number"), int)
        ]
        if isinstance(claims, list)
        else []
    )
    claim_types = {
        claim.get("claim_number"): claim.get("type")
        for claim in claims
        if isinstance(claim, dict) and isinstance(claim.get("claim_number"), int)
    } if isinstance(claims, list) else {}
    order = plan.get("claim_order")
    if (
        not isinstance(order, list)
        or any(not isinstance(value, int) for value in order)
        or sorted(order) != sorted(claim_numbers)
        or len(order) != len(set(order))
    ):
        errors.append(f"{label}: claim_order must contain every claim exactly once")
    sections = plan.get("claim_sections")
    if not isinstance(sections, list):
        return [*errors, f"{label}: claim_sections must be an array"]
    confirmed = {
        item.get("member_claim_number"): item
        for item in packet.get("confirmed_family_reuse", [])
        if isinstance(item, dict) and item.get("status") == "accepted"
    }
    seen: set[int] = set()
    for index, section in enumerate(sections):
        section_label = f"{label}: claim_sections[{index}]"
        if not isinstance(section, dict):
            errors.append(f"{section_label}: section must be an object")
            continue
        allowed_section = {"claim_number", "transition_template_id", "family_reuse"}
        extra = sorted(set(section) - allowed_section)
        if extra:
            errors.append(f"{section_label}: protected or unknown fields are forbidden: {extra}")
        number = section.get("claim_number")
        if not isinstance(number, int) or number not in claim_numbers or number in seen:
            errors.append(f"{section_label}: claim_number is unknown or duplicated")
        if isinstance(number, int):
            seen.add(number)
        transition_template_id = section.get("transition_template_id")
        if transition_template_id not in TRANSITION_TEMPLATES:
            errors.append(
                f"{section_label}: transition_template_id must be one of "
                f"{sorted(TRANSITION_TEMPLATES)}"
            )
        reuse = section.get("family_reuse")
        if transition_template_id == "independent_claim_analysis" and claim_types.get(number) != "independent":
            errors.append(
                f"{section_label}: independent_claim_analysis requires an independent claim"
            )
        if transition_template_id == "family_reuse_with_extras" and not isinstance(reuse, dict):
            errors.append(
                f"{section_label}: family_reuse_with_extras requires non-empty family_reuse"
            )
        if reuse is not None and transition_template_id != "family_reuse_with_extras":
            errors.append(
                f"{section_label}: family_reuse requires family_reuse_with_extras"
            )
        if reuse is not None:
            if not isinstance(reuse, dict):
                errors.append(f"{section_label}: family_reuse must be an object")
            else:
                allowed_reuse = {
                    "family_id",
                    "primary_claim_number",
                    "referenced_unit_mapping_ids",
                    "member_extra_unit_ids",
                }
                reuse_extra = sorted(set(reuse) - allowed_reuse)
                if reuse_extra:
                    errors.append(f"{section_label}: family_reuse contains protected fields: {reuse_extra}")
                decision = confirmed.get(number)
                referenced_ids = reuse.get("referenced_unit_mapping_ids")
                extra_ids = reuse.get("member_extra_unit_ids")
                if not isinstance(referenced_ids, list) or any(
                    not isinstance(value, str) for value in referenced_ids
                ):
                    errors.append(f"{section_label}: referenced_unit_mapping_ids must be a string array")
                elif not referenced_ids:
                    errors.append(f"{section_label}: referenced_unit_mapping_ids must be non-empty")
                if not isinstance(extra_ids, list) or any(
                    not isinstance(value, str) for value in extra_ids
                ):
                    errors.append(f"{section_label}: member_extra_unit_ids must be a string array")
                elif not extra_ids:
                    errors.append(f"{section_label}: member_extra_unit_ids must be non-empty")
                if decision is None:
                    errors.append(f"{section_label}: family reuse was not accepted by judge")
                elif (
                    reuse.get("family_id") != decision.get("family_id")
                    or reuse.get("primary_claim_number") != decision.get("primary_claim_number")
                    or reuse.get("referenced_unit_mapping_ids")
                    != decision.get("confirmed_unit_mapping_ids")
                    or reuse.get("member_extra_unit_ids") != decision.get("member_extra_unit_ids")
                ):
                    errors.append(f"{section_label}: family reuse differs from the judge-confirmed scope")
    if seen != set(claim_numbers):
        errors.append(f"{label}: claim_sections must cover every claim exactly once")
    return errors


def validate_strict_report_file(path: Path, data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if data.get("report_contract_version") != STRICT_REPORT_VERSION:
        return errors
    root = path.parent
    state_path = _resolve_under(
        root, data.get("workflow_state_file"), "report.workflow_state_file", errors
    )
    packet_path = _resolve_under(
        root, data.get("report_packet_file"), "report.report_packet_file", errors
    )
    plan_path = _resolve_under(
        root, data.get("selected_report_plan_file"), "report.selected_report_plan_file", errors
    )
    state = None
    packet = None
    plan = None
    for source_path, name in (
        (state_path, "workflow state"),
        (packet_path, "report packet"),
        (plan_path, "selected report plan"),
    ):
        if source_path is None:
            continue
        try:
            loaded = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"report: unreadable {name}: {exc}")
            continue
        if not isinstance(loaded, dict):
            errors.append(f"report: {name} must be an object")
        elif name == "workflow state":
            state = loaded
        elif name == "report packet":
            packet = loaded
        else:
            plan = loaded
    if isinstance(state, dict):
        selected_feature = selected_output_files(state, "feature")
        selected_judge = selected_output_files(state, "judge")
        selected_compare = selected_output_files(state, "compare")
        selected_report = selected_output_files(state, "report")
        report_compare = data.get("selected_compare_result_files")
        if not isinstance(report_compare, list) or any(
            not isinstance(value, str) for value in report_compare
        ):
            errors.append("report.selected_compare_result_files must be a string array")
            report_compare = []
        if selected_feature != [data.get("selected_feature_result_file")]:
            errors.append("report.selected_feature_result_file is not workflow_state selected feature")
        if selected_judge != [data.get("selected_judge_result_file")]:
            errors.append("report.selected_judge_result_file is not workflow_state selected judge")
        if selected_compare != sorted(report_compare):
            errors.append("report.selected_compare_result_files are not workflow_state selected compare results")
        if selected_report != [data.get("selected_report_plan_file")]:
            errors.append("report.selected_report_plan_file is not workflow_state selected report attempt")
        report_fulltexts = data.get("selected_fulltext_files")
        allowed_fulltexts = selected_fetch_artifacts(root, state, errors)
        if not isinstance(report_fulltexts, dict) or any(
            relative not in allowed_fulltexts for relative in report_fulltexts.values()
        ):
            errors.append("report.selected_fulltext_files are not current workflow_state selected fetch artifacts")
    task_info_path = _resolve_under(root, data.get("task_info_file"), "report.task_info_file", errors)
    feature_path = _resolve_under(
        root, data.get("selected_feature_result_file"), "report.selected_feature_result_file", errors
    )
    judge_path = _resolve_under(
        root, data.get("selected_judge_result_file"), "report.selected_judge_result_file", errors
    )
    task_info = None
    feature_result = None
    judge_result = None
    for source_path, name in (
        (task_info_path, "task_info"),
        (feature_path, "selected feature result"),
        (judge_path, "selected judge result"),
    ):
        if source_path is None:
            continue
        try:
            loaded = json.loads(source_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"report: unreadable {name}: {exc}")
            continue
        if name == "task_info":
            task_info = loaded
        elif name == "selected judge result":
            judge_result = loaded
        else:
            feature_result = loaded
    fulltexts: dict[str, str] = {}
    selected = data.get("selected_fulltext_files")
    if not isinstance(selected, dict):
        errors.append("report.selected_fulltext_files must be an object")
    else:
        for doc_id, relative in selected.items():
            source_path = _resolve_under(root, relative, f"report.selected_fulltext_files[{doc_id!r}]", errors)
            if source_path is not None:
                try:
                    fulltexts[str(doc_id)] = source_path.read_text(encoding="utf-8")
                except OSError as exc:
                    errors.append(f"report: unreadable selected fulltext for {doc_id}: {exc}")
    if isinstance(judge_result, dict):
        if data.get("selected_feature_result_file") != judge_result.get("selected_feature_result_file"):
            errors.append("report selected feature pointer differs from selected judge input")
        if data.get("selected_compare_result_files") != judge_result.get("selected_compare_result_files"):
            errors.append("report selected compare pointers differ from selected judge inputs")
        if data.get("claim_correspondence_analysis") != judge_result.get("claim_correspondence_analysis"):
            errors.append("report.claim_correspondence_analysis must exactly copy the selected judge result")
        if data.get("selected_fulltext_files") != judge_result.get("selected_fulltext_files"):
            errors.append("report.selected_fulltext_files must exactly copy the selected judge result")
        if data.get("claim_correspondence_contract_version") != judge_result.get(
            "claim_correspondence_contract_version"
        ):
            errors.append("report correspondence contract version differs from selected judge result")
        if data.get("confirmed_family_reuse") != judge_result.get("confirmed_family_reuse"):
            errors.append("report.confirmed_family_reuse must exactly copy the selected judge result")
        if data.get("targeted_context_provenance") != judge_result.get(
            "targeted_context_provenance", []
        ):
            errors.append("report.targeted_context_provenance must exactly copy the selected judge result")
    if isinstance(packet, dict):
        if packet.get("packet_type") != "report" or packet.get("packet_contract_version") != 1:
            errors.append("report packet contract is invalid")
        if packet.get("packet_sha256") != packet_content_sha256(packet):
            errors.append("report packet hash is invalid")
        errors.extend(validate_packet_source_hashes(root, packet, "report packet"))
        expected_pointers = {
            "task_info_file": data.get("task_info_file"),
            "selected_feature_result_file": data.get("selected_feature_result_file"),
            "selected_compare_result_files": data.get("selected_compare_result_files"),
            "selected_judge_result_file": data.get("selected_judge_result_file"),
            "selected_fulltext_files": data.get("selected_fulltext_files"),
        }
        if packet.get("selected_pointers") != expected_pointers:
            errors.append("report packet pointers differ from materialized report")
        if packet.get("claim_correspondence_analysis") != data.get("claim_correspondence_analysis"):
            errors.append("report protected claim analysis differs from report packet")
        if packet.get("confirmed_family_reuse") != data.get("confirmed_family_reuse"):
            errors.append("report family reuse differs from report packet")
        if packet.get("targeted_context_provenance") != data.get("targeted_context_provenance"):
            errors.append("report targeted-context provenance differs from report packet")
        if packet.get("failed_paper_fulltexts") != data.get("failed_paper_fulltexts"):
            errors.append("report failed-paper inventory differs from report packet")
        if isinstance(plan, dict):
            errors.extend(validate_report_plan(plan, packet))
            if data.get("report_plan") != plan:
                errors.append("report.report_plan must exactly copy the selected report plan")
    if isinstance(task_info, dict):
        if isinstance(feature_result, dict):
            errors.extend(validate_claim_units(feature_result, task_info, "selected feature result"))
            errors.extend(validate_claim_families(feature_result, task_info, "selected feature result"))
        strict_payload = {
            "claim_correspondence_contract_version": data.get("claim_correspondence_contract_version"),
            "judge_packet_file": (
                judge_result.get("judge_packet_file")
                if isinstance(judge_result, dict)
                else None
            ),
            "judge_packet_sha256": (
                judge_result.get("judge_packet_sha256")
                if isinstance(judge_result, dict)
                else None
            ),
            "claim_correspondence_analysis": data.get("claim_correspondence_analysis"),
            "confirmed_family_reuse": data.get("confirmed_family_reuse"),
            "selected_fulltext_files": data.get("selected_fulltext_files"),
            "targeted_context_provenance": data.get("targeted_context_provenance"),
        }
        errors.extend(validate_judge_result(strict_payload, task_info, fulltexts, feature_result, "report"))
    return errors


def display_key(key: str) -> str:
    if key in TITLE_MAP:
        return TITLE_MAP[key]
    return key.replace("_", " ")


def scalar_to_text(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if value is None:
        return "无"
    if isinstance(value, list):
        return "、".join(scalar_to_text(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def is_simple_dict(value: Any) -> bool:
    return isinstance(value, dict) and all(is_scalar(v) for v in value.values())


def is_simple_table(value: Any) -> bool:
    return (
        isinstance(value, list)
        and value
        and all(isinstance(item, dict) for item in value)
        and all(all(is_scalar(v) for v in item.values()) for item in value)
    )


def escape_cell(value: Any) -> str:
    text = scalar_to_text(value).replace("\n", "<br>")
    return text.replace("|", "\\|")


def render_table(rows: list[dict[str, Any]]) -> list[str]:
    keys: list[str] = []
    for row in rows:
        for key in row:
            if key not in keys:
                keys.append(key)
    lines = [
        "| " + " | ".join(display_key(key) for key in keys) + " |",
        "| " + " | ".join("---" for _ in keys) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(escape_cell(row.get(key, "")) for key in keys) + " |")
    return lines


def render_value(key: str, value: Any, level: int = 2) -> list[str]:
    title = display_key(key)
    heading = "#" * min(level, 6)

    if is_scalar(value):
        return [f"{heading} {title}", "", scalar_to_text(value), ""]

    if isinstance(value, list):
        if not value:
            return [f"{heading} {title}", "", "无", ""]
        if is_simple_table(value):
            return [f"{heading} {title}", "", *render_table(value), ""]
        lines = [f"{heading} {title}", ""]
        for index, item in enumerate(value, 1):
            if is_scalar(item):
                lines.append(f"- {scalar_to_text(item)}")
            elif is_simple_dict(item):
                label = item.get("doc_id") or item.get("title") or item.get("claim_number") or f"项目 {index}"
                lines.append(f"### {label}")
                lines.extend(render_simple_dict(item))
                lines.append("")
            else:
                label = ""
                if isinstance(item, dict):
                    label = str(item.get("doc_id") or item.get("title") or item.get("claim_number") or "")
                lines.append(f"{'#' * min(level + 1, 6)} {label or f'项目 {index}'}")
                lines.extend(render_any(item, level + 2))
        lines.append("")
        return lines

    if isinstance(value, dict):
        if not value:
            return [f"{heading} {title}", "", "无", ""]
        if is_simple_dict(value):
            return [f"{heading} {title}", "", *render_simple_dict(value), ""]
        lines = [f"{heading} {title}", ""]
        lines.extend(render_any(value, level + 1))
        lines.append("")
        return lines

    return [f"{heading} {title}", "", scalar_to_text(value), ""]


def render_simple_dict(value: dict[str, Any]) -> list[str]:
    return [f"- **{display_key(key)}**：{scalar_to_text(item)}" for key, item in value.items()]


def render_any(value: Any, level: int = 2) -> list[str]:
    if isinstance(value, dict):
        lines: list[str] = []
        ordered_keys = [key for key in TOP_ORDER if key in value]
        ordered_keys.extend(key for key in value if key not in ordered_keys and key not in META_KEYS)
        for key in ordered_keys:
            lines.extend(render_value(key, value[key], level))
        return lines
    if isinstance(value, list):
        lines: list[str] = []
        for index, item in enumerate(value, 1):
            lines.extend(render_value(f"项目 {index}", item, level))
        return lines
    return [scalar_to_text(value)]


def compact_summary(data: dict[str, Any]) -> list[str]:
    lines = ["## 基本信息", ""]
    for key in META_KEYS:
        if key in data:
            lines.append(f"- **{display_key(key)}**：{scalar_to_text(data[key])}")
    lines.append("")

    conclusion = data.get("final_conclusion") or data.get("examination_conclusion")
    if isinstance(conclusion, dict):
        picked = []
        for key in ("allowable", "claims_allowable", "novelty", "inventive_step", "rejection_type", "summary", "reasoning"):
            if key in conclusion:
                picked.append(f"- **{display_key(key)}**：{scalar_to_text(conclusion[key])}")
        if picked:
            lines.extend(["## 结论速览", "", *picked, ""])

    return lines


def render_failed_paper_fulltexts(data: dict[str, Any]) -> list[str]:
    lines = ["### 4.3 论文全文获取失败清单", ""]
    papers = data.get("failed_paper_fulltexts")
    if papers is None:
        return [*lines, "当前 `report.json` 未提供该清单。", ""]
    if not isinstance(papers, list):
        return [*lines, "`failed_paper_fulltexts` 格式无效。", ""]
    if not papers:
        return [*lines, "无。", ""]

    rows = []
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        reason = paper.get("failure_reason") or paper.get("error") or "未说明"
        error_code = paper.get("error_code")
        if error_code:
            reason = f"{error_code}: {reason}"
        rows.append(
            {
                "论文标题": paper.get("title") or paper.get("external_doc_id") or "未知",
                "DOI": paper.get("doi") or "未提供",
                "最终状态": paper.get("status") or "未知",
                "失败原因": reason,
                "身份校验": paper.get("identity_check_status") or "未记录",
                "相关缺口特征": paper.get("affected_feature_ids") or [],
                "人工全文处理": paper.get("manual_fulltext_status") or "未记录",
            }
        )
    return [*lines, *(render_table(rows) if rows else ["无有效记录。"]), ""]


def _quoted_claim_parts(parts: object) -> str:
    if not isinstance(parts, list):
        return ""
    return "、".join(f"“{part}”" for part in parts)


def render_strict_claim_sections(data: dict[str, Any]) -> list[str]:
    status_text = {
        "direct": "直接公开",
        "partial": "部分公开",
        "missing": "未公开",
        "equivalent": "等同但非直接公开",
    }
    content_text = {
        "direct_quote": "直接引文",
        "faithful_summary": "忠实概括",
    }
    lines = ["## 六、逐项权利要求对应、新颖性和创造性分析", ""]
    analyses_by_number = {
        item.get("claim_number"): item
        for item in data.get("claim_correspondence_analysis", [])
        if isinstance(item, dict)
    }
    plan = data.get("report_plan")
    order = plan.get("claim_order") if isinstance(plan, dict) else None
    analyses = [
        analyses_by_number[number]
        for number in order
        if number in analyses_by_number
    ] if isinstance(order, list) else list(analyses_by_number.values())
    sections = {
        item.get("claim_number"): item
        for item in (plan.get("claim_sections", []) if isinstance(plan, dict) else [])
        if isinstance(item, dict)
    }
    for analysis in analyses:
        if not isinstance(analysis, dict):
            continue
        number = analysis.get("claim_number")
        d1 = analysis.get("d1_doc_id") or "D1"
        d2 = analysis.get("d2_doc_id")
        lines.extend(
            [
                f"### 权利要求{number}",
                "",
                "**完整原文：**",
                "",
                str(analysis.get("claim_text_exact", "")),
                "",
                f"#### （一）对比文件1（{d1}）公开的内容",
                "",
            ]
        )
        planned = sections.get(number, {})
        transition = TRANSITION_TEMPLATES.get(planned.get("transition_template_id"))
        if transition:
            lines.extend([transition, ""])
        reuse = planned.get("family_reuse")
        if isinstance(reuse, dict):
            lines.extend(
                [
                    f"> 经 judge 确认，本权利要求可引用权利要求{reuse.get('primary_claim_number')}的对应分析；"
                    f"本权利要求新增单元仍在下文单独分析："
                    f"{'、'.join(reuse.get('member_extra_unit_ids', [])) or '无'}。",
                    "",
                ]
            )
        disclosed = False
        for disclosure in analysis.get("d1_disclosures", []):
            if not isinstance(disclosure, dict) or disclosure.get("coverage_status") == "missing":
                continue
            disclosed = True
            location = disclosure.get("disclosure_location") or "未提供位置"
            kind = content_text.get(disclosure.get("content_type"), disclosure.get("content_type", ""))
            lines.extend(
                [
                    f"**对比文件1内容[{location}]（{kind}，{status_text.get(disclosure.get('coverage_status'), '')}）：**",
                    "",
                    f"“{disclosure.get('prior_art_content', '')}”",
                    "",
                    f"（相当于本申请权利要求{number}中的：{_quoted_claim_parts(disclosure.get('claim_excerpt_parts'))}）。",
                    "",
                ]
            )
        if not disclosed:
            lines.extend(["无经核验的公开对应项。", ""])

        lines.extend([f"#### （二）对比文件1（{d1}）未公开的内容", ""])
        missing = analysis.get("d1_missing_claim_texts", [])
        lines.extend([*(f"- “{item}”" for item in missing), ""] if missing else ["无。", ""])

        lines.extend(
            [
                f"#### （三）对比文件2（{d2 or '未采用'}）是否公开上述未公开内容",
                "",
            ]
        )
        d2_review = analysis.get("d2_review_of_d1_gaps", [])
        if d2_review:
            for item in d2_review:
                if not isinstance(item, dict):
                    continue
                location = item.get("disclosure_location") or "无"
                prior_content = item.get("prior_art_content") or "无"
                if item.get("coverage_status") != "missing":
                    parts = item.get("claim_excerpt_parts") or [item.get("claim_text_exact", "")]
                    lines.extend(
                        [
                            f"**对比文件2内容[{location}]：**",
                            "",
                            f"“{prior_content}”",
                            "",
                            f"（相当于本申请权利要求{number}中的：{_quoted_claim_parts(parts)}）。",
                            "",
                            f"- 判断：{status_text.get(item.get('coverage_status'), item.get('coverage_status', ''))}",
                            f"- 理由：{item.get('reason') or '未提供'}",
                            "",
                        ]
                    )
                else:
                    lines.extend(
                        [
                            f"- 权利要求原文：“{item.get('claim_text_exact', '')}”",
                            "  - 判断：未公开",
                            f"  - 理由：{item.get('reason') or '未提供'}",
                        ]
                    )
            lines.append("")
        else:
            lines.extend(["未采用对比文件2；D1 缺口保持不变。", ""])

        lines.extend(["#### （四）结合后的剩余区别特征", ""])
        remaining = analysis.get("remaining_distinguishing_claim_texts", [])
        lines.extend([*(f"- “{item}”" for item in remaining), ""] if remaining else ["无。", ""])

        lines.extend(["#### （五）结合动机及惯用手段", "", "**结合动机：**", ""])
        motivation = analysis.get("combination_motivation")
        lines.extend(render_any(motivation, 6) if isinstance(motivation, (dict, list)) else [scalar_to_text(motivation), ""])
        lines.extend(["**惯用手段/公知常识：**", ""])
        common = analysis.get("common_knowledge_analysis", [])
        if common:
            for item in common:
                if not isinstance(item, dict):
                    continue
                sources = item.get("evidence_sources", [])
                source_text = "；".join(
                    str(source.get("citation"))
                    for source in sources
                    if isinstance(source, dict) and source.get("citation")
                ) or "无"
                lines.extend(
                    [
                        f"- 权利要求原文：“{item.get('claim_text_exact', '')}”",
                        f"  - 认定状态：{item.get('status')}",
                        f"  - 证据：{source_text}",
                        f"  - 分析：{item.get('reason') or '未提供'}",
                    ]
                )
            lines.append("")
        else:
            lines.extend(["未主张以惯用手段或公知常识补足。", ""])

        lines.extend(
            [
                "**该权利要求结论：**",
                "",
                f"- 新颖性：{scalar_to_text(analysis.get('novelty_conclusion'))}",
                f"- 创造性：{scalar_to_text(analysis.get('inventive_step_conclusion'))}",
                f"- 风险：{scalar_to_text(analysis.get('risk'))}",
                "",
            ]
        )
    return lines


def render_law_report(data: dict[str, Any]) -> list[str]:
    final = data.get("final_conclusion") if isinstance(data.get("final_conclusion"), dict) else {}
    exam = data.get("examination_conclusion") if isinstance(data.get("examination_conclusion"), dict) else {}
    b_summary = first_present(data, "b_group_summary", "b_judgment_corrected", "b_final_judgment")
    if not isinstance(b_summary, dict):
        b_summary = {}

    publication_number = first_present(data, "publication_number", "task_id") or ""
    title = first_present(data, "patent_title") or "未命名专利"
    applicant = first_present(data, "applicant") or "未提供"
    report_date = first_present(data, "examination_date", "report_date", "patent_date") or "未提供"
    allowable = nested_first(
        data,
        [
            ("final_conclusion", "allowable"),
            ("examination_conclusion", "claims_allowable"),
            ("b_group_summary", "claims_allowable"),
            ("b_judgment_corrected", "claims_allowable"),
            ("b_final_judgment", "claims_allowable"),
        ],
    )
    rejection_type = nested_first(
        data,
        [
            ("examination_conclusion", "rejection_type"),
            ("b_group_summary", "rejection_type"),
            ("b_judgment_corrected", "rejection_type"),
            ("b_final_judgment", "rejection_type"),
        ],
    ) or "none"
    novelty = nested_first(
        data,
        [
            ("final_conclusion", "novelty"),
            ("novelty_assessment", "claim_1"),
            ("b_group_summary", "novelty_conclusion"),
            ("b_final_judgment", "novelty_conclusion"),
        ],
    ) or "未提供明确结论"
    inventive = nested_first(
        data,
        [
            ("final_conclusion", "inventive_step"),
            ("rigorous_inventive_step_analysis", "overall_conclusion"),
            ("b_group_summary", "inventive_step_conclusion"),
            ("b_final_judgment", "inventive_step_conclusion"),
        ],
    ) or "未提供明确结论"
    closest = first_present(b_summary, "closest_prior_art", "closest_prior_art_id")
    if not closest:
        closest = nested_first(data, [("rigorous_inventive_step_analysis", "step1_closest_prior_art", "doc_id")])
    closest = closest or "未明确"

    tech_problem = nested_first(
        data,
        [
            ("e_decomposition_summary", "technical_problem"),
            ("e_group_summary", "technical_problem"),
            ("e_result_summary", "technical_problem"),
            ("claim_1_decomposition", "technical_problem"),
        ],
    ) or first_present(data, "technical_problem") or "未提供"

    missing = first_present(b_summary, "missing_features")
    missing_text = "、".join(map(str, missing)) if isinstance(missing, list) else scalar_to_text(missing or "未明确")

    lines = [
        "## 一、结论速览",
        "",
        "| 项目 | 结论 |",
        "| --- | --- |",
        f"| 公开号 | {publication_number} |",
        f"| 专利名称 | {title} |",
        f"| 申请人 | {applicant} |",
        f"| 审查日期 | {report_date} |",
        f"| 是否建议授权 | {scalar_to_text(allowable) if allowable is not None else '未明确'} |",
        f"| 驳回类型 | {rejection_type} |",
        f"| 新颖性结论 | {escape_cell(novelty)} |",
        f"| 创造性结论 | {escape_cell(inventive)} |",
        f"| 最接近现有技术 | {closest} |",
        f"| 主要区别/缺失特征 | {escape_cell(missing_text)} |",
        "",
    ]

    summary = first_present(final, "reasoning") or first_present(exam, "summary") or first_present(data, "final_recommendation")
    if summary:
        lines.extend(["**总评：**", "", scalar_to_text(summary), ""])

    lines.extend(
        [
            "## 二、审查依据和判断标准",
            "",
            "1. 新颖性依据《中华人民共和国专利法》第二十二条第二款进行判断。评价时坚持单篇对比原则：只有单一现有技术文件公开权利要求的全部技术特征，才可认定相应权利要求不具备新颖性。",
            "2. 创造性依据《中华人民共和国专利法》第二十二条第三款进行判断。创造性分析采用中国专利审查指南中的三步法：确定最接近现有技术、确定区别特征和实际解决的技术问题、判断现有技术整体上是否给出技术启示。",
            "3. 如以公知常识补足区别特征，应给出教材、工具书、技术手册或独立专利证据；不能仅以“属于公知常识”替代举证和论证。",
            "",
            "## 三、权利要求和技术方案基础",
            "",
            f"**技术问题：** {scalar_to_text(tech_problem)}",
            "",
        ]
    )

    claim_text = nested_first(data, [("claim_1_decomposition", "claim_text")])
    if not claim_text and isinstance(data.get("claims_analysis"), list) and data["claims_analysis"]:
        claim_text = data["claims_analysis"][0].get("claim_text")
    if claim_text:
        lines.extend(["### 3.1 独立权利要求概述", "", scalar_to_text(claim_text), ""])

    features = nested_first(data, [("claim_1_decomposition", "technical_features")])
    if isinstance(features, dict) and features:
        lines.extend(["### 3.2 必要技术特征", "", "| 编号 | 技术特征 |", "| --- | --- |"])
        for key, value in features.items():
            lines.append(f"| {key} | {escape_cell(value)} |")
        lines.append("")
    else:
        e_summary = first_present(data, "e_group_summary", "e_decomposition_summary", "e_result_summary")
        if isinstance(e_summary, dict):
            lines.extend(["### 3.2 E组拆解摘要", ""])
            for key in ("feature_count", "atomic_features_count", "essential_features", "dependent_features", "ipc_classification_suggestion"):
                if key in e_summary:
                    lines.append(f"- **{display_key(key)}**：{scalar_to_text(e_summary[key])}")
            lines.append("")

    c_summary = first_present(data, "c_group_summary", "c_search_summary", "c_search_strategy")
    d_summary = first_present(data, "d_group_summary", "d_screening_summary", "d_screening_results")
    lines.extend(["## 四、检索和筛选过程", ""])
    if isinstance(c_summary, dict):
        lines.extend(["### 4.1 检索策略", ""])
        for key, value in c_summary.items():
            if "query" in key or "queries" in key or "reason" in key or key in ("total_rounds", "search_tools"):
                lines.append(f"- **{display_key(key)}**：{scalar_to_text(value)}")
        lines.append("")
    if isinstance(d_summary, dict):
        lines.extend(["### 4.2 筛选结果", ""])
        for key in ("total_documents_evaluated", "round_1_count", "round_2_count", "total_need_fulltext", "high_relevance_count", "max_relevance_score", "max_relevance_doc", "re_search_needed", "key_finding"):
            if key in d_summary:
                lines.append(f"- **{display_key(key)}**：{scalar_to_text(d_summary[key])}")
        lines.append("")

    lines.extend(render_failed_paper_fulltexts(data))

    lines.extend(["## 五、主要对比文件", ""])
    top_matches = nested_first(data, [("a_comparison_summary", "top_matches")])
    if isinstance(top_matches, list) and top_matches:
        rows = []
        for item in top_matches[:10]:
            if isinstance(item, dict):
                rows.append(
                    {
                        "文献": item.get("doc_id", ""),
                        "匹配率/置信度": item.get("overall_match_rate", item.get("confidence", "")),
                        "破坏新颖性": scalar_to_text(item.get("novelty_destroyed", "")),
                        "创造性风险": scalar_to_text(item.get("inventive_step_concern", "")),
                        "关键区别": "；".join(map(str, item.get("key_differences", [])[:3])),
                    }
                )
        if rows:
            lines.extend(render_table(rows))
            lines.append("")
    elif closest != "未明确":
        lines.append(f"最接近现有技术为 **{closest}**。")
        lines.append("")

    if data.get("report_contract_version") == STRICT_REPORT_VERSION:
        lines.extend(render_strict_claim_sections(data))
    else:
        lines.extend(["## 六、新颖性分析", ""])
        claim_analysis = data.get("claims_analysis")
        if isinstance(claim_analysis, list) and claim_analysis:
            first_claim = claim_analysis[0]
            novelty_obj = first_claim.get("novelty") if isinstance(first_claim, dict) else None
            if isinstance(novelty_obj, dict):
                lines.append(scalar_to_text(novelty_obj.get("rationale", novelty)))
            else:
                lines.append(scalar_to_text(novelty))
        else:
            lines.append(scalar_to_text(novelty))
        lines.extend(["", "**结论：** " + scalar_to_text(novelty), ""])

        lines.extend(["## 七、创造性分析", ""])
        rigorous = data.get("rigorous_inventive_step_analysis")
        if isinstance(rigorous, dict):
            for key in ("step1_closest_prior_art", "step2_distinguishing_features", "overall_conclusion"):
                if key in rigorous:
                    lines.extend(render_value(key, rigorous[key], 3))
        elif isinstance(claim_analysis, list) and claim_analysis:
            inventive_obj = claim_analysis[0].get("inventive_step") if isinstance(claim_analysis[0], dict) else None
            if isinstance(inventive_obj, dict):
                lines.append(scalar_to_text(inventive_obj.get("rationale", inventive)))
            else:
                lines.append(scalar_to_text(inventive))
            lines.append("")
        else:
            lines.append(scalar_to_text(inventive))
            lines.append("")
        lines.extend(["**创造性结论：** " + scalar_to_text(inventive), ""])

        claim_conclusion = first_present(data, "claim_by_claim_conclusion", "claim_analysis")
        if claim_conclusion:
            lines.extend(["## 八、逐项权利要求结论", ""])
            lines.extend(render_any(claim_conclusion, 3))

    not_citable = first_present(b_summary, "not_citable_documents", "not_citable_reasons_summary")
    if not_citable:
        lines.extend(["## 九、不可引用或相关度不足文献说明", ""])
        lines.extend(render_any(not_citable, 3))

    risk = first_present(data, "risk_mitigation", "final_recommendation") or first_present(exam, "risk_assessment")
    if risk:
        lines.extend(["## 十、风险评估和应对建议", ""])
        lines.extend(render_any(risk, 3) if not is_scalar(risk) else [scalar_to_text(risk), ""])

    limitations = first_present(data, "limitations", "search_exhaustion")
    if limitations:
        lines.extend(["## 十一、检索穷尽性和局限", ""])
        lines.extend(render_any(limitations, 3))

    final_text = first_present(data, "final_recommendation") or summary or novelty
    lines.extend(["## 十二、最终结论", "", scalar_to_text(final_text), ""])
    return lines


def normalize_report(data: Any) -> dict[str, Any]:
    if isinstance(data, dict) and set(data.keys()) == {"report"} and isinstance(data["report"], dict):
        return data["report"]
    if not isinstance(data, dict):
        raise ValueError("report.json top level must be an object")
    return data


def convert_file(path: Path) -> Path:
    data = normalize_report(json.loads(path.read_text(encoding="utf-8")))
    errors = validate_strict_report_file(path, data)
    if errors:
        raise ValueError("strict report validation failed:\n- " + "\n- ".join(errors))
    task_id = data.get("publication_number") or data.get("task_id") or path.parent.name
    title = data.get("patent_title") or "专利审查报告"

    lines = [
        f"# {task_id} - {title}",
        "",
        "> 本文件由 `report.json` 自动转换生成，便于阅读和归档。",
        "",
    ]
    lines.extend(render_law_report(data))
    lines.extend(["---", "", "## 附录：结构化明细", ""])
    lines.extend(render_any(data, 2))

    out_path = path.with_suffix(".md")
    content = "\n".join(lines)
    while "\n\n\n" in content:
        content = content.replace("\n\n\n", "\n\n")
    out_path.write_text(content.rstrip() + "\n", encoding="utf-8")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, help="report.json files to convert")
    parser.add_argument("--root", type=Path, default=Path("workspace"), help="root to search for report.json")
    args = parser.parse_args()

    paths = args.paths or sorted(args.root.glob("*/report.json"))
    if not paths:
        raise SystemExit("No report.json files found.")

    for path in paths:
        out_path = convert_file(path)
        print(out_path)


if __name__ == "__main__":
    main()
