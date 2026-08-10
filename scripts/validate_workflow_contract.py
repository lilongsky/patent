#!/usr/bin/env python3
"""Validate the cross-file patent workflow contract with no dependencies."""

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
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".claude" / "agents"
COORDINATOR = AGENTS / "coordinator.md"
FETCH_VALIDATOR_PATH = ROOT / ".claude/skills/fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_fetch_result", FETCH_VALIDATOR_PATH
)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)
FETCH_RESULT_CONTRACT = json.loads(
    (ROOT / ".claude/skills/fetch-document/references/result-contract.json").read_text(encoding="utf-8")
)
EXPECTED_MODELS = {
    "compare": "opus",
    "feature": "fable",
    "fetch": "haiku",
    "judge": "opus",
    "paper": "sonnet",
    "pscreen": "sonnet",
    "report": "haiku",
    "screen": "sonnet",
    "search": "fable",
}
REQUIRED_MCP_TOOLS = {
    "search": {"mcp__epo__search_patents", "mcp__epo__get_usage_stats", "mcp__patsnap-search-mcp__search_patents"},
    "paper": {
        "mcp__aminer_mcp__search_papers",
        "mcp__aminer_mcp__search_papers_pro",
        "mcp__aminer_mcp__search_papers_by_title",
        "mcp__aminer_mcp__get_paper_info",
    },
    "fetch": {
        "mcp__epo__get_patent_fulltext",
        "mcp__annas__article_search",
        "mcp__annas__article_download",
        "mcp__PaddleOCR-VL__paddleocr_vl",
        "mcp__DeepSeek-OCR-2__paddleocr_vl",
    },
}
OUTPUT_IDENTITY_AGENTS = {"feature", "search", "screen", "compare", "judge", "paper", "pscreen"}
LEGACY_INPUT_MARKERS = {
    "search": ("a_results/*.json", "/b_result.json"),
    "screen": ("a_results/*.json",),
    "paper": ("/e_result.json", "paper_rounds/{previous_round_id}/h_result.json"),
    "compare": ("从 `e_result.json`",),
    "judge": ("paper_rounds/*/h_result.json",),
}
CONTROLLED_NOVELTY_REASONS = {
    "full_coverage_doc_found",
    "coverage_complete_no_more_direction",
    "stagnation_with_incomplete_coverage",
    "max_rounds_with_incomplete_coverage",
    "tool_failure",
}
GAP_ROUTE_CONFIDENCE = {"high", "medium", "low"}
GAP_ROUTE_REASONS = {
    "algorithm_or_mathematical_mechanism",
    "scientific_measurement_or_relation",
    "device_structure_or_relationship",
    "manufacturing_or_process",
    "engineering_control_or_integration",
    "mixed_or_uncertain_default",
}
GAP_ROUTE_STATUSES = {"resolved", "running", "completed"}
GAP_SOURCE_PROGRESS_STATUSES = {
    "not_started", "running", "completed", "failed", "blocked", "not_needed",
}
GAP_SOURCE_TERMINAL_STATUSES = {"completed", "failed", "blocked"}
GAP_ROUTE_COMPLETION_REASONS = {
    "covered_by_preferred_source",
    "both_sources_terminated",
    "user_instruction_skip_search",
}
TASK_INFO_FIELDS = {
    "task_id",
    "publication_number",
    "patent_title",
    "claims",
    "abstract",
    "ipc_classifications",
    "applicant_type",
    "priority_dates",
    "filing_date",
    "publication_date",
    "prior_art_cutoff_date",
    "date_boundary_status",
}
RUNNING_TASK_FIELDS = {
    "task_key", "agent", "attempt_id", "attempt_dir", "output_file",
    "input_files", "status",
}
PAPER_F_FIELDS = set(FETCH_RESULT_CONTRACT["common_required"]) | set(
    FETCH_RESULT_CONTRACT["modes"]["paper_doi"]["required"]
)
DATE_RE = re.compile(r"^\d{8}$")
TERMINAL_LOOP_STATUSES = {"completed", "failed"}
ROUTING_HANDOFF_STATUSES = TERMINAL_LOOP_STATUSES | {"blocked"}
INCOMPLETE_NOVELTY_REASONS = {
    "stagnation_with_incomplete_coverage",
    "max_rounds_with_incomplete_coverage",
    "no_relevant_candidates",
    "stagnation",
    "max_rounds",
    "failed_mcp_unavailable",
    "tool_failure",
}
GAP_LIST_FIELDS = {
    "unsearched_essential_feature_ids",
    "gap_features_for_search",
}
EXPRESSION_PURPOSES = {
    "machine_translation_proximity": "translation_variants_en",
    "native_expression_proximity": "feature_native_en+synonyms_en",
}
_CLEAN_CN_TERM_RE = re.compile(r"^[\u3400-\u9fffA-Za-z0-9](?:[\u3400-\u9fffA-Za-z0-9 /-]*[\u3400-\u9fffA-Za-z0-9])?$")
V3_RESULT_REQUIRED_KEYS = {"retrieval_contract_version", "task_key", "attempt_id", "round_id", "search_goal", "input_feature", "gap_route_id", "prior_art_cutoff_date", "patsnap_queries", "patsnap_calls"}
V3_RESULT_OPTIONAL_KEYS = {"fallback_reason", "fallback_source_files", "search_queries", "query_diversity"}
V3_PURPOSES = {"gap_feature_proximity", "gap_feature_proxy", "gap_technical_relation"}
V3_EXCEPTIONS = {"single_target_feature_no_sen", "single_word_group_no_w2", "explicit_proximity_relation"}
V3_EVIDENCE_KEYS = {"schema_version", "evidence_schema_version", "provider", "tool", "recorded_at", "query_sha256", "pub_date_before", "call_role", "call_receipt", "query_validation", "request", "response"}
V3_REQUEST_REQUIRED_KEYS = {"method", "path", "body", "output_file", "call_role"}
V3_TERM_FIELDS = {"zh": ("feature_cn", "synonyms_cn", "key_terms_cn"), "en_native": ("feature_native_en", "synonyms_en"), "en_machine": ("translation_variants_en",)}
V3_FORBIDDEN_FIELDS_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(TTL|ABST|CLMS|ICLMS|DESC|TA|TAC)\s*:")
V3_RECORDED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$")
SEARCH_FRONTMATTER_TOOLS = ["Read", "Write", "Bash", "WebFetch", "WebSearch", "mcp__epo__search_patents", "mcp__epo__get_usage_stats", "mcp__patsnap-search-mcp__search_patents"]
SEARCH_FRONTMATTER_SERVERS = ["epo", "patsnap-search-mcp"]


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _frontmatter_scalar(value: str) -> str | None:
    if not value:
        return ""
    if value[0] in "'\"":
        return value[1:-1] if len(value) > 1 and value[-1] == value[0] else None
    if value[-1] in "'\"" or value[0] in "{}[],&*!|>@`#?":
        return None
    return value


def parse_frontmatter(text: str) -> dict[str, object] | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    if "---" not in lines[1:]: return None
    end = lines.index("---", 1)
    fields: dict[str, object] = {}
    index = 1
    while index < end:
        line = lines[index].strip()
        index += 1
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"): return None
        key, separator, value = line.partition(":")
        if not separator: return None
        key, value = key.strip(), value.strip()
        if not key or key in fields or any(char.isspace() for char in key): return None
        if value.startswith("[") or value.endswith("]"):
            if not (value.startswith("[") and value.endswith("]")):
                return None
            raw_items = [item.strip() for item in value[1:-1].split(",")]
            if any(not item for item in raw_items):
                return None
            items = [_frontmatter_scalar(item) for item in raw_items]
            if any(item is None or not item for item in items):
                return None
            fields[key] = items
        elif value:
            parsed = _frontmatter_scalar(value)
            if parsed is None:
                return None
            fields[key] = parsed
        else:
            items: list[str] = []
            while index < end:
                item = lines[index].strip()
                if not item or item.startswith("#"):
                    index += 1
                    continue
                if not item.startswith("-") or ":" in item[1:]:
                    break
                parsed = _frontmatter_scalar(item[1:].strip())
                if parsed is None or not parsed:
                    return None
                items.append(parsed)
                index += 1
            fields[key] = items
    return fields
def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)

def is_clean_cn_term(value: object, *, require_chinese: bool = False) -> bool:
    # ponytail: syntax-only gate; dictionary/NLP semantic validation stays out of M1.
    if not isinstance(value, str):
        return False
    value = value.strip()
    return bool(_CLEAN_CN_TERM_RE.fullmatch(value)) and (
        not require_chinese or bool(re.search(r"[\u3400-\u9fff]", value))
    )

def is_unique_string_list(value: object, *, nonempty: bool = True) -> bool:
    return (
        isinstance(value, list)
        and (bool(value) or not nonempty)
        and all(isinstance(item, str) and item for item in value)
        and len(value) == len(set(value))
    )

def validate_contract() -> list[str]:
    errors: list[str] = []
    require(COORDINATOR.is_file(), ".claude/agents/coordinator.md: missing executable coordinator", errors)
    coordinator = COORDINATOR.read_text(encoding="utf-8") if COORDINATOR.is_file() else ""
    match = re.search(r"Agent\(([^)]+)\)", coordinator)
    require(match is not None, "coordinator: missing scoped Agent(...) list", errors)

    declared = {p.stem for p in AGENTS.glob("*.md")}
    workers = declared - {"coordinator"}
    callable_names = {x.strip() for x in match.group(1).split(",")} if match else set()
    require(callable_names == workers, f"agent mismatch: coordinator={sorted(callable_names)} files={sorted(workers)}", errors)
    require(set(EXPECTED_MODELS) == workers, "model tier map must cover every worker agent", errors)
    coordinator_model = re.search(r"^model:\s*(\S+)$", coordinator, re.MULTILINE)
    require(
        coordinator_model is not None and coordinator_model.group(1) == "sonnet",
        "coordinator: model must be sonnet",
        errors,
    )
    coordinator_tools = re.search(r"^tools:\s*(.+)$", coordinator, re.MULTILINE)
    require(
        coordinator_tools is not None and "Edit" not in coordinator_tools.group(1),
        "coordinator: Edit cannot atomically update a multi-field state transition",
        errors,
    )

    for path in AGENTS.glob("*.md"):
        if path == COORDINATOR:
            continue
        text = path.read_text(encoding="utf-8")
        frontmatter = parse_frontmatter(text)
        name = frontmatter.get("name") if isinstance(frontmatter, dict) else None
        require(name == path.stem, f"{path}: frontmatter name must match filename", errors)
        model = frontmatter.get("model") if isinstance(frontmatter, dict) else None
        expected_model = EXPECTED_MODELS.get(path.stem)
        require(
            expected_model is not None and model == expected_model,
            f"{path}: model must be {expected_model}",
            errors,
        )
        for tool in REQUIRED_MCP_TOOLS.get(path.stem, set()):
            require(isinstance(frontmatter, dict) and tool in frontmatter.get("tools", []), f"{path}: required MCP tool {tool!r} is absent from tools allowlist", errors)
        if path.stem == "search":
            require(
                isinstance(frontmatter, dict)
                and set(frontmatter) == {"name", "description", "tools", "mcpServers", "model"}
                and isinstance(frontmatter.get("description"), str)
                and bool(frontmatter["description"].strip())
                and frontmatter.get("tools") == SEARCH_FRONTMATTER_TOOLS
                and frontmatter.get("mcpServers") == SEARCH_FRONTMATTER_SERVERS,
                f"{path}: search frontmatter keys/description/tools/server allowlist is invalid",
                errors,
            )
        for marker in LEGACY_INPUT_MARKERS.get(path.stem, ()):
            require(marker not in text, f"{path}: stale fixed input path {marker!r}", errors)

    coordinator_rules = (
        "workflow-state.md",
        "attempt-recovery.md",
        "cdfa-rounds.md",
        "paper-branch.md",
    )
    for filename in coordinator_rules:
        require(
            not (ROOT / ".claude" / "rules" / filename).exists(),
            f".claude/rules/{filename}: coordinator-only contract must live in patent-workflow skill",
            errors,
        )

    markers = {
        "CLAUDE.md": ["claude --agent coordinator", "workspace_root", "selected pointers"],
        ".claude/agents/coordinator.md": ["patent-workflow", "scripts/update_workflow_state.py", "禁止用 Edit 或全量 Write", "未加载对应 reference 不得写", "selected 结果", "不得等待同轮其余 `fetch`", "不得在依赖任务仍为 running 时结束本轮", "DOCUMENT_NAMESPACE_MISMATCH", "task-notification", "validate_workflow_contract.py --task"],
        ".claude/skills/patent-workflow/SKILL.md": ["Coordinator-only", "references/workflow-state.md", "references/attempt-recovery.md", "references/patent-rounds.md", "references/paper-branch.md", "never ask a subagent"],
        ".claude/agents/fetch.md": ["mode\": \"target_patent", "`task_info.json` 由协调者", "fetch-document", "SINGLE_DOCUMENT_TASK_REQUIRED", "DOCUMENT_NAMESPACE_MISMATCH", "fetch_{doc_id}", "fetch_NPL_{external_doc_id}", "不得改写为绝对路径", "validation pending", "mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "mcp__annas__article_download", "机器生成模板"],
        ".claude/skills/fetch-document/SKILL.md": ["references/patent-fulltext.md", "references/paper-doi.md", "references/external-document.md", "exactly one", "validate_fetch_result.py", "--print-template"],
        ".claude/skills/fetch-document/references/patent-fulltext.md": ["local_pdf_path", "local_pdf_ocr", "`local_pdf`", "`paddleocr_vl`", "`deepseek_ocr_2`", "Never call EPO fulltext for a CN", "fetch_google_patent.py", "never the HTML candidate or formal full text", "Copy its `attempts`", "mcp__DeepSeek-OCR-2__paddleocr_vl", "if both OCR MCPs fail", "generated result template"],
        ".claude/skills/fetch-document/references/paper-doi.md": ["mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "Never replace failed/unavailable OCR MCP calls", "public_open_access_pdf_ocr", "exact DOI only"],
        ".claude/skills/fetch-document/scripts/fetch_google_patent.py": ["--fulltext-output-file", "os.replace", '"attempts"'],
        ".claude/skills/fetch-document/references/result-contract.json": ["common_required", "attempt_required", "identity_required", "local_pdf_ocr"],
        ".claude/skills/fetch-document/scripts/validate_fetch_result.py": ["load_contract", "template_for_mode", "char_count mismatch", "local_pdf_ocr attempts must use only local PDF or OCR sources"],
        "mcp_servers_mac/epo-ops-mcp/main.go": ["EPO OPS fulltext does not support CN publications", "get_patent_fulltext"],
        ".claude/agents/pscreen.md": ["\"doc_id\": \"NPL:paper_001\"", "不预先指定后续 F/A 物理路径"],
        ".claude/agents/compare.md": ["selected F", "source_result_file: null", "逐字继承 selected F", "d_result_file: null", "每次调用只处理**一个** `doc_id`", "DOCUMENT_NAMESPACE_MISMATCH", "compare_{doc_id}", "compare_NPL_{external_doc_id}"],
        ".claude/agents/feature.md": [
            "retrieval_contract_version",
            '"retrieval_contract_version": 3',
            "translation_variants_en",
            "机器翻译变体",
            "synonyms_cn",
            "key_terms_cn",
            "TACD:(...)",
            "$W2",
            "$SEN",
            "PatSnap 查询",
        ],
        ".claude/agents/search.md": ["retrieval_contract_version", "machine_translation_proximity", "native_expression_proximity", "functional_chain", "query_diversity", "GAP_ROUTE_INPUT_REQUIRED", "GAP_ROUTE_TARGET_MISMATCH", "不可扩大的权威集合", "没有 compare 或 compare 中没有该 ID 的记录不得导致失败"],
        ".claude/agents/screen.md": ["retrieval_contract_version", "ungrounded_covered_feature_ids", "machine_translation_track_accepted"],
        ".claude/skills/patent-workflow/references/workflow-state.md": ["contract 5", "search_source_priority", "gap_source_routes", "search_gap_exists", "scripts/update_workflow_state.py", "同一受限", "禁止用 Edit 或全量 Write", "不构成整批屏障", "不等待其余 fetch", "有效纯 Markdown"],
        ".claude/skills/patent-workflow/references/attempt-recovery.md": ["task_key + attempt_id", "late_completed", "output_collision", "DOCUMENT_NAMESPACE_MISMATCH", "fetch_{doc_id}", "compare_{doc_id}", "fetch_NPL_{external_doc_id}", "scripts/update_workflow_state.py", "JSON/JSONL", "report.invalid.md"],
        ".claude/skills/patent-workflow/references/patent-rounds.md": ["search_gap_exists=true", "confirmed_partial", "Gap Source Routing", "gap_route_id", "user_provided_local_pdf", "local_pdf_path", "source_result_file: null", "不得等待同轮其余 `fetch`", "不得在委派消息中重排来源"],
        ".claude/skills/patent-workflow/references/paper-branch.md": ["search_source_priority", "gap_source_routes", "paper_a_confirmation", "不得等待同轮其余 `fetch`"],
        ".claude/agents/judge.md": ["blocked_search_source_barrier", "禁止把 false 写成"],
        ".claude/rules/external-prior-art.md": ["只有非专利外部文献", "comparative_docs", "不得添加 `NPL`"],
        ".claude/rules/report-output.md": ["paper_search_recommended=false", "covered_by_preferred_source", "failed_paper_fulltexts"],
        "scripts/update_workflow_state.py": ["--expected-revision", "--ops-json", "fcntl.flock", "os.replace", "revision is managed by the helper"],
    }
    for relative, expected in markers.items():
        text = read(relative)
        for marker in expected:
            require(marker in text, f"{relative}: missing contract marker {marker!r}", errors)

    for name in declared:
        if name == "coordinator":
            continue
        text = read(f".claude/agents/{name}.md")
        for marker in ("task_key", "attempt_id", "output_file"):
            require(marker in text, f".claude/agents/{name}.md: missing attempt marker {marker!r}", errors)

    for name in OUTPUT_IDENTITY_AGENTS:
        text = read(f".claude/agents/{name}.md")
        for field in ("task_key", "attempt_id"):
            require(
                f'"{field}": "{{{field}}}"' in text,
                f".claude/agents/{name}.md: JSON examples must include {field}",
                errors,
            )

    require(
        not (ROOT / ".mcp.json").exists(),
        ".mcp.json must remain absent; project-scoped MCPs override the user-managed configuration",
        errors,
    )
    require(not (ROOT / ".claude/settings.example.json").exists(), "remove stale .claude/settings.example.json MCP template", errors)
    require("claude --agent coordinator" in read("README.md"), "README.md: must document coordinator startup", errors)
    return errors


def load_json(path: Path, errors: list[str]) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{path}: root must be an object")
        return None
    return value


def is_json(text: str) -> bool:
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    return True

def validate_report_markdown(path: Path, errors: list[str]) -> None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"{path}: unreadable Markdown: {exc}")
        return
    lines = [line for line in text.splitlines() if line.strip()]
    require(
        not is_json(text) and not (len(lines) > 1 and all(is_json(line) for line in lines)),
        f"{path}: report must be plain Markdown, not JSON/JSONL",
        errors,
    )
    require(text.count("\n") >= 2, f"{path}: report Markdown must contain real line breaks", errors)

def resolve_under(root: Path, relative: object, label: str, errors: list[str]) -> Path | None:
    if not isinstance(relative, str) or not relative:
        errors.append(f"{label}: path must be a non-empty task-relative string")
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        errors.append(f"{label}: path escapes workspace or must be task-relative without traversal")
        return None
    root = root.resolve()
    parent = root
    for component in candidate.parent.parts:
        parent /= component
        try:
            if stat.S_ISLNK(os.lstat(parent).st_mode):
                errors.append(f"{label}: parent component must not be a symlink")
                return None
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{label}: parent identity read failed: {exc}")
            return None
    return parent / candidate.name

def is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def validate_paper_f_result(task_dir: Path, result_path: Path, result: dict, errors: list[str]) -> None:
    missing = sorted(PAPER_F_FIELDS - result.keys())
    require(not missing, f"{result_path}: paper F result missing {', '.join(missing)}", errors)
    if result.get("status") == "success":
        identity = result.get("identity_check")
        require(
            isinstance(identity, dict) and identity.get("status") == "passed",
            f"{result_path}: success requires passed identity_check",
            errors,
        )
        file_path = result.get("file_path")
        artifact = resolve_under(task_dir, file_path, f"{result_path}: file_path", errors)
        require(
            artifact is not None and artifact.is_file(),
            f"{result_path}: success file_path is missing",
            errors,
        )


def validate_fetch_attempt(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    result: dict,
    errors: list[str],
) -> None:
    mode = result.get("mode")
    if not isinstance(mode, str):
        errors.append(f"{result_path}: fetch result lacks mode")
        return
    fulltext_output_file = result.get("file_path")
    fetch_errors = FETCH_VALIDATOR.validate_result(
        result,
        mode,
        task_key,
        attempt_id,
        fulltext_output_file if isinstance(fulltext_output_file, str) else None,
        task_dir.resolve(),
        result_path,
    )
    errors.extend(f"{result_path}: fetch {error}" for error in fetch_errors)
    if result.get("status") == "success":
        artifact = resolve_under(task_dir, fulltext_output_file, f"{result_path}: file_path", errors)
        require(
            artifact is not None and is_under(artifact, attempt_dir),
            f"{result_path}: success artifact must stay inside attempt_dir",
            errors,
        )


def validate_feature_result(result_path: Path, result: dict, errors: list[str]) -> None:
    version = result.get("retrieval_contract_version")
    require(
        version in {2, 3},
        f"{result_path}: Feature retrieval_contract_version must be 2 or 3",
        errors,
    )
    features = result.get("atomic_features")
    require(isinstance(features, list) and features, f"{result_path}: atomic_features must be a non-empty array", errors)
    for feature in features if isinstance(features, list) else []:
        if not isinstance(feature, dict):
            errors.append(f"{result_path}: atomic feature must be an object")
            continue
        variants = feature.get("translation_variants_en")
        require(
            isinstance(variants, list) and 2 <= len(variants) <= 5 and all(isinstance(item, str) and item.strip() for item in variants),
            f"{result_path}: feature {feature.get('id')!r} requires 2-5 translation_variants_en",
            errors,
        )
        if version != 3:
            continue
        synonyms_cn = feature.get("synonyms_cn")
        require(
            isinstance(synonyms_cn, list)
            and bool(synonyms_cn)
            and all(is_clean_cn_term(item) for item in synonyms_cn),
            f"{result_path}: feature {feature.get('id')!r} v3 requires non-empty clean synonyms_cn string array",
            errors,
        )
        key_terms_cn = feature.get("key_terms_cn")
        require(
            isinstance(key_terms_cn, list)
            and 2 <= len(key_terms_cn) <= 4
            and all(is_clean_cn_term(item, require_chinese=True) for item in key_terms_cn),
            f"{result_path}: feature {feature.get('id')!r} v3 requires 2-4 non-empty Chinese key_terms_cn with clean term syntax",
            errors,
        )
def _v3_keys(value: object, required: set[str], optional: set[str], label: str, errors: list[str]) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{label}: must be an object")
        return False
    missing = sorted(required - set(value))
    unknown = sorted(set(value) - required - optional)
    require(not missing, f"{label}: missing {', '.join(missing)}", errors)
    require(not unknown, f"{label}: unknown fields {', '.join(unknown)}", errors)
    return not missing and not unknown
def _v3_date(value: object) -> bool:
    try:
        return isinstance(value, str) and DATE_RE.fullmatch(value) is not None and datetime.strptime(value, "%Y%m%d") is not None
    except ValueError:
        return False
def _v3_read_json(path: Path, label: str, errors: list[str]) -> tuple[bytes, object] | None:
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            errors.append(f"{label}: evidence must be a single-link regular file")
            return None
        raw = os.read(fd, before.st_size)
        after = os.fstat(fd)
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"{label}: single-fd read failed: {exc}")
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or after.st_nlink != 1 or len(raw) != before.st_size or after.st_size != before.st_size:
        errors.append(f"{label}: file identity changed during read")
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        errors.append(f"{label}: invalid JSON bytes: {exc}")
        return None
    return raw, value


def _v3_artifact_identity(path: Path, label: str, errors: list[str]) -> tuple[int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        errors.append(f"{label}: artifact identity read failed: {exc}")
        return None
    valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(valid, f"{label}: artifact must be a single-link regular file", errors)
    return (info.st_dev, info.st_ino) if valid else None
def _v3_skip_quote(raw: str, index: int) -> int:
    quote = raw[index]
    index += 1
    while index < len(raw):
        if raw[index] == "\\":
            index += 2
        elif raw[index] == quote:
            return index + 1
        else:
            index += 1
    return index
V3_FIELD_RE = re.compile(r"(?i)[a-z][a-z0-9_]*")
V3_TERM_TOKEN_RE = re.compile(r"\$(?:W2|SEN)|[A-Za-z][A-Za-z0-9]*(?:\*)?|[\u3400-\u9fff]+", re.IGNORECASE)
def _v3_balanced_end(raw: str, index: int) -> int:
    depth = 0
    while index < len(raw):
        if raw[index] in "'\"":
            index = _v3_skip_quote(raw, index)
            continue
        if raw[index] == "\\":
            index += 2
            continue
        if raw[index] == "(":
            depth += 1
        elif raw[index] == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1
def _v3_field_value_end(raw: str, index: int) -> int:
    while index < len(raw) and raw[index].isspace():
        index += 1
    if index >= len(raw): return index
    if raw[index] == "(":
        end = _v3_balanced_end(raw, index)
        return -1 if end < 0 else end + 1
    if raw[index] in "'\"":
        return _v3_skip_quote(raw, index)
    while index < len(raw) and not raw[index].isspace():
        index += 1
    return index
def _v3_tacd_text(raw: str) -> list[str]:
    found: list[str] = []
    bare_field = False
    index = 0
    while index < len(raw):
        if raw[index] in "'\"":
            index = _v3_skip_quote(raw, index)
            continue
        if raw[index] == "\\":
            index += 2
            continue
        match = V3_FIELD_RE.match(raw, index)
        if not match:
            index += 1
            continue
        field_end = match.end()
        colon = field_end
        while colon < len(raw) and raw[colon].isspace():
            colon += 1
        name = raw[index:field_end].upper()
        if colon >= len(raw) or raw[colon] != ":":
            if bare_field and name in {"AND", "OR"}:
                bare_field = False
            index = field_end
            continue
        value = colon + 1
        while value < len(raw) and raw[value].isspace():
            value += 1
        end = _v3_field_value_end(raw, value)
        if end < 0: return []
        if value < len(raw) and raw[value] == "(":
            if name == "TACD" and not bare_field:
                found.append(raw[value + 1:end - 1])
            index = end
            bare_field = False
            continue
        bare_field = True
        index = end
    return found
def _v3_tokens(value: str) -> list[str]:
    tokens: list[str] = []
    index = 0
    while index < len(value):
        field = V3_FIELD_RE.match(value, index)
        if field:
            colon = field.end()
            while colon < len(value) and value[colon].isspace():
                colon += 1
            if colon < len(value) and value[colon] == ":":
                index = _v3_field_value_end(value, colon + 1)
                if index < 0: return []
                continue
        token = V3_TERM_TOKEN_RE.match(value, index)
        if token:
            if not token.group().startswith("$"):
                tokens.append(token.group().casefold())
            index = token.end()
        else:
            index += 1
    return tokens
def _v3_term_in_tacd(term: str, tacd_text: list[str]) -> bool:
    wanted = _v3_tokens(term)
    if not wanted or any("*" in token and not token.endswith("*") for token in wanted): return False
    return any(
        all(actual[start + offset].startswith(token[:-1]) if token.endswith("*") else actual[start + offset] == token for offset, token in enumerate(wanted))
        for text in tacd_text
        for actual in [_v3_tokens(text)]
        for start in range(max(0, len(actual) - len(wanted) + 1))
    )
def _v3_int64(value: object) -> bool:
    return type(value) is int and 0 <= value < (1 << 63)
def _v3_recorded_at(value: object) -> bool:
    try:
        return isinstance(value, str) and V3_RECORDED_AT_RE.fullmatch(value) is not None and datetime.fromisoformat(value.replace("Z", "+00:00")) is not None
    except ValueError:
        return False
def _v3_feature_context(task_dir: Path, state: dict, result_path: Path, result: dict, task: dict, attempt_id: str, errors: list[str]) -> dict[str, dict] | None:
    ref = result.get("input_feature")
    if not _v3_keys(ref, {"task_key", "attempt_id", "result_file", "sha256"}, set(), f"{result_path}: input_feature", errors): return None
    if not all(isinstance(ref.get(field), str) and ref[field] for field in ("task_key", "attempt_id", "result_file")) or not isinstance(ref.get("sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]) is None:
        errors.append(f"{result_path}: input_feature identity/hash is invalid")
        return None
    tasks = state.get("tasks")
    feature_task = tasks.get(ref["task_key"]) if isinstance(tasks, dict) else None
    attempts = feature_task.get("attempts") if isinstance(feature_task, dict) and feature_task.get("agent") == "feature" else None
    feature_attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == ref["attempt_id"]), None) if isinstance(attempts, list) else None
    if not isinstance(feature_attempt, dict):
        require(False, f"{result_path}: input_feature attempt is not registered", errors)
        return None
    require(feature_attempt.get("status") in {"completed", "late_completed", "superseded"} and feature_attempt.get("output_file") == ref["result_file"], f"{result_path}: input_feature attempt/pointer is not frozen", errors)
    feature_path = resolve_under(task_dir, ref["result_file"], f"{result_path}: input_feature.result_file", errors)
    loaded = _v3_read_json(feature_path, f"{result_path}: input_feature", errors) if feature_path else None
    if loaded is None: return None
    raw, feature_result = loaded
    require(hashlib.sha256(raw).hexdigest() == ref["sha256"], f"{result_path}: input_feature.sha256 mismatch", errors)
    if not isinstance(feature_result, dict):
        require(False, f"{result_path}: input Feature must be an object", errors)
        return None
    if task.get("selected_attempt") == attempt_id:
        require(isinstance(feature_task, dict) and feature_task.get("selected_attempt") == ref["attempt_id"], f"{result_path}: current Feature pointer mismatch", errors)
    features = feature_result.get("atomic_features")
    by_id = {feature["id"]: feature for feature in (features if isinstance(features, list) else []) if isinstance(feature, dict) and isinstance(feature.get("id"), str) and feature["id"]}
    return by_id
def _v3_route_context(task_dir: Path, state: dict, result_path: Path, result: dict, feature_ids: set[str], task_key: str, errors: list[str]) -> tuple[str, set[str]] | None:
    cutoff = result.get("prior_art_cutoff_date")
    valid_cutoff = _v3_date(cutoff)
    require(valid_cutoff, f"{result_path}: prior_art_cutoff_date must be a real YYYYMMDD date", errors)
    if not valid_cutoff: return None
    task_info = load_json(task_dir / "task_info.json", errors)
    require(isinstance(task_info, dict) and task_info.get("prior_art_cutoff_date") == cutoff, f"{result_path}: cutoff does not match task_info", errors)
    require(state.get("prior_art_cutoff_date") == cutoff, f"{result_path}: cutoff does not match workflow_state", errors)
    route_id = result.get("gap_route_id")
    routes = state.get("gap_source_routes")
    route = routes.get(route_id) if isinstance(routes, dict) and isinstance(route_id, str) else None
    targets = route.get("target_feature_ids") if isinstance(route, dict) else None
    if not isinstance(route, dict) or not is_unique_string_list(targets):
        errors.append(f"{result_path}: gap_route_id/route target is invalid")
        return None
    require(feature_ids.issuperset(set(targets)), f"{result_path}: route target is absent from Feature", errors)
    rounds = state.get("rounds")
    round_state = rounds.get(result.get("round_id")) if isinstance(rounds, dict) else None
    require(isinstance(round_state, dict) and round_state.get("search_goal") == "gap_search" and round_state.get("gap_route_id") == route_id and round_state.get("search_task_key") == task_key and round_state.get("source") == "patent", f"{result_path}: route/round pointer mismatch", errors)
    return cutoff, set(targets)
def _v3_validate_query(result_path: Path, query: object, feature_map: dict[str, dict], route_id: str, route_targets: set[str], errors: list[str]) -> dict | None:
    label = f"{result_path}: patsnap query"
    if not _v3_keys(query, {"query_id", "scope", "query_text", "expression_source", "term_groups"}, {"narrow_syntax_exception_reason"}, label, errors): return None
    query_id, scope = query.get("query_id"), query.get("scope")
    if not isinstance(query_id, str) or not query_id or not _v3_keys(scope, {"gap_route_id", "language", "purpose", "target_feature_ids"}, set(), f"{label} {query_id!r} scope", errors): return None
    language, purpose, target_ids = scope.get("language"), scope.get("purpose"), scope.get("target_feature_ids")
    require(scope.get("gap_route_id") == route_id and type(language) is str and language in {"zh", "en"} and type(purpose) is str and purpose in V3_PURPOSES, f"{label} {query_id!r}: scope is invalid", errors)
    require(is_unique_string_list(target_ids) and target_ids == sorted(target_ids) and set(target_ids) <= route_targets, f"{label} {query_id!r}: target_feature_ids are invalid", errors)
    text, expression, groups = query.get("query_text"), query.get("expression_source"), query.get("term_groups")
    require(isinstance(text, str) and text.strip() and isinstance(expression, str) and expression and isinstance(groups, list) and groups, f"{label} {query_id!r}: query fields are invalid", errors)
    if not is_unique_string_list(target_ids) or not isinstance(text, str) or not isinstance(expression, str) or not isinstance(groups, list) or not groups: return None
    allowed = V3_TERM_FIELDS["zh"] if language == "zh" else V3_TERM_FIELDS["en_machine"] if expression == "translation_variants_en" else V3_TERM_FIELDS["en_native"]
    used, seen = set(), set()
    for group in groups:
        if not _v3_keys(group, {"target_feature_id", "terms", "source"}, set(), f"{label} {query_id!r} term_group", errors): continue
        target, terms, source = group.get("target_feature_id"), group.get("terms"), group.get("source")
        valid_group = type(target) is str and target in target_ids and target not in seen and is_unique_string_list(terms) and isinstance(source, str)
        require(valid_group, f"{label} {query_id!r}: term_group is invalid", errors)
        if not valid_group: continue
        prefix, _, field = source.rpartition(".")
        value = feature_map.get(target, {}).get(field) if prefix == target and field in allowed else None
        values = [value] if isinstance(value, str) and value else value if isinstance(value, list) and all(isinstance(item, str) and item for item in value) else []
        require(bool(values) and all(term in values for term in terms), f"{label} {query_id!r}: term source is not Feature material", errors)
        seen.add(target)
        used.add(field)
    require(seen == set(target_ids) and expression == "+".join(field for field in allowed if field in used), f"{label} {query_id!r}: term groups/expression_source mismatch", errors)
    raw = text.strip()
    tacd_text = _v3_tacd_text(raw)
    declared_terms = [term for group in groups if isinstance(group, dict) and isinstance(group.get("terms"), list) for term in group["terms"] if isinstance(term, str)]
    require(tacd_text and all(_v3_term_in_tacd(term, tacd_text) for term in declared_terms), f"{label} {query_id!r}: terms must occur in real TACD", errors)
    require(V3_FORBIDDEN_FIELDS_RE.search(raw) is None, f"{label} {query_id!r}: forbidden technical field", errors)
    if language == "zh":
        require(not any(char in raw for char in "*?#"), f"{label} {query_id!r}: Chinese query wildcard is forbidden", errors)
    else:
        for match in re.finditer(r"\*", raw):
            pos = match.start()
            token = re.search(r"[A-Za-z][A-Za-z0-9_-]*\*$", raw[:pos + 1])
            require(token is not None and len(token.group(0)) >= 4 and (pos + 1 == len(raw) or not raw[pos + 1].isalnum() and raw[pos + 1] != "*"), f"{label} {query_id!r}: English wildcard must be a safe token suffix", errors)
        require("?" not in raw and "#" not in raw, f"{label} {query_id!r}: unsupported English wildcard", errors)
    exception = query.get("narrow_syntax_exception_reason")
    require(exception is None or (isinstance(exception, str) and exception in V3_EXCEPTIONS), f"{label} {query_id!r}: syntax exception is invalid", errors)
    has_sen, has_w2 = "$SEN" in raw.upper(), "$W2" in raw.upper()
    if len(target_ids) > 1 and not has_sen:
        require(exception == "explicit_proximity_relation" and "prox" in raw.lower(), f"{label} {query_id!r}: multiple features require $SEN", errors)
    multiword = any(isinstance(group, dict) and isinstance(group.get("terms"), list) and (len(group["terms"]) > 1 or any(isinstance(term, str) and any(char.isspace() for char in term) for term in group["terms"])) for group in groups)
    if multiword and not has_w2:
        require(exception == "explicit_proximity_relation" and "prox" in raw.lower(), f"{label} {query_id!r}: multi-term group requires $W2", errors)
    if exception == "single_target_feature_no_sen":
        require(len(target_ids) == 1 and not has_sen, f"{label} {query_id!r}: invalid single-target exception", errors)
    if exception == "single_word_group_no_w2":
        require(not multiword and not has_w2, f"{label} {query_id!r}: invalid single-word exception", errors)
    if exception == "explicit_proximity_relation":
        require("prox" in raw.lower(), f"{label} {query_id!r}: proximity exception lacks prox", errors)
    return query
def _v3_receipt(request: dict, response: dict) -> str:
    values = [request.get("method", ""), request.get("path", ""), "", request.get("body", ""), request.get("output_file", ""), request.get("call_role", ""), str(request.get("probe", False)).lower(), str(response.get("http_status", 0)), response.get("body", ""), response.get("error", "")]
    return hashlib.sha256("".join(f"{len(value.encode('utf-8'))}:{value}" for value in values).encode("utf-8")).hexdigest()
def _v3_evidence(task_dir: Path, attempt_dir: Path, attempt: dict, call: dict, query: dict, cutoff: str, result_path: Path, errors: list[str], identities: set) -> dict | None:
    label = f"{result_path}: evidence call {call.get('evidence_file')!r}"
    require(isinstance(attempt.get("artifact_files"), list) and call.get("evidence_file") in attempt["artifact_files"], f"{label}: evidence_file is not registered", errors)
    path = resolve_under(task_dir, call.get("evidence_file"), label, errors)
    if path is None or not is_under(path, attempt_dir / "evidence"):
        errors.append(f"{label}: evidence must stay under current attempt/evidence")
        return None
    loaded = _v3_read_json(path, label, errors)
    if loaded is None: return None
    raw, evidence = loaded
    receipt = evidence.get("call_receipt") if isinstance(evidence, dict) else None
    if not isinstance(evidence, dict) or not _v3_keys(evidence, V3_EVIDENCE_KEYS, set(), label, errors) or not isinstance(receipt, str): return None
    require(evidence.get("schema_version") == "patsnap-mcp-evidence-v1" and type(evidence.get("evidence_schema_version")) is int and evidence.get("evidence_schema_version") == 2 and evidence.get("provider") == "patsnap" and evidence.get("tool") == "search_patents", f"{label}: evidence identity/schema is invalid", errors)
    require(_v3_recorded_at(evidence.get("recorded_at")), f"{label}: recorded_at is invalid", errors)
    request, response = evidence.get("request"), evidence.get("response")
    if not _v3_keys(request, V3_REQUEST_REQUIRED_KEYS, {"probe"}, f"{label}: request", errors) or not _v3_keys(response, set(), {"http_status", "body", "error"}, f"{label}: response", errors): return None
    if not all(isinstance(request.get(field), str) for field in V3_REQUEST_REQUIRED_KEYS):
        errors.append(f"{label}: request/response types are invalid")
        return None
    if type(response.get("http_status", 0)) is not int or any(field in response and not isinstance(response[field], str) for field in ("body", "error")):
        errors.append(f"{label}: response body/error/status types are invalid")
        return None
    probe = request.get("probe", False)
    if type(probe) is not bool or request.get("method") != "POST" or request.get("path") != "/search/patent/query-search-patent/v2" or evidence.get("call_role") != request.get("call_role") or request.get("call_role") != call.get("role") or request.get("output_file") != str(path):
        errors.append(f"{label}: role/output binding is invalid")
    if _v3_receipt(request, response) != receipt:
        errors.append(f"{label}: call_receipt mismatch")
    identity = (("raw", hashlib.sha256(raw).hexdigest()), ("receipt", receipt))
    if any(item in identities for item in identity):
        errors.append(f"{label}: evidence inode/raw bytes/receipt reused")
    identities.update(identity)
    body = request.get("body")
    try:
        body_value = json.loads(body) if isinstance(body, str) else None
    except json.JSONDecodeError:
        body_value = None
    if not _v3_keys(body_value, {"query_text", "limit", "offset"}, set(), f"{label}: request.body", errors): return None
    expected = query["query_text"].strip() + f" AND PBDT:[* TO {cutoff}]"
    limit = body_value.get("limit")
    require(body_value.get("query_text") == expected and type(limit) is int and type(body_value.get("offset")) is int and body_value.get("offset") == 0, f"{label}: normalized request is invalid", errors)
    if type(limit) is not int: return None
    validation = evidence.get("query_validation")
    if not _v3_keys(validation, {"normalized_query", "has_tacd"}, set(), f"{label}: query_validation", errors): return None
    real_tacd = bool(_v3_tacd_text(query["query_text"]))
    require(type(validation.get("has_tacd")) is bool and validation.get("has_tacd") == real_tacd and real_tacd and validation.get("normalized_query") == expected and evidence.get("query_sha256") == hashlib.sha256(expected.encode()).hexdigest() and evidence.get("pub_date_before") == cutoff, f"{label}: Go query facts/hash/cutoff mismatch", errors)
    require((call["role"] == "probe") == probe == (limit == 1), f"{label}: probe/limit mismatch", errors)
    if call["role"] == "materialize":
        require(not probe and 1 <= limit <= 150, f"{label}: materialize request is invalid", errors)
    status = response.get("http_status", 0)
    if status == 0:
        return {"path": call["evidence_file"], "role": call["role"], "error": "transport", "query_id": call["query_id"]} if response.get("error") else None
    if status < 200 or status >= 300:
        return {"path": call["evidence_file"], "role": call["role"], "error": "http", "query_id": call["query_id"]}
    body = response.get("body", "")
    envelope = json.loads(body) if is_json(body) else None
    data = envelope.get("data") if isinstance(envelope, dict) else None
    valid = isinstance(envelope, dict) and type(envelope.get("status")) is bool and envelope.get("status") is True and type(envelope.get("error_code")) is int and envelope.get("error_code") == 0
    if not valid or not isinstance(data, dict) or not isinstance(data.get("results"), list) or not _v3_int64(data.get("result_count")) or not _v3_int64(data.get("total_search_result_count")):
        return {"path": call["evidence_file"], "role": call["role"], "error": "provider", "query_id": call["query_id"]}
    return {"path": call["evidence_file"], "role": call["role"], "query_id": call["query_id"], "total": data["total_search_result_count"], "limit": limit, "normalized_query": expected, "query_sha256": evidence["query_sha256"], "pub_date_before": evidence["pub_date_before"]}
def _v3_probe_state(state: dict, record: dict) -> None:
    total = record["total"]
    if total == 0:
        state.update(over=0, cap=100, last_accepted=None)
        return
    if 0 < total <= state["cap"]:
        if state["cap"] == 100:
            state["over"] = 0
        state["last_accepted"] = record
        return
    if state["cap"] == 100:
        state["over"] += 1
        if state["over"] >= 2:
            state["cap"] = 150
            state["last_accepted"] = record
def validate_search_v3_attempt(task_dir: Path, attempt_dir: Path, result_path: Path, task_key: str, attempt_id: str, task: dict, attempt: dict, state: dict, result: dict, errors: list[str]) -> None:
    label = str(result_path)
    if not _v3_keys(result, V3_RESULT_REQUIRED_KEYS, V3_RESULT_OPTIONAL_KEYS, label, errors): return
    require(type(result.get("retrieval_contract_version")) is int and result.get("retrieval_contract_version") == 3 and result.get("task_key") == task_key and result.get("attempt_id") == attempt_id and result.get("search_goal") == "gap_search", f"{label}: Search v3 identity/goal is invalid", errors)
    if not isinstance(result.get("round_id"), str) or not isinstance(result.get("gap_route_id"), str):
        errors.append(f"{label}: round_id/gap_route_id must be strings")
        return
    features = _v3_feature_context(task_dir, state, result_path, result, task, attempt_id, errors)
    route = _v3_route_context(task_dir, state, result_path, result, set(features or {}), task_key, errors) if features is not None else None
    if features is None or route is None: return
    cutoff, route_targets = route
    queries, calls = result.get("patsnap_queries"), result.get("patsnap_calls")
    require(isinstance(queries, list) and bool(queries) and isinstance(calls, list) and bool(calls), f"{label}: patsnap_queries/calls must be non-empty arrays", errors)
    if not isinstance(queries, list) or not isinstance(calls, list): return
    by_query = {}
    for query in queries:
        valid = _v3_validate_query(result_path, query, features, result["gap_route_id"], route_targets, errors)
        if valid is not None:
            require(valid["query_id"] not in by_query, f"{label}: query_id is duplicated", errors)
            by_query[valid["query_id"]] = valid
    target_union = set().union(*(set(query["scope"]["target_feature_ids"]) for query in by_query.values()))
    require(target_union == route_targets, f"{label}: query target union must equal route targets", errors)
    states = {qid: {"cap": 100, "over": 0, "last_accepted": None} for qid in by_query}
    identities, records, seen_en = set(), [], False
    for call in calls:
        if not _v3_keys(call, {"query_id", "role", "evidence_file"}, set(), f"{label}: patsnap_call", errors): continue
        qid, role, evidence_file = call.get("query_id"), call.get("role"), call.get("evidence_file")
        if not (isinstance(qid, str) and qid in by_query and isinstance(role, str) and role in {"probe", "materialize"} and isinstance(evidence_file, str) and evidence_file):
            errors.append(f"{label}: patsnap_call identity/role is invalid")
            continue
        language = by_query[qid]["scope"]["language"]
        if language == "en":
            seen_en = True
        elif seen_en:
            errors.append(f"{label}: Chinese calls must precede English calls")
        record = _v3_evidence(task_dir, attempt_dir, attempt, call, by_query[qid], cutoff, result_path, errors, identities)
        if record is None: continue
        records.append(record)
        qstate = states[qid]
        if record.get("error"):
            continue
        if role == "materialize":
            require(qstate["last_accepted"] is not None, f"{label}: materialize requires an accepted probe", errors)
            if qstate["last_accepted"] is not None:
                accepted_probe = qstate["last_accepted"]
                require(record["path"] != accepted_probe["path"] and record["limit"] <= qstate["cap"] and record["total"] == accepted_probe["total"] and record["normalized_query"] == accepted_probe["normalized_query"] and record["query_sha256"] == accepted_probe["query_sha256"] and record["pub_date_before"] == accepted_probe["pub_date_before"], f"{label}: materialize does not match accepted probe", errors)
        else:
            _v3_probe_state(qstate, record)
    for qid, qstate in states.items():
        require(any(record.get("query_id") == qid and record.get("role") == "probe" for record in records), f"{label}: query {qid!r} has no probe call", errors)
    languages = {by_query[record["query_id"]]["scope"]["language"] for record in records if record["query_id"] in by_query}
    require(languages == {"zh", "en"}, f"{label}: both zh and en tracks are required", errors)
    accepted = [qstate["last_accepted"] for qstate in states.values() if qstate["last_accepted"] is not None]
    fallback_keys = {key for key in V3_RESULT_OPTIONAL_KEYS if key in result}
    if accepted:
        require(not any(record.get("error") and states[record["query_id"]]["last_accepted"] is None for record in records), f"{label}: query with provider error has no accepted probe", errors)
        require(not fallback_keys, f"{label}: accepted PatSnap cannot contain fallback/EPO fields", errors)
        return
    reason, sources = result.get("fallback_reason"), result.get("fallback_source_files")
    require(isinstance(reason, str) and isinstance(sources, list), f"{label}: no accepted result needs fallback_reason/source_files", errors)
    if not isinstance(reason, str) or not isinstance(sources, list): return
    error_records = [record for record in records if record.get("error")]
    if error_records:
        expected = {"http": "patsnap_http_error", "transport": "patsnap_transport_error", "provider": "patsnap_provider_error"}
        categories = {record["error"] for record in error_records}
        require(len(categories) == 1 and reason == expected.get(next(iter(categories))), f"{label}: fallback error reason does not match evidence", errors)
        expected_sources = {record["path"] for record in error_records}
    else:
        require(reason == "patsnap_bilingual_no_accepted" and all(record["role"] == "probe" for record in records), f"{label}: no-accepted reason/calls are invalid", errors)
        expected_sources = {record["path"] for record in records if record["role"] == "probe"}
    require(is_unique_string_list(sources) and set(sources) == expected_sources and (error_records or languages == {"zh", "en"}), f"{label}: fallback_source_files are not exact", errors)
    require({"search_queries", "query_diversity"} <= set(result), f"{label}: EPO fallback structure is missing", errors)
    validate_search_result(result_path, result, errors)
def query_terms(query: dict) -> set[str]:
    terms: set[str] = set()
    for group in query.get("term_groups") if isinstance(query.get("term_groups"), list) else []:
        if isinstance(group, dict):
            values = group.get("terms")
            terms.update(str(term).strip().lower() for term in (values if isinstance(values, list) else []) if str(term).strip())
    return terms
def normalized_words(value: str) -> set[str]:
    return {word.rstrip("*") for word in re.findall(r"[a-z0-9]+\*?", value.lower())}
def validate_search_result(result_path: Path, result: dict, errors: list[str]) -> None:
    search_queries = result.get("search_queries")
    queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    require(isinstance(queries, list) and queries, f"{result_path}: search_queries.epo must be a non-empty array", errors)
    queries = queries if isinstance(queries, list) else []
    by_purpose: dict[str, list[dict]] = {}
    for query in queries:
        if not isinstance(query, dict):
            errors.append(f"{result_path}: EPO query must be an object")
            continue
        purpose = query.get("purpose")
        by_purpose.setdefault(str(purpose), []).append(query)
        for field in ("expression_source", "basis_feature_ids", "term_groups", "mandatory_terms_not_in_feature"):
            require(field in query, f"{result_path}: query {purpose!r} missing {field}", errors)
        require(isinstance(query.get("accepted"), bool), f"{result_path}: query {purpose!r} accepted must be boolean", errors)
        require(isinstance(query.get("cql"), str) and bool(query.get("cql")), f"{result_path}: query {purpose!r} needs cql", errors)
        require(isinstance(query.get("mandatory_terms_not_in_feature"), list), f"{result_path}: query {purpose!r} mandatory_terms_not_in_feature must be an array", errors)
        require(bool(query.get("basis_feature_ids")), f"{result_path}: query {purpose!r} needs basis_feature_ids", errors)
        require(bool(query.get("term_groups")), f"{result_path}: query {purpose!r} needs term_groups", errors)
        for group in query.get("term_groups", []) if isinstance(query.get("term_groups"), list) else []:
            terms = group.get("terms") if isinstance(group, dict) else None
            require(isinstance(group, dict) and is_unique_string_list(terms) and bool(group.get("source")), f"{result_path}: query {purpose!r} has invalid term_group", errors)
            if isinstance(group, dict) and isinstance(query.get("cql"), str):
                cql_words = normalized_words(query["cql"])
                for term in terms if isinstance(terms, list) else []:
                    require(
                        normalized_words(str(term)).issubset(cql_words),
                        f"{result_path}: query {purpose!r} declares term {term!r} but does not use it in cql",
                        errors,
                    )

    for purpose, source in EXPRESSION_PURPOSES.items():
        require(purpose in by_purpose, f"{result_path}: missing {purpose} query", errors)
        for query in by_purpose.get(purpose, []):
            require(query.get("expression_source") == source, f"{result_path}: {purpose} must use {source}", errors)
            group_sources = {
                group.get("source") for group in query.get("term_groups", [])
                if isinstance(group, dict) and isinstance(group.get("source"), str)
            }
            if purpose == "machine_translation_proximity":
                require(
                    group_sources and all(item.endswith(".translation_variants_en") for item in group_sources),
                    f"{result_path}: machine track term_groups must come from translation_variants_en",
                    errors,
                )
            else:
                require(
                    group_sources and all(item.endswith((".feature_native_en", ".synonyms_en")) for item in group_sources),
                    f"{result_path}: native track term_groups must come from feature_native_en or synonyms_en",
                    errors,
                )

    if result.get("search_goal") == "novelty_search":
        require("functional_chain" in by_purpose, f"{result_path}: novelty_search missing functional_chain query", errors)

    machine_terms = set().union(*(query_terms(q) for q in by_purpose.get("machine_translation_proximity", [])))
    native_terms = set().union(*(query_terms(q) for q in by_purpose.get("native_expression_proximity", [])))
    if machine_terms and native_terms:
        require(machine_terms != native_terms, f"{result_path}: machine and native tracks use identical core terms", errors)
        require(bool(machine_terms - native_terms), f"{result_path}: machine track lacks distinct translation terms", errors)
        require(bool(native_terms - machine_terms), f"{result_path}: native track lacks distinct native terms", errors)

    diversity = result.get("query_diversity")
    require(isinstance(diversity, dict), f"{result_path}: query_diversity must be an object", errors)
    if isinstance(diversity, dict):
        expected = {
            "machine_translation_track_attempted": "machine_translation_proximity" in by_purpose,
            "native_expression_track_attempted": "native_expression_proximity" in by_purpose,
            "functional_chain_track_attempted": "functional_chain" in by_purpose,
        }
        for field, value in expected.items():
            require(diversity.get(field) is value, f"{result_path}: query_diversity.{field} is inconsistent", errors)
        require(isinstance(diversity.get("claim_scope_recall_query_present"), bool), f"{result_path}: claim_scope_recall_query_present must be boolean", errors)
        require(isinstance(diversity.get("narrowing_terms_required_by_all_accepted_queries"), list), f"{result_path}: narrowing terms must be an array", errors)


def validate_screen_result(result_path: Path, result: dict, errors: list[str]) -> None:
    coverage = result.get("coverage_observations")
    require(isinstance(coverage, dict), f"{result_path}: coverage_observations must be an object", errors)
    if not isinstance(coverage, dict):
        return
    required_bools = (
        "machine_translation_track_attempted",
        "machine_translation_track_accepted",
        "native_expression_track_attempted",
        "native_expression_track_accepted",
        "functional_chain_track_attempted",
        "functional_chain_track_accepted",
        "claim_scope_recall_query_present",
    )
    for field in required_bools:
        require(isinstance(coverage.get(field), bool), f"{result_path}: coverage_observations.{field} must be boolean", errors)
    narrowing = coverage.get("narrowing_terms_required_by_all_accepted_queries")
    ungrounded = coverage.get("ungrounded_covered_feature_ids")
    require(isinstance(narrowing, list), f"{result_path}: coverage narrowing terms must be an array", errors)
    require(isinstance(ungrounded, list), f"{result_path}: ungrounded_covered_feature_ids must be an array", errors)
    if result.get("search_goal") != "novelty_search":
        return
    blocked = (
        any(coverage.get(field) is not True for field in required_bools)
        or bool(narrowing)
        or bool(ungrounded)
    )
    if blocked:
        require(result.get("novelty_stop_blocker") is True, f"{result_path}: incomplete expression/recall coverage requires novelty_stop_blocker=true", errors)


def selected_result_paths(state: dict) -> set[str]:
    paths: set[str] = set()

    def visit(value: object, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                visit(child_value, child_key)
        elif key.startswith("selected_") and "result_file" in key:
            if isinstance(value, str):
                paths.add(value)
            elif isinstance(value, list):
                paths.update(item for item in value if isinstance(item, str))

    visit(state)
    return paths


def result_has_explicit_gap(result: dict) -> bool:
    if result.get("novelty_stop_blocker") is True:
        return True
    return any(isinstance(result.get(field), list) and result[field] for field in GAP_LIST_FIELDS)


def validate_gap_source_routes(
    state_path: Path,
    state: dict,
    gap_source_files: object,
    judge_started: bool,
    errors: list[str],
) -> None:
    routes = state.get("gap_source_routes")
    require(isinstance(routes, dict), f"{state_path}: contract 5 requires gap_source_routes", errors)
    if not isinstance(routes, dict):
        return

    gap_rounds: list[tuple[str, str, dict]] = []
    for source, field in (("patent", "rounds"), ("paper", "paper_rounds")):
        rounds = state.get(field, {})
        if not isinstance(rounds, dict):
            continue
        for round_id, round_state in rounds.items():
            if isinstance(round_state, dict) and round_state.get("search_goal") == "gap_search":
                gap_rounds.append((source, round_id, round_state))

    gap_started = bool(gap_rounds)
    if not gap_started:
        for loops_field in ("search_loops", "paper_search_loops"):
            loops = state.get(loops_field, {})
            loop = loops.get("gap_search", {}) if isinstance(loops, dict) else {}
            if isinstance(loop, dict) and loop.get("status") not in {None, "not_started", "not_needed"}:
                gap_started = True
                break

    if state.get("search_gap_exists") is True and (gap_started or judge_started):
        require(bool(routes), f"{state_path}: gap search or judge started before gap_source_routes resolved", errors)

    global_priority = state.get("search_source_priority", {})
    route_ids = set(routes)
    valid_gap_source_files = set(gap_source_files) if isinstance(gap_source_files, list) else set()
    for route_id, route in routes.items():
        label = f"{state_path}: gap_source_routes[{route_id!r}]"
        require(isinstance(route, dict), f"{label} must be an object", errors)
        if not isinstance(route, dict):
            continue

        status = route.get("status")
        preferred = route.get("preferred")
        fallback = route.get("fallback")
        confidence = route.get("confidence")
        target_feature_ids = route.get("target_feature_ids")
        source_files = route.get("source_files")
        reason_codes = route.get("reason_codes")
        progress = route.get("source_progress")
        completion_reason = route.get("completion_reason")

        require(status in GAP_ROUTE_STATUSES, f"{label} status is invalid", errors)
        require(
            {preferred, fallback} == {"paper", "patent"} and preferred != fallback,
            f"{label} must order paper and patent",
            errors,
        )
        require(confidence in GAP_ROUTE_CONFIDENCE, f"{label} confidence is invalid", errors)
        require(
            is_unique_string_list(target_feature_ids),
            f"{label} target_feature_ids must be a non-empty unique string array",
            errors,
        )
        require(
            is_unique_string_list(source_files),
            f"{label} source_files must be a non-empty string array",
            errors,
        )
        if is_unique_string_list(source_files):
            require(
                set(source_files) <= valid_gap_source_files,
                f"{label} source_files must come from search_gap_source_files",
                errors,
            )
        require(
            is_unique_string_list(reason_codes) and set(reason_codes) <= GAP_ROUTE_REASONS,
            f"{label} reason_codes are invalid",
            errors,
        )
        if confidence == "low":
            require(
                isinstance(reason_codes, list) and "mixed_or_uncertain_default" in reason_codes,
                f"{label} low confidence requires mixed_or_uncertain_default",
                errors,
            )
            if isinstance(global_priority, dict):
                require(
                    preferred == global_priority.get("preferred")
                    and fallback == global_priority.get("fallback"),
                    f"{label} low confidence must use search_source_priority",
                    errors,
                )

        require(isinstance(progress, dict), f"{label} source_progress must be an object", errors)
        if not isinstance(progress, dict):
            continue
        require(set(progress) == {"paper", "patent"}, f"{label} source_progress must contain paper and patent", errors)
        for source in ("paper", "patent"):
            require(
                progress.get(source) in GAP_SOURCE_PROGRESS_STATUSES,
                f"{label} {source} source_progress is invalid",
                errors,
            )

        preferred_progress = progress.get(preferred)
        fallback_progress = progress.get(fallback)
        if completion_reason != "user_instruction_skip_search":
            require(preferred_progress != "not_needed", f"{label} preferred source cannot be not_needed", errors)
        if fallback_progress not in {None, "not_started", "not_needed"}:
            require(
                preferred_progress in GAP_SOURCE_TERMINAL_STATUSES,
                f"{label} fallback {fallback} started before preferred {preferred} source terminated",
                errors,
            )

        if status == "completed":
            require(
                completion_reason in GAP_ROUTE_COMPLETION_REASONS,
                f"{label} completed route requires a controlled completion_reason",
                errors,
            )
            if completion_reason == "covered_by_preferred_source":
                require(
                    preferred_progress == "completed" and fallback_progress == "not_needed",
                    f"{label} covered_by_preferred_source requires completed preferred and not_needed fallback",
                    errors,
                )
            elif completion_reason == "both_sources_terminated":
                require(
                    preferred_progress in GAP_SOURCE_TERMINAL_STATUSES
                    and fallback_progress in GAP_SOURCE_TERMINAL_STATUSES,
                    f"{label} both_sources_terminated requires both sources terminal",
                    errors,
                )
        else:
            require(completion_reason is None, f"{label} unfinished route cannot have completion_reason", errors)

    for source, round_id, round_state in gap_rounds:
        route_id = round_state.get("gap_route_id")
        require(
            isinstance(route_id, str) and route_id in route_ids,
            f"{state_path}: {source} gap round {round_id!r} must reference a resolved gap_route_id",
            errors,
        )
        route = routes.get(route_id)
        if isinstance(route, dict):
            progress = route.get("source_progress", {})
            require(
                isinstance(progress, dict) and progress.get(source) not in {None, "not_started", "not_needed"},
                f"{state_path}: {source} gap round {round_id!r} is not reflected in route source_progress",
                errors,
            )

    if judge_started and state.get("search_gap_exists") is True:
        require(bool(routes), f"{state_path}: judge started without a resolved gap route", errors)
        for route_id, route in routes.items():
            require(
                isinstance(route, dict) and route.get("status") == "completed",
                f"{state_path}: judge started before gap route {route_id!r} completed",
                errors,
            )


def validate_search_source_semantics(task_dir: Path, state: dict, errors: list[str]) -> None:
    state_path = task_dir / "workflow_state.json"
    priority = state.get("search_source_priority")
    require(isinstance(priority, dict), f"{state_path}: search_source_priority must be an object", errors)
    if not isinstance(priority, dict):
        return

    preferred = priority.get("preferred")
    fallback = priority.get("fallback")
    priority_status = priority.get("status")
    require(priority_status in {"pending", "resolved"}, f"{state_path}: search_source_priority status is invalid", errors)
    gap_exists = state.get("search_gap_exists")
    gap_source_files = state.get("search_gap_source_files")
    require(isinstance(gap_exists, bool), f"{state_path}: search_gap_exists must be boolean", errors)
    require(isinstance(gap_source_files, list), f"{state_path}: search_gap_source_files must be an array", errors)
    if priority_status not in {"pending", "resolved"}:
        return
    if priority_status == "pending":
        search_agents = {"search", "screen", "paper", "pscreen"}
        tasks = state.get("tasks", {})
        started = (
            bool(state.get("rounds"))
            or bool(state.get("paper_rounds"))
            or any(
                task.get("agent") in search_agents
                for task in (tasks.values() if isinstance(tasks, dict) else [])
                if isinstance(task, dict)
            )
        )
        require(not started, f"{state_path}: search started before search_source_priority resolved", errors)
        return
    valid_order = {preferred, fallback} == {"paper", "patent"} and preferred != fallback
    require(
        valid_order,
        f"{state_path}: search_source_priority must order paper and patent",
        errors,
    )
    require(bool(priority.get("basis")), f"{state_path}: search_source_priority basis is required", errors)
    if not valid_order:
        return

    patent_loops = state.get("search_loops")
    paper_loops = state.get("paper_search_loops")
    require(isinstance(patent_loops, dict), f"{state_path}: search_loops must be an object", errors)
    require(isinstance(paper_loops, dict), f"{state_path}: paper_search_loops must be an object", errors)
    source_loops = {
        "patent": patent_loops if isinstance(patent_loops, dict) else {},
        "paper": paper_loops if isinstance(paper_loops, dict) else {},
    }
    source_order_goals = ("novelty_search",) if state.get("contract_version", 0) >= 5 else (
        "novelty_search", "gap_search",
    )
    for goal in source_order_goals:
        preferred_loop = source_loops[preferred].get(goal)
        fallback_loop = source_loops[fallback].get(goal)
        preferred_status = preferred_loop.get("status") if isinstance(preferred_loop, dict) else None
        fallback_status = fallback_loop.get("status") if isinstance(fallback_loop, dict) else None
        fallback_started = fallback_status not in {None, "not_started", "not_needed"}
        if fallback_started:
            require(
                preferred_status in ROUTING_HANDOFF_STATUSES,
                f"{state_path}: fallback {fallback} {goal} started before preferred {preferred} source terminated",
                errors,
            )

    detected_gap_files: list[str] = []
    for relative in selected_result_paths(state):
        path = resolve_under(task_dir, relative, f"{state_path}: selected result", errors)
        if path is None or not path.is_file():
            continue
        result = load_json(path, errors)
        if result is not None and result_has_explicit_gap(result):
            detected_gap_files.append(relative)
    novelty_loops = (
        source_loops["patent"].get("novelty_search", {}),
        source_loops["paper"].get("novelty_search", {}),
    )
    novelty_ended_incomplete = any(
        isinstance(loop, dict)
        and loop.get("status") == "completed"
        and loop.get("termination_reason") in INCOMPLETE_NOVELTY_REASONS
        for loop in novelty_loops
    )
    tasks_value = state.get("tasks", {})
    judge = tasks_value.get("judge", {}) if isinstance(tasks_value, dict) else {}
    judge_started = isinstance(judge, dict) and bool(judge.get("attempts"))
    if judge_started and novelty_ended_incomplete and detected_gap_files:
        require(gap_exists is True, f"{state_path}: selected results expose a search gap but search_gap_exists is not true", errors)
        require(
            bool(set(detected_gap_files) & set(gap_source_files if isinstance(gap_source_files, list) else [])),
            f"{state_path}: search_gap_source_files must reference selected gap evidence",
            errors,
        )

    if state.get("contract_version", 0) >= 5:
        validate_gap_source_routes(state_path, state, gap_source_files, judge_started, errors)
        return

    if gap_exists is not True or preferred not in {"paper", "patent"}:
        return

    loops = {}
    for source, goals in source_loops.items():
        loop = goals.get("gap_search")
        loops[source] = loop if isinstance(loop, dict) else {}
    preferred_loop = loops[preferred]
    fallback_loop = loops[fallback]
    require(preferred_loop.get("status") != "not_needed", f"{state_path}: preferred {preferred} gap_search cannot be not_needed while a gap exists", errors)

    if not judge_started:
        return

    require(
        preferred_loop.get("status") in TERMINAL_LOOP_STATUSES,
        f"{state_path}: judge started before preferred {preferred} gap_search terminated",
        errors,
    )
    preferred_covered = preferred_loop.get("coverage_complete") is True or preferred_loop.get("termination_reason") in {
        "coverage_confirmed", "full_coverage_doc_found",
    }
    if preferred_covered:
        if fallback_loop.get("status") == "not_needed":
            require(
                fallback_loop.get("reason") == "covered_by_preferred_source",
                f"{state_path}: fallback not_needed requires reason='covered_by_preferred_source'",
                errors,
            )
        return
    require(
        fallback_loop.get("status") in TERMINAL_LOOP_STATUSES,
        f"{state_path}: judge started before fallback {fallback} gap_search terminated",
        errors,
    )
def validate_task_workspace(task_dir: Path) -> list[str]:
    errors: list[str] = []
    state_path = task_dir / "workflow_state.json"
    state = load_json(state_path, errors)
    if state is None:
        return errors

    require(state.get("contract_version", 0) >= 4, f"{state_path}: contract_version 4 migration required", errors)
    tasks = state.get("tasks")
    require(isinstance(tasks, dict), f"{state_path}: tasks must be an object", errors)

    task_attempt_ids: dict[str, set[str]] = {}
    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            if not isinstance(task, dict):
                errors.append(f"{state_path}: tasks[{task_key!r}] must be an object")
                continue
            is_report = task_key == "report" and task.get("agent") == "report"
            attempts = task.get("attempts")
            require(isinstance(attempts, list) and attempts, f"{state_path}: task {task_key!r} has no attempts", errors)
            by_id: dict[str, dict] = {}
            if isinstance(attempts, list):
                for attempt in attempts:
                    if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str):
                        errors.append(f"{state_path}: task {task_key!r} has invalid attempt")
                        continue
                    attempt_id = attempt["attempt_id"]
                    require(attempt_id not in by_id, f"{state_path}: duplicate {task_key!r} {attempt_id!r}", errors)
                    by_id[attempt_id] = attempt
                    attempt_dir = resolve_under(
                        task_dir,
                        attempt.get("attempt_dir"),
                        f"{state_path}: attempt {task_key!r}/{attempt_id} attempt_dir",
                        errors,
                    )
                    output_file = attempt.get("output_file")
                    result_path = resolve_under(
                        task_dir,
                        output_file,
                        f"{state_path}: attempt {task_key!r}/{attempt_id} output_file",
                        errors,
                    )
                    if is_report:
                        require(
                            result_path == (task_dir / "report.md").resolve(),
                            f"{state_path}: report output_file must be report.md",
                            errors,
                        )
                    else:
                        require(
                            attempt_dir is not None and result_path is not None and is_under(result_path, attempt_dir),
                            f"{state_path}: attempt {task_key!r}/{attempt_id} output_file must stay inside attempt_dir",
                            errors,
                        )
                    artifact_files = attempt.get("artifact_files", [])
                    require(
                        isinstance(artifact_files, list),
                        f"{state_path}: attempt {task_key!r}/{attempt_id} artifact_files must be an array",
                        errors,
                    )
                    artifact_keys, artifact_inodes = set(), set()
                    for artifact_file in artifact_files if isinstance(artifact_files, list) else []:
                        artifact_label = f"{state_path}: attempt {task_key!r}/{attempt_id} artifact_files {artifact_file!r}"
                        if not isinstance(artifact_file, str):
                            errors.append(f"{artifact_label}: artifact must be a non-empty string")
                            continue
                        artifact_path = resolve_under(task_dir, artifact_file, artifact_label, errors)
                        if artifact_path is None:
                            continue
                        path_key = unicodedata.normalize("NFC", artifact_file).casefold()
                        require(path_key not in artifact_keys, f"{artifact_label}: path alias is duplicated", errors)
                        artifact_keys.add(path_key)
                        inode = _v3_artifact_identity(artifact_path, artifact_label, errors)
                        if inode is not None:
                            require(inode not in artifact_inodes, f"{artifact_label}: artifact inode is duplicated", errors)
                            artifact_inodes.add(inode)
                    if attempt.get("status") in {"completed", "late_completed", "superseded"}:
                        require(isinstance(output_file, str), f"{state_path}: completed attempt {task_key!r}/{attempt_id} lacks output_file", errors)
                        if result_path is not None:
                            if is_report:
                                validate_report_markdown(result_path, errors)
                            else:
                                result = load_json(result_path, errors)
                                if result is None:
                                    continue
                                require(result.get("task_key") == task_key, f"{result_path}: task_key mismatch", errors)
                                require(result.get("attempt_id") == attempt_id, f"{result_path}: attempt_id mismatch", errors)
                                if task.get("agent") == "fetch" and attempt_dir is not None:
                                    validate_fetch_attempt(
                                        task_dir,
                                        attempt_dir,
                                        result_path,
                                        task_key,
                                        attempt_id,
                                        result,
                                        errors,
                                    )
                                elif task.get("agent") == "feature":
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    version = result.get("retrieval_contract_version")
                                    require(
                                        is_legacy or version in {2, 3},
                                        f"{result_path}: Feature retrieval_contract_version 2 or 3 required",
                                        errors,
                                    )
                                    if not is_legacy and version in {2, 3}:
                                        validate_feature_result(result_path, result, errors)
                                elif task.get("agent") in {"search", "screen"}:
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    version = result.get("retrieval_contract_version")
                                    rounds = state.get("rounds")
                                    selected_gap = state.get("contract_version") == 5 and task.get("agent") == "search" and task.get("selected_attempt") == attempt_id and isinstance(rounds, dict) and any(isinstance(round_state, dict) and round_state.get("search_goal") == "gap_search" and round_state.get("source") == "patent" and round_state.get("search_task_key") == task_key for round_state in rounds.values())
                                    required_versions = {3} if selected_gap else {2} if task.get("agent") == "screen" else {2, 3}
                                    require((is_legacy and not selected_gap) or version in required_versions, f"{result_path}: retrieval_contract_version 2 required for v2 (or 3 canonical); selected contract-5 gap Search requires v3", errors)
                                    if not is_legacy and task.get("agent") == "search" and version == 3 and attempt_dir is not None:
                                        validate_search_v3_attempt(task_dir, attempt_dir, result_path, task_key, attempt_id, task, attempt, state, result, errors)
                                    elif not is_legacy and version == 2:
                                        if task["agent"] == "search" and result.get("search_goal") in {"novelty_search", "common_knowledge_evidence"}:
                                            require("patsnap" not in json.dumps(result, ensure_ascii=False).casefold(), f"{result_path}: novelty/common Search v2 is EPO-only", errors)
                                        (validate_search_result if task["agent"] == "search" else validate_screen_result)(result_path, result, errors)
            selected = task.get("selected_attempt")
            task_attempt_ids[task_key] = set(by_id)
            if selected is not None:
                require(isinstance(selected, str) and selected in by_id, f"{state_path}: task {task_key!r} selects unknown attempt {selected!r}", errors)
                if isinstance(selected, str) and selected in by_id:
                    require(
                        by_id[selected].get("status") in {"completed", "late_completed"},
                        f"{state_path}: task {task_key!r} selects non-completed attempt {selected!r}",
                        errors,
                    )

    running_tasks = state.get("running_tasks")
    require(isinstance(running_tasks, list), f"{state_path}: running_tasks must be an array", errors)
    running_seen: set[tuple[str, str]] = set()
    for running in running_tasks if isinstance(running_tasks, list) else []:
        if not isinstance(running, dict):
            errors.append(f"{state_path}: running task must be an object")
            continue
        missing = sorted(RUNNING_TASK_FIELDS - running.keys())
        require(not missing, f"{state_path}: running task missing {', '.join(missing)}", errors)
        key = (str(running.get("task_key")), str(running.get("attempt_id")))
        require(key not in running_seen, f"{state_path}: duplicate running task {key}", errors)
        require(running.get("status") == "running", f"{state_path}: running task {key} status must be running", errors)
        require(
            key[0] in task_attempt_ids and key[1] in task_attempt_ids[key[0]],
            f"{state_path}: running task {key} is not registered in tasks",
            errors,
        )
        running_seen.add(key)

    for f_result_path in sorted((task_dir / "external_fulltext_results").glob("*_f_result.json")):
        result = load_json(f_result_path, errors)
        if result is None:
            continue
        validate_paper_f_result(task_dir, f_result_path, result, errors)
    validate_search_source_semantics(task_dir, state, errors)
    return errors


def inspect_workspace(workspace: Path) -> list[str]:
    warnings: list[str] = []
    for task_info_path in workspace.glob("*/task_info.json"):
        try:
            task_info = json.loads(task_info_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{task_info_path}: unreadable JSON: {exc}")
            continue
        missing = sorted(TASK_INFO_FIELDS - task_info.keys())
        if missing:
            warnings.append(f"{task_info_path}: legacy task_info missing {', '.join(missing)}")
        for field in ("filing_date", "publication_date", "prior_art_cutoff_date"):
            value = task_info.get(field)
            if value is not None and not DATE_RE.fullmatch(str(value)):
                warnings.append(f"{task_info_path}: {field} must use YYYYMMDD, got {value!r}")
        for claim in task_info.get("claims", []):
            if not {"claim_number", "type", "category", "text"}.issubset(claim):
                warnings.append(f"{task_info_path}: claim uses legacy or incomplete field names")
                break

    for state_path in workspace.glob("*/workflow_state.json"):
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{state_path}: unreadable JSON: {exc}")
            continue
        novelty = state.get("search_loops", {}).get("novelty_search", {})
        reason = novelty.get("termination_reason")
        if novelty.get("status") == "completed" and reason not in CONTROLLED_NOVELTY_REASONS:
            warnings.append(f"{state_path}: legacy novelty termination_reason={reason!r}; semantic migration required")
        if state.get("contract_version", 0) < 4:
            warnings.append(f"{state_path}: contract_version migration required")
        if state.get("contract_version", 0) >= 4 and not isinstance(state.get("search_source_priority"), dict):
            warnings.append(f"{state_path}: search_source_priority missing")
    return warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", action="store_true", help="also report legacy workspace records")
    parser.add_argument("--task", type=Path, help="strictly validate one task workspace")
    args = parser.parse_args()

    errors = validate_contract()
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        return 1

    if args.task:
        task_errors = validate_task_workspace(args.task)
        for error in task_errors:
            print(f"ERROR: {error}")
        if task_errors:
            return 1

    if args.workspace:
        for warning in inspect_workspace(ROOT / "workspace"):
            print(f"WARNING: {warning}")
    print("workflow contract: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
