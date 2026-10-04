"""Frozen, human-readable evidence and legal conclusions for root Reports."""
from __future__ import annotations

import copy
import html
from collections.abc import Mapping

SUMMARY_FIELDS = ("claims_allowable", "rejection_type", "novelty_conclusion", "inventive_step_conclusion")
EVIDENCE_TITLE = "逐项权利要求与全文证据"
CONCLUSION_TITLE = "最终结论"


def _schema_version(value: object) -> int:
    if type(value) is not int or value not in (1, 2):
        raise ValueError("unsupported Report semantic projection schema_version")
    return value


def build_projection(feature: Mapping, judge: Mapping, compare_records: list[tuple[dict, str, str]], *, schema_version: int = 2) -> dict:
    """Project every inherited claim/F row and all immutable Compare occurrences."""
    schema_version = _schema_version(schema_version)
    features = {item["id"]: item for item in feature.get("atomic_features", []) if isinstance(item, dict) and isinstance(item.get("id"), str)}
    claims = []
    for claim in feature.get("claim_feature_sets", []):
        rows = []
        for fid in claim.get("necessary_feature_ids", []):
            f = features.get(fid)
            if f is None:
                raise ValueError("Report projection claim references an unknown Feature")
            evidence = []
            for compare, path, digest in compare_records:
                matrix = [item for item in compare.get("feature_matrix", []) if item.get("feature_id") == fid]
                if len(matrix) != 1:
                    raise ValueError("Report projection needs one Compare row per selected F")
                row = matrix[0]
                evidence.append({"doc_id": compare.get("doc_id"), "path": path, "sha256": digest,
                    "match_status": row.get("match_status"), "evidence_quote": row.get("evidence_quote"),
                    "evidence_location": row.get("disclosure_location"), "evidence_type": row.get("evidence_type"),
                    "evidence_ref_feature_id": row.get("evidence_ref_feature_id")})
            rows.append({"feature_id": fid, "claim_quote": f.get("claim_quote", f.get("text_zh")), "evidence": evidence})
        claims.append({"claim_number": claim.get("claim_number"), "features": rows})
    if not claims:
        raise ValueError("Report projection needs the selected Feature's claim_feature_sets")
    return {"schema_version": schema_version, "claims": claims, "judge_summary": {key: copy.deepcopy(judge.get(key)) for key in SUMMARY_FIELDS},
        "legal_conclusion_ready": judge.get("legal_conclusion_ready"), "conclusion_status": judge.get("conclusion_status"),
        "claim_results": copy.deepcopy(judge.get("claim_results", []))}


def _cell(value: object, *, schema_version: int = 2) -> str:
    schema_version = _schema_version(schema_version)
    if value is None:
        return "未记录"
    if isinstance(value, list):
        value = "、".join(str(item) for item in value) or "无"
    # New projections render source tags/entities as literal evidence before
    # adding line-break tags. Frozen v1 projections retain their original text.
    text = str(value)
    if schema_version == 2:
        text = html.escape(text, quote=False)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>").replace("\r", "<br>")


def evidence_markdown(projection: Mapping) -> str:
    schema_version = _schema_version(projection["schema_version"])
    lines = ["## " + EVIDENCE_TITLE, "", "|权利要求|特征|权利要求原文|对比来源|公开程度|全文引文|原文位置|引用特征|", "|---|---|---|---|---|---|---|---|"]
    for claim in projection["claims"]:
        for feature in claim["features"]:
            sources = feature["evidence"] or [{"doc_id": "无可用对比", "match_status": "missing"}]
            for source in sources:
                reference = source.get("doc_id")
                if source.get("path"):
                    reference = f"{reference}；{source['path']}；SHA-256={source['sha256']}"
                lines.append("|" + "|".join(_cell(value, schema_version=schema_version) for value in (claim["claim_number"], feature["feature_id"], feature["claim_quote"], reference,
                    source.get("match_status"), source.get("evidence_quote"), source.get("evidence_location"), source.get("evidence_ref_feature_id"))) + "|")
    return "\n".join(lines)


def conclusion_markdown(projection: Mapping) -> str:
    schema_version = _schema_version(projection["schema_version"])
    summary = projection["judge_summary"]
    allowable = summary["claims_allowable"]
    decision = "建议授权" if allowable is True else "建议驳回" if allowable is False else "证据不足，暂不作确定性结论"
    lines = ["## " + CONCLUSION_TITLE, "", "案件结论：" + decision, "驳回类型：" + _cell(summary["rejection_type"], schema_version=schema_version),
        "新颖性结论：" + _cell(summary["novelty_conclusion"], schema_version=schema_version), "创造性结论：" + _cell(summary["inventive_step_conclusion"], schema_version=schema_version)]
    for item in projection.get("claim_results", []):
        lines.append("权利要求" + str(item.get("claim_number")) + "：" + ("可授权" if item.get("claims_allowable") is True else "应驳回" if item.get("claims_allowable") is False else "待定") + "；驳回类型=" + _cell(item.get("rejection_type"), schema_version=schema_version) + "；缺失特征=" + _cell(item.get("missing_features"), schema_version=schema_version) + "；引证=" + _cell(item.get("compare_doc_ids"), schema_version=schema_version))
    return "\n".join(lines)
