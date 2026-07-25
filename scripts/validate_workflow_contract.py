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
AGENTS = ROOT / ".claude" / "agents"
COORDINATOR = AGENTS / "coordinator.md"
FETCH_VALIDATOR_PATH = ROOT / ".claude/skills/fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_fetch_result", FETCH_VALIDATOR_PATH
)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)
REPORT_CONVERTER_PATH = ROOT / "scripts/report_json_to_md.py"
REPORT_CONVERTER_SPEC = importlib.util.spec_from_file_location(
    "report_json_to_md", REPORT_CONVERTER_PATH
)
assert REPORT_CONVERTER_SPEC and REPORT_CONVERTER_SPEC.loader
REPORT_CONVERTER = importlib.util.module_from_spec(REPORT_CONVERTER_SPEC)
REPORT_CONVERTER_SPEC.loader.exec_module(REPORT_CONVERTER)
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
    "report": "opus",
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
OUTPUT_IDENTITY_AGENTS = {"feature", "search", "screen", "compare", "judge", "report", "paper", "pscreen"}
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


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def require(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(message)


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
        coordinator_model is not None and coordinator_model.group(1) == "fable",
        "coordinator: model must be fable",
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
        ".claude/agents/coordinator.md": ["patent-workflow", "未加载对应 reference 不得写", "selected 结果", "不得在依赖任务仍为 running 时结束本轮", "build-report-packet", "materialize"],
        ".claude/skills/patent-workflow/SKILL.md": ["Coordinator-only", "references/workflow-state.md", "references/attempt-recovery.md", "references/patent-rounds.md", "references/paper-branch.md", "never ask a subagent"],
        ".claude/agents/fetch.md": ["mode\": \"target_patent", "`task_info.json` 由协调者", "fetch-document", "SINGLE_DOCUMENT_TASK_REQUIRED", "不得改写为绝对路径", "validation pending", "mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "mcp__annas__article_download", "机器生成模板"],
        ".claude/skills/fetch-document/SKILL.md": ["references/patent-fulltext.md", "references/paper-doi.md", "references/external-document.md", "exactly one", "validate_fetch_result.py", "--print-template"],
        ".claude/skills/fetch-document/references/patent-fulltext.md": ["fetch_google_patent.py", "never the HTML candidate or formal full text", "Copy its `attempts`", "mcp__DeepSeek-OCR-2__paddleocr_vl", "if both OCR MCPs fail", "generated result template"],
        ".claude/skills/fetch-document/references/paper-doi.md": ["mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl", "Never replace failed/unavailable OCR MCP calls", "public_open_access_pdf_ocr", "exact DOI only"],
        ".claude/skills/fetch-document/scripts/fetch_google_patent.py": ["--fulltext-output-file", "os.replace", '"attempts"'],
        ".claude/skills/fetch-document/references/result-contract.json": ["common_required", "attempt_required", "identity_required"],
        ".claude/skills/fetch-document/scripts/validate_fetch_result.py": ["load_contract", "template_for_mode", "char_count mismatch"],
        ".claude/agents/pscreen.md": ["\"doc_id\": \"NPL:paper_001\"", "不预先指定后续 F/A 物理路径"],
        ".claude/agents/compare.md": ["selected F", "每次调用只处理**一个** `doc_id`", "claim_correspondence"],
        ".claude/agents/feature.md": ["retrieval_contract_version", "translation_variants_en", "机器翻译变体", "claim_units"],
        ".claude/agents/search.md": ["retrieval_contract_version", "machine_translation_proximity", "native_expression_proximity", "functional_chain", "query_diversity"],
        ".claude/agents/screen.md": ["retrieval_contract_version", "ungrounded_covered_feature_ids", "machine_translation_track_accepted"],
        ".claude/skills/patent-workflow/references/workflow-state.md": ["contract_version: 4", "search_source_priority", "search_gap_exists"],
        ".claude/skills/patent-workflow/references/attempt-recovery.md": ["task_key + attempt_id", "late_completed", "output_collision"],
        ".claude/skills/patent-workflow/references/patent-rounds.md": ["search_gap_exists=true", "confirmed_partial"],
        ".claude/skills/patent-workflow/references/paper-branch.md": ["search_source_priority", "paper_a_confirmation"],
        ".claude/agents/judge.md": ["blocked_search_source_barrier", "禁止把 false 写成", "claim_correspondence_analysis"],
        ".claude/agents/report.md": ["report_packet_file", "report_plan_contract_version", "confirmed_family_reuse"],
        ".claude/rules/report-output.md": ["paper_search_recommended=false", "covered_by_preferred_source", "failed_paper_fulltexts", "report_contract_version"],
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
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{path}: root must be an object")
        return None
    return value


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
    if result.get("status") == "success":
        artifact = resolve_under(task_dir, fulltext_output_file, f"{result_path}: file_path", errors)
        require(
            artifact is not None and is_under(artifact, attempt_dir),
            f"{result_path}: success artifact must stay inside attempt_dir",
            errors,
        )


def validate_feature_result(
    result_path: Path,
    result: dict,
    errors: list[str],
    task_info: dict | None = None,
) -> None:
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
    require(
        result.get("claim_correspondence_contract_version") == 1,
        f"{result_path}: claim_correspondence_contract_version 1 required",
        errors,
    )
    if isinstance(task_info, dict):
        errors.extend(
            REPORT_CONVERTER.validate_claim_units(result, task_info, str(result_path))
        )
        errors.extend(
            REPORT_CONVERTER.validate_claim_families(result, task_info, str(result_path))
        )


def load_selected_fulltexts(
    task_dir: Path,
    selected: object,
    label: str,
    errors: list[str],
) -> dict[str, str]:
    texts: dict[str, str] = {}
    if not isinstance(selected, dict):
        errors.append(f"{label}: selected_fulltext_files must be an object")
        return texts
    for doc_id, relative in selected.items():
        path = resolve_under(task_dir, relative, f"{label}[{doc_id!r}]", errors)
        if path is None:
            continue
        try:
            texts[str(doc_id)] = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{label}[{doc_id!r}]: unreadable selected fulltext: {exc}")
    return texts


def validate_judge_packet_reference(
    task_dir: Path,
    result: dict,
    label: str,
    errors: list[str],
) -> None:
    packet_file = result.get("judge_packet_file")
    packet_hash = result.get("judge_packet_sha256")
    if (
        not isinstance(packet_file, str)
        or not packet_file.strip()
        or not isinstance(packet_hash, str)
        or not packet_hash.strip()
    ):
        errors.append(
            f"{label}: strict judge requires non-empty judge_packet_file and judge_packet_sha256"
        )
        return
    packet_path = resolve_under(task_dir, packet_file, f"{label}: judge_packet_file", errors)
    if packet_path is None:
        return
    packet = load_json(packet_path, errors)
    if packet is None:
        return
    require(
        packet.get("packet_contract_version") == 1 and packet.get("packet_type") == "judge",
        f"{label}: judge packet contract is invalid",
        errors,
    )
    require(
        packet.get("packet_sha256") == packet_hash
        and packet.get("packet_sha256") == REPORT_CONVERTER.packet_content_sha256(packet),
        f"{label}: judge packet hash is invalid",
        errors,
    )
    expected_pointers = {
        "task_info_file": "task_info.json",
        "selected_feature_result_file": result.get("selected_feature_result_file"),
        "selected_compare_result_files": result.get("selected_compare_result_files"),
        "selected_fulltext_files": result.get("selected_fulltext_files"),
    }
    require(
        packet.get("selected_pointers") == expected_pointers,
        f"{label}: judge packet pointers differ from judge selected inputs",
        errors,
    )
    errors.extend(
        REPORT_CONVERTER.validate_packet_source_hashes(
            task_dir, packet, f"{label}: judge packet"
        )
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
    for goal in ("novelty_search", "gap_search"):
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
    task_info_path = task_dir / "task_info.json"
    task_info = load_json(task_info_path, errors) if task_info_path.is_file() else None

    require(state.get("contract_version", 0) >= 4, f"{state_path}: contract_version 4 migration required", errors)
    tasks = state.get("tasks")
    require(isinstance(tasks, dict), f"{state_path}: tasks must be an object", errors)
    selected_feature_result = None
    if isinstance(tasks, dict):
        feature_task = next(
            (
                task
                for task in tasks.values()
                if isinstance(task, dict) and task.get("agent") == "feature"
            ),
            None,
        )
        if isinstance(feature_task, dict):
            selected_id = feature_task.get("selected_attempt")
            selected_attempt = next(
                (
                    attempt
                    for attempt in feature_task.get("attempts", [])
                    if isinstance(attempt, dict) and attempt.get("attempt_id") == selected_id
                ),
                None,
            )
            if isinstance(selected_attempt, dict):
                selected_path = resolve_under(
                    task_dir,
                    selected_attempt.get("output_file"),
                    f"{state_path}: selected feature result",
                    errors,
                )
                if selected_path is not None and selected_path.is_file():
                    selected_feature_result = load_json(selected_path, errors)

    task_attempt_ids: dict[str, set[str]] = {}
    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            if not isinstance(task, dict):
                errors.append(f"{state_path}: tasks[{task_key!r}] must be an object")
                continue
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
                    for artifact_file in artifact_files if isinstance(artifact_files, list) else []:
                        resolve_under(
                            task_dir,
                            artifact_file,
                            f"{state_path}: attempt {task_key!r}/{attempt_id} artifact_files",
                            errors,
                        )
                    if attempt.get("status") in {"completed", "late_completed", "superseded"}:
                        require(isinstance(output_file, str), f"{state_path}: completed attempt {task_key!r}/{attempt_id} lacks output_file", errors)
                        if result_path is not None:
                            result = load_json(result_path, errors)
                            if result is not None:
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
                                elif task.get("agent") in {"feature", "search", "screen"}:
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
                                        if task["agent"] == "feature":
                                            validate_feature_result(result_path, result, errors, task_info)
                                        else:
                                            validators[task["agent"]](result_path, result, errors)
                                elif task.get("agent") == "compare":
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    if not is_legacy:
                                        selected_fulltext = result.get("selected_fulltext_file")
                                        fulltext_path = resolve_under(
                                            task_dir,
                                            selected_fulltext,
                                            f"{result_path}: selected_fulltext_file",
                                            errors,
                                        )
                                        fulltext = None
                                        if fulltext_path is not None:
                                            try:
                                                fulltext = fulltext_path.read_text(encoding="utf-8")
                                            except OSError as exc:
                                                errors.append(f"{result_path}: unreadable selected fulltext: {exc}")
                                        if isinstance(task_info, dict):
                                            errors.extend(
                                                REPORT_CONVERTER.validate_compare_result(
                                                result,
                                                task_info,
                                                fulltext,
                                                selected_feature_result,
                                                label=str(result_path),
                                            )
                                            )
                                elif task.get("agent") == "judge":
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    if not is_legacy and isinstance(task_info, dict):
                                        validate_judge_packet_reference(
                                            task_dir, result, str(result_path), errors
                                        )
                                        fulltexts = load_selected_fulltexts(
                                            task_dir,
                                            result.get("selected_fulltext_files"),
                                            f"{result_path}: selected_fulltext_files",
                                            errors,
                                        )
                                        errors.extend(
                                            REPORT_CONVERTER.validate_judge_result(
                                                result,
                                                task_info,
                                                fulltexts,
                                                selected_feature_result,
                                                label=str(result_path),
                                            )
                                        )
                                elif task.get("agent") == "report":
                                    packet_candidates = [
                                        relative
                                        for relative in attempt.get("input_files", [])
                                        if isinstance(relative, str) and relative.endswith("report_packet.json")
                                    ]
                                    require(
                                        len(packet_candidates) == 1,
                                        f"{result_path}: report attempt requires exactly one report_packet.json input",
                                        errors,
                                    )
                                    if len(packet_candidates) == 1:
                                        packet_path = resolve_under(
                                            task_dir,
                                            packet_candidates[0],
                                            f"{result_path}: report packet",
                                            errors,
                                        )
                                        packet = load_json(packet_path, errors) if packet_path else None
                                        if packet is not None:
                                            errors.extend(
                                                REPORT_CONVERTER.validate_report_plan(
                                                    result, packet, str(result_path)
                                                )
                                            )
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
    selected_judge_is_strict = False
    for task in tasks.values() if isinstance(tasks, dict) else []:
        if not isinstance(task, dict) or task.get("agent") != "judge":
            continue
        selected_id = task.get("selected_attempt")
        selected_attempt = next(
            (
                attempt
                for attempt in task.get("attempts", [])
                if isinstance(attempt, dict) and attempt.get("attempt_id") == selected_id
            ),
            None,
        )
        if not isinstance(selected_attempt, dict):
            continue
        selected_path = resolve_under(
            task_dir,
            selected_attempt.get("output_file"),
            f"{state_path}: selected judge result",
            errors,
        )
        if selected_path is not None and selected_path.is_file():
            selected_result = load_json(selected_path, errors)
            selected_judge_is_strict = selected_judge_is_strict or (
                isinstance(selected_result, dict)
                and selected_result.get("claim_correspondence_contract_version") == 1
            )
    report_path = task_dir / "report.json"
    if report_path.is_file():
        report = load_json(report_path, errors)
        if report is not None:
            require(
                not selected_judge_is_strict or report.get("report_contract_version") == 2,
                f"{report_path}: strict selected judge requires report_contract_version 2",
                errors,
            )
            if report.get("report_contract_version") == 2:
                errors.extend(REPORT_CONVERTER.validate_strict_report_file(report_path, report))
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
