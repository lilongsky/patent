#!/usr/bin/env python3
"""Convert patent review report.json files into readable Markdown."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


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
    "follow_up_search": "后续检索建议",
    "search_purpose": "检索目的",
    "query_zh": "中文检索式",
    "query_en": "英文检索式",
    "target_features": "目标特征",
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

GENERIC_APPENDIX_EXCLUDED_KEYS = {"follow_up_search"}

FOLLOW_UP_REASON_LABELS = {
    "case_level_final_rejection": "案件级终局驳回",
    "common_knowledge_only": "仅剩公知常识证据需求",
    "no_usable_comparison": "没有可用的比对结果",
    "unresolved_retrieval_gap": "普通技术特征缺口在补充检索后仍未填补",
    "no_follow_up_needed": "无需补充检索建议",
}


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
        ordered_keys = [
            key for key in TOP_ORDER
            if key in value and key not in GENERIC_APPENDIX_EXCLUDED_KEYS
        ]
        ordered_keys.extend(
            key
            for key in value
            if key not in ordered_keys
            and key not in META_KEYS
            and key not in GENERIC_APPENDIX_EXCLUDED_KEYS
        )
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


def render_follow_up_search(data: dict[str, Any]) -> list[str]:
    """Render only coordinator-supplied required follow-up suggestions."""
    follow_up = data.get("follow_up_search")
    if not isinstance(follow_up, dict) or follow_up.get("required") is not True:
        return []
    suggestions = follow_up.get("suggestions")
    heading = "## 后续检索建议"
    if not isinstance(suggestions, list):
        return [heading, "", "建议数据格式无效。", ""]
    reason = FOLLOW_UP_REASON_LABELS.get(str(follow_up.get("reason")), "未说明")
    lines = [
        heading,
        "",
        f"**建议原因：** {reason}",
        "",
        "以下检索式仅作为人工后续检索线索，不会自动执行。",
        "",
    ]
    for index, suggestion in enumerate(suggestions, 1):
        if not isinstance(suggestion, dict):
            continue
        purpose = suggestion.get("search_purpose") or f"检索目的 {index}"
        targets = suggestion.get("target_features") or []
        lines.extend([
            f"#### {purpose}",
            "",
            f"目标特征：{scalar_to_text(targets)}",
            "",
            "中文检索式：",
            "",
            "```text",
            str(suggestion.get("query_zh", "")),
            "```",
            "",
            "英文检索式：",
            "",
            "```text",
            str(suggestion.get("query_en", "")),
            "```",
            "",
        ])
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
    lines.extend(render_follow_up_search(data))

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
