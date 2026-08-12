#!/usr/bin/env python3
"""Validate the cross-file patent workflow contract with no dependencies."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STATE_UPDATER_PATH = ROOT / "scripts" / "update_workflow_state.py"
STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "workflow_contract_state_updater", STATE_UPDATER_PATH
)
assert STATE_UPDATER_SPEC and STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(STATE_UPDATER_SPEC)
STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)
AGENTS = ROOT / ".claude" / "agents"
COORDINATOR = AGENTS / "coordinator.md"
FETCH_VALIDATOR_PATH = ROOT / ".claude/skills/fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_fetch_result", FETCH_VALIDATOR_PATH
)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)
REPLY_VALIDATOR_PATH = ROOT / "scripts" / "validate_reply_round.py"
REPLY_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_reply_round", REPLY_VALIDATOR_PATH
)
assert REPLY_VALIDATOR_SPEC and REPLY_VALIDATOR_SPEC.loader
REPLY_VALIDATOR = importlib.util.module_from_spec(REPLY_VALIDATOR_SPEC)
REPLY_VALIDATOR_SPEC.loader.exec_module(REPLY_VALIDATOR)
FETCH_RESULT_CONTRACT = json.loads(
    (ROOT / ".claude/skills/fetch-document/references/result-contract.json").read_text(encoding="utf-8")
)
EXPECTED_MODELS = {
    "amendment-review": "opus",
    "compare": "opus",
    "feature": "fable",
    "fetch": "haiku",
    "judge": "opus",
    "paper": "sonnet",
    "pscreen": "sonnet",
    "report": "haiku",
    "reply": "haiku",
    "reply-review": "opus",
    "screen": "sonnet",
    "search": "fable",
}
REQUIRED_MCP_TOOLS = {
    "search": {"mcp__epo__search_patents", "mcp__epo__get_usage_stats"},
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
OUTPUT_IDENTITY_AGENTS = {
    "amendment-review", "feature", "search", "screen", "compare", "judge", "paper", "pscreen", "reply-review",
}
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
CASE_DOCUMENT_TASK_RE = re.compile(r"^case-document:oa_(\d{2}):([a-z0-9_]+)$")
CASE_DOCUMENT_ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
REPLY_STAGE_TASK_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply):oa_(\d{2})$")
REPLY_STAGE_ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
REPLY_RECHECK_TASK_RE = REPLY_VALIDATOR.RECHECK_TASK_RE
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


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)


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
        name = re.search(r"^name:\s*(\S+)$", text, re.MULTILINE)
        require(name is not None and name.group(1) == path.stem, f"{path}: frontmatter name must match filename", errors)
        model = re.search(r"^model:\s*(\S+)$", text, re.MULTILINE)
        expected_model = EXPECTED_MODELS.get(path.stem)
        require(
            expected_model is not None and model is not None and model.group(1) == expected_model,
            f"{path}: model must be {expected_model}",
            errors,
        )
        for tool in REQUIRED_MCP_TOOLS.get(path.stem, set()):
            require(tool in text, f"{path}: required MCP tool {tool!r} is absent from tools allowlist", errors)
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
        ".claude/agents/coordinator.md": ["patent-workflow", "reply-office-action.md", "scripts/update_workflow_state.py", "禁止用 Edit 或全量 Write", "未加载对应 reference 不得写", "selected 结果", "不得等待同轮其余 `fetch`", "不得在依赖任务仍为 running 时结束本轮", "DOCUMENT_NAMESPACE_MISMATCH", "task-notification", "validate_workflow_contract.py --task", "validate_reply_round.py", "validate_reply_candidate.py", "--apply", "--expected-revision", "不得用通用 state patch 写 attempt/task status、selected pointer、round status", "claim_anchor.py", "--task-key", "--attempt-id", "input_files", "artifact_files", "claim_anchor_sha256", "--bind-claim-anchor", "协调者交付边界", "协调者绝对不得直接 unlink", "start_reply_case_document_attempt.py", "start_reply_stage_attempt.py", "--verify", "--interrupt", "不得手写 running marker"],
        ".claude/skills/patent-workflow/SKILL.md": ["Coordinator-only", "references/workflow-state.md", "references/attempt-recovery.md", "references/patent-rounds.md", "references/paper-branch.md", "references/reply-office-action.md", "never ask a subagent"],
        ".claude/agents/fetch.md": ["mode\": \"target_patent", "case_document", "`task_info.json` 由协调者", "fetch-document", "SINGLE_DOCUMENT_TASK_REQUIRED", "DOCUMENT_NAMESPACE_MISMATCH", "fetch_{doc_id}", "fetch_NPL_{external_doc_id}", "不得改写为绝对路径", "validation pending", "mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "mcp__annas__article_download", "机器生成模板", "start_reply_case_document_attempt.py", "CASE_DOCUMENT_ATTEMPT_UNREGISTERED", "--verify"],
        ".claude/skills/fetch-document/SKILL.md": ["references/patent-fulltext.md", "references/paper-doi.md", "references/external-document.md", "references/case-document.md", "exactly one", "validate_fetch_result.py", "--print-template"],
        ".claude/skills/fetch-document/references/patent-fulltext.md": ["local_pdf_path", "local_pdf_ocr", "`local_pdf`", "`paddleocr_vl`", "`deepseek_ocr_2`", "Never call EPO fulltext for a CN", "fetch_google_patent.py", "never the HTML candidate or formal full text", "Copy its `attempts`", "mcp__DeepSeek-OCR-2__paddleocr_vl", "if both OCR MCPs fail", "generated result template"],
        ".claude/skills/fetch-document/references/paper-doi.md": ["mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "Never replace failed/unavailable OCR MCP calls", "public_open_access_pdf_ocr", "exact DOI only"],
        ".claude/skills/fetch-document/scripts/fetch_google_patent.py": ["--fulltext-output-file", "os.replace", '"attempts"'],
        ".claude/skills/fetch-document/references/result-contract.json": ["common_required", "attempt_required", "identity_required", "local_pdf_ocr", "case_document"],
        ".claude/skills/fetch-document/references/case-document.md": ["start_reply_case_document_attempt.py", "--verify", "CASE_DOCUMENT_ATTEMPT_UNREGISTERED"],
        ".claude/skills/fetch-document/scripts/validate_fetch_result.py": ["load_contract", "template_for_mode", "char_count mismatch", "local_pdf_ocr attempts must use only local PDF or OCR sources", "case_document source_copy_path must be an immutable reply input path"],
        "mcp_servers_mac/epo-ops-mcp/main.go": ["EPO OPS fulltext does not support CN publications", "get_patent_fulltext"],
        ".claude/agents/pscreen.md": ["\"doc_id\": \"NPL:paper_001\"", "不预先指定后续 F/A 物理路径"],
        ".claude/agents/compare.md": ["selected F", "source_result_file: null", "逐字继承 selected F", "d_result_file: null", "每次调用只处理**一个** `doc_id`", "DOCUMENT_NAMESPACE_MISMATCH", "compare_{doc_id}", "compare_NPL_{external_doc_id}"],
        ".claude/agents/feature.md": ["retrieval_contract_version", "translation_variants_en", "机器翻译变体"],
        ".claude/agents/search.md": ["retrieval_contract_version", "machine_translation_proximity", "native_expression_proximity", "functional_chain", "query_diversity", "GAP_ROUTE_INPUT_REQUIRED", "GAP_ROUTE_TARGET_MISMATCH", "不可扩大的权威集合", "没有 compare 或 compare 中没有该 ID 的记录不得导致失败"],
        ".claude/agents/screen.md": ["retrieval_contract_version", "ungrounded_covered_feature_ids", "machine_translation_track_accepted"],
        ".claude/skills/patent-workflow/references/workflow-state.md": ["contract 5", "search_source_priority", "gap_source_routes", "search_gap_exists", "scripts/update_workflow_state.py", "同一受限", "禁止用 Edit 或全量 Write", "不构成整批屏障", "不等待其余 fetch", "有效纯 Markdown"],
        ".claude/skills/patent-workflow/references/attempt-recovery.md": ["task_key + attempt_id", "late_completed", "output_collision", "DOCUMENT_NAMESPACE_MISMATCH", "fetch_{doc_id}", "compare_{doc_id}", "fetch_NPL_{external_doc_id}", "scripts/update_workflow_state.py", "JSON/JSONL", "report.invalid.md", "start_reply_stage_attempt.py", "不得手写 running marker"],
        ".claude/skills/patent-workflow/references/patent-rounds.md": ["search_gap_exists=true", "confirmed_partial", "Gap Source Routing", "gap_route_id", "user_provided_local_pdf", "local_pdf_path", "source_result_file: null", "不得等待同轮其余 `fetch`", "不得在委派消息中重排来源"],
        ".claude/skills/patent-workflow/references/paper-branch.md": ["search_source_priority", "gap_source_routes", "paper_a_confirmation", "不得等待同轮其余 `fetch`"],
        ".claude/agents/judge.md": ["blocked_search_source_barrier", "禁止把 false 写成", "selected precheck", "presumed_established", "普通 `judge`", "basis_ids"],
        ".claude/rules/external-prior-art.md": ["只有非专利外部文献", "comparative_docs", "不得添加 `NPL`"],
        ".claude/rules/report-output.md": ["paper_search_recommended=false", "covered_by_preferred_source", "failed_paper_fulltexts"],
        "scripts/update_workflow_state.py": ["--expected-revision", "--ops-json", "fcntl.flock", "os.replace", "revision is managed by the helper", "update_state_checked", "Reply V1 selection/status is reserved", "selected_reply_precheck", "reply_prechecked"],
        "scripts/prepare_reply_inputs.py": ["immutable", "notice_round", "PDF magic", "registered_current_claims"],
        "scripts/claim_anchor.py": ["claim_anchors.json", "--task-key", "--attempt-id", "workflow_state.json", "refusing to overwrite"],
        "scripts/start_reply_case_document_attempt.py": ["update_workflow_state.py", "validate_workflow_contract.py", "input_ready", "--verify", "--interrupt", "untrusted symlink"],
        "scripts/start_reply_stage_attempt.py": ["update_workflow_state.py", "validate_workflow_contract.py", "amendment-review", "reply-review-precheck", "reply-review", "reply-feature", "reply-compare", "reply-judge", "delivery_file", "selected precheck", "--verify", "--interrupt", "--bind-claim-anchor", "untrusted symlink"],
        "scripts/validate_reply_round.py": ["statement_complete_claim_numbers", "points and replies", "final response cannot", "mixed response", "unassessable", "pending reply", "selected_reply_precheck", "PRECHECK_SCHEMA_VERSION", "basis_id", "challenge_status", "common_knowledge_basis_results", "judge_only", "claim_projection"],
        "scripts/validate_reply_candidate.py": ["CANDIDATE GATE", "--candidate-task-key", "--candidate-attempt-id", "--apply", "update_state_checked", "candidate gate: OK", "reply-review-precheck", "precheck_sha256", "basis_ids"],
        ".claude/agents/amendment-review.md": ["第 33 条", "直接地、毫无疑义", "清楚性", "支持性", "prior_review_files", "amendment_changes", "clarity_support.clarity", "task_key", "attempt_id", "output_file", "JSON", "start_reply_stage_attempt.py", "--verify", "不得自行 mkdir", "`claims_basis.kind` 与 `hypothesis.status` 的允许配对", "`claims_basis.kind = authoritative` 仅可与 `hypothesis.status`", "`claims_basis.kind = hypothetical` 仅可与 `hypothesis.status = unique` 配对", "`hypothesis.status = unique` 仅在 agent 实际采纳"],
        ".claude/agents/reply-review.md": ["申请人主张", "裁判依据", "有效意见", "反事实检查", "claim_basis", "argument_merit", "chain_coverage", "reuse_feature_compare_rerun_judge", "schema_version", "basis_id", "challenge_status", "presumed_established", "不得检索", "task_key", "attempt_id", "output_file", "JSON", "start_reply_stage_attempt.py", "--verify", "不得自行 mkdir"],
        ".claude/agents/reply.md": ["原样写入", "task_key", "attempt_id", "output_file", "Markdown", "start_reply_stage_attempt.py", "--verify", "不得自行 mkdir", "可独立阅读", "正式审查文书", "最终读者视角", "完整说理链", "相对工作轮次", "不是正式正文"],
        ".claude/skills/patent-workflow/references/reply-office-action.md": ["协调者交付边界", "basis_id", "challenge_status", "presumed_established", "协调者绝对不得直接 unlink、删除、清理或覆盖任何旧 attempt-local 输出", "删除/清理**仅**由", "验证当前 reply candidate 的轮次、outcome、路径和哈希后执行"],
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
        if path.name == "workflow_state.json":
            payload, _mode = STATE_UPDATER.read_state_readonly(path)
            value = json.loads(payload.decode("utf-8"))
        else:
            value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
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
    if candidate.is_absolute():
        errors.append(f"{label}: path must be task-relative")
        return None
    root = root.resolve()
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        errors.append(f"{label}: path escapes workspace")
        return None
    return resolved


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
    if mode == "case_document":
        require(
            result.get("attempt_dir") == str(attempt_dir.relative_to(task_dir)),
            f"{result_path}: case_document result attempt_dir must match state attempt_dir",
            errors,
        )
    if result.get("status") == "success":
        artifact = resolve_under(task_dir, fulltext_output_file, f"{result_path}: file_path", errors)
        require(
            artifact is not None and is_under(artifact, attempt_dir),
            f"{result_path}: success artifact must stay inside attempt_dir",
            errors,
        )


def validate_feature_result(result_path: Path, result: dict, errors: list[str]) -> None:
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


def query_terms(query: dict) -> set[str]:
    terms: set[str] = set()
    for group in query.get("term_groups", []):
        if isinstance(group, dict):
            terms.update(str(term).strip().lower() for term in group.get("terms", []) if str(term).strip())
    return terms


def normalized_words(value: str) -> set[str]:
    return {word.rstrip("*") for word in re.findall(r"[a-z0-9]+\*?", value.lower())}


def validate_search_result(result_path: Path, result: dict, errors: list[str]) -> None:
    queries = result.get("search_queries", {}).get("epo")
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
            require(
                isinstance(group, dict) and bool(group.get("terms")) and bool(group.get("source")),
                f"{result_path}: query {purpose!r} has invalid term_group",
                errors,
            )
            if isinstance(group, dict) and isinstance(query.get("cql"), str):
                cql_words = normalized_words(query["cql"])
                for term in group.get("terms", []) if isinstance(group.get("terms"), list) else []:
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
    judge = state.get("tasks", {}).get("judge", {})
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


def validate_case_document_attempt_directories(task_dir: Path, state: dict, errors: list[str]) -> None:
    """Reject case-document attempt directories that were never state-registered."""
    tasks = state.get("tasks")
    registered: set[str] = set()
    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            match = CASE_DOCUMENT_TASK_RE.fullmatch(task_key) if isinstance(task_key, str) else None
            if not match or not isinstance(task, dict):
                continue
            number, role = match.groups()
            attempts = task.get("attempts")
            for attempt in attempts if isinstance(attempts, list) else []:
                if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str):
                    continue
                attempt_id = attempt["attempt_id"]
                if not CASE_DOCUMENT_ATTEMPT_RE.fullmatch(attempt_id):
                    errors.append(f"{task_dir}/workflow_state.json: case_document {task_key!r} has invalid attempt_id")
                    continue
                expected = f"attempts/case_document_oa_{number}_{role}/{attempt_id}"
                if attempt.get("attempt_dir") != expected:
                    errors.append(f"{task_dir}/workflow_state.json: case_document {task_key!r} attempt_dir is invalid")
                    continue
                if attempt.get("output_file") != f"{expected}/result.json":
                    errors.append(f"{task_dir}/workflow_state.json: case_document {task_key!r} output_file is invalid")
                    continue
                registered.add(expected)
    attempts_root = task_dir / "attempts"
    if not attempts_root.exists():
        return
    if attempts_root.is_symlink() or not attempts_root.is_dir():
        errors.append(f"{attempts_root}: attempts root is not a trusted directory")
        return
    for family in attempts_root.iterdir():
        family_match = re.fullmatch(r"case_document_oa_(\d{2})_([a-z0-9_]+)", family.name)
        if not family_match:
            continue
        if family.is_symlink() or not family.is_dir():
            errors.append(f"{family}: case_document attempt family is not a trusted directory")
            continue
        for attempt_dir in family.iterdir():
            if not CASE_DOCUMENT_ATTEMPT_RE.fullmatch(attempt_dir.name):
                continue
            if attempt_dir.is_symlink() or not attempt_dir.is_dir():
                errors.append(f"{attempt_dir}: case_document attempt directory is not a trusted directory")
                continue
            relative = str(attempt_dir.relative_to(task_dir))
            if relative not in registered:
                errors.append(f"{attempt_dir}: unregistered case_document attempt directory")


def validate_reply_stage_attempt_directories(task_dir: Path, state: dict, errors: list[str]) -> None:
    """Keep Reply V1 review/writing attempt paths state-registered and immutable."""
    tasks = state.get("tasks")
    registered: set[str] = set()
    task_attempts: dict[tuple[str, str], dict] = {}

    def task_parts(task_key: object) -> tuple[str, str, str | None, str] | None:
        if not isinstance(task_key, str):
            return None
        match = REPLY_STAGE_TASK_RE.fullmatch(task_key)
        if match:
            stage, number = match.groups()
            agent = "reply-review" if stage == "reply-review-precheck" else stage
            return stage, number, None, agent
        match = REPLY_RECHECK_TASK_RE.fullmatch(task_key)
        if match:
            kind, number, doc_id = match.groups()
            if (kind == "compare") != bool(doc_id):
                return None
            return f"reply-{kind}", number, doc_id, kind
        return None

    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            parts = task_parts(task_key)
            if parts is None or not isinstance(task, dict):
                continue
            stage, number, doc_id, _agent = parts
            attempts = task.get("attempts")
            for attempt in attempts if isinstance(attempts, list) else []:
                if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str):
                    continue
                attempt_id = attempt["attempt_id"]
                if not REPLY_STAGE_ATTEMPT_RE.fullmatch(attempt_id):
                    errors.append(f"{task_dir}/workflow_state.json: reply stage {task_key!r} has invalid attempt_id")
                    continue
                if doc_id is not None:
                    try:
                        doc_id_fs = REPLY_VALIDATOR.recheck_task_key_fs(doc_id)
                    except ValueError:
                        errors.append(f"{task_dir}/workflow_state.json: reply recheck {task_key!r} has invalid document id")
                        continue
                    expected_dir = f"attempts/reply_compare_oa_{number}_{doc_id_fs}/{attempt_id}"
                else:
                    expected_dir = f"attempts/{stage.replace('-', '_')}_oa_{number}/{attempt_id}"
                if attempt.get("attempt_dir") != expected_dir:
                    errors.append(f"{task_dir}/workflow_state.json: reply stage {task_key!r} attempt_dir is invalid")
                    continue
                if stage == "reply":
                    delivery_file = attempt.get("delivery_file")
                    expected_output = (
                        f"{expected_dir}/{Path(delivery_file).name}"
                        if isinstance(delivery_file, str) and delivery_file else None
                    )
                else:
                    expected_output = f"{expected_dir}/result.json"
                if attempt.get("output_file") != expected_output:
                    errors.append(f"{task_dir}/workflow_state.json: reply stage {task_key!r} output_file is invalid")
                    continue
                registered.add(expected_dir)
                task_attempts[(task_key, attempt_id)] = attempt

    attempts_root = task_dir / "attempts"
    if attempts_root.exists() and (attempts_root.is_symlink() or not attempts_root.is_dir()):
        errors.append(f"{attempts_root}: attempts root is not a trusted directory")
        return
    if attempts_root.exists():
        family_to_stage = {
            "amendment_review": "amendment-review",
            "reply_review_precheck": "reply-review-precheck",
            "reply_review": "reply-review",
            "reply": "reply",
            "reply_feature": "reply-feature",
            "reply_compare": "reply-compare",
            "reply_judge": "reply-judge",
        }
        for family in attempts_root.iterdir():
            family_match = re.fullmatch(
                r"(amendment_review|reply_review_precheck|reply_review|reply|reply_feature|reply_judge)_oa_(\d{2})"
                r"|reply_compare_oa_(\d{2})_(.+)",
                family.name,
            )
            if family_match is None:
                continue
            if family.is_symlink() or not family.is_dir():
                errors.append(f"{family}: reply stage attempt family is not a trusted directory")
                continue
            groups = family_match.groups()
            _family_stage, _number = groups[0], groups[1]
            if _family_stage is None:
                _family_stage, _number = "reply_compare", groups[2]
            if family_to_stage.get(_family_stage) is None:
                continue
            for attempt_dir in family.iterdir():
                if not REPLY_STAGE_ATTEMPT_RE.fullmatch(attempt_dir.name):
                    continue
                if attempt_dir.is_symlink() or not attempt_dir.is_dir():
                    errors.append(f"{attempt_dir}: reply stage attempt directory is not a trusted directory")
                    continue
                relative = str(attempt_dir.relative_to(task_dir))
                if relative not in registered:
                    errors.append(f"{attempt_dir}: unregistered reply stage attempt directory")

    running = state.get("running_tasks")
    running_items = running if isinstance(running, list) else []
    markers = {
        (item.get("task_key"), item.get("attempt_id")): item
        for item in running_items if isinstance(item, dict)
    }
    for (task_key, attempt_id), attempt in task_attempts.items():
        if attempt.get("status") != "running":
            continue
        marker = markers.get((task_key, attempt_id))
        if not isinstance(marker, dict):
            errors.append(f"{task_dir}/workflow_state.json: reply stage {task_key!r}/{attempt_id} running attempt lacks marker")
            continue
        task = tasks.get(task_key) if isinstance(tasks, dict) else None
        parts = task_parts(task_key)
        expected_agent = parts[3] if parts is not None else None
        require(
            isinstance(task, dict) and task.get("status") == "running" and task.get("selected_attempt") is None,
            f"{task_dir}/workflow_state.json: reply stage {task_key!r}/{attempt_id} task is not running",
            errors,
        )
        for field in ("attempt_dir", "output_file", "input_files"):
            require(
                marker.get(field) == attempt.get(field),
                f"{task_dir}/workflow_state.json: reply stage {task_key!r}/{attempt_id} running marker {field} mismatch",
                errors,
            )
        require(
            marker.get("agent") == expected_agent and marker.get("status") == "running",
            f"{task_dir}/workflow_state.json: reply stage {task_key!r}/{attempt_id} running marker identity mismatch",
            errors,
        )
    for (task_key, attempt_id), marker in markers.items():
        if task_parts(task_key) is None:
            continue
        attempt = task_attempts.get((task_key, attempt_id))
        require(
            isinstance(attempt, dict) and attempt.get("status") == "running",
            f"{task_dir}/workflow_state.json: reply stage running marker {task_key!r}/{attempt_id!r} has no running attempt",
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
            is_reply = task.get("agent") == "reply"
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
                        if is_reply:
                            delivery_file = attempt.get("delivery_file")
                            delivery_path = resolve_under(
                                task_dir,
                                delivery_file,
                                f"{state_path}: reply attempt {task_key!r}/{attempt_id} delivery_file",
                                errors,
                            )
                            round_id = task.get("reply_round_id")
                            expected_delivery_dir = (task_dir / "reply_rounds" / round_id).resolve() if isinstance(round_id, str) else None
                            expected_delivery_names = {
                                Path(REPLY_VALIDATOR.expected_output(round_id, outcome)).name
                                for outcome in REPLY_VALIDATOR.OUTPUT_NAMES
                            } if isinstance(round_id, str) else set()
                            require(
                                expected_delivery_dir is not None
                                and delivery_path is not None
                                and delivery_path.parent == expected_delivery_dir
                                and delivery_path.name in expected_delivery_names,
                                f"{state_path}: reply attempt {task_key!r}/{attempt_id} delivery_file must be the round canonical Markdown",
                                errors,
                            )
                    artifact_files = attempt.get("artifact_files", [])
                    require(
                        isinstance(artifact_files, list),
                        f"{state_path}: attempt {task_key!r}/{attempt_id} artifact_files must be an array",
                        errors,
                    )
                    for artifact_file in artifact_files if isinstance(artifact_files, list) else []:
                        resolve_under(
                            task_dir,
                            artifact_file,
                            f"{state_path}: attempt {task_key!r}/{attempt_id} artifact_files",
                            errors,
                        )
                    # A selected amendment-review attempt owns one exact
                    # immutable claim anchor.  Failed historical attempts stay
                    # untouched and are not retroactively reshaped.
                    if task.get("agent") == "amendment-review" and task.get("selected_attempt") == attempt_id:
                        attempt_input_files = attempt.get("input_files", [])
                        require(
                            isinstance(attempt_input_files, list),
                            f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} input_files must be an array",
                            errors,
                        )
                        if isinstance(attempt_input_files, list):
                            anchor_files = [
                                f for f in attempt_input_files
                                if isinstance(f, str) and f.endswith("claim_anchors.json")
                            ]
                            require(
                                len(anchor_files) == 1,
                                f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} input_files must contain exactly one claim_anchors.json",
                                errors,
                            )
                            if len(anchor_files) == 1 and isinstance(artifact_files, list):
                                require(
                                    artifact_files.count(anchor_files[0]) == 1,
                                    f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} artifact_files must contain exactly one claim_anchors.json",
                                    errors,
                                )
                            # Verify the anchor file path matches attempt_dir/claim_anchors.json
                            if len(anchor_files) == 1 and isinstance(attempt.get("attempt_dir"), str):
                                expected_anchor = str(Path(attempt["attempt_dir"]) / "claim_anchors.json")
                                require(
                                    anchor_files[0] == expected_anchor,
                                    f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} claim_anchors.json must be exactly <attempt_dir>/claim_anchors.json",
                                    errors,
                                )
                                require(
                                    attempt.get("claim_anchor_file") == expected_anchor,
                                    f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} claim_anchor_file must be exact",
                                    errors,
                                )
                                require(
                                    REPLY_VALIDATOR.valid_hash(attempt.get("claim_anchor_sha256")),
                                    f"{state_path}: amendment-review attempt {task_key!r}/{attempt_id} claim_anchor_sha256 must be SHA-256",
                                    errors,
                                )
                    if attempt.get("status") in {"completed", "late_completed", "superseded"}:
                        require(isinstance(output_file, str), f"{state_path}: completed attempt {task_key!r}/{attempt_id} lacks output_file", errors)
                        if result_path is not None:
                            if is_report or is_reply:
                                validate_report_markdown(result_path, errors)
                                if is_reply:
                                    result_hash = attempt.get("result_sha256")
                                    require(
                                        REPLY_VALIDATOR.valid_hash(result_hash),
                                        f"{state_path}: reply attempt {task_key!r}/{attempt_id} result_sha256 must be SHA-256",
                                        errors,
                                    )
                                    if REPLY_VALIDATOR.valid_hash(result_hash):
                                        require(
                                            REPLY_VALIDATOR.sha256_file(result_path) == result_hash,
                                            f"{result_path}: reply attempt result_sha256 mismatch",
                                            errors,
                                        )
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
                                elif task.get("agent") in {"feature", "search", "screen"} and not task_key.startswith("reply-"):
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    require(
                                        is_legacy or result.get("retrieval_contract_version") == 2,
                                        f"{result_path}: retrieval_contract_version 2 required",
                                        errors,
                                    )
                                    if not is_legacy and result.get("retrieval_contract_version") == 2:
                                        validators = {
                                            "feature": validate_feature_result,
                                            "search": validate_search_result,
                                            "screen": validate_screen_result,
                                        }
                                        validators[task["agent"]](result_path, result, errors)
            selected = task.get("selected_attempt")
            task_attempt_ids[task_key] = set(by_id)
            if selected is not None:
                require(selected in by_id, f"{state_path}: task {task_key!r} selects unknown attempt {selected!r}", errors)
                if selected in by_id:
                    require(
                        by_id[selected].get("status") in {"completed", "late_completed"},
                        f"{state_path}: task {task_key!r} selects non-completed attempt {selected!r}",
                        errors,
                    )
            reply_v1_agents = {"amendment-review", "reply-review", "reply"}
            if task.get("agent") in reply_v1_agents and task.get("status") == "completed":
                require(
                    selected is not None,
                    f"{state_path}: task {task_key!r} status=completed must have selected_attempt",
                    errors,
                )

    validate_case_document_attempt_directories(task_dir, state, errors)
    validate_reply_stage_attempt_directories(task_dir, state, errors)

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
    REPLY_VALIDATOR.validate_reply_rounds(task_dir, state, errors)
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
            payload, _mode = STATE_UPDATER.read_state_readonly(state_path)
            state = json.loads(payload.decode("utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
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
        task_errors = validate_task_workspace(args.task.resolve())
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
