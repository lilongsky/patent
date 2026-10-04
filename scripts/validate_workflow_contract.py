#!/usr/bin/env python3
"""Validate the cross-file patent workflow contract with no dependencies."""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import tomllib
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from xml.etree import ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
REPORT_SEMANTICS_SPEC = importlib.util.spec_from_file_location("workflow_report_semantics", ROOT / "scripts" / "report_semantics.py")
assert REPORT_SEMANTICS_SPEC and REPORT_SEMANTICS_SPEC.loader
REPORT_SEMANTICS = importlib.util.module_from_spec(REPORT_SEMANTICS_SPEC)
REPORT_SEMANTICS_SPEC.loader.exec_module(REPORT_SEMANTICS)
LEGAL_VERDICTS_SPEC = importlib.util.spec_from_file_location("workflow_legal_verdicts", ROOT / "scripts" / "legal_verdicts.py")
assert LEGAL_VERDICTS_SPEC and LEGAL_VERDICTS_SPEC.loader
LEGAL_VERDICTS = importlib.util.module_from_spec(LEGAL_VERDICTS_SPEC)
LEGAL_VERDICTS_SPEC.loader.exec_module(LEGAL_VERDICTS)
STATE_UPDATER_PATH = ROOT / "scripts" / "update_workflow_state.py"
STATE_UPDATER_SPEC = importlib.util.spec_from_file_location(
    "workflow_contract_state_updater", STATE_UPDATER_PATH
)
assert STATE_UPDATER_SPEC and STATE_UPDATER_SPEC.loader
STATE_UPDATER = importlib.util.module_from_spec(STATE_UPDATER_SPEC)
STATE_UPDATER_SPEC.loader.exec_module(STATE_UPDATER)
WEB_FALLBACK_PATH = ROOT / "scripts" / "web_search_fallback.py"
WEB_FALLBACK_SPEC = importlib.util.spec_from_file_location(
    "workflow_web_search_fallback", WEB_FALLBACK_PATH
)
assert WEB_FALLBACK_SPEC and WEB_FALLBACK_SPEC.loader
WEB_FALLBACK = importlib.util.module_from_spec(WEB_FALLBACK_SPEC)
WEB_FALLBACK_SPEC.loader.exec_module(WEB_FALLBACK)
WEB_HISTORY_PATH = ROOT / "scripts" / "web_history_contract.py"
WEB_HISTORY_SPEC = importlib.util.spec_from_file_location(
    "workflow_web_history_contract", WEB_HISTORY_PATH
)
assert WEB_HISTORY_SPEC and WEB_HISTORY_SPEC.loader
WEB_HISTORY = importlib.util.module_from_spec(WEB_HISTORY_SPEC)
WEB_HISTORY_SPEC.loader.exec_module(WEB_HISTORY)
AGENTS_DIR = ROOT / ".codex" / "agents"
COORDINATOR = AGENTS_DIR / "coordinator.toml"
SKILLS_DIR = ROOT / ".agents" / "skills"
FETCH_VALIDATOR_PATH = SKILLS_DIR / "fetch-document/scripts/validate_fetch_result.py"
FETCH_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_fetch_result", FETCH_VALIDATOR_PATH
)
assert FETCH_VALIDATOR_SPEC and FETCH_VALIDATOR_SPEC.loader
FETCH_VALIDATOR = importlib.util.module_from_spec(FETCH_VALIDATOR_SPEC)
FETCH_VALIDATOR_SPEC.loader.exec_module(FETCH_VALIDATOR)
CONVERTER_PATH = ROOT / "scripts" / "patsnap_results_to_publication_numbers.py"
CONVERTER_SPEC = importlib.util.spec_from_file_location("patsnap_results_to_publication_numbers", CONVERTER_PATH)
assert CONVERTER_SPEC and CONVERTER_SPEC.loader
CONVERTER = importlib.util.module_from_spec(CONVERTER_SPEC)
CONVERTER_SPEC.loader.exec_module(CONVERTER)
SECURITY_PATH = ROOT / "scripts" / "reply_security.py"
SECURITY_SPEC = importlib.util.spec_from_file_location("workflow_contract_security", SECURITY_PATH)
assert SECURITY_SPEC and SECURITY_SPEC.loader
SECURITY = importlib.util.module_from_spec(SECURITY_SPEC)
SECURITY_SPEC.loader.exec_module(SECURITY)
GAP_PATH = ROOT / "scripts" / "workflow_v7_gap.py"
GAP_SPEC = importlib.util.spec_from_file_location("workflow_contract_v7_gap", GAP_PATH)
assert GAP_SPEC and GAP_SPEC.loader
GAP = importlib.util.module_from_spec(GAP_SPEC)
GAP_SPEC.loader.exec_module(GAP)


class _DuplicateJSONKey(ValueError):
    pass


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateJSONKey(f"duplicate JSON key {key!r}")
        value[key] = item
    return value


def _strict_json_loads(value: str | bytes) -> object:
    return json.loads(value, object_pairs_hook=_strict_object_pairs)


REPLY_VALIDATOR_PATH = ROOT / "scripts" / "validate_reply_round.py"
REPLY_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_reply_round", REPLY_VALIDATOR_PATH
)
assert REPLY_VALIDATOR_SPEC and REPLY_VALIDATOR_SPEC.loader
REPLY_VALIDATOR = importlib.util.module_from_spec(REPLY_VALIDATOR_SPEC)
REPLY_VALIDATOR_SPEC.loader.exec_module(REPLY_VALIDATOR)
TASK_INFO_BUILDER_PATH = ROOT / "scripts" / "build_task_info.py"
TASK_INFO_BUILDER_SPEC = importlib.util.spec_from_file_location(
    "build_task_info", TASK_INFO_BUILDER_PATH
)
assert TASK_INFO_BUILDER_SPEC and TASK_INFO_BUILDER_SPEC.loader
TASK_INFO_BUILDER = importlib.util.module_from_spec(TASK_INFO_BUILDER_SPEC)
TASK_INFO_BUILDER_SPEC.loader.exec_module(TASK_INFO_BUILDER)
PROACTIVE_VALIDATOR_PATH = ROOT / "scripts" / "validate_proactive_amendment.py"
PROACTIVE_VALIDATOR_SPEC = importlib.util.spec_from_file_location(
    "validate_proactive_amendment", PROACTIVE_VALIDATOR_PATH
)
assert PROACTIVE_VALIDATOR_SPEC and PROACTIVE_VALIDATOR_SPEC.loader
PROACTIVE_VALIDATOR = importlib.util.module_from_spec(PROACTIVE_VALIDATOR_SPEC)
PROACTIVE_VALIDATOR_SPEC.loader.exec_module(PROACTIVE_VALIDATOR)
SUGGESTIONS_PATH = ROOT / "scripts" / "report_search_suggestions.py"
SUGGESTIONS_SPEC = importlib.util.spec_from_file_location(
    "report_search_suggestions", SUGGESTIONS_PATH
)
assert SUGGESTIONS_SPEC and SUGGESTIONS_SPEC.loader
SUGGESTIONS = importlib.util.module_from_spec(SUGGESTIONS_SPEC)
SUGGESTIONS_SPEC.loader.exec_module(SUGGESTIONS)
FETCH_RESULT_CONTRACT = _strict_json_loads(
    (SKILLS_DIR / "fetch-document/references/result-contract.json").read_text(encoding="utf-8")
)
WORKER_AGENTS = {
    "amendment-review", "compare", "feature", "fetch", "judge", "paper",
    "pscreen", "report", "reply", "reply-review", "screen", "search",
}
EXPECTED_AGENTS = WORKER_AGENTS | {"coordinator"}
REQUIRED_MCP_TOOLS = {
    "search": {
        "mcp__epo__search_patents",
        "mcp__epo__get_patent_abstracts",
        "mcp__epo__get_usage_stats",
        "mcp__minimax__web_search",
    },
    "paper": {
        "mcp__aminer_mcp__search_papers",
        "mcp__aminer_mcp__search_papers_pro",
        "mcp__aminer_mcp__search_papers_by_title",
        "mcp__aminer_mcp__get_paper_info",
    },
}
OUTPUT_IDENTITY_AGENTS = {
    "amendment-review", "feature", "search", "screen", "compare", "judge", "paper", "pscreen", "reply-review",
}
# Search v2's task-local handoff is intentionally semantic-only: its identity
# and mechanical result fields are bound later by the coordinator assembler.
# Other role examples remain formal result examples and keep the identity gate.
SEMANTIC_HANDOFF_AGENTS = {"search"}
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
GAP_ROUTE_STATUSES = {"resolved", "running", "completed", "superseded"}
GAP_SOURCE_PROGRESS_STATUSES = {
    "not_started", "running", "completed", "failed", "blocked", "not_needed",
}
GAP_SOURCE_TERMINAL_STATUSES = {"completed", "failed", "blocked"}
GAP_ROUTE_COMPLETION_REASONS = {
    "covered_by_preferred_source",
    "covered_by_ordered_source",
    "both_sources_terminated",
    "all_sources_terminated",
    "user_instruction_skip_search",
}

# Contract 6 adds MiniMax WebSearch as a final, candidate-only source.  It is
# deliberately kept outside ``search_source_priority`` (which remains the
# paper/patent ordering) and outside the EPO v3/v4 result contracts.
WEB_SEARCH_RESULT_VERSION = 1
WEB_SEARCH_PROVIDER = "minimax"
WEB_SEARCH_TOOL = "mcp__minimax__web_search"
WEB_SEARCH_STATUSES = {"not_started", "running", "completed", "failed", "blocked", "not_needed"}
WEB_SEARCH_TERMINAL_STATUSES = {"completed", "failed", "blocked"}
WEB_SEARCH_OUTCOMES = {
    "accepted",
    "zero_results",
    "provider_failure",
    "transport_failure",
    "service_failure",
}
WEB_SEARCH_SUCCESS_OUTCOMES = {"accepted", "zero_results"}
WEB_SEARCH_FAILURE_OUTCOMES = {"provider_failure", "transport_failure", "service_failure"}
WEB_SEARCH_ROUND_ID_RE = re.compile(r"^web_round_\d{3}$")
WEB_SEARCH_LOOP_GOALS = {"novelty_search"}
WEB_SEARCH_RECEIPT_REQUIRED_KEYS = {
    "schema_version", "evidence_schema_version", "provider", "tool",
    "recorded_at", "query", "query_sha256", "provider_status", "outcome",
    "organic", "provider_raw",
}
WEB_SEARCH_RESULT_REQUIRED_KEYS = {
    "retrieval_contract_version", "task_key", "attempt_id", "round_id",
    "source", "search_goal", "gap_route_id", "retrieval_target_feature_ids",
    "prior_art_cutoff_date", "provider", "tool", "provider_status", "status",
    "outcome", "queries",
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
    "target_fetch",
    "claims_source",
}
PROACTIVE_TASK_INFO_FIELDS = {"description_source", "review_basis"}
RUNNING_TASK_FIELDS = {
    "task_key", "agent", "attempt_id", "attempt_dir", "output_file",
    "input_files", "status",
}
CASE_DOCUMENT_TASK_RE = re.compile(r"^case-document:oa_(\d{2}):([a-z0-9_]+)$")
CASE_DOCUMENT_ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
REPLY_STAGE_TASK_RE = re.compile(r"^(amendment-review|reply-review-precheck|reply-review|reply):oa_(\d{2})$")
REPLY_STAGE_ATTEMPT_RE = re.compile(r"^attempt_\d{3}$")
REPLY_RECHECK_TASK_RE = REPLY_VALIDATOR.RECHECK_TASK_RE
PROACTIVE_CLAIMS_TASK_KEYS = PROACTIVE_VALIDATOR.PROACTIVE_CLAIMS_TASK_KEYS
PROACTIVE_REVIEW_TASK_KEYS = PROACTIVE_VALIDATOR.PROACTIVE_REVIEW_TASK_KEYS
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
V3_RESULT_REQUIRED_KEYS = {"retrieval_contract_version", "task_key", "attempt_id", "round_id", "search_goal", "input_feature", "gap_route_id", "retrieval_target_feature_ids", "prior_art_cutoff_date", "patsnap_queries", "patsnap_calls"}
V3_RESULT_OPTIONAL_KEYS = {"fallback_reason", "fallback_source_files", "search_queries", "query_diversity", "query_diagnostics", "enrichment_manifest", "inherited_evidence"}
V4_RESULT_REQUIRED_KEYS = {
    "retrieval_contract_version", "task_key", "attempt_id", "round_id",
    "search_goal", "input_feature", "gap_route_id",
    "retrieval_target_feature_ids", "prior_art_cutoff_date",
    "search_queries", "epo_calls",
}
V4_RESULT_OPTIONAL_KEYS = {
    "task_id", "target_features", "query_diagnostics", "status", "outcome",
    "accepted", "business_round_completed", "substantive_round_completed",
    "provider_calls_used", "failure_reason", "failure_class", "errors",
    "summary", "accepted_query_ids", "attempted_query_ids", "epo_candidate_policy",
    "runtime_failure",
}
V4_QUERY_OPTIONAL_KEYS = {
    "normalized_cql", "evidence_file", "log_file", "raw_sha256",
    "original_keywords", "cutoff", "max_results", "total_results",
    "status", "outcome", "error", "failure_reason", "failure_class",
    "returned_results", "truncated", "provider_calls_used", "continuation_error", "retrieved_through", "start_position",
    "unavailable_positions",
}
V4_OUTCOMES = {
    "accepted", "zero_results", "unavailable_results", "over_limit", "provider_failure",
    "transport_failure", "service_failure", "partial_failure",
    "no_actionable_results", "version_mismatch",
}
V4_QUERY_PURPOSES = {
    "machine_translation_proximity", "native_expression_proximity",
    "functional_chain", "claim_scope_recall", "gap_feature_proximity",
    "gap_feature_proxy", "gap_technical_relation",
}
V4_CALL_REQUIRED_KEYS = {"query_id", "role", "evidence_file"}
V4_CALL_OPTIONAL_KEYS = {"status", "outcome", "error"}
V4_MAX_EPO_CALLS = 6
V4_RUNTIME_FAILURE_CODE = "EPO_EMPTY_ARGUMENT_EOF"
V4_RUNTIME_FAILURE_KEYS = {
    "error_code", "failure_origin", "preserved_valid_evidence", "provider_calls_used",
}
EPO_CANDIDATE_POLICY_BOUNDED_WINDOW = "bounded_window_v1"
EPO_CANDIDATE_POLICY_SCREEN_BATCHES = "screen_batches_320_v1"
M4_SCREEN_BATCH_SIZE = 80
M4_SCREEN_BATCH_MAX = 320
M4_SCREEN_QUERY_MAX = 160
# Search v4/v2 policy used by the two-stage Screen batching flow.  Keep this
# separate from bounded_window_v1: the latter is a historical 80-result
# contract and its hash/one-provider-call requirements remain unchanged.
EPO_CANDIDATE_POLICIES = frozenset({
    EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
    EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
})
V3_PURPOSES = {"gap_feature_proximity", "gap_feature_proxy", "gap_technical_relation"}
V3_EXCEPTIONS = {"single_target_feature_no_sen", "single_word_group_no_w2", "explicit_proximity_relation"}
V3_EVIDENCE_KEYS = {"schema_version", "evidence_schema_version", "provider", "tool", "recorded_at", "query_sha256", "pub_date_before", "call_role", "call_receipt", "query_validation", "request", "response"}
V3_INHERITED_EVIDENCE_KEYS = {
    "source_task_key", "source_attempt_id", "evidence_file", "sha256",
    "query_id", "role",
}
V3_REQUEST_REQUIRED_KEYS = {"method", "path", "body", "output_file", "call_role"}
V3_TERM_FIELDS = {"zh": ("feature_cn", "synonyms_cn", "key_terms_cn"), "en_native": ("feature_native_en", "synonyms_en"), "en_machine": ("translation_variants_en",)}
V3_W2_TERM_FIELDS = {"synonyms_cn", "key_terms_cn", "synonyms_en", "translation_variants_en"}
V3_PATSNAP_MAX_QUERY_CHARS = 3000
V3_PATSNAP_CUTOFF_SUFFIX = " AND PBDT:[* TO 00000000]"
V3_PATSNAP_QUERY_MAX_CHARS = V3_PATSNAP_MAX_QUERY_CHARS - len(V3_PATSNAP_CUTOFF_SUFFIX)
V3_RELATION_BATCH_SIZE = 3
V3_PATSNAP_MAX_TARGETS = 5
V3_RETRIEVAL_PRIORITIES = {1, 2, 3}
V3_RETRIEVAL_ROLE_HINTS = {"semantic", "carrier_candidate"}
V3_FORBIDDEN_FIELDS_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(TTL|ABST|CLMS|ICLMS|DESC|TA|TAC)\s*:")
V3_RECORDED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$")
M4_ROUND_ID_RE = re.compile(r"^round_(\d{3})$")
M4_TRACK_PURPOSES = {
    "machine_translation_track": "machine_translation_proximity",
    "native_expression_track": "native_expression_proximity",
    "functional_chain_track": "functional_chain",
}
M4_MANIFEST_KEYS = {"enriched_candidate_log", "p011_evidence_files"}
M4_LOG_KEYS = {"schema_version", "candidates"}
M4_CANDIDATE_KEYS = {"candidate_key", "identity", "primary_provenance", "supplemental_provenance", "p011"}
M4_PROVENANCE_KEYS = {"language", "query_id", "evidence_file", "result_index"}
M4_P011_REF_KEYS = {"evidence_file", "response_index"}
M4_P011_EVIDENCE_KEYS = {"schema_version", "evidence_schema_version", "provider", "tool", "recorded_at", "call_role", "call_receipt", "request", "response"}
M4_P011_EVIDENCE_OPTIONAL_KEYS = {"query_sha256", "pub_date_before", "query_validation"}
M4_P011_REQUEST_KEYS = {"method", "path", "query", "output_file", "call_role"}
M4_V2_MANIFEST_KEYS = {"enriched_candidate_log", "publication_number_handoff", "epo_abstract_evidence_file"}
M4_V2_LOG_KEYS = {"schema_version", "candidates"}
M4_V2_CANDIDATE_KEYS = {"candidate_key", "identity", "publication_number", "primary_provenance", "supplemental_provenance", "epo_abstract"}
M4_V2_EPO_REF_KEYS = {"evidence_file", "response_index", "status"}
M4_V2_HANDOFF_KEYS = {"schema_version", "candidates"}
M4_V2_EPO_KEYS = {"schema_version", "evidence_schema_version", "provider", "tool", "recorded_at", "call_receipt", "request", "batches", "results"}
M4_V2_EPO_REQUEST_KEYS = {"method", "path", "content_type", "accept", "output_file", "publication_numbers"}
M4_V2_EPO_BATCH_KEYS = {"publication_numbers", "docdb_numbers", "request_body", "response"}
M4_V2_EPO_RESULT_KEYS = {"requested_publication_number", "status", "publication_number", "abstract", "abstract_language", "title", "publication_date"}
M4_V2_PUBLICATION_RE = re.compile(r"^([A-Z]{2})([0-9]{1,15})([A-Z][0-9]?)$")
M4_V2_EPO_EXCHANGE_NS = "http://www.epo.org/exchange"
M4_SCREEN_REQUIRED_KEYS = {"retrieval_contract_version", "task_key", "attempt_id", "round_id", "search_goal", "input_search", "candidate_rankings"}
M4_SCREEN_OPTIONAL_KEYS = {
    "task_id", "target_features", "is_valid_round", "re_search_needed", "novelty_stop_blocker",
    "has_actionable_candidates", "coverage_complete", "coverage_gap_exists", "search_gap_exists",
    "coverage_observations", "re_search_suggestion", "high_relevance", "low_relevance", "not_relevant",
    "duplicate_doc_ids", "excluded_results", "unassessed", "new_candidate_doc_ids", "summary", "need_fulltext", "optional_fulltext", "enriched_candidate_log",
}
M4_RANKING_KEYS = {"provider", "query_id", "candidate_key", "rank", "evidence_file"}
M4_SCREEN_CANDIDATE_REQUIRED_KEYS = {
    "candidate_key", "id", "title", "abstract", "rank", "query_id", "evidence_file",
}
M4_SCREEN_CANDIDATE_OPTIONAL_KEYS = {
    "publication_date", "publication_date_unavailable", "status",
}
M4_ID_FIELDS = ("patent_id", "patentId", "id")
M4_PN_FIELDS = ("pn", "patent_number", "patentNumber", "publication_number", "publicationNumber")
M4_LOG_IDENTITY_KEYS = {"patent_id", "pn"}
M4_EPO_POINTER_FIELDS = ("log_file", "evidence_file")
M4_EPO_SCHEMA_VERSION = 3
M4_EPO_OUTPUT_KEYS = {"evidence_schema_version", "query_id", "request", "query_sha256", "request_sha256", "results", "total_results", "range"}
# New screen_batches_320_v1 raw files may omit the legacy hash fields.  They
# remain required by the legacy/ bounded validators, so they are optional only
# at the common shape gate and are checked conditionally below.
M4_EPO_OUTPUT_OPTIONAL_KEYS = {"provider_response", "query_sha256", "request_sha256", "provider_calls_used", "continuation_error", "retrieved_through", "unavailable_positions", "status", "failure_class", "error", "http_status", "error_type"}
M4_EPO_REQUEST_KEYS = {"original_keywords", "normalized_cql", "cutoff", "max_results", "output_path"}
M4_EPO_REQUEST_OPTIONAL_KEYS = {"start_position"}
M4_EPO_RESULT_KEYS = {"id", "title", "abstract", "rank"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PAPER_CALL_LEDGER_VERSION = 1
PAPER_CALL_LEDGER_SCHEMA = "paper-aminer-call-ledger-v1"
PAPER_CALL_RECORD_SCHEMA = "paper-aminer-call-record-v1"
PAPER_CALL_CAPTURE_VERSION = 1
PAPER_CALL_RECEIPT_SCHEMA = "paper-aminer-call-receipt-v1"
PAPER_CALL_RECEIPT_MANIFEST_SCHEMA = "paper-aminer-receipt-manifest-v1"
PAPER_CALL_SUMMARY_SCHEMA = "paper-aminer-call-summary-v1"
PAPER_CALL_STATUSES = {"success", "no_data", "error"}
PAPER_CALL_TOOL_TO_API = {
    "mcp__aminer_mcp__search_papers": "paper_qa_search",
    "mcp__aminer_mcp__search_papers_pro": "paper_search_pro",
    "mcp__aminer_mcp__search_papers_by_title": "paper_search_free",
    "mcp__aminer_mcp__get_paper_info": "paper_info",
}
PAPER_CALL_API_KEYS = set(PAPER_CALL_TOOL_TO_API.values()) | {"paper_detail"}
TARGET_TASK_KEYS = {"target_patent", "fetch:target"}
RETRIEVAL_ONLY_FEATURE_KEYS = {
    "feature_en", "feature_native_en", "synonyms_cn", "synonyms_en",
    "translation_variants_en", "key_terms_cn", "key_terms_en",
    "retrieval_priority", "retrieval_reason", "retrieval_role_hint",
}
CLAIM_ONLY_FEATURE_KEYS = {
    "id", "source_claim", "source_claim_type", "source_claim_category",
    "claim_quote", "claim_anchor", "feature_cn", "is_essential",
} | RETRIEVAL_ONLY_FEATURE_KEYS
CLAIM_ONLY_RESULT_KEYS = {
    "retrieval_contract_version", "feature_scope", "task_id", "task_key",
    "attempt_id", "publication_number", "task_info_file", "task_info_sha256",
    "claims_sha256", "atomic_features", "claim_feature_sets",
}
COMPARE_MATCH_STATUSES = {"full", "equivalent", "partial", "missing"}
JUDGE_REJECTION_TYPES = {"novelty", "inventive_step", "no_prior_art", "none"}

# Stable machine-readable validation receipt. The historical validator API
# remains list[str]; callers that need severity/rule IDs use diagnostics.
VALIDATION_RECEIPT_SCHEMA = "workflow-validation-receipt-v1"
VALIDATION_SEVERITIES = {"hard", "warning", "note"}
REPORT_END_SENTINEL = "<!-- REPORT_END -->"
PRELAUNCH_SUPERSESSION_SCOPES = frozenset({"attempt_supersession", "contract_correction"})


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _advisory(condition: bool, message: str, errors: list[str]) -> None:
    if not condition:
        errors.append(f"producer label advisory: {message}")


def _task_by_key(tasks: object, task_key: object) -> dict | None:
    if not isinstance(tasks, dict) or not isinstance(task_key, str):
        return None
    task = tasks.get(task_key)
    if isinstance(task, dict):
        return task
    if task_key.startswith("/tasks/"):
        parts = task_key[1:].split("/")
        if len(parts) == 2 and parts[0] == "tasks":
            decoded = parts[1].replace("~1", "/").replace("~0", "~")
            value = tasks.get(decoded)
            return value if isinstance(value, dict) else None
    if "~1" in task_key or "~0" in task_key:
        value = tasks.get(task_key.replace("~1", "/").replace("~0", "~"))
        return value if isinstance(value, dict) else None
    return None


def _receipt_rule_id(message: str) -> str:
    lowered = message.casefold()
    if "epo abstract pointer is not exact" in lowered:
        return "VC-EPO-ABSTRACT-POINTER"
    if "producer label advisory" in lowered:
        return "VC-PRODUCER-LABEL"
    if "unknown fields" in lowered:
        return "VC-EXTENSION-UNKNOWN"
    if "expression_source" in lowered:
        return "VC-EXPRESSION-SOURCE"
    if "coverage" in lowered and "derived" in lowered:
        return "VC-COVERAGE-DERIVED"
    if "probe" in lowered and "accepted" in lowered:
        return "VC-PROBE-ACCEPTANCE"
    normalized = re.sub(r"/(?:private/)?[^: ]+", "<path>", message)
    return "VC-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def _validation_issue(severity: str, message: str, *, code: str = "") -> dict[str, str]:
    if severity not in VALIDATION_SEVERITIES:
        raise ValueError(f"invalid validation severity: {severity!r}")
    return {"severity": severity, "message": str(message), "rule_id": code or _receipt_rule_id(message)}


def _receipt_severity(message: str) -> str:
    lowered = message.casefold()
    hard_markers = ("evidence", "receipt", "sha", "hash", "cutoff", "identity", "provider", "publication")
    if lowered.startswith("workspace warning:"):
        return "warning"
    if "ordering differs" in lowered and ("set is unchanged" in lowered or "identity set is unchanged" in lowered):
        return "warning"
    if "calls must be ordered" in lowered or "calls ordering differs" in lowered:
        return "warning"
    if "legacy search_gap_exists" in lowered and "differs" in lowered:
        return "warning"
    if "more than three semantic" in lowered or "more than 3 semantic" in lowered:
        return "warning"
    if "unknown fields" in lowered:
        names = lowered.split("unknown fields", 1)[-1]
        tokens = [token.strip(" ,.'\"") for token in names.split(",") if token.strip()]
        return "note" if tokens and all(token.startswith(("x_", "extension_")) for token in tokens) else "warning"
    if "producer label advisory" in lowered:
        return "warning"
    if "expression_source" in lowered and ("mismatch" in lowered or "must use" in lowered) and not any(marker in lowered for marker in hard_markers):
        return "warning"
    if "not derived" in lowered and "coverage" in lowered:
        return "warning"
    if "unaccepted" in lowered and any(marker in lowered for marker in ("probe", "materialize", "query")) and not any(marker in lowered for marker in hard_markers):
        return "warning"
    if any(marker in lowered for marker in ("order differs", "ordering differs", "same id", "same set")) and not any(marker in lowered for marker in hard_markers):
        return "warning"
    if "is_valid_round" in lowered and any(marker in lowered for marker in ("actionable", "independent", "derived")) and not any(marker in lowered for marker in hard_markers):
        return "warning"
    return "hard"


def _hard_validation_errors(messages: list[str]) -> list[str]:
    return [message for message in messages if _receipt_severity(message) == "hard"]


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

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_json(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def validate_user_authorized_override(value: object, label: str, errors: list[str]) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        errors.append(f"{label}: user_authorized_override must be an object")
        return
    scope = value.get("scope")
    require(value.get("authorized_by") == "user", f"{label}: override authorized_by must be user", errors)
    require(
        isinstance(scope, list)
        and bool(scope)
        and all(isinstance(item, str) and bool(item.strip()) for item in scope)
        and len(scope) == len(set(scope)),
        f"{label}: override scope must be a non-empty unique string array",
        errors,
    )
    require(
        isinstance(value.get("reason"), str) and bool(value["reason"].strip()),
        f"{label}: override reason must be non-empty",
        errors,
    )
    require(
        isinstance(value.get("executor"), str) and bool(value["executor"].strip()),
        f"{label}: override executor must be non-empty",
        errors,
    )

def validate_contract() -> list[str]:
    errors: list[str] = []
    require(COORDINATOR.is_file(), ".codex/agents/coordinator.toml: missing coordinator contract", errors)
    declared = {p.stem for p in AGENTS_DIR.glob("*.toml")}
    require(declared == EXPECTED_AGENTS, f"Codex agent mismatch: expected={sorted(EXPECTED_AGENTS)} files={sorted(declared)}", errors)

    expected_models = {
        role: f"patent.{role}" for role in EXPECTED_AGENTS - {"coordinator"}
    }
    expected_efforts = {
        role: "max" if role in {"fetch", "reply", "report"} else "xhigh" for role in expected_models
    }
    active_text: dict[str, str] = {}
    stale_runtime = re.compile(
        r"(?i)(?:legacy_prompt_path|legacy_runtime|server_tool|Codex Read|Codex Write|"
        r"read\(file_path=|write\(file_path=|task-notification|\{project_path\}|"
        r"workspace/\{publication_number\}|\bBash\b)"
    )
    flattened_tools = re.compile(
        r"(?<![A-Za-z0-9_])(?:epo_(?:search_patents|get_patent_abstracts|get_usage_stats|get_patent_fulltext)|"
        r"annas_(?:article_search|article_download)|aminer_mcp_(?:search_papers(?:_pro|_by_title)?|get_paper_info)|"
        r"PaddleOCR-VL_paddleocr_vl|DeepSeek-OCR-2_paddleocr_vl|patsnap-search-mcp_search_patents)(?![A-Za-z0-9_])"
    )
    for path in sorted(AGENTS_DIR.glob("*.toml")):
        try:
            config = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            errors.append(f"{path}: unreadable TOML: {exc}")
            continue
        role = path.stem
        require(config.get("name") == role, f"{path}: name must be {role!r}", errors)
        require(isinstance(config.get("description"), str) and config["description"].strip(), f"{path}: description is required", errors)
        if role != "coordinator":
            require(config.get("model") == expected_models[role], f"{path}: fixed model mismatch", errors)
            require(config.get("model_reasoning_effort") == expected_efforts[role], f"{path}: fixed reasoning effort mismatch", errors)
        instructions = config.get("developer_instructions")
        require(isinstance(instructions, str) and len(instructions.strip()) >= 500, f"{path}: complete developer_instructions required", errors)
        if not isinstance(instructions, str):
            continue
        active_text[role] = instructions
        require(not stale_runtime.search(instructions), f"{path}: stale legacy runtime wording", errors)
        require(not flattened_tools.search(instructions), f"{path}: flattened MCP tool name is forbidden", errors)
        for marker in LEGACY_INPUT_MARKERS.get(role, ()):
            require(marker not in instructions, f"{path}: stale fixed input path {marker!r}", errors)
        for tool in REQUIRED_MCP_TOOLS.get(role, set()):
            require(tool in instructions, f"{path}: required Codex MCP tool {tool!r} is absent", errors)

    profile_path = ROOT / ".codex-cli" / "patent.config.toml"
    try:
        profile = tomllib.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        errors.append(f"{profile_path}: unreadable TOML: {exc}")
        profile = {}
    require(profile.get("model") == "patent.coordinator", f"{profile_path}: coordinator model mismatch", errors)
    require(profile.get("model_reasoning_effort") == "max", f"{profile_path}: coordinator reasoning effort mismatch", errors)
    configured = profile.get("agents")
    registered = {name for name, value in configured.items() if isinstance(value, dict)} if isinstance(configured, dict) else set()
    require(registered == WORKER_AGENTS, f"{profile_path}: specialist registration mismatch", errors)
    if isinstance(configured, dict):
        for role in WORKER_AGENTS:
            entry = configured.get(role)
            require(isinstance(entry, dict), f"{profile_path}: missing agent entry {role!r}", errors)
            if isinstance(entry, dict):
                expected_path = (AGENTS_DIR / f"{role}.toml").resolve()
                configured_value = entry.get("config_file")
                configured_path = None
                if isinstance(configured_value, str) and configured_value.strip():
                    configured_path = Path(configured_value)
                    if not configured_path.is_absolute():
                        configured_path = profile_path.parent / configured_path
                    configured_path = configured_path.resolve()
                require(
                    configured_path == expected_path,
                    f"{profile_path}: {role} must reference {expected_path} (resolved relative to the profile)",
                    errors,
                )
                require(expected_path.is_file(), f"{profile_path}: {role} config_file is missing", errors)
    require(profile.get("mcp_servers", {}).get("epo", {}).get("tools", {}).get("get_usage_stats", {}).get("approval_mode") == "approve",
            f"{profile_path}: EPO approval stanza changed", errors)
    require(profile.get("mcp_servers", {}).get("PaddleOCR-VL", {}).get("tools", {}).get("paddleocr_vl", {}).get("approval_mode") == "approve",
            f"{profile_path}: PaddleOCR approval stanza changed", errors)

    for legacy in (ROOT / ".opencode", ROOT / ".claude"):
        require(not legacy.exists(), f"{legacy}: legacy runtime directory must be absent", errors)
    for skill in ("patent-workflow", "patent-evidence-output", "fetch-document"):
        skill_dir = SKILLS_DIR / skill
        require(skill_dir.is_dir() and not skill_dir.is_symlink(), f"{skill_dir}: skill must be a real directory", errors)
        require((skill_dir / "SKILL.md").is_file(), f"{skill_dir}/SKILL.md: missing", errors)

    markers = {
        "AGENTS.md": [
            "The top-level `coordinator` owns the current user intent",
            "Keep ccLoad aliases `patent.<role>` fixed",
            "The project's `.codex/config.toml` is the only Codex MCP registration source",
            "Keep PatSnap retired: never re-enable its MCP, call its binary, or use its HTTP API",
            "Engineering work on this checkout does not authorize changes to global MCP or CC Switch configuration",
            "New attempts use `contract_version: 7`",
            "Feature is claim-only; Search preserves raw receipts; Fetch verifies identity, full text, and public date",
        ],
        "coordinator": [
            "## 使命", "## 最新用户意图与范围", "## 决策循环", "## 自治策略", "## 证据职责", "## 异常与交付",
            "coordinator-actions-v7.md", "direct-fetch-bootstrap.md",
            "PatSnap 保持退休", "不得伪造执行记录", "不得声称盲审",
            "已完成的用户义务、未解阻塞、证据就绪状态", "回案答复、reply-review 与主动补正",
        ],
        ".agents/skills/patent-workflow/SKILL.md": [
            "Coordinator-only", "references/agent-contract-v7.md", "references/workflow-state.md",
            "references/attempt-recovery.md", "references/patent-rounds.md", "references/paper-branch.md",
            "Load no coordinator reference into a specialist's context",
        ],
        ".agents/skills/patent-evidence-output/SKILL.md": [
            "references/external-prior-art.md", "references/common-knowledge.md",
            "references/report-output.md", "Load only the reference required by the current decision",
            "does not automatically add it to an external prior-art catalog",
        ],
        "fetch": [
            "mode: \"candidate_document\"", "material_normalization", "fetch-document",
            "fetch_contract_version: 7", "source_candidate_id", "publication_date_evidence",
            "fulltext_sha256", "target_patent", "不得补造 Search", "公开日期",
        ],
        ".agents/skills/fetch-document/SKILL.md": [
            "references/patent-fulltext.md", "references/paper-doi.md", "references/external-document.md",
            "references/review-support-document.md", "references/case-document.md", "exactly one", "validate_fetch_result.py", "--print-template",
            "mcp__web_history__check_web_history", "historical_trigger", "corroborate_claimed_date",
            "find_pre_cutoff_version",
        ],
        ".agents/skills/fetch-document/references/review-support-document.md": [
            "review_support_document", "DOCUMENT_CLASSIFICATION_MISMATCH", "review_support_documents",
            "review_support_files", "never uses an `NPL:` prefix",
        ],
        ".agents/skills/fetch-document/references/patent-fulltext.md": [
            "local_pdf_path", "local_pdf_ocr", "workspace_root", "local_pdf", "paddleocr_vl",
            "deepseek_ocr_2", "Never call EPO fulltext for a CN", "fetch_google_patent.py",
            "不读取 HTML candidate 或正式全文", "将其 `attempts` 和 metadata 复制",
            "mcp__DeepSeek-OCR-2__paddleocr_vl", "if both OCR MCPs fail", "generated result template",
        ],
        ".agents/skills/fetch-document/references/paper-doi.md": [
            "mcp__PaddleOCR-VL__paddleocr_vl", "mcp__DeepSeek-OCR-2__paddleocr_vl",
            "workspace_root", "Never replace failed/unavailable OCR MCP calls", "public_open_access_pdf_ocr", "exact DOI only",
        ],
        ".agents/skills/fetch-document/scripts/fetch_google_patent.py": [
            "--fulltext-output-file", "os.replace", "attempts",
        ],
        ".agents/skills/fetch-document/references/result-contract.json": [
            "common_required", "attempt_required", "identity_required", "local_pdf_ocr", "case_document",
            "review_support_document", "review_support", "archive_snapshot", "archive_evidence",
            "ocr_bridge",
        ],
        ".agents/skills/fetch-document/references/case-document.md": [
            "start_reply_case_document_attempt.py", "--verify", "workspace_root", "CASE_DOCUMENT_ATTEMPT_UNREGISTERED",
        ],
        ".agents/skills/fetch-document/scripts/validate_fetch_result.py": [
            "load_contract", "template_for_mode", "char_count mismatch",
            "local_pdf_ocr attempts must use only local PDF or OCR sources",
            "case_document source_copy_path must be an immutable reply input path",
        ],
        "scripts/web_history_contract.py": [
            "mcp__web_history__check_web_history", "derived_utc_bounds", "captured_at",
            "archive_snapshot_pdf_ocr", "ocr_bridge", "history_enabled",
        ],
        "docs/web-history-integration.md": [
            "mcp__web_history__check_web_history", "corroborate_claimed_date",
            "find_pre_cutoff_version", "ocr_bridge", "current-page comparison and citation",
        ],
        "pscreen": ["NPL:paper_001", "不预先指定后续 F/A 物理路径", "CLAIM_ONLY_FEATURE_REQUIRED"],
        "paper": ["CLAIM_ONLY_FEATURE_REQUIRED", "claim_quote"],
        "compare": [
            "candidate_id", "source_candidate_id", "selected Fetch", "claim_quote",
            "fulltext", "精确位置", "v6 及更早", "source_round_id",
            "purpose", "identity",
        ],
        "feature": [
            "retrieval_contract_version", "retrieval_contract_version\": 3", "translation_variants_en", "机器翻译变体",
            "synonyms_cn", "key_terms_cn", "TACD:(...)", "$W2", "$SEN", "PatSnap 查询",
            "feature_scope", "claim_quote", "INSUFFICIENT_CLAIMS",
        ],
        "search": [
            "retrieval_contract_version", "machine_translation_proximity", "native_expression_proximity", "functional_chain",
            "query_diversity", "GAP_ROUTE_INPUT_REQUIRED", "GAP_ROUTE_TARGET_MISMATCH", "不可扩大的权威集合",
            "没有 compare 或 compare 中没有该 ID 的记录不得导致失败", "get_patent_abstracts",
            "EPO v3 SearchOutput", "evidence_schema_version", "normalized_cql", "raw_sha256",
            "历史 PatSnap 结果（只读兼容）", "不得调用、编译、配置、重放", "CLAIM_ONLY_FEATURE_REQUIRED", "claim_quote",
            "review_support_files", "F#.retrieval_expansion",
            "high_relevance", "trigger", "mcp__web_history__check_web_history",
        ],
        "screen": [
            "retrieval_contract_version", "ungrounded_covered_feature_ids", "machine_translation_track_accepted",
            "enriched candidate log", "candidate_rankings", "摘要工具不得在 Screen 之后调用", "selected Feature v3",
            "accepted 查询", "country+document-number root", "A-kind 优先", "handoff 只做初步过滤",
            "patent_id", "apno", "不得仅凭标题相似猜 family", "canonical first A",
            "不得分类为 duplicate", "CLAIM_ONLY_FEATURE_REQUIRED", "claim_quote",
        ],
        ".agents/skills/patent-workflow/references/workflow-state.md": [
            "contract 5", "search_source_priority", "gap_source_routes", "search_gap_exists",
            "scripts/restart_task.py", "scripts/update_workflow_state.py", "同一受限", "禁止用编辑操作或全量覆盖更新已有 state",
            "不构成整批屏障", "不等待其余 fetch", "有效纯 Markdown", "task_info.json.claims",
            "feature_scope: \"claim_only\"", "user_authorized_override", "attempt_copy", "manual_accept",
            "review_support_documents", "review_support_files", "不计入检索覆盖",
        ],
        ".agents/skills/patent-workflow/references/attempt-recovery.md": [
            "task_key + attempt_id", "late_completed", "output_collision", "DOCUMENT_NAMESPACE_MISMATCH",
            "fetch_{doc_id}", "compare_{doc_id}", "fetch_NPL_{external_doc_id}", "scripts/update_workflow_state.py",
            "JSON/JSONL", "report.invalid.md", "start_reply_stage_attempt.py", "不得手写 running marker",
            "用户授权的流程策略例外", "user_authorized_override", "attempt_copy", "manual_accept", "copied_from_attempt_id",
            "fetch_support_{support_doc_id}", "没有 Compare task",
        ],
        ".agents/skills/patent-workflow/references/patent-rounds.md": [
            "search_gap_exists=true", "confirmed_partial", "Gap Source Routing", "gap_route_id", "user_provided_local_pdf",
            "local_pdf_path", "source_result_file: null", "不得等待同轮其余", "不得在委派消息中重排来源",
            "current_patent_gap_round_id", "validator 只用这个 state pointer 选择当前轮", "publication-number handoff",
            "get_patent_abstracts", "evidence_schema_version: 3", "request.original_keywords",
            "feature_scope: \"claim_only\"", "claim_quote",
        ],
        ".agents/skills/patent-workflow/references/paper-branch.md": [
            "search_source_priority", "gap_source_routes", "paper_a_confirmation", "不得等待同轮其余",
        ],
        "judge": [
            "法律判断", "selected Compare", "selected Feature", "claims_allowable",
            "novelty_conclusion", "inventive_step_conclusion", "claim_quote",
        ],
        "report": [
            "agent-contract-v7.md", "report-output.md", "draft_file", "manifest",
            "role_io.selected_inputs", "role_io.report_context.summary", "workflow_state.json", "不扫描目录",
            "用户义务是否完成", "证据是否支持确定结论", "忠实呈现",
        ],
        ".agents/skills/patent-evidence-output/references/external-prior-art.md": [
            "只有非专利外部文献", "comparative_docs", "不得添加",
        ],
        ".agents/skills/patent-evidence-output/references/common-knowledge.md": [
            "最多 2 次证据循环", "common_knowledge_evidence", "不得继续启动",
        ],
        ".agents/skills/patent-evidence-output/references/report-output.md": [
            "paper_search_recommended=false", "covered_by_preferred_source", "failed_paper_fulltexts", "claim_quote",
            "review_support_manifest", "用户审查辅助材料",
        ],
        "scripts/prepare_manual_input.py": [
            "review_support_document", "content-addressed input path",
        ],
        "mcp_servers_mac/epo-ops-mcp/main.go": [
            "EPO OPS fulltext does not support CN publications", "get_patent_fulltext",
        ],
        "scripts/update_workflow_state.py": [
            "--expected-revision", "--ops-json", "fcntl.flock", "os.replace",
            "revision is managed by the helper", "update_state_checked", "Reply V1 selection/status is reserved",
            "selected_reply_precheck", "reply_prechecked",
        ],
        "scripts/build_task_info.py": [
            "selected target", "extract_claims", "validate_task_info", "os.replace", "TASK_INFO_BUILD_FAILED",
        ],
        "scripts/restart_task.py": [
            "running_tasks", 'workspace / ".history"', "os.rename", "TASK_RESTART_FAILED",
        ],
        "scripts/prepare_reply_inputs.py": [
            "immutable", "notice_round", "PDF magic", "registered_current_claims",
        ],
        "scripts/claim_anchor.py": [
            "claim_anchors.json", "--task-key", "--attempt-id", "workflow_state.json", "refusing to overwrite",
        ],
        "scripts/start_reply_case_document_attempt.py": [
            "update_workflow_state.py", "validate_workflow_contract.py", "input_ready", "--verify", "--interrupt", "untrusted symlink",
        ],
        "scripts/start_reply_stage_attempt.py": [
            "update_workflow_state.py", "validate_workflow_contract.py", "amendment-review", "reply-review-precheck",
            "reply-review", "reply-feature", "reply-compare", "reply-judge", "delivery_file", "selected precheck",
            "--verify", "--interrupt", "--bind-claim-anchor", "untrusted symlink",
        ],
        "scripts/validate_reply_round.py": [
            "statement_complete_claim_numbers", "points and replies", "final response cannot", "mixed response",
            "unassessable", "pending reply", "selected_reply_precheck", "PRECHECK_SCHEMA_VERSION", "basis_id",
            "challenge_status", "common_knowledge_basis_results", "judge_only", "claim_projection",
        ],
        "scripts/validate_reply_candidate.py": [
            "CANDIDATE GATE", "--candidate-task-key", "--candidate-attempt-id", "--apply", "update_state_checked",
            "candidate gate: OK", "reply-review-precheck", "precheck_sha256", "basis_ids",
        ],
        "amendment-review": [
            "第 33 条", "直接地、毫无疑义", "清楚性", "支持性", "prior_review_files", "amendment_changes",
            "clarity_support.clarity", "task_key", "attempt_id", "output_file", "JSON", "start_reply_stage_attempt.py",
            "--verify", "不得自行 mkdir", "`claims_basis.kind` 与 `hypothesis.status` 的允许配对",
            "`claims_basis.kind = authoritative` 仅可与 `hypothesis.status`",
            "`claims_basis.kind = hypothetical` 仅可与 `hypothesis.status = unique` 配对",
            "`hypothesis.status = unique` 仅在 agent 实际采纳",
        ],
        "reply-review": [
            "申请人主张", "裁判依据", "有效意见", "反事实检查", "claim_basis", "argument_merit",
            "chain_coverage", "reuse_feature_compare_rerun_judge", "schema_version", "basis_id", "challenge_status",
            "presumed_established", "不得检索", "task_key", "attempt_id", "output_file", "JSON",
            "start_reply_stage_attempt.py", "--verify", "不得自行 mkdir",
        ],
        "reply": [
            "原样写入", "task_key", "attempt_id", "output_file", "Markdown", "start_reply_stage_attempt.py",
            "--verify", "不得自行 mkdir", "可独立阅读", "正式审查文书", "最终读者视角", "完整说理链",
            "相对工作轮次", "不是正式正文",
        ],
        ".agents/skills/patent-workflow/references/reply-office-action.md": [
            "协调者交付边界", "basis_id", "challenge_status", "presumed_established",
            "协调者绝对不得直接 unlink、删除、清理或覆盖任何旧 attempt-local 输出", "删除/清理**仅**由",
            "验证当前 reply candidate 的轮次、outcome、路径和哈希后执行",
        ],
    }
    for relative, expected in markers.items():
        if relative in active_text:
            text = active_text[relative]
        else:
            path = ROOT / relative
            require(path.is_file(), f"{relative}: missing contract source", errors)
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        for marker in expected:
            require(marker in text, f"{relative}: missing contract marker {marker!r}", errors)

    coordinator_text = active_text.get("coordinator", "")
    shared_contract = read(".agents/skills/patent-workflow/references/agent-contract-v7.md")
    public_invariants = read("AGENTS.md")
    require("Keep ccLoad aliases `patent.<role>` fixed" in public_invariants, "AGENTS.md: fixed ccLoad role aliases are missing", errors)
    require("never substitute another model alias" in shared_contract, "shared contract: specialist alias boundary is missing", errors)
    require("retains its real `patent.coordinator` runtime identity" in shared_contract, "shared contract: coordinator takeover identity is missing", errors)
    require("sole Codex MCP registration source" in shared_contract, "shared contract: project MCP ownership is missing", errors)
    require("Engineering work on this checkout does not authorize changes to global MCP or CC Switch configuration" in public_invariants, "AGENTS.md: global MCP/CC Switch boundary is missing", errors)
    require("use its HTTP API to bypass" in public_invariants, "AGENTS.md: retired PatSnap bypass boundary is missing", errors)
    require("stop instruction remains binding" in shared_contract, "shared contract: user hard limits are missing", errors)

    main_roles = {"feature", "search", "screen", "fetch", "compare", "judge", "report", "paper", "pscreen"}
    for role in main_roles:
        text = active_text.get(role, "")
        require(
            ".agents/skills/patent-workflow/references/agent-contract-v7.md" in text,
            f"{role}: shared v7 permission/execution contract is not routed",
            errors,
        )
    require("claim_only" in active_text.get("feature", ""), "feature: claim-only method was removed", errors)
    require("raw receipt" in active_text.get("search", "").lower(), "search: provider receipt method was removed", errors)
    require("公开日期" in active_text.get("fetch", ""), "fetch: publication-date verification was removed", errors)
    require("direct_quote" in active_text.get("compare", ""), "compare: exact quotation method was removed", errors)
    require("法律判断" in active_text.get("judge", ""), "judge: legal-assessment boundary was removed", errors)
    require("忠实" in active_text.get("report", ""), "report: faithful-reporting duty was removed", errors)

    fetch_role = active_text.get("fetch", "")
    fetch_skill = read(".agents/skills/fetch-document/SKILL.md")
    require("patent-fulltext.md" in fetch_role and "paper-doi.md" in fetch_role and "external-document.md" in fetch_role,
            "fetch: candidate document methods are not routed by document type", errors)
    require("material_normalization" in fetch_role and "candidate_document" in fetch_role,
            "fetch: v7 candidate and material routes are missing", errors)
    require("mcp_servers.epo" in read(".codex/config.toml") and "mcp_servers.annas" in read(".codex/config.toml")
            and "mcp_servers.PaddleOCR-VL" in read(".codex/config.toml")
            and "mcp_servers.DeepSeek-OCR-2" in read(".codex/config.toml"),
            "fetch: registered EPO, Anna, and OCR capability routes are missing", errors)
    require("ocr_cli_bridge.py" in fetch_skill and "mcp__web_history__check_web_history" in fetch_skill,
            "fetch: OCR bridge or web-history method route is missing", errors)

    search_contract = active_text.get("search", "")
    require("mcp__patsnap-search-mcp__search_patents" not in search_contract, "search: retired PatSnap tool must not be in the live prompt", errors)
    require("compile-patsnap-suite" not in search_contract, "search: retired PatSnap compiler must not be in the live prompt", errors)
    require("--patsnap-query" not in search_contract, "search: retired PatSnap preflight must not be in the live prompt", errors)
    require("历史 PatSnap/v3 结果只读兼容" in search_contract, "search: historical read-only boundary is missing", errors)
    require("patsnap" not in active_text.get("fetch", "").casefold(), "fetch: Fetch must remain free of PatSnap", errors)

    project_mcp = tomllib.loads(read(".codex/config.toml")).get("mcp_servers", {})
    require(
        isinstance(project_mcp.get("patsnap-search-mcp"), dict)
        and project_mcp["patsnap-search-mcp"].get("enabled") is False,
        ".codex/config.toml: retired PatSnap MCP must remain disabled",
        errors,
    )

    for name in OUTPUT_IDENTITY_AGENTS:
        text = active_text.get(name, "")
        if name in SEMANTIC_HANDOFF_AGENTS:
            require(
                "### 步骤 4：写 semantic handoff" in text
                and '"feedback_basis"' in text
                and '"search_queries"' in text,
                f".codex/agents/{name}.toml: semantic handoff example is missing",
                errors,
            )
            continue
        for field in ("task_key", "attempt_id"):
            require(
                f'"{field}": "{{{field}}}"' in text,
                f".codex/agents/{name}.toml: JSON examples must include {field}",
                errors,
            )

    require(not (ROOT / ".mcp.json").exists(), ".mcp.json must remain absent; project-scoped MCPs override the user-managed configuration", errors)
    for relative in ("o" + "pencode.json", "o" + "pencode.jsonc"):
        require(not (ROOT / relative).exists(), f"{relative}: project-level runtime/model configuration is forbidden", errors)
    require("/回案文件/" in read(".gitignore"), ".gitignore: missing exact root-scoped 回案文件 ignore rule", errors)
    require("./scripts/start_patent_codex.sh" in read("README.md"), "README.md: must document Codex startup", errors)
    return errors
def load_json(path: Path, errors: list[str]) -> dict | None:
    try:
        if path.name == "workflow_state.json":
            payload, _mode = STATE_UPDATER.read_state_readonly(path)
            value = _strict_json_loads(payload.decode("utf-8"))
        else:
            value = _strict_json_loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, _DuplicateJSONKey) as exc:
        errors.append(f"{path}: unreadable JSON: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{path}: root must be an object")
        return None
    return value


def is_json(text: str) -> bool:
    try:
        _strict_json_loads(text)
    except (json.JSONDecodeError, _DuplicateJSONKey):
        return False
    return True


def _is_reply_task_key(task_key: object) -> bool:
    return isinstance(task_key, str) and bool(REPLY_STAGE_TASK_RE.fullmatch(task_key) or REPLY_RECHECK_TASK_RE.fullmatch(task_key) or CASE_DOCUMENT_TASK_RE.fullmatch(task_key))


def _is_proactive_state(state: object) -> bool:
    return (
        isinstance(state, dict)
        and isinstance(state.get("review_basis"), dict)
        and state["review_basis"].get("mode") in PROACTIVE_VALIDATOR.PROACTIVE_MODES
    )


def _is_proactive_claims_task(task_key: object, task: object) -> bool:
    return (
        isinstance(task_key, str)
        and task_key in PROACTIVE_CLAIMS_TASK_KEYS
        and isinstance(task, dict)
        and task.get("agent") == "fetch"
        and task.get("mode") in PROACTIVE_VALIDATOR.CLAIMS_MODES
    )


def _is_proactive_review_task(task_key: object, task: object) -> bool:
    return (
        isinstance(task_key, str)
        and task_key in PROACTIVE_REVIEW_TASK_KEYS
        and isinstance(task, dict)
        and task.get("agent") == "amendment-review"
        and task.get("mode") == PROACTIVE_VALIDATOR.PROACTIVE_MODE
    )


def _is_superseded_feature_history(task: object) -> bool:
    """Whether a Feature task is only immutable superseded history.

    The proactive pre-review gate may ignore this history while the claims
    basis is migrated.  Failed/interrupted attempts are retained as ordinary
    terminal history; any completed, late-completed, running, or unknown
    attempt status still means downstream work has not been safely retired.
    At least one superseded attempt is required to prove that this is a basis
    replacement rather than an ordinary Feature task with no selected result.
    """

    if not isinstance(task, dict) or task.get("agent") != "feature" or task.get("selected_attempt") is not None:
        return False
    attempts = task.get("attempts")
    return (
        isinstance(attempts, list)
        and bool(attempts)
        and any(
            isinstance(attempt, dict) and attempt.get("status") == "superseded"
            for attempt in attempts
        )
        and all(
            isinstance(attempt, dict)
            and attempt.get("status") in {"failed", "interrupted", "superseded"}
            for attempt in attempts
        )
    )


def validate_prelaunch_superseded_attempt(
    task_dir: Path,
    state_path: Path,
    task_key: str,
    attempt_id: str,
    task: Mapping[str, Any],
    attempt: Mapping[str, Any],
    result_path: Path | None,
    attempts_by_id: Mapping[str, Mapping[str, Any]],
    errors: list[str],
) -> None:
    """Validate an artifact-free attempt retired before its agent was started."""
    label = f"{state_path}: pre-launch superseded attempt {task_key!r}/{attempt_id}"
    successor_id = attempt.get("superseded_by_attempt")
    require(
        isinstance(successor_id, str) and successor_id and successor_id != attempt_id,
        f"{label}: superseded_by_attempt must name a different attempt",
        errors,
    )
    require(
        task.get("selected_attempt") == successor_id,
        f"{label}: superseded_by_attempt must be the task's selected attempt",
        errors,
    )
    successor = attempts_by_id.get(successor_id) if isinstance(successor_id, str) else None
    if successor is None:
        all_attempts = task.get("attempts")
        successor = next(
            (
                item for item in all_attempts
                if isinstance(item, Mapping) and item.get("attempt_id") == successor_id
            ),
            None,
        ) if isinstance(all_attempts, list) else None
    require(
        isinstance(successor, Mapping) and successor.get("status") in {"completed", "late_completed"},
        f"{label}: selected successor must be completed or late_completed",
        errors,
    )
    require(
        attempt.get("error_code") == "CONTRACT_CORRECTION_NOT_STARTED",
        f"{label}: error_code must be CONTRACT_CORRECTION_NOT_STARTED",
        errors,
    )
    require(
        isinstance(attempt.get("superseded_reason"), str) and bool(attempt["superseded_reason"].strip()),
        f"{label}: superseded_reason must be non-empty",
        errors,
    )
    authorization = attempt.get("supersession_authorization")
    validate_user_authorized_override(authorization, f"{label}: supersession_authorization", errors)
    if isinstance(authorization, Mapping):
        scope = authorization.get("scope")
        require(
            isinstance(scope, list) and set(scope) == PRELAUNCH_SUPERSESSION_SCOPES,
            f"{label}: supersession_authorization scope must be attempt_supersession and contract_correction",
            errors,
        )
    require(
        "result_sha256" not in attempt,
        f"{label}: pre-launch superseded attempt must not have result_sha256",
        errors,
    )
    require(
        attempt.get("artifact_files") == [],
        f"{label}: pre-launch superseded attempt must not have artifacts",
        errors,
    )
    for record_label, record in (
        ("attempt", attempt),
        ("recovery_marker", attempt.get("recovery_marker")),
    ):
        if record is None:
            continue
        require(
            isinstance(record, Mapping),
            f"{label}: {record_label} must be an object",
            errors,
        )
        if isinstance(record, Mapping):
            require(
                "runtime_task_id" not in record and "runtime_generation" not in record,
                f"{label}: {record_label} must not have a runtime binding",
                errors,
            )
    if result_path is not None:
        require(
            not os.path.lexists(result_path),
            f"{label}: pre-launch superseded attempt must not have a formal result file",
            errors,
        )
    require(
        attempt.get("status") == "superseded",
        f"{label}: attempt status must be superseded",
        errors,
    )


def validate_proactive_review_gate(
    task_dir: Path, state: dict, tasks: dict, errors: list[str]
) -> None:
    """Require a passing proactive pre-review before the main chain starts."""
    if not _is_proactive_state(state):
        return
    basis = state["review_basis"]
    selected = basis.get("selected_amendment_review")
    review_result = None
    if isinstance(selected, dict):
        result_path = resolve_under(
            task_dir, selected.get("result_file"),
            f"{task_dir}/workflow_state.json: proactive selected review", errors,
        )
        if result_path is not None and result_path.is_file():
            review_result = load_json(result_path, errors)
    gate_proceeds = (
        isinstance(review_result, dict)
        and isinstance(review_result.get("gate"), dict)
        and review_result["gate"].get("status") == "proceed"
    )
    for task_key, task in tasks.items():
        if not isinstance(task, dict):
            continue
        attempts = task.get("attempts")
        has_attempts = isinstance(attempts, list) and bool(attempts)
        if not has_attempts:
            continue
        agent = task.get("agent")
        if agent == "feature" and not task_key.startswith("reply-") and _is_superseded_feature_history(task):
            continue
        if agent in {"feature", "search", "screen", "paper", "pscreen", "compare", "judge"}:
            if not isinstance(selected, dict):
                errors.append(f"{task_dir}/workflow_state.json: proactive pre-review is required before {task_key!r}")
            elif not gate_proceeds:
                errors.append(f"{task_dir}/workflow_state.json: proactive pre-review gate must be proceed before {task_key!r}")
        elif agent == "report" and not isinstance(selected, dict):
            errors.append(f"{task_dir}/workflow_state.json: proactive report requires selected pre-review")


def _coverage_gap_exists(state: dict, label: str, errors: list[str]) -> bool | None:
    coverage = state.get("coverage_gap_exists")
    legacy = state.get("search_gap_exists")
    if coverage is not None:
        require(type(coverage) is bool, f"{label}: coverage_gap_exists must be boolean", errors)
    if legacy is not None:
        require(type(legacy) is bool, f"{label}: search_gap_exists must be boolean", errors)
    if type(coverage) is bool:
        if type(legacy) is bool and legacy != coverage:
            errors.append(f"{label}: legacy search_gap_exists differs from authoritative coverage_gap_exists and is ignored")
        return coverage
    return legacy if type(legacy) is bool else None


def _search_work_pending(state: dict, label: str, errors: list[str]) -> bool | None:
    value = state.get("search_work_pending")
    if value is not None:
        require(type(value) is bool, f"{label}: search_work_pending must be boolean", errors)
        return value if type(value) is bool else None
    return None


UNAVAILABLE_EVIDENCE_REASONS = {"evidence_unavailable", "abstract_unavailable", "publication_date_unavailable", "provider_no_record", "unassessed"}


def result_has_unavailable_evidence(result: dict) -> bool:
    unassessed = {item.get("doc_id") for item in result.get("unassessed", []) if isinstance(item, dict) and isinstance(item.get("doc_id"), str)}
    required_queue = {item.get("doc_id") for item in result.get("need_fulltext", []) if isinstance(item, dict) and isinstance(item.get("doc_id"), str)}
    if unassessed - required_queue:
        return True
    excluded = result.get("excluded_results")
    return isinstance(excluded, list) and any(isinstance(item, dict) and item.get("reason") in UNAVAILABLE_EVIDENCE_REASONS for item in excluded)


def _validate_profile_manifest(task_dir: Path | None, result: dict, label: str, errors: list[str], *, expected_cutoff: str | None = None) -> None:
    cutoff = result.get("prior_art_cutoff_date", result.get("cutoff"))
    require(isinstance(cutoff, str) and _v3_date(cutoff), f"{label}: prior-art cutoff is required in the new validation profile", errors)
    if isinstance(expected_cutoff, str) and _v3_date(expected_cutoff):
        require(cutoff == expected_cutoff, f"{label}: prior-art cutoff does not match the authoritative workflow cutoff", errors)
        if isinstance(task_dir, Path):
            task_info = load_json(task_dir / "task_info.json", errors)
            require(isinstance(task_info, dict) and task_info.get("prior_art_cutoff_date") == expected_cutoff, f"{label}: task_info prior_art_cutoff_date does not match the authoritative workflow cutoff", errors)
    for field in ("input_manifest", "evidence_manifest"):
        manifest = result.get(field)
        require(isinstance(manifest, (dict, list)) and bool(manifest), f"{label}: {field} with path/hash entries is required in the new validation profile", errors)
        entries = list(manifest.values()) if isinstance(manifest, dict) else manifest
        for index, entry in enumerate(entries if isinstance(entries, list) else []):
            item_label = f"{label}: {field}[{index}]"
            require(isinstance(entry, dict), f"{item_label} must be an object", errors)
            if not isinstance(entry, dict):
                continue
            require(isinstance(entry.get("path"), str) and bool(entry["path"]), f"{item_label}.path is required", errors)
            require(isinstance(entry.get("sha256"), str) and SHA256_RE.fullmatch(entry.get("sha256", "")) is not None, f"{item_label}.sha256 is required", errors)
            if isinstance(task_dir, Path) and isinstance(entry.get("path"), str):
                artifact = resolve_under(task_dir, entry["path"], f"{item_label}.path", errors)
                require(artifact is not None and artifact.is_file(), f"{item_label}.path does not exist", errors)
                if artifact is not None and artifact.is_file() and isinstance(entry.get("sha256"), str):
                    require(hashlib.sha256(artifact.read_bytes()).hexdigest() == entry["sha256"], f"{item_label}.sha256 mismatch", errors)


def _validate_paper_call_capture(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    result: dict,
    entries: list[dict],
    raw_paths: list[str],
    api_counts: dict[str, int],
    capture_pointer: object,
    manifest_by_path: dict[str, str],
    errors: list[str],
) -> None:
    """Bind a capture marker to service-issued receipts and derived summary.

    The check is deliberately opt-in.  Historical Paper attempts keep the
    v1 local-ledger contract; a capture marker requires the immutable receipt
    manifest and summary emitted by the mechanical builder.  This still does
    not establish native transcript completeness, which remains a runtime
    audit concern.
    """

    label = f"{result_path}: capture_manifest"
    if not _v3_keys(capture_pointer, {"result_file", "sha256"}, set(), label, errors):
        return
    summary_relative = capture_pointer.get("result_file")
    summary_sha256 = capture_pointer.get("sha256")
    summary_path = resolve_under(task_dir, summary_relative, f"{label}.result_file", errors)
    if summary_path is None:
        return
    require(
        is_under(summary_path, attempt_dir) and not is_under(attempt_dir, summary_path),
        f"{label} must stay inside the registered attempt directory",
        errors,
    )
    require(
        isinstance(attempt.get("artifact_files"), list) and summary_relative in attempt.get("artifact_files", []),
        f"{label} must be registered in attempt artifact_files",
        errors,
    )
    if isinstance(summary_relative, str):
        require(
            summary_relative in manifest_by_path,
            f"{label} must be registered in evidence_manifest",
            errors,
        )
    loaded_summary = _v3_read_json(summary_path, label, errors)
    if loaded_summary is None:
        return
    summary_raw, summary = loaded_summary
    require(
        isinstance(summary_sha256, str) and SHA256_RE.fullmatch(summary_sha256) is not None,
        f"{label}.sha256 must be a SHA-256",
        errors,
    )
    require(
        isinstance(summary_sha256, str) and hashlib.sha256(summary_raw).hexdigest() == summary_sha256,
        f"{label}.sha256 does not match summary bytes",
        errors,
    )
    if isinstance(summary_relative, str) and summary_relative in manifest_by_path:
        require(
            hashlib.sha256(summary_raw).hexdigest() == manifest_by_path[summary_relative],
            f"{label} evidence_manifest hash does not match summary bytes",
            errors,
        )
    if not isinstance(summary, dict):
        errors.append(f"{label}: summary must be an object")
        return
    if not _v3_keys(
        summary,
        {"schema_version", "task_key", "attempt_id", "receipts_file", "call_ledger", "logs", "api_calls"},
        set(),
        label,
        errors,
    ):
        return
    require(summary.get("schema_version") == PAPER_CALL_SUMMARY_SCHEMA, f"{label}.schema_version is invalid", errors)
    require(summary.get("task_key") == task_key, f"{label}.task_key mismatch", errors)
    require(summary.get("attempt_id") == attempt_id, f"{label}.attempt_id mismatch", errors)
    require(summary.get("call_ledger") == result.get("call_ledger"), f"{label}.call_ledger is not bound to result", errors)
    summary_logs = summary.get("logs")
    result_logs = result.get("logs")
    require(
        isinstance(summary_logs, dict) and isinstance(result_logs, dict) and summary_logs.get("raw") == result_logs.get("raw"),
        f"{label}.logs.raw is not bound to result",
        errors,
    )
    require(summary.get("api_calls") == result.get("api_calls"), f"{label}.api_calls is not bound to result", errors)
    if not _v3_keys(summary.get("receipts_file"), {"result_file", "sha256"}, set(), f"{label}.receipts_file", errors):
        return
    receipts_relative = summary["receipts_file"]["result_file"]
    receipts_sha256 = summary["receipts_file"]["sha256"]
    receipts_path = resolve_under(task_dir, receipts_relative, f"{label}.receipts_file.result_file", errors)
    if receipts_path is None:
        return
    require(
        is_under(receipts_path, attempt_dir) and not is_under(attempt_dir, receipts_path),
        f"{label}.receipts_file must stay inside the registered attempt directory",
        errors,
    )
    require(
        isinstance(attempt.get("artifact_files"), list) and receipts_relative in attempt.get("artifact_files", []),
        f"{label}.receipts_file must be registered in attempt artifact_files",
        errors,
    )
    require(receipts_relative in manifest_by_path, f"{label}.receipts_file must be registered in evidence_manifest", errors)
    loaded_receipts = _v3_read_json(receipts_path, f"{label}.receipts_file", errors)
    if loaded_receipts is None:
        return
    receipts_raw, receipts_manifest = loaded_receipts
    require(
        isinstance(receipts_sha256, str) and SHA256_RE.fullmatch(receipts_sha256) is not None,
        f"{label}.receipts_file.sha256 must be a SHA-256",
        errors,
    )
    receipts_digest = hashlib.sha256(receipts_raw).hexdigest()
    require(receipts_digest == receipts_sha256, f"{label}.receipts_file.sha256 does not match bytes", errors)
    if receipts_relative in manifest_by_path:
        require(receipts_digest == manifest_by_path[receipts_relative], f"{label}.receipts_file evidence hash mismatch", errors)
    if not isinstance(receipts_manifest, dict):
        errors.append(f"{label}.receipts_file must contain an object")
        return
    if not _v3_keys(
        receipts_manifest,
        {"schema_version", "task_key", "attempt_id", "receipts"},
        set(),
        f"{label}.receipts_file",
        errors,
    ):
        return
    require(
        receipts_manifest.get("schema_version") == PAPER_CALL_RECEIPT_MANIFEST_SCHEMA,
        f"{label}.receipts_file.schema_version is invalid",
        errors,
    )
    require(receipts_manifest.get("task_key") == task_key, f"{label}.receipts_file.task_key mismatch", errors)
    require(receipts_manifest.get("attempt_id") == attempt_id, f"{label}.receipts_file.attempt_id mismatch", errors)
    receipts = receipts_manifest.get("receipts")
    require(isinstance(receipts, list), f"{label}.receipts_file.receipts must be an array", errors)
    if not isinstance(receipts, list):
        return
    require(len(receipts) == len(entries), f"{label}.receipts_file count must equal ledger entries", errors)
    receipt_required = {
        "schema_version", "task_key", "attempt_id", "ordinal", "local_call_id", "tool", "api",
        "status", "raw_file", "raw_sha256", "request_sha256", "response_sha256",
    }
    for index, receipt in enumerate(receipts):
        receipt_label = f"{label}.receipts_file.receipts[{index}]"
        if not _v3_keys(receipt, receipt_required, {"error"}, receipt_label, errors):
            continue
        if index >= len(entries) or not isinstance(receipt, dict) or not isinstance(entries[index], dict):
            continue
        entry = entries[index]
        require(
            receipt.get("schema_version") == PAPER_CALL_RECEIPT_SCHEMA,
            f"{receipt_label}.schema_version is invalid",
            errors,
        )
        for field in ("task_key", "attempt_id", "ordinal", "local_call_id", "tool", "api", "status", "raw_file", "raw_sha256", "request_sha256", "response_sha256"):
            require(receipt.get(field) == (task_key if field == "task_key" else attempt_id if field == "attempt_id" else entry.get(field)), f"{receipt_label}.{field} is not bound to ledger", errors)
        if "error" in receipt:
            require(isinstance(receipt.get("error"), str), f"{receipt_label}.error must be text", errors)
    require(
        isinstance(summary_logs, dict) and summary_logs.get("raw") == raw_paths,
        f"{label}.logs.raw must equal receipt order",
        errors,
    )
    require(
        isinstance(summary.get("api_calls"), dict) and summary.get("api_calls") == api_counts,
        f"{label}.api_calls must equal receipt-derived counts",
        errors,
    )


def _validate_paper_call_ledger(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    result: dict,
    errors: list[str],
) -> None:
    """Validate the opt-in per-call AMiner ledger for modern Paper attempts.

    Historical Paper results predate this ledger and remain readable when both
    the state attempt and result omit ``paper_call_ledger_version``.  A marker
    on either side activates the contract and therefore requires the other
    side, the immutable ledger, and one call record per invocation represented
    by the attempt.  ``paper_call_capture_version`` is a second opt-in marker
    for service-issued receipts; it is required on both sides when present and
    does not change the historical no-marker path.  These are structural
    binding checks; they cannot prove that an agent did not omit a native
    invocation from every local artifact.  Native transcript completeness is
    an independent runtime audit.
    """
    attempt_version = attempt.get("paper_call_ledger_version")
    result_version = result.get("paper_call_ledger_version")
    capture_attempt_version = attempt.get("paper_call_capture_version")
    capture_result_version = result.get("paper_call_capture_version")
    capture_marked = capture_attempt_version is not None or capture_result_version is not None
    if attempt_version is None and result_version is None:
        if capture_marked:
            label = str(result_path)
            require(
                type(attempt_version) is int and attempt_version == PAPER_CALL_LEDGER_VERSION,
                f"{label}: state attempt must register paper_call_ledger_version=1 with the capture marker",
                errors,
            )
            require(
                type(result_version) is int and result_version == PAPER_CALL_LEDGER_VERSION,
                f"{label}: Paper result must declare paper_call_ledger_version=1 with the capture marker",
                errors,
            )
            require(
                type(capture_attempt_version) is int and capture_attempt_version == PAPER_CALL_CAPTURE_VERSION,
                f"{label}: state attempt must register paper_call_capture_version=1 with the ledger marker",
                errors,
            )
            require(
                type(capture_result_version) is int and capture_result_version == PAPER_CALL_CAPTURE_VERSION,
                f"{label}: Paper result must declare paper_call_capture_version=1 with the ledger marker",
                errors,
            )
        return

    label = str(result_path)
    require(
        type(attempt_version) is int and attempt_version == PAPER_CALL_LEDGER_VERSION,
        f"{label}: state attempt must register paper_call_ledger_version=1",
        errors,
    )
    require(
        type(result_version) is int and result_version == PAPER_CALL_LEDGER_VERSION,
        f"{label}: Paper result must declare paper_call_ledger_version=1",
        errors,
    )
    if type(attempt_version) is not int or attempt_version != PAPER_CALL_LEDGER_VERSION or type(result_version) is not int or result_version != PAPER_CALL_LEDGER_VERSION:
        return
    if capture_marked:
        require(
            type(capture_attempt_version) is int and capture_attempt_version == PAPER_CALL_CAPTURE_VERSION,
            f"{label}: state attempt must register paper_call_capture_version=1",
            errors,
        )
        require(
            type(capture_result_version) is int and capture_result_version == PAPER_CALL_CAPTURE_VERSION,
            f"{label}: Paper result must declare paper_call_capture_version=1",
            errors,
        )

    pointer = result.get("call_ledger")
    if not _v3_keys(pointer, {"result_file", "sha256"}, set(), f"{label}: call_ledger", errors):
        return
    ledger_relative = pointer.get("result_file")
    ledger_sha256 = pointer.get("sha256")
    require(
        isinstance(ledger_sha256, str) and SHA256_RE.fullmatch(ledger_sha256) is not None,
        f"{label}: call_ledger.sha256 must be a SHA-256",
        errors,
    )
    ledger_path = resolve_under(task_dir, ledger_relative, f"{label}: call_ledger.result_file", errors)
    if ledger_path is None:
        return
    require(
        is_under(ledger_path, attempt_dir) and not is_under(attempt_dir, ledger_path),
        f"{label}: call_ledger must stay inside the registered attempt directory",
        errors,
    )
    registered = attempt.get("artifact_files")
    require(
        isinstance(registered, list) and ledger_relative in registered,
        f"{label}: call_ledger must be registered in attempt artifact_files",
        errors,
    )
    loaded_ledger = _v3_read_json(ledger_path, f"{label}: call_ledger", errors)
    if loaded_ledger is None:
        return
    ledger_raw, ledger = loaded_ledger
    if isinstance(ledger_sha256, str):
        require(
            hashlib.sha256(ledger_raw).hexdigest() == ledger_sha256,
            f"{label}: call_ledger.sha256 does not match its bytes",
            errors,
        )
    if not _v3_keys(
        ledger,
        {"schema_version", "task_key", "attempt_id", "entries"},
        set(),
        f"{label}: call_ledger",
        errors,
    ):
        return
    require(
        ledger.get("schema_version") == PAPER_CALL_LEDGER_SCHEMA,
        f"{label}: call_ledger schema_version is invalid",
        errors,
    )
    require(ledger.get("task_key") == task_key, f"{label}: call_ledger task_key mismatch", errors)
    require(ledger.get("attempt_id") == attempt_id, f"{label}: call_ledger attempt_id mismatch", errors)
    entries = ledger.get("entries")
    if not isinstance(entries, list):
        errors.append(f"{label}: call_ledger entries must be an array")
        return
    empty_failure = result.get("status") == "failed_mcp_unavailable"
    require(bool(entries) or empty_failure, f"{label}: call_ledger entries must be non-empty unless status is failed_mcp_unavailable", errors)
    if not entries and not empty_failure:
        return

    entry_required = {
        "ordinal", "local_call_id", "tool", "api", "raw_file", "raw_sha256",
        "request_sha256", "response_sha256", "status",
    }
    entry_optional = {"native_call_id"}
    record_required = {
        "schema_version", "local_call_id", "ordinal", "tool", "api", "request",
        "response", "request_sha256", "response_sha256", "status",
    }
    record_optional = {"native_call_id"}
    ordinals: list[int] = []
    local_call_ids: list[str] = []
    raw_paths: list[str] = []
    api_counts = {key: 0 for key in PAPER_CALL_API_KEYS}
    for index, entry in enumerate(entries):
        entry_label = f"{label}: call_ledger.entries[{index}]"
        if not _v3_keys(entry, entry_required, entry_optional, entry_label, errors):
            continue
        ordinal = entry.get("ordinal")
        local_call_id = entry.get("local_call_id")
        native_call_id = entry.get("native_call_id")
        tool = entry.get("tool")
        api = entry.get("api")
        status = entry.get("status")
        raw_relative = entry.get("raw_file")
        for value, field in ((ordinal, "ordinal"), (local_call_id, "local_call_id"), (tool, "tool"), (api, "api"), (raw_relative, "raw_file"), (status, "status")):
            require(value is not None, f"{entry_label}.{field} is required", errors)
        require(type(ordinal) is int and ordinal >= 1, f"{entry_label}.ordinal must be a positive integer", errors)
        require(isinstance(local_call_id, str) and bool(local_call_id), f"{entry_label}.local_call_id must be non-empty", errors)
        if native_call_id is not None:
            require(isinstance(native_call_id, str) and bool(native_call_id), f"{entry_label}.native_call_id must be non-empty when present", errors)
        tool_valid = isinstance(tool, str) and tool in PAPER_CALL_TOOL_TO_API
        require(tool_valid, f"{entry_label}.tool is not an allowed AMiner tool", errors)
        expected_api = PAPER_CALL_TOOL_TO_API.get(tool) if tool_valid else None
        require(api == expected_api, f"{entry_label}.api does not match tool", errors)
        require(isinstance(status, str) and status in PAPER_CALL_STATUSES, f"{entry_label}.status is invalid", errors)
        require(isinstance(raw_relative, str) and bool(raw_relative), f"{entry_label}.raw_file must be a path", errors)
        for field in ("raw_sha256", "request_sha256", "response_sha256"):
            require(
                isinstance(entry.get(field), str) and SHA256_RE.fullmatch(entry.get(field, "")) is not None,
                f"{entry_label}.{field} must be a SHA-256",
                errors,
            )
        if type(ordinal) is int and ordinal >= 1:
            ordinals.append(ordinal)
        if isinstance(local_call_id, str) and local_call_id:
            local_call_ids.append(local_call_id)
        if isinstance(raw_relative, str) and raw_relative:
            raw_paths.append(raw_relative)
        if expected_api is not None:
            api_counts[expected_api] += 1

        raw_path = resolve_under(task_dir, raw_relative, f"{entry_label}.raw_file", errors)
        if raw_path is None:
            continue
        require(
            is_under(raw_path, attempt_dir) and not is_under(attempt_dir, raw_path),
            f"{entry_label}.raw_file must stay inside the registered attempt directory",
            errors,
        )
        require(
            isinstance(registered, list) and raw_relative in registered,
            f"{entry_label}.raw_file must be registered in attempt artifact_files",
            errors,
        )
        loaded_record = _v3_read_json(raw_path, f"{entry_label}.raw_file", errors)
        if loaded_record is None:
            continue
        record_raw, record = loaded_record
        raw_sha256 = entry.get("raw_sha256")
        if isinstance(raw_sha256, str):
            require(
                hashlib.sha256(record_raw).hexdigest() == raw_sha256,
                f"{entry_label}.raw_sha256 does not match raw call record bytes",
                errors,
            )
        if not _v3_keys(record, record_required, record_optional, f"{entry_label}.raw_file", errors):
            continue
        require(record.get("schema_version") == PAPER_CALL_RECORD_SCHEMA, f"{entry_label}.raw_file schema_version is invalid", errors)
        for field in ("local_call_id", "ordinal", "tool", "api", "status"):
            require(record.get(field) == entry.get(field), f"{entry_label}.raw_file {field} is not bound to ledger", errors)
        if "native_call_id" in entry or "native_call_id" in record:
            require(record.get("native_call_id") == entry.get("native_call_id"), f"{entry_label}.raw_file native_call_id is not bound to ledger", errors)
        request = record.get("request")
        require(isinstance(request, dict), f"{entry_label}.raw_file request must be the captured business payload object", errors)
        request_sha256 = sha256_json(request)
        response_sha256 = sha256_json(record.get("response"))
        require(record.get("request_sha256") == request_sha256, f"{entry_label}.raw_file request_sha256 is not derived from request", errors)
        require(record.get("response_sha256") == response_sha256, f"{entry_label}.raw_file response_sha256 is not derived from response", errors)
        require(record.get("request_sha256") == entry.get("request_sha256"), f"{entry_label}.request_sha256 is not bound to raw call record", errors)
        require(record.get("response_sha256") == entry.get("response_sha256"), f"{entry_label}.response_sha256 is not bound to raw call record", errors)

    require(ordinals == list(range(1, len(entries) + 1)), f"{label}: call_ledger ordinals must be contiguous and ordered", errors)
    require(len(local_call_ids) == len(set(local_call_ids)), f"{label}: call_ledger local_call_id values must be unique", errors)
    require(len(raw_paths) == len(set(raw_paths)), f"{label}: call_ledger raw_file values must be unique", errors)

    logs = result.get("logs")
    require(isinstance(logs, dict), f"{label}: modern Paper result logs object is required", errors)
    raw_logs = logs.get("raw") if isinstance(logs, dict) else None
    require(raw_logs == raw_paths, f"{label}: logs.raw must list every call record once in ledger order", errors)

    api_calls = result.get("api_calls")
    require(isinstance(api_calls, dict), f"{label}: modern Paper result api_calls object is required", errors)
    if isinstance(api_calls, dict):
        unknown = sorted(set(api_calls) - PAPER_CALL_API_KEYS)
        require(not unknown, f"{label}: api_calls has unknown keys {', '.join(unknown)}", errors)
        for key in sorted(PAPER_CALL_API_KEYS):
            require(type(api_calls.get(key)) is int and api_calls[key] >= 0, f"{label}: api_calls.{key} must be a non-negative integer", errors)
            require(api_calls.get(key) == api_counts[key], f"{label}: api_calls.{key} must equal the call ledger count", errors)

    manifest = result.get("evidence_manifest")
    manifest_entries = list(manifest.values()) if isinstance(manifest, dict) else manifest if isinstance(manifest, list) else None
    manifest_by_path: dict[str, str] = {}
    if manifest_entries is None:
        errors.append(f"{label}: modern Paper evidence_manifest is required")
    else:
        for index, item in enumerate(manifest_entries):
            item_label = f"{label}: evidence_manifest[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{item_label} must be an object")
                continue
            path = item.get("path")
            sha256 = item.get("sha256")
            require(isinstance(path, str) and bool(path), f"{item_label}.path is required", errors)
            require(isinstance(sha256, str) and SHA256_RE.fullmatch(sha256 or "") is not None, f"{item_label}.sha256 is required", errors)
            if isinstance(path, str) and path:
                require(path not in manifest_by_path, f"{item_label}.path is duplicated", errors)
                manifest_by_path[path] = sha256 if isinstance(sha256, str) else ""
        required_manifest = [ledger_relative, *raw_paths]
        for path in required_manifest:
            require(path in manifest_by_path, f"{label}: evidence_manifest must include {path!r}", errors)
            if path in manifest_by_path:
                evidence_path = resolve_under(task_dir, path, f"{label}: evidence_manifest path", errors)
                if evidence_path is not None and evidence_path.is_file():
                    require(hashlib.sha256(evidence_path.read_bytes()).hexdigest() == manifest_by_path[path], f"{label}: evidence_manifest hash mismatch for {path!r}", errors)
    if capture_marked and capture_attempt_version == PAPER_CALL_CAPTURE_VERSION and capture_result_version == PAPER_CALL_CAPTURE_VERSION:
        _validate_paper_call_capture(
            task_dir,
            attempt_dir,
            result_path,
            task_key,
            attempt_id,
            attempt,
            result,
            entries,
            raw_paths,
            api_counts,
            result.get("capture_manifest"),
            manifest_by_path,
            errors,
        )

def _validate_stage_result(agent: str, task_key: str, result: dict, path: Path, errors: list[str], *, coverage_gap: bool = False, new_profile: bool = False, task_dir: Path | None = None, expected_cutoff: str | None = None) -> None:
    label = str(path)
    if _is_reply_task_key(task_key):
        return
    if new_profile and agent in {"paper", "pscreen", "judge"}:
        _validate_profile_manifest(task_dir, result, label, errors, expected_cutoff=expected_cutoff)
    # Screen v3 binds provenance through input_search and state, not duplicate manifests.
    if new_profile and agent == "screen":
        for field in ("is_valid_round", "has_actionable_candidates", "coverage_complete"):
            _advisory(type(result.get(field)) is bool, f"{label}: screen {field} must be boolean in the new validation profile", errors)
        _advisory(isinstance(result.get("summary"), str) and bool(result["summary"].strip()), f"{label}: screen summary is required", errors)
    if agent == "paper" and (new_profile or any(field in result for field in ("paper_search_goal", "query_plan", "logs"))):
        require(result.get("paper_search_goal") in {"novelty_search", "gap_search"}, f"{label}: paper_search_goal is invalid", errors)
        require(isinstance(result.get("round_id"), str) and result["round_id"], f"{label}: paper round_id is required", errors)
        require(isinstance(result.get("query_plan"), list) and result["query_plan"], f"{label}: paper query_plan is required", errors)
        require(isinstance(result.get("logs"), dict), f"{label}: paper logs manifest is required", errors)
        for field in ("candidate_count", "doi_present_count", "doi_missing_count"):
            require(type(result.get(field)) is int and result[field] >= 0, f"{label}: paper {field} must be a non-negative integer", errors)
    elif agent == "pscreen" and (new_profile or any(field in result for field in ("paper_search_goal", "high_relevance", "low_relevance", "need_fulltext"))):
        require(result.get("paper_search_goal") in {"novelty_search", "gap_search"}, f"{label}: pscreen paper_search_goal is invalid", errors)
        for field in ("round_id", "high_relevance", "low_relevance", "not_relevant", "need_fulltext", "optional_fulltext"):
            require(field in result, f"{label}: pscreen missing {field}", errors)
        for field in ("high_relevance", "low_relevance", "not_relevant", "need_fulltext", "optional_fulltext"):
            require(isinstance(result.get(field), list), f"{label}: pscreen {field} must be an array", errors)
        _advisory(type(result.get("is_valid_round")) is bool, f"{label}: pscreen is_valid_round must be boolean", errors)
        require(type(result.get("re_search_needed")) is bool, f"{label}: pscreen re_search_needed must be boolean", errors)
        _advisory(isinstance(result.get("summary"), str) and bool(result["summary"].strip()), f"{label}: pscreen summary is required", errors)
        if new_profile:
            for field in ("has_actionable_candidates", "coverage_complete"):
                _advisory(type(result.get(field)) is bool, f"{label}: pscreen {field} must be boolean in the new validation profile", errors)
            actionable = bool(result.get("high_relevance") or result.get("low_relevance") or result.get("need_fulltext") or result.get("optional_fulltext"))
            coverage = result.get("coverage_observations")
            require(isinstance(coverage, dict), f"{label}: pscreen coverage_observations is required in the new validation profile", errors)
            if isinstance(coverage, dict):
                expected_complete = not bool(coverage.get("unsearched_essential_feature_ids") or coverage.get("ungrounded_covered_feature_ids") or coverage.get("narrowing_terms_required_by_all_accepted_queries") or result_has_unavailable_evidence(result))
                _advisory(result.get("has_actionable_candidates") is actionable, f"{label}: pscreen has_actionable_candidates must be derived from queues", errors)
                _advisory(result.get("coverage_complete") is expected_complete, f"{label}: pscreen coverage_complete must be derived from coverage observations", errors)
        if not new_profile and "is_valid_round" in result and "has_actionable_candidates" not in result and result.get("is_valid_round") is not bool(result.get("high_relevance") or result.get("low_relevance")):
            errors.append(f"{label}: is_valid_round is independent of actionable candidates; use has_actionable_candidates")
    elif agent == "judge" and (new_profile or coverage_gap or any(field in result for field in ("rejection_type", "claims_allowable", "novelty_conclusion", "inventive_step_conclusion"))):
        require(result.get("rejection_type") in ({None, "novelty", "inventive_step", "no_prior_art", "none"} if coverage_gap else {"novelty", "inventive_step", "no_prior_art", "none"}), f"{label}: judge rejection_type is invalid", errors)
        if new_profile:
            require(isinstance(result.get("novelty_conclusion"), str) and bool(result["novelty_conclusion"].strip()), f"{label}: judge novelty_conclusion is required", errors)
            require(isinstance(result.get("inventive_step_conclusion"), str) and bool(result["inventive_step_conclusion"].strip()), f"{label}: judge inventive_step_conclusion is required", errors)
        if not coverage_gap:
            require(type(result.get("claims_allowable")) is bool, f"{label}: judge claims_allowable must be boolean", errors)
        if coverage_gap:
            require(result.get("legal_conclusion_ready") is False and result.get("conclusion_status") in {"provisional", "indeterminate", "insufficient_coverage"} and result.get("claims_allowable") is None and result.get("rejection_type") in {None, "none"}, f"{label}: incomplete coverage permits Judge work but forbids a deterministic conclusion", errors)


def _coverage_selected(task_dir: Path, state: dict, key: str) -> tuple[dict, dict, Path] | None:
    """Read a completed selected input; running and abandoned work is not proof."""
    tasks = state.get("tasks")
    task = tasks.get(key) if isinstance(tasks, dict) else None
    if not isinstance(task, dict):
        return None
    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        return None
    selected = task.get("selected_attempt")
    matches = [a for a in attempts if isinstance(a, dict) and a.get("attempt_id") == selected]
    if len(matches) != 1 or matches[0].get("status") not in {"completed", "late_completed"}:
        return None
    attempt = matches[0]
    errors: list[str] = []
    path = resolve_under(task_dir, attempt.get("output_file"), "coverage selected input", errors)
    result = load_json(path, errors) if path is not None and path.is_file() else None
    if errors or not isinstance(result, dict):
        return None
    return result, attempt, path


def _screen_other_coverage_gap(result: dict) -> bool:
    coverage = result.get("coverage_observations", {})
    return bool(
        not isinstance(coverage, dict)
        or any(coverage.get(field) for field in (
            "unsearched_essential_feature_ids", "ungrounded_covered_feature_ids",
            "narrowing_terms_required_by_all_accepted_queries",
        ))
        or result.get("search_gap_exists") is True
        or result.get("novelty_stop_blocker") is True
        or result_has_unavailable_evidence(result)
    )


def _resolved_provider_gap_screens(task_dir: Path, state: dict) -> set[str]:
    """Use the shared, revalidated route-chain residual projection.

    Contract-7 routes include intermediate Paper/PScreen and fallback results;
    the GAP resolver checks those against the exact current witnesses. Legacy
    route handling below remains unchanged.
    """
    routes = state.get("gap_source_routes")
    rounds = state.get("rounds")
    if not isinstance(routes, dict):
        return set()
    v7_route_ids = {
        route_id for route_id, route in routes.items()
        if isinstance(route_id, str) and isinstance(route, dict) and isinstance(route.get("source_order"), list)
    }
    resolved = GAP.resolved_gap_source_task_keys(task_dir, state)
    legacy_routes = {
        route_id: route for route_id, route in routes.items()
        if isinstance(route_id, str) and isinstance(route, dict) and route_id not in v7_route_ids
    }
    if not legacy_routes or not isinstance(rounds, dict):
        return resolved
    errors: list[str] = []
    validate_gap_source_routes(task_dir / "workflow_state.json", state, state.get("search_gap_source_files"), False, errors)
    if _hard_validation_errors(errors):
        return resolved
    current_id = state.get("current_patent_gap_round_id")
    current = rounds.get(current_id) if isinstance(current_id, str) else None
    _m4_current_gap_pointer(task_dir, state, task_dir / "workflow_state.json", False, errors)
    if _hard_validation_errors(errors):
        return resolved
    for route_id, route in legacy_routes.items():
        if not isinstance(route, dict) or route.get("status") != "completed" or route.get("completion_reason") != "covered_by_preferred_source" or route.get("remaining_feature_ids") != []:
            continue
        required_round = current_id if isinstance(current, dict) and current.get("gap_route_id") == route_id else None
        resolved.update(_resolved_route_provider_gap_screens(task_dir, state, route_id, required_round))
    return resolved


def _resolved_route_provider_gap_screens(task_dir: Path, state: dict, route_id: str, current_id: str | None) -> set[str]:
    """Use validated evidence within one route, preserving all historical facts.

    Route flags only permit considering a resolution. Proof comes from selected
    raw Search/Screen or full-text Compare, with required siblings and queues
    closed. Other gap kinds retain their existing behavior.
    """
    errors: list[str] = []
    rounds = state["rounds"]
    # Use the existing exact selected Fetch/Compare provenance and quote checks.
    task_info = load_json(task_dir / "task_info.json", errors)
    chain = validate_selected_compare_chain(task_dir, state, task_info, errors) if isinstance(task_info, dict) else None
    if chain is None or _hard_validation_errors(errors):
        return set()
    feature_ids = {f["id"] for f in chain[0].get("atomic_features", []) if isinstance(f, dict) and isinstance(f.get("id"), str)}
    route = state["gap_source_routes"][route_id]
    origin_sources = set(route.get("source_files", []))
    comparisons: dict[tuple[str, str], dict] = {}
    for compare, compare_path, _hash in chain[3]:
        key = compare.get("task_key")
        task = state["tasks"].get(key, {})
        fetch_key = task.get("source_fetch_task_key")
        fetched = _coverage_selected(task_dir, state, fetch_key) if isinstance(fetch_key, str) else None
        if not isinstance(key, str) or _coverage_selected(task_dir, state, key) is None or fetched is None:
            continue
        fetch, attempt, path = fetched
        fetch_errors: list[str] = []
        validate_fetch_attempt(task_dir, path.parent, path, fetch_key, attempt["attempt_id"], attempt, fetch, fetch_errors, state)
        if not _hard_validation_errors(fetch_errors):
            comparisons[(compare.get("d_result_file"), compare.get("doc_id"))] = compare
            # A route may be opened by either its selected Screen or the
            # selected Compare which retains that Screen's source pointer.
            if compare_path in origin_sources and isinstance(compare.get("d_result_file"), str):
                origin_sources.add(compare["d_result_file"])

    validated: dict[str, tuple[dict, list[tuple[str, dict, str]]]] = {}
    for round_id, round_state in rounds.items():
        if not isinstance(round_state, dict) or round_state.get("status") not in {"a_confirmed", "completed"}:
            continue
        version = round_state.get("retrieval_contract_version", 2)
        v2_origin = version == 2 and round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES
        if not v2_origin and not (version == 4 and round_state.get("gap_route_id") == route_id):
            continue
        search_key = round_state.get("search_task_key")
        search_selected = _coverage_selected(task_dir, state, search_key) if isinstance(search_key, str) else None
        keys = _m4_round_task_keys(round_state, "screen")
        if search_selected is None or not keys:
            continue
        search, search_attempt, search_path = search_selected
        round_errors: list[str] = []
        if v2_origin:
            selected_screens = [_coverage_selected(task_dir, state, key) for key in keys]
            # Initial novelty/common-knowledge rounds have no gap_route_id.
            # Follow explicit route source pointers, never shared feature IDs
            # alone, and keep their complete sibling/queue obligations.
            if not any(selected is not None and str(selected[2].relative_to(task_dir)) in origin_sources for selected in selected_screens):
                continue
            if str(chain[1].relative_to(task_dir)) not in search_attempt.get("input_files", []):
                continue
            _m4_authoritative_round(state, search_key, "search", search_path, search, round_errors)
            validate_search_result(search_path, search, round_errors)
        screen_records: list[tuple[str, dict, str]] = []
        cache: dict = {}
        for key in keys:
            selected = _coverage_selected(task_dir, state, key)
            if selected is None:
                break
            screen, attempt, path = selected
            if v2_origin:
                require(screen.get("retrieval_contract_version") == 2 and screen.get("task_key") == key and screen.get("attempt_id") == attempt["attempt_id"], f"{path}: v2 coverage origin must match its selected identity", round_errors)
                _m4_authoritative_round(state, key, "screen", path, screen, round_errors)
                _m4_validate_v2_screen_candidates(task_dir, path, state, attempt, screen, round_errors, round_state=round_state)
                validate_screen_result(path, screen, round_errors)
            else:
                validate_screen_v4_attempt(task_dir, path.parent, path, key, attempt["attempt_id"], state["tasks"][key], attempt, state, screen, round_errors, cache)
            rel = str(path.relative_to(task_dir))
            screen_records.append((key, screen, rel))
        if len(screen_records) == len(keys) and not _hard_validation_errors(round_errors):
            validated[round_id] = search, screen_records
    # A Compare keeps its original source pointer when the same publication is
    # found again. Reuse it by publication ID only after that source round has
    # passed the same selected Search/Screen validation within this route.
    source_paths = {rel for _search, screens in validated.values() for _key, _screen, rel in screens}
    comparisons = {(source, doc): compare for (source, doc), compare in comparisons.items() if source in source_paths}
    compared_ids = {doc for _source, doc in comparisons}
    closed: dict[str, tuple[dict, list[tuple[str, dict, str]]]] = {}
    for round_id, record in validated.items():
        queues_closed = True
        for _key, screen, rel in record[1]:
            required = {item.get("doc_id") for item in screen.get("need_fulltext", []) if isinstance(item, dict)}
            for fetch_key, fetch_task in state["tasks"].items():
                if not isinstance(fetch_task, dict) or fetch_task.get("agent") != "fetch":
                    continue
                selected_fetch = _coverage_selected(task_dir, state, fetch_key)
                if selected_fetch is not None and selected_fetch[0].get("d_result_file") == rel:
                    required.add(selected_fetch[0].get("doc_id"))
                # A currently running optional Fetch is pending; an unrelated,
                # unselected historical attempt is not a new queue obligation.
                for running in state.get("running_tasks", []):
                    if isinstance(running, dict) and running.get("task_key") == fetch_key and rel in running.get("input_files", []):
                        queues_closed = False
            if not required <= compared_ids:
                queues_closed = False
        if queues_closed:
            closed[round_id] = record
    if current_id is not None and current_id not in closed:
        return set()
    # A route with a live round is not resolved merely by a completion flag.
    if any(isinstance(r, dict) and r.get("gap_route_id") == route_id and r.get("status") not in {"completed", "a_confirmed", "failed", "abandoned", "terminated"} for r in rounds.values()):
        return set()
    covered: set[str] = set()
    closed_sources = {rel for _search, screens in closed.values() for _key, _screen, rel in screens}
    for (source, _doc), compare in comparisons.items():
        if source in closed_sources:
            covered.update(row.get("feature_id") for row in compare.get("feature_matrix", []) if isinstance(row, dict) and row.get("match_status") in {"full", "equivalent"})
    # For the active route, only its state-owned current round can prove clean
    # retrieval. Closed historical routes retain their independently validated
    # completion evidence; dictionary order and round numbers select nothing.
    witnesses = [closed[current_id]] if current_id is not None else list(closed.values())
    for search, screens in witnesses:
        clean = all(not _screen_other_coverage_gap(screen) and screen.get("coverage_gap_exists") is not True for _key, screen, _rel in screens)
        if clean and search.get("status") == "completed" and search.get("accepted") is True and not search.get("query_diagnostics", {}).get("unavailable_positions") and not search.get("runtime_failure"):
            for query in search.get("search_queries", {}).get("epo", []):
                if query.get("accepted") is True and query.get("truncated") is False and not query.get("unavailable_positions") and not query.get("continuation_error"):
                    covered.update(query.get("basis_feature_ids", []))

    resolved: set[str] = set()
    for round_id, (search, screens) in closed.items():
        affected: set[str] = set()
        positions = search.get("query_diagnostics", {}).get("unavailable_positions", [])
        query_ids = {entry.get("query_id") for entry in positions if isinstance(entry, dict) and entry.get("positions")}
        queries = {q.get("query_id"): q for q in search.get("search_queries", {}).get("epo", [])}
        if not query_ids:
            continue
        for query_id in query_ids:
            basis = queries.get(query_id, {}).get("basis_feature_ids")
            if not is_unique_string_list(basis) or not set(basis) <= feature_ids:
                break
            affected.update(basis)
        else:
            if affected and affected <= covered and affected <= set(route.get("target_feature_ids", [])):
                resolved.update(key for key, screen, _rel in screens if not _screen_other_coverage_gap(screen))
    return resolved


def _derive_effective_coverage_gap(task_dir: Path, state: dict, errors: list[str]) -> bool:
    derived = False
    resolved_provider_screens = _resolved_provider_gap_screens(task_dir, state)
    new_profile = isinstance(state.get("validation_contract"), dict)
    tasks = state.get("tasks") if isinstance(state, dict) else None
    if not isinstance(tasks, dict):
        return False
    for task_key, task in tasks.items():
        if not isinstance(task, dict) or _is_reply_task_key(task_key) or task.get("agent") not in {"screen", "pscreen", "compare"}:
            continue
        selected = task.get("selected_attempt")
        attempts = task.get("attempts")
        attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected), None) if isinstance(attempts, list) and isinstance(selected, str) else None
        path = resolve_under(task_dir, attempt.get("output_file"), f"{task_dir}/workflow_state.json: selected {task_key} output", errors) if isinstance(attempt, dict) else None
        result = load_json(path, errors) if path is not None and path.is_file() else None
        if not isinstance(result, dict):
            continue
        coverage = result.get("coverage_observations")
        if task_key in resolved_provider_screens:
            continue
        if task.get("agent") in {"screen", "pscreen"}:
            input_search = result.get("input_search")
            search_key = input_search.get("task_key") if isinstance(input_search, dict) else None
            if result.get("retrieval_contract_version") == 2:
                binding_errors: list[str] = []
                binding = _m4_authoritative_round(state, task_key, "screen", path, result, binding_errors)
                if binding is not None and not binding_errors:
                    search_key = binding[1].get("search_task_key")
            search = _coverage_selected(task_dir, state, search_key) if isinstance(search_key, str) else None
            if search is not None and search[0].get("query_diagnostics", {}).get("unavailable_positions"):
                derived = True
            if (result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True
                    or result.get("novelty_stop_blocker") is True
                    or (isinstance(coverage, dict) and bool(
                        coverage.get("unsearched_essential_feature_ids")
                        or coverage.get("ungrounded_covered_feature_ids")
                        or coverage.get("narrowing_terms_required_by_all_accepted_queries")
                        or result_has_unavailable_evidence(result)
                    ))):
                derived = True
        elif result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True or (isinstance(coverage, dict) and bool(coverage.get("unsearched_essential_feature_ids") or coverage.get("ungrounded_covered_feature_ids") or coverage.get("narrowing_terms_required_by_all_accepted_queries"))) or (not new_profile and (result.get("re_search_needed") is True or bool(result.get("gap_features_for_search")))):
            derived = True
    state_gap = state.get("coverage_gap_exists", state.get("search_gap_exists"))
    if state_gap is False and derived:
        errors.append(f"{task_dir}/workflow_state.json: state coverage_gap_exists=false contradicts selected screening evidence")
    return derived


def _report_selected_feature_ids(task_dir: Path, state: Mapping[str, Any], errors: list[str]) -> list[str]:
    """Read the selected claim-only Feature IDs for report gate validation."""
    tasks = state.get("tasks") if isinstance(state, Mapping) else None
    feature_task = tasks.get("feature") if isinstance(tasks, Mapping) else None
    if not isinstance(feature_task, Mapping):
        return []
    selected = feature_task.get("selected_attempt")
    attempts = feature_task.get("attempts")
    attempt = next(
        (item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected),
        None,
    ) if isinstance(attempts, list) and isinstance(selected, str) else None
    output = resolve_under(task_dir, attempt.get("output_file"), f"{task_dir}/workflow_state.json: report Feature", errors) if isinstance(attempt, Mapping) else None
    result = load_json(output, errors) if output is not None and output.is_file() else None
    items = result.get("atomic_features") if isinstance(result, Mapping) else None
    return [
        item["id"]
        for item in items
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"]
    ] if isinstance(items, list) else []


def _report_selected_feature_records(task_dir: Path, state: Mapping[str, Any], errors: list[str]) -> list[dict[str, Any]]:
    """Read selected Feature records for carrier/semantic target filtering."""
    tasks = state.get("tasks") if isinstance(state, Mapping) else None
    feature_task = tasks.get("feature") if isinstance(tasks, Mapping) else None
    if not isinstance(feature_task, Mapping):
        return []
    selected = feature_task.get("selected_attempt")
    attempts = feature_task.get("attempts")
    attempt = next(
        (item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected),
        None,
    ) if isinstance(attempts, list) and isinstance(selected, str) else None
    output = resolve_under(task_dir, attempt.get("output_file"), f"{task_dir}/workflow_state.json: report Feature", errors) if isinstance(attempt, Mapping) else None
    result = load_json(output, errors) if output is not None and output.is_file() else None
    items = result.get("atomic_features") if isinstance(result, Mapping) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _report_selected_compare_results(task_dir: Path, state: Mapping[str, Any], errors: list[str], judge: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Read selected root Compare outputs used by the selected Judge."""
    tasks = state.get("tasks") if isinstance(state, Mapping) else None
    results: list[dict[str, Any]] = []
    records: list[tuple[dict, str, str]] = []
    for task_key, task in tasks.items() if isinstance(tasks, Mapping) else []:
        if not isinstance(task_key, str) or not isinstance(task, Mapping) or task.get("agent") != "compare":
            continue
        if task.get("reply_round_id") is not None or task_key.startswith("reply-"):
            continue
        selected = task.get("selected_attempt")
        attempts = task.get("attempts")
        attempt = next(
            (item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected),
            None,
        ) if isinstance(attempts, list) and isinstance(selected, str) else None
        output = resolve_under(task_dir, attempt.get("output_file"), f"{task_dir}/workflow_state.json: report Compare {task_key}", errors) if isinstance(attempt, Mapping) else None
        result = load_json(output, errors) if output is not None and output.is_file() else None
        if isinstance(result, dict):
            results.append(result)
            records.append((result, str(output.relative_to(task_dir.resolve())), sha256_file(output)))
    if isinstance(judge, dict) and "compare_document_groups" in judge:
        groups = selected_compare_document_groups(task_dir, state, records, errors)
        return [compare for compare, _path, _digest in validate_compare_identity_resolution(judge, records, groups, errors, "Report selected Judge")]
    return results


_FOLLOW_UP_TITLE_RE = re.compile(
    r"^(?:(?:[（(](?:[0-9]+(?:[.．][0-9]+)*|[一二三四五六七八九十百千万]+)[）)][ \t]*|(?:[0-9]+(?:[.．][0-9]+)*|[一二三四五六七八九十百千万]+)(?:[.．、)）]|[ \t]+)))[ \t]*后续检索建议$"
)


def _markdown_all_atx_headings(text: str) -> list[tuple[int, int, int, str]]:
    """Return ATX headings outside fenced code blocks.

    The offsets include the complete heading line, which lets the caller
    retain nested headings and ordinary report text while finding a section's
    end at the next heading of the same or a higher level.
    """

    headings: list[tuple[int, int, int, str]] = []
    offset = 0
    fence_char: str | None = None
    fence_length = 0
    for line in text.splitlines(keepends=True):
        raw = line.rstrip("\r\n")
        stripped = raw.lstrip(" \t")
        if fence_char is not None:
            if re.fullmatch(rf"{re.escape(fence_char)}{{{fence_length},}}[ \t]*", stripped):
                fence_char = None
                fence_length = 0
            offset += len(line)
            continue
        fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence is not None:
            fence_char = fence.group(1)[0]
            fence_length = len(fence.group(1))
            offset += len(line)
            continue
        match = re.match(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", stripped)
        if match is not None:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", match.group(2)).strip()
            headings.append((offset, offset + len(line), len(match.group(1)), title))
        offset += len(line)
    return headings


def _markdown_atx_headings(text: str) -> list[tuple[int, int, int, str]]:
    """Return matching follow-up headings outside fenced code blocks."""

    return [
        item
        for item in _markdown_all_atx_headings(text)
        if _FOLLOW_UP_TITLE_RE.fullmatch(item[3]) or item[3] == "后续检索建议"
    ]


def _fenced_block_contents(text: str) -> list[str]:
    """Return complete fenced block bodies, trimming only delimiter newlines."""

    contents: list[str] = []
    lines = text.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        stripped = lines[index].lstrip(" \t")
        opening = re.match(r"^(`{3,}|~{3,})", stripped)
        if opening is None:
            index += 1
            continue
        fence_char = opening.group(1)[0]
        fence_length = len(opening.group(1))
        index += 1
        body: list[str] = []
        while index < len(lines):
            candidate = lines[index].rstrip("\r\n").lstrip(" \t")
            if re.fullmatch(rf"{re.escape(fence_char)}{{{fence_length},}}[ \t]*", candidate):
                value = "".join(body)
                if value.endswith("\n"):
                    value = value[:-1]
                    if value.endswith("\r"):
                        value = value[:-1]
                contents.append(value)
                index += 1
                break
            body.append(lines[index])
            index += 1
        else:
            # An unclosed fence is reported by the existing strict Markdown
            # checks; it is not a candidate exact query block here.
            break
    return contents


def _parse_follow_up_fence(
    lines: list[str],
    index: int,
    *,
    field: str,
    label: str,
    errors: list[str],
) -> tuple[str, int] | None:
    """Parse one query fence immediately after its Markdown label.

    The renderer and template use a fenced block for each expression.  Keep
    the body byte-for-byte (apart from the delimiter line ending), so the
    validator can bind the expression to the suggestion that owns the block.
    """

    if index >= len(lines):
        errors.append(f"{label} {field} fenced expression is missing")
        return None
    opening_line = lines[index].rstrip("\r\n").lstrip(" \t")
    opening = re.match(r"^(`{3,}|~{3,})", opening_line)
    if opening is None:
        errors.append(f"{label} {field} must be followed by a fenced expression")
        return None
    fence_char = opening.group(1)[0]
    fence_length = len(opening.group(1))
    index += 1
    body: list[str] = []
    while index < len(lines):
        candidate = lines[index].rstrip("\r\n").lstrip(" \t")
        if re.fullmatch(rf"{re.escape(fence_char)}{{{fence_length},}}[ \t]*", candidate):
            value = "".join(body)
            if value.endswith("\n"):
                value = value[:-1]
                if value.endswith("\r"):
                    value = value[:-1]
            return value, index + 1
        body.append(lines[index])
        index += 1
    errors.append(f"{label} {field} fenced expression is not closed")
    return None


def _parse_follow_up_group(
    text: str,
    *,
    expected_targets: list[str],
    label: str,
    errors: list[str],
) -> tuple[str, str] | None:
    """Parse one suggestion group and return its Chinese/English bodies.

    A group is deliberately narrow: target line, Chinese label plus one
    fence, then English label plus one fence.  This prevents a valid query
    from another group, or an extra block, from satisfying a membership-only
    check.
    """

    lines = text.splitlines(keepends=True)

    def skip_blank(index: int) -> int:
        while index < len(lines) and not lines[index].strip():
            index += 1
        return index

    index = skip_blank(0)
    if index >= len(lines):
        errors.append(f"{label} is empty")
        return None

    target_line = lines[index].rstrip("\r\n").strip()
    target_prefix = "目标特征："
    if not target_line.startswith(target_prefix):
        errors.append(f"{label} must start with {target_prefix}")
        return None
    rendered_targets = target_line[len(target_prefix) :]
    expected_target_text = "、".join(expected_targets)
    if rendered_targets != expected_target_text:
        errors.append(
            f"{label} target_features render as {rendered_targets!r}; "
            f"expected {expected_target_text!r}"
        )
        return None
    index = skip_blank(index + 1)

    chinese_label = "中文检索式："
    english_label = "英文检索式："
    if index >= len(lines) or lines[index].strip() != chinese_label:
        errors.append(f"{label} must contain one {chinese_label} label before its query")
        return None
    chinese = _parse_follow_up_fence(
        lines,
        skip_blank(index + 1),
        field="query_zh",
        label=label,
        errors=errors,
    )
    if chinese is None:
        return None
    query_zh, index = chinese
    index = skip_blank(index)
    if index >= len(lines) or lines[index].strip() != english_label:
        errors.append(f"{label} must contain one {english_label} label after query_zh")
        return None
    english = _parse_follow_up_fence(
        lines,
        skip_blank(index + 1),
        field="query_en",
        label=label,
        errors=errors,
    )
    if english is None:
        return None
    query_en, index = english
    if skip_blank(index) != len(lines):
        errors.append(f"{label} contains extra content or fenced expressions")
        return None
    return query_zh, query_en


def _validate_report_follow_up_search(
    manifest: Path,
    text: str,
    payload: Mapping[str, Any],
    *,
    state: Mapping[str, Any] | None,
    task_dir: Path | None,
    errors: list[str],
    use_registered_legacy_gate: bool = False,
) -> None:
    """Verify the optional gate and its conditional Markdown projection."""
    # Completed legacy manifests predate this field.  They remain readable;
    # prepare_report_manifest is the writer that makes it mandatory for new
    # manifests.
    if "follow_up_search" not in payload:
        return
    selected_judge_result: Mapping[str, Any] | None = None
    compares: list[dict[str, Any]] = []
    feature_ids: list[str] = []
    feature_records: list[dict[str, Any]] = []
    if isinstance(state, Mapping) and isinstance(task_dir, Path):
        tasks = state.get("tasks")
        judge_task = tasks.get("judge") if isinstance(tasks, Mapping) else None
        selected = judge_task.get("selected_attempt") if isinstance(judge_task, Mapping) else None
        attempts = judge_task.get("attempts") if isinstance(judge_task, Mapping) else None
        attempt = next(
            (item for item in attempts if isinstance(item, Mapping) and item.get("attempt_id") == selected),
            None,
        ) if isinstance(attempts, list) and isinstance(selected, str) else None
        judge_path = resolve_under(task_dir, attempt.get("output_file"), f"{manifest}: selected Judge", errors) if isinstance(attempt, Mapping) else None
        judge_result = load_json(judge_path, errors) if judge_path is not None and judge_path.is_file() else None
        selected_judge_result = judge_result if isinstance(judge_result, Mapping) else None
        compares = _report_selected_compare_results(task_dir, state, errors, selected_judge_result)
        feature_ids = _report_selected_feature_ids(task_dir, state, errors)
        feature_records = _report_selected_feature_records(task_dir, state, errors)
    if selected_judge_result is None:
        # The shape is still checked when this API is used for a legacy or
        # standalone report with no workflow state.  Gate recomputation waits
        # for the authoritative selected Judge in the full task validator.
        try:
            normalized = SUGGESTIONS.normalize_and_validate_follow_up_search(
                payload.get("follow_up_search"),
                label=f"{manifest}: follow_up_search",
            )
        except SUGGESTIONS.SearchExpressionError as exc:
            errors.append(f"{manifest}: {exc}")
            return
    elif use_registered_legacy_gate:
        # Earlier registered Report I/O omitted the route/loop snapshot. Its
        # original manifest digest freezes the gate; later route changes cannot
        # replace it. Frozen source Feature IDs still bind every proposed target.
        try:
            follow_up = payload.get("follow_up_search")
            suggestions = follow_up.get("suggestions", []) if isinstance(follow_up, Mapping) else []
            targets = [target for suggestion in suggestions if isinstance(suggestion, Mapping)
                for target in (suggestion.get("target_features", []) if isinstance(suggestion.get("target_features"), list) else []) if isinstance(target, str)] if isinstance(suggestions, list) else []
            normalized = SUGGESTIONS.normalize_and_validate_follow_up_search(
                follow_up, selected_feature_ids=feature_ids, expected_targets=targets,
                label=f"{manifest}: follow_up_search",
            )
        except SUGGESTIONS.SearchExpressionError as exc:
            errors.append(f"{manifest}: {exc}")
            return
    else:
        expected_gate = SUGGESTIONS.derive_follow_up_search_gate(
            selected_judge_result,
            compares,
            state,
            feature_records=feature_records,
        )
        expected_targets = SUGGESTIONS.derive_follow_up_target_features(
            selected_judge_result,
            feature_ids,
            state,
            compares,
            feature_records=feature_records,
        )
        try:
            normalized = SUGGESTIONS.normalize_and_validate_follow_up_search(
                payload.get("follow_up_search"),
                expected_gate=expected_gate,
                expected_targets=expected_targets,
                selected_feature_ids=feature_ids,
                label=f"{manifest}: follow_up_search",
            )
        except SUGGESTIONS.SearchExpressionError as exc:
            errors.append(f"{manifest}: {exc}")
            return
    require(
        payload.get("follow_up_search") == normalized,
        f"{manifest}: follow_up_search expressions must use canonical exact strings",
        errors,
    )
    follow_up = normalized
    headings = _markdown_atx_headings(text)

    def section_text() -> str | None:
        if len(headings) != 1:
            return None
        _heading_start, heading_end, heading_level, _title = headings[0]
        # ``headings`` contains only follow-up title headings, so find the
        # section boundary against every ATX heading in the same fenced-aware
        # scan rather than treating a nested purpose heading as a boundary.
        all_headings = _markdown_all_atx_headings(text)
        next_heading = next(
            (
                heading_start
                for heading_start, _end, level, _name in all_headings
                if heading_start >= heading_end and level <= heading_level
            ),
            None,
        )
        end = next_heading if next_heading is not None else len(text)
        return text[heading_end:end]

    if follow_up.get("required") is True:
        rendered_section = section_text()
        require(
            rendered_section is not None,
            f"{manifest.with_suffix('.md')}: required follow-up section is missing or duplicated",
            errors,
        )
        if rendered_section is not None:
            all_headings = _markdown_all_atx_headings(text)
            section_heading = headings[0]
            section_start = section_heading[1]
            section_end = section_start + len(rendered_section)
            nested_headings = [
                heading
                for heading in all_headings
                if section_start <= heading[0] < section_end
            ]
            suggestions = follow_up.get("suggestions", [])
            expected_count = len(suggestions) if isinstance(suggestions, list) else 0
            report_path = manifest.with_suffix(".md")
            require(
                len(_fenced_block_contents(rendered_section)) == 2 * expected_count,
                f"{report_path}: follow-up section must contain exactly two query fences per suggestion",
                errors,
            )
            require(
                len(nested_headings) == expected_count,
                f"{report_path}: follow-up section must render exactly {expected_count} suggestion group(s)",
                errors,
            )
            if nested_headings:
                group_level = nested_headings[0][2]
                require(
                    group_level > section_heading[2]
                    and all(heading[2] == group_level for heading in nested_headings),
                    f"{report_path}: follow-up suggestion headings must share one level below the section heading",
                    errors,
                )
            if (
                len(nested_headings) == expected_count
                and expected_count > 0
                and all(heading[2] == nested_headings[0][2] for heading in nested_headings)
                and nested_headings[0][2] > section_heading[2]
            ):
                for index, suggestion in enumerate(suggestions):
                    if not isinstance(suggestion, Mapping):
                        continue
                    label = f"{report_path}: follow_up_search.suggestions[{index}]"
                    heading = nested_headings[index]
                    purpose = suggestion.get("search_purpose")
                    require(
                        isinstance(purpose, str) and heading[3] == purpose,
                        f"{label} search_purpose is not rendered in its own group heading",
                        errors,
                    )
                    targets = suggestion.get("target_features")
                    if not isinstance(targets, list) or not all(isinstance(item, str) for item in targets):
                        continue
                    group_start = heading[1]
                    group_end = (
                        nested_headings[index + 1][0]
                        if index + 1 < len(nested_headings)
                        else section_end
                    )
                    parsed = _parse_follow_up_group(
                        text[group_start:group_end],
                        expected_targets=targets,
                        label=label,
                        errors=errors,
                    )
                    if parsed is None:
                        continue
                    query_zh, query_en = parsed
                    require(
                        query_zh == suggestion.get("query_zh"),
                        f"{label} query_zh is not rendered in its own group or is not exact",
                        errors,
                    )
                    require(
                        query_en == suggestion.get("query_en"),
                        f"{label} query_en is not rendered in its own group or is not exact",
                        errors,
                    )
    else:
        require(
            not headings,
            f"{manifest.with_suffix('.md')}: follow-up section must be omitted when required=false",
            errors,
        )

def _report_attempt_artifact_pairs(task_dir: Path, report: dict, attempt: dict, errors: list[str]) -> set[tuple[Path, Path]]:
    output = resolve_under(task_dir, attempt.get("output_file"), "Report failure disclosure output", errors)
    pairs = {(output, output.with_name("report.json"))} if output is not None else set()
    if output is not None and attempt.get("status") == "running":
        pairs.add((output.with_name("report.preflight.md"), output.with_name("report.preflight.json")))
    if report.get("selected_attempt") == attempt.get("attempt_id"):
        delivery = resolve_under(task_dir, attempt.get("delivery_file", "report.md"), "Report failure disclosure delivery", errors)
        if delivery is not None:
            pairs.add((delivery, task_dir / "report.json"))
    # Normalize trusted system aliases without following workspace links.
    return {tuple(SECURITY._normalize_system_alias(item) for item in pair) for pair in pairs}


def _validate_report_failure_disclosure(payload: dict, text: str, task_dir: Path | None, state: dict | None, evidence_paths: set[str], errors: list[str], *, report_path: Path, manifest_path: Path) -> None:
    # Compatibility belongs to the registered receipt, not to a field that
    # can be removed from a new manifest (even together with its attempt_id).
    if "failure_disclosure" not in payload:
        if isinstance(task_dir, Path) and isinstance(state, dict):
            report = state.get("tasks", {}).get("report", {})
            actual_report = SECURITY._normalize_system_alias(report_path)
            for attempt in report.get("attempts", []):
                io = attempt.get("role_io") if isinstance(attempt, dict) else None
                if not isinstance(io, dict) or "failure_disclosure" not in io:
                    continue
                pairs = _report_attempt_artifact_pairs(task_dir, report, attempt, errors)
                if actual_report in {pair[0] for pair in pairs}:
                    errors.append("Report manifest lacks its registered frozen failure disclosure")
        return
    disclosure = payload.get("failure_disclosure")
    require(isinstance(disclosure, dict), "Report failure_disclosure must be an object", errors)
    if not isinstance(disclosure, dict):
        return
    require(payload.get("failed_paper_fulltexts") == disclosure.get("papers"), "Report failed_paper_fulltexts differs from frozen failure disclosure", errors)
    bindings = payload.get("selected_input_bindings", [])
    failure_only = {item.get("path") for item in bindings if isinstance(item, dict) and item.get("kind") == "failure_disclosure"} if isinstance(bindings, list) else set()
    require(not (failure_only & evidence_paths), "Report failure-disclosure-only inputs cannot enter selected evidence", errors)
    if isinstance(task_dir, Path):
        try:
            GAP.V7._failure_disclosure_rules().validate_frozen_disclosure(task_dir, disclosure)
            if isinstance(state, dict):
                report = state.get("tasks", {}).get("report", {})
                attempts = [item for item in report.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == payload.get("attempt_id")]
                require(len(attempts) == 1, "Report failure disclosure lacks one exact registered Report attempt", errors)
                if len(attempts) == 1:
                    attempt = attempts[0]
                    require(attempt.get("role_io", {}).get("failure_disclosure") == disclosure, "Report failure disclosure differs from frozen dispatch payload", errors)
                    artifact_pair = tuple(SECURITY._normalize_system_alias(item) for item in (report_path, manifest_path))
                    allowed_pairs = _report_attempt_artifact_pairs(task_dir, report, attempt, errors)
                    bound_artifact = artifact_pair in allowed_pairs
                    require(bound_artifact, "Report failure disclosure artifact does not match its registered Report attempt", errors)
                    terminal = attempt.get("status") in {"completed", "late_completed", "superseded"}
                    if bound_artifact and terminal:
                        for field, artifact in (("result_sha256", report_path), ("report_manifest_sha256", manifest_path)):
                            registered_hash = attempt.get(field)
                            if attempt.get("contract_version") == 7 or registered_hash is not None:
                                valid_hash = isinstance(registered_hash, str) and SHA256_RE.fullmatch(registered_hash) is not None
                                require(valid_hash, f"Report terminal attempt {field} must be SHA-256", errors)
                                if valid_hash:
                                    require(SECURITY.read_path(artifact, "registered Report artifact").digest == registered_hash, f"Report terminal artifact {field} mismatch", errors)
                    # Completed unselected receipts retain their own frozen
                    # sources; later failures belong to the next Report. Active
                    # and currently selected Reports still cover current facts.
                    historical = (
                        bound_artifact
                        and terminal
                        and report.get("selected_attempt") != attempt.get("attempt_id")
                    )
                    GAP.V7.validate_frozen_io(task_dir, state, attempt, require_current_selection=not historical)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            errors.append(f"Report failure disclosure rejected: {exc}")
    papers = disclosure.get("papers")
    if isinstance(papers, list) and papers:
        require("论文全文获取失败清单" in text, "Report must render the failed-paper disclosure table", errors)
        rendered = " ".join(re.sub(r"\\([\\`*_{}\[\]()#+\-.!|>])", r"\1", text).split())
        for paper in papers:
            if not isinstance(paper, dict):
                errors.append("Report failure disclosure paper must be an object")
                continue
            for field in ("title", "failure_reason", "f_result_file", "h_result_file"):
                value = paper.get(field)
                if isinstance(value, str) and value:
                    require(" ".join(value.split()) in rendered, f"Report failure table omits {field} for {paper.get('doc_id')}", errors)


def _report_validation_state(task_dir: Path, state: dict, report_path: Path, manifest_path: Path, payload: dict, errors: list[str]) -> tuple[dict, dict | None, bool]:
    """Identify a Report by its actual artifact before choosing frozen/current I/O."""
    report = state.get("tasks", {}).get("report", {})
    pair = tuple(SECURITY._normalize_system_alias(item) for item in (report_path, manifest_path))
    matches = [attempt for attempt in report.get("attempts", []) if isinstance(attempt, dict)
        and pair in _report_attempt_artifact_pairs(task_dir, report, attempt, errors)]
    if len(matches) != 1:
        # Legacy standalone drafts have no registered v7 I/O to interpret.
        return state, None, False
    attempt = matches[0]
    io = attempt.get("role_io")
    if not isinstance(io, dict) or attempt.get("contract_version") != 7:
        return state, attempt, False
    require(payload.get("attempt_id") == attempt.get("attempt_id"), "Report manifest attempt_id differs from its registered artifact", errors)
    terminal = attempt.get("status") in {"completed", "late_completed", "superseded"}
    historical = terminal and report.get("selected_attempt") != attempt.get("attempt_id")
    if terminal:
        for field, artifact in (("result_sha256", report_path), ("report_manifest_sha256", manifest_path)):
            registered_hash = attempt.get(field)
            valid_hash = isinstance(registered_hash, str) and SHA256_RE.fullmatch(registered_hash) is not None
            require(valid_hash, f"Report terminal attempt {field} must be SHA-256", errors)
            if valid_hash:
                try:
                    require(SECURITY.read_path(artifact, "registered Report artifact").digest == registered_hash, f"Report terminal artifact {field} mismatch", errors)
                except (ValueError, OSError) as exc:
                    errors.append(f"Report terminal artifact rejected: {exc}")
    try:
        GAP.V7.validate_frozen_io(task_dir, state, attempt, require_current_selection=not historical)
    except (ValueError, OSError, TypeError, KeyError) as exc:
        errors.append(f"Report frozen inputs rejected: {exc}")
    for field in ("report_context", "report_semantics", "report_validation_context"):
        if field in io:
            require(payload.get(field) == io[field], f"Report {field} differs from its registered frozen dispatch", errors)
    require(payload.get("selected_input_bindings") == attempt.get("selected_inputs"), "Report selected_input_bindings differs from its registered inputs", errors)
    judge_bindings = [item for item in attempt.get("selected_inputs", []) if item.get("kind") == "judge"]
    if len(judge_bindings) == 1:
        binding = judge_bindings[0]
        require(payload.get("selected_judge") == {"path": binding["path"], "sha256": binding["sha256"]}, "Report selected_judge differs from its frozen input", errors)
    if "report_semantics" in io:
        try:
            feature_bindings = [item for item in attempt.get("selected_inputs", []) if item.get("kind") == "feature"]
            if len(feature_bindings) != 1 or len(judge_bindings) != 1:
                raise ValueError("Report semantic projection needs exact Feature and Judge bindings")
            feature = json.loads(SECURITY.read_relative(task_dir, feature_bindings[0]["path"], "Report frozen Feature").data)
            judge_result = json.loads(SECURITY.read_relative(task_dir, judge_bindings[0]["path"], "Report frozen Judge").data)
            records = [(json.loads(SECURITY.read_relative(task_dir, item["path"], "Report frozen Compare").data), item["path"], item["sha256"])
                for item in attempt.get("selected_inputs", []) if item.get("kind") == "compare"]
            expected = REPORT_SEMANTICS.build_projection(feature, judge_result, records,
                schema_version=io["report_semantics"]["schema_version"])
            require(io["report_semantics"] == expected, "Report semantic projection differs from frozen source evidence", errors)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            errors.append(f"Report semantic projection rejected: {exc}")
    if not historical and "report_context" in io:
        require(io["report_context"] == GAP.V7.report_context(state), "Report current context changed after dispatch", errors)
    if not historical:
        return state, attempt, False
    frozen = copy.deepcopy(state)
    context = io.get("report_validation_context")
    if isinstance(context, dict):
        frozen.update(copy.deepcopy(context))
    summary = io.get("report_context", {}).get("summary")
    if isinstance(summary, dict):
        coordination = frozen.setdefault("coordination", {})
        for key in ("materials", "candidates", "obligations", "maintenance", "evidence_revision"):
            if key in summary:
                coordination[key] = copy.deepcopy(summary[key])
        coordination.setdefault("intent", {})["current"] = copy.deepcopy(summary.get("current_intent"))
    if not isinstance(context, dict) and "review_support_manifest" in payload:
        # Earlier v7 Report I/O froze the support Fetch results, while the
        # immutable Report manifest recorded the normalized Markdown hashes.
        # Rebuild those pointers from that original graph; later selections
        # cannot redefine which support document the historical Report used.
        frozen["review_support_documents"] = {}
        for entry in payload.get("review_support_manifest", []) if isinstance(payload.get("review_support_manifest"), list) else []:
            if not isinstance(entry, dict):
                continue
            support_id = entry.get("support_doc_id")
            bindings = [item for item in attempt.get("selected_inputs", []) if item.get("kind") == "fetch" and item.get("task_key") == f"fetch_support_{support_id}"]
            require(len(bindings) == 1, "Report historical support lacks one frozen Fetch binding", errors)
            if len(bindings) != 1:
                continue
            binding = bindings[0]
            try:
                result = json.loads(SECURITY.read_relative(task_dir, binding["path"], "Report frozen support Fetch").data)
                require(result.get("mode") == "review_support_document" and result.get("support_doc_id") == support_id
                    and result.get("file_path") == entry.get("path") and result.get("title") == entry.get("title"),
                    "Report historical support differs from its frozen Fetch", errors)
                frozen["review_support_documents"][support_id] = {"classification": "review_support", "title": entry.get("title"),
                    "task_key": binding["task_key"], "selected_attempt": binding["attempt_id"], "result_file": binding["path"],
                    "result_sha256": binding["sha256"], "fulltext_file": entry.get("path"), "fulltext_sha256": entry.get("sha256")}
            except (ValueError, OSError, TypeError, KeyError) as exc:
                errors.append(f"Report historical support rejected: {exc}")
    # Selection is reconstructed from the Report's immutable source receipts,
    # never from later selected attempts or arbitrary manifest pointers.
    for task in frozen.get("tasks", {}).values():
        if isinstance(task, dict):
            task["selected_attempt"] = None
    for binding in attempt.get("selected_inputs", []):
        if binding.get("kind") == "failure_disclosure":
            continue
        key = binding.get("task_key")
        task = frozen.get("tasks", {}).get(key)
        if isinstance(task, dict):
            task["selected_attempt"] = binding.get("attempt_id")
            task["status"] = "completed"
    return frozen, attempt, True


def _validate_report_semantic_projection(text: str, projection: dict, errors: list[str], label: str) -> None:
    # Frozen sections must be visible document sections.  Invisible comments
    # cannot supply the required evidence/conclusion while ordinary prose says
    # the opposite. Code examples cannot supply authoritative sections either.
    text = LEGAL_VERDICTS.visible_markdown(text)
    section_text = re.sub(r"(?ms)^\s*(`{3,}|~{3,}).*?^\s*\1\s*$", "", text)
    headings = _markdown_all_atx_headings(section_text)
    try:
        sections = ((REPORT_SEMANTICS.EVIDENCE_TITLE, REPORT_SEMANTICS.evidence_markdown(projection)),
                    (REPORT_SEMANTICS.CONCLUSION_TITLE, REPORT_SEMANTICS.conclusion_markdown(projection)))
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"{label}: Report semantic projection is malformed: {exc}")
        return
    frozen_sections = []
    for title, expected in sections:
        found = [item for item in headings if item[3] == title]
        require(len(found) == 1, f"{label}: Report requires one {title} section", errors)
        if len(found) != 1:
            continue
        start, end, level, _title = found[0]
        boundary = next((offset for offset, _end, other_level, _name in headings if offset >= end and other_level <= level), len(section_text))
        rendered = section_text[start:boundary].strip()
        require(rendered == expected, f"{label}: Report {title} must exactly render frozen claim/evidence/Judge projection", errors)
        frozen_sections.append((start, boundary))
    # Exact frozen sections are checked above. Analyze the rest as the Report
    # author's prose, avoiding reinterpreting verbatim prior-art evidence quotes.
    prose = section_text
    for start, end in sorted(frozen_sections, reverse=True):
        prose = prose[:start] + "\n" * prose[start:end].count("\n") + prose[end:]
    # Exact frozen rendering is the authority for canonical Judge values,
    # including a current Judge's discussion of an earlier OA. Speaker
    # heuristics apply only to additional prose outside these bound sections.
    authoritative = LEGAL_VERDICTS.current_author_markdown(prose)
    for label_text in ("案件结论", "驳回类型", "新颖性结论", "创造性结论"):
        occurrences = re.findall(re.escape(label_text) + r"\s*[：:]", authoritative)
        require(not occurrences, f"{label}: Report authoritative conclusion label {label_text!r} must occur once in the frozen conclusion section", errors)
    judge = dict(projection.get("judge_summary", {}))
    judge["claim_results"] = projection.get("claim_results", [])
    errors.extend(f"{label}: {item}" for item in LEGAL_VERDICTS.legal_verdict_conflicts(prose, judge))


def validate_report_markdown(path: Path, errors: list[str], *, state: dict | None = None, task_dir: Path | None = None, strict: bool = False, manifest_path: Path | None = None) -> None:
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
    if strict:
        nonempty_lines = [line.strip() for line in text.splitlines() if line.strip()]
        require(nonempty_lines and nonempty_lines[-1] == REPORT_END_SENTINEL, f"{path}: report sentinel missing; must end with {REPORT_END_SENTINEL}", errors)
        require(text.count("```") % 2 == 0, f"{path}: report contains an unclosed fenced code block", errors)
        unfenced = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        require(unfenced.count("`") % 2 == 0, f"{path}: report contains an unclosed inline code span", errors)
    manifest = Path(manifest_path) if manifest_path is not None else path.with_name("report.json")
    proactive_report = _is_proactive_state(state)
    if proactive_report:
        require(manifest.is_file(), f"{path}: proactive report.json is required", errors)
    if strict:
        require(manifest.is_file(), f"{path}: report.json is required for a published report attempt", errors)
    if not manifest.is_file():
        return
    try:
        payload = _strict_json_loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, _DuplicateJSONKey) as exc:
        errors.append(f"{manifest}: report manifest is unreadable: {exc}")
        return
    require(isinstance(payload, dict), f"{manifest}: report manifest root must be an object", errors)
    if not isinstance(payload, dict):
        return
    if _is_proactive_state(state) and isinstance(task_dir, Path):
        task_info = load_json(task_dir / "task_info.json", errors) if isinstance(task_dir, Path) else None
        claims_source = task_info.get("claims_source") if isinstance(task_info, dict) else None
        description_source = task_info.get("description_source") if isinstance(task_info, dict) else None
        review_basis = state.get("review_basis") if isinstance(state, dict) else None
        selected_review = review_basis.get("selected_amendment_review") if isinstance(review_basis, dict) else None
        claims_path = claims_source.get("path", claims_source.get("fulltext_file")) if isinstance(claims_source, dict) else None
        claims_sha = claims_source.get("sha256", claims_source.get("fulltext_sha256")) if isinstance(claims_source, dict) else None
        description_path = description_source.get("path", description_source.get("fulltext_file")) if isinstance(description_source, dict) else None
        description_sha = description_source.get("sha256", description_source.get("fulltext_sha256")) if isinstance(description_source, dict) else None
        errors.extend(
            f"{manifest}: {error}"
            for error in PROACTIVE_VALIDATOR.validate_report_manifest(
                task_dir,
                payload,
                claims_path=claims_path,
                claims_sha256=claims_sha,
                description_path=description_path,
                description_sha256=description_sha,
                selected_review=selected_review if isinstance(selected_review, dict) else None,
            )
        )
        active_markdown_terms = (
            "主动补正", "当前权利要求依据", "公开文本/说明书依据",
            "身份", "完整性", "清楚性", "支持性", "not_reviewed",
        )
        for term in active_markdown_terms:
            require(term in text, f"{path}: proactive report is missing disclosure {term!r}", errors)
    require(isinstance(payload.get("failed_paper_fulltexts"), list), f"{manifest}: failed_paper_fulltexts must be an array", errors)
    for term in ("新颖性", "创造性", "检索", "最终结论"):
        require(term in text, f"{path}: report is missing required section {term!r}", errors)
    if not strict:
        return
    actual_state = state
    registered_attempt = None
    historical_report = False
    if isinstance(state, dict) and isinstance(task_dir, Path):
        state, registered_attempt, historical_report = _report_validation_state(task_dir, state, path, manifest, payload, errors)
    projection = registered_attempt.get("role_io", {}).get("report_semantics") if isinstance(registered_attempt, dict) else payload.get("report_semantics")
    if isinstance(projection, dict):
        _validate_report_semantic_projection(text, projection, errors, str(path))
    evidence_manifest = payload.get("selected_evidence_manifest", payload.get("evidence_manifest"))
    require(isinstance(evidence_manifest, (dict, list)) and bool(evidence_manifest), f"{manifest}: selected evidence manifest with paths and SHA-256 is required", errors)
    entries = list(evidence_manifest.values()) if isinstance(evidence_manifest, dict) else evidence_manifest
    evidence_paths: set[str] = set()
    for index, entry in enumerate(entries if isinstance(entries, list) else []):
        require(isinstance(entry, dict), f"{manifest}: evidence manifest entry {index} must be an object", errors)
        if isinstance(entry, dict):
            require(isinstance(entry.get("path"), str) and bool(entry["path"]), f"{manifest}: evidence manifest entry {index} lacks path", errors)
            require(isinstance(entry.get("sha256"), str) and SHA256_RE.fullmatch(entry.get("sha256", "")) is not None, f"{manifest}: evidence manifest entry {index} lacks SHA-256", errors)
            if isinstance(entry.get("path"), str):
                evidence_paths.add(entry["path"])
            if isinstance(task_dir, Path) and isinstance(entry.get("path"), str):
                evidence_path = resolve_under(task_dir, entry["path"], f"{manifest}: evidence manifest entry {index}", errors)
                require(evidence_path is not None and evidence_path.is_file(), f"{manifest}: evidence manifest entry {index} path does not exist", errors)
                if evidence_path is not None and evidence_path.is_file() and isinstance(entry.get("sha256"), str):
                    require(hashlib.sha256(evidence_path.read_bytes()).hexdigest() == entry["sha256"], f"{manifest}: evidence manifest entry {index} SHA-256 mismatch", errors)
    _validate_report_failure_disclosure(payload, text, task_dir, actual_state, evidence_paths, errors, report_path=path, manifest_path=manifest)
    review_support_manifest = payload.get("review_support_manifest")
    if review_support_manifest is not None:
        require(isinstance(review_support_manifest, list), f"{manifest}: review_support_manifest must be an array", errors)
        support_entries = review_support_manifest if isinstance(review_support_manifest, list) else []
        if support_entries:
            require("用户审查辅助材料" in text, f"{path}: report is missing required section '用户审查辅助材料'", errors)
        seen_support_ids: set[str] = set()
        seen_support_paths: set[str] = set()
        for index, entry in enumerate(support_entries):
            label = f"{manifest}: review_support_manifest entry {index}"
            require(isinstance(entry, dict), f"{label} must be an object", errors)
            if not isinstance(entry, dict):
                continue
            required = {"support_doc_id", "title", "path", "sha256"}
            require(required <= set(entry), f"{label} fields are incomplete", errors)
            support_doc_id = entry.get("support_doc_id")
            support_path_value = entry.get("path")
            require(
                isinstance(support_doc_id, str)
                and FETCH_VALIDATOR.SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is not None
                and support_doc_id not in seen_support_ids,
                f"{label} support_doc_id is invalid or duplicated",
                errors,
            )
            require(isinstance(entry.get("title"), str) and bool(entry["title"].strip()), f"{label} title is required", errors)
            require(
                isinstance(support_path_value, str)
                and support_path_value not in seen_support_paths
                and support_path_value not in evidence_paths,
                f"{label} path is invalid, duplicated, or mixed into selected evidence",
                errors,
            )
            require(isinstance(entry.get("sha256"), str) and SHA256_RE.fullmatch(entry.get("sha256", "")) is not None, f"{label} sha256 is required", errors)
            if isinstance(support_doc_id, str):
                seen_support_ids.add(support_doc_id)
            if isinstance(support_path_value, str):
                seen_support_paths.add(support_path_value)
            if isinstance(task_dir, Path) and isinstance(support_path_value, str):
                support_path = resolve_under(task_dir, support_path_value, label, errors)
                require(support_path is not None and support_path.is_file(), f"{label} path does not exist", errors)
                if support_path is not None and support_path.is_file() and isinstance(entry.get("sha256"), str):
                    require(hashlib.sha256(support_path.read_bytes()).hexdigest() == entry["sha256"], f"{label} SHA-256 mismatch", errors)
        if isinstance(state, dict) and isinstance(task_dir, Path):
            selected_support = validate_review_support_documents(task_dir, state, errors)
            require(support_entries == selected_support, f"{manifest}: review_support_manifest must exactly match selected review support pointers", errors)
    selected_judge = payload.get("selected_judge")
    require(isinstance(selected_judge, dict), f"{manifest}: selected_judge path/hash pointer is required", errors)
    summary = payload.get("judge_summary")
    required_summary = {"claims_allowable", "rejection_type", "novelty_conclusion", "inventive_step_conclusion"}
    require(isinstance(summary, dict) and required_summary <= set(summary), f"{manifest}: judge_summary must contain the core Judge fields", errors)
    if isinstance(selected_judge, dict):
        require(isinstance(selected_judge.get("path"), str) and bool(selected_judge["path"]), f"{manifest}: selected_judge.path is required", errors)
        require(isinstance(selected_judge.get("sha256"), str) and SHA256_RE.fullmatch(selected_judge.get("sha256", "")) is not None, f"{manifest}: selected_judge.sha256 is required", errors)
        if isinstance(task_dir, Path) and isinstance(selected_judge.get("path"), str):
            selected_judge_path = resolve_under(task_dir, selected_judge["path"], f"{manifest}: selected_judge.path", errors)
            require(selected_judge_path is not None and selected_judge_path.is_file(), f"{manifest}: selected_judge.path does not exist", errors)
            if selected_judge_path is not None and selected_judge_path.is_file() and isinstance(selected_judge.get("sha256"), str):
                require(hashlib.sha256(selected_judge_path.read_bytes()).hexdigest() == selected_judge["sha256"], f"{manifest}: selected_judge.sha256 mismatch", errors)
    if isinstance(state, dict) and isinstance(task_dir, Path):
        judge = state.get("tasks", {}).get("judge") if isinstance(state.get("tasks"), dict) else None
        selected = judge.get("selected_attempt") if isinstance(judge, dict) else None
        attempt = next((item for item in judge.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == selected), None) if isinstance(judge, dict) and isinstance(selected, str) else None
        require(isinstance(judge, dict) and isinstance(selected, str) and isinstance(attempt, dict), f"{manifest}: state selected Judge pointer is required", errors)
        judge_path = resolve_under(task_dir, attempt.get("output_file"), f"{manifest}: selected Judge", errors) if isinstance(attempt, dict) else None
        judge_result = load_json(judge_path, errors) if judge_path is not None else None
        if isinstance(summary, dict) and isinstance(judge_result, dict):
            for field in required_summary:
                require(summary.get(field) == judge_result.get(field), f"{manifest}: judge_summary.{field} disagrees with selected Judge", errors)
        history_errors: list[str] = []
        expected_history = WEB_HISTORY.collect_history_evidence(
            task_dir,
            state,
            errors=history_errors,
        )
        if historical_report and "report_validation_context" not in (registered_attempt or {}).get("role_io", {}):
            expected_history = payload.get("historical_evidence", [])
            history_errors = []
        errors.extend(f"{manifest}: {error}" for error in history_errors)
        if expected_history:
            require(
                payload.get("historical_evidence") == expected_history,
                f"{manifest}: historical_evidence must derive from all terminal Web Fetch attempts",
                errors,
            )
            disclosure = WEB_HISTORY.history_markdown_disclosure(expected_history)
            require(
                disclosure in text,
                f"{path}: Report must include the machine-derived Web history disclosure table",
                errors,
            )
        elif "historical_evidence" in payload:
            require(
                payload.get("historical_evidence") == [],
                f"{manifest}: historical_evidence must be empty when no history Fetch is registered",
                errors,
            )
    if strict:
        schema_version = payload.get("schema_version")
        if isinstance(schema_version, int) and schema_version >= 2:
            require("follow_up_search" in payload, f"{manifest}: schema_version >= 2 requires follow_up_search", errors)
        _validate_report_follow_up_search(
            manifest,
            text,
            payload,
            state=state,
            task_dir=task_dir,
            errors=errors,
            use_registered_legacy_gate=historical_report and "report_validation_context" not in (registered_attempt or {}).get("role_io", {}),
        )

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
    attempt: dict,
    result: dict,
    errors: list[str],
    state: dict | None = None,
) -> None:
    mode = result.get("mode")
    if not isinstance(mode, str):
        errors.append(f"{result_path}: fetch result lacks mode")
        return
    if mode == "comparative_docs":
        require(
            ("input_origin" in attempt) == ("input_origin" in result),
            f"{result_path}: comparative input_origin presence must match state attempt",
            errors,
        )
    fulltext_output_file = result.get("file_path")
    fetch_errors = FETCH_VALIDATOR.validate_result(
        result,
        mode,
        task_key,
        attempt_id,
        fulltext_output_file if isinstance(fulltext_output_file, str) else None,
        task_dir.resolve(),
        result_path,
        allow_legacy_comparative="input_origin" not in attempt,
        expected_input_origin=attempt.get("input_origin") if "input_origin" in attempt else None,
        registered_attempt=attempt,
        workflow_state=state if isinstance(state, dict) else None,
    )
    errors.extend(f"{result_path}: fetch {error}" for error in fetch_errors)
    if mode == "target_patent":
        _validate_v7_target_local_pdf_binding(task_dir, attempt, result, errors, state)
    registered_task = (
        state.get("tasks", {}).get(task_key)
        if isinstance(state, dict) and isinstance(state.get("tasks"), dict)
        else None
    )
    history_projection: dict[str, Any] | None = None
    strict_history_dispatch = (
        mode == "external_document"
        and isinstance(state, dict)
        and attempt.get("history_dispatch_version") == WEB_HISTORY.HISTORY_DISPATCH_VERSION
    )
    if strict_history_dispatch:
        history_projection = WEB_HISTORY.validate_history_dispatch(
            task_dir,
            state,
            registered_task if isinstance(registered_task, dict) else None,
            attempt,
            result=result,
            errors=errors,
        )
        if isinstance(history_projection, dict) and isinstance(state.get("prior_art_cutoff_date"), str):
            history_projection = WEB_HISTORY.derive_post_fetch_history_dispatch(
                history_projection,
                result,
                prior_art_cutoff_date=state["prior_art_cutoff_date"],
                label=f"{result_path}: postFetch",
                errors=errors,
            )
    if (
        mode == "external_document"
        and isinstance(state, dict)
        and attempt.get("history_dispatch_version") == WEB_HISTORY.HISTORY_DISPATCH_VERSION
    ):
        trigger = history_projection.get("historical_trigger") if isinstance(history_projection, dict) else None
        expected_query = history_projection.get("historical_query") if isinstance(history_projection, dict) else None
        high_only = (
            isinstance(trigger, Mapping)
            and trigger.get("high_relevance") is True
            and trigger.get("page_claim_before_cutoff") is not True
        )
        WEB_HISTORY.validate_history_fetch(
            task_dir,
            attempt_dir,
            result_path,
            result,
            state,
            attempt=attempt,
            expected_query=expected_query if isinstance(expected_query, Mapping) else None,
            require_receipt=isinstance(expected_query, Mapping),
            require_selected=high_only and result.get("status") == "success",
            errors=errors,
        )
    if mode == "external_document" and "web_search_binding" in result:
        WEB_FALLBACK.validate_web_bound_fetch(
            task_dir,
            state if isinstance(state, dict) else {},
            result_path,
            task_key,
            result,
            errors,
        )
    input_files = attempt.get("input_files")
    result_attempts = result.get("attempts")
    result_attempts = result_attempts if isinstance(result_attempts, list) else []
    if mode == "comparative_docs" and attempt.get("input_origin") == "screen_selected":
        d_result_file = result.get("d_result_file")
        require(
            isinstance(input_files, list)
            and isinstance(d_result_file, str)
            and input_files.count(d_result_file) == 1,
            f"{result_path}: screen_selected d_result_file must occur exactly once in state attempt input_files",
            errors,
        )
    if (
        mode == "comparative_docs"
        and attempt.get("input_origin") == "user_local_pdf"
    ):
        source_copy_paths = [
            item.get("source_copy_path")
            for item in result_attempts
            if isinstance(item, dict)
            and item.get("source") == "local_pdf"
        ]
        require(
            isinstance(input_files, list)
            and len(source_copy_paths) == 1
            and isinstance(source_copy_paths[0], str)
            and input_files.count(source_copy_paths[0]) == 1,
            f"{result_path}: user_local_pdf source_copy_path must occur exactly once in state attempt input_files",
            errors,
        )
    if mode == "paper_doi" and result.get("method") == "manual_fulltext_ocr":
        source_copy_paths = [
            item.get("source_copy_path")
            for item in result_attempts
            if isinstance(item, dict)
            and item.get("source") == "manual_fulltext"
        ]
        require(
            isinstance(input_files, list)
            and len(source_copy_paths) == 1
            and isinstance(source_copy_paths[0], str)
            and input_files.count(source_copy_paths[0]) == 1,
            f"{result_path}: manual_fulltext source_copy_path must occur exactly once in state attempt input_files",
            errors,
        )
    if mode in PROACTIVE_VALIDATOR.CLAIMS_MODES:
        source_copy_path = result.get("source_copy_path")
        require(
            isinstance(input_files, list)
            and isinstance(source_copy_path, str)
            and input_files.count(source_copy_path) == 1,
            f"{result_path}: proactive amended claims source_copy_path must occur exactly once in state attempt input_files",
            errors,
        )
    source_path = result.get("source_path")
    source_parts = Path(source_path).parts if isinstance(source_path, str) else ()
    if (
        mode == "external_document"
        and isinstance(source_path, str)
        and not Path(source_path).is_absolute()
        and source_parts[:2] == ("manual_inputs", "external_document")
    ):
        require(
            isinstance(input_files, list) and input_files.count(source_path) == 1,
            f"{result_path}: staged external_document source_path must occur exactly once in state attempt input_files",
            errors,
        )
    if (
        mode == "review_support_document"
        and isinstance(source_path, str)
        and not Path(source_path).is_absolute()
        and source_parts[:2] == ("manual_inputs", "review_support_document")
    ):
        require(
            isinstance(input_files, list) and input_files.count(source_path) == 1,
            f"{result_path}: staged review_support_document source_path must occur exactly once in state attempt input_files",
            errors,
        )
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


def _validate_v7_target_local_pdf_binding(
    task_dir: Path, attempt: dict, result: dict, errors: list[str], state: dict | None,
) -> None:
    """Bind a v7 target's local PDF result to its registered material bytes."""
    role_io = attempt.get("role_io") if isinstance(attempt.get("role_io"), dict) else {}
    local_source = role_io.get("local_pdf_source")
    if not isinstance(local_source, dict):
        require(attempt.get("local_pdf_source") is None, "v7 target attempt has an unbound local PDF source", errors)
        require(result.get("local_pdf_source") is None, "target result claims an unregistered local PDF source", errors)
        require(result.get("local_parse_only") in {None, False}, "target result claims local_parse_only without a registered local PDF", errors)
        return

    required_source_fields = {"material_id", "path", "sha256"}
    require(set(local_source) == required_source_fields, "target local_pdf_source requires exact material_id/path/sha256", errors)
    require(attempt.get("local_pdf_source") == local_source, "target attempt local PDF metadata differs from frozen role IO", errors)
    require(result.get("local_pdf_source") == local_source, "target result local PDF source differs from the frozen registered source", errors)
    require(role_io.get("local_pdf_path") == local_source.get("path"), "target local_pdf_path differs from the registered material path", errors)
    require(attempt.get("input_files") == [local_source.get("path")], "target local PDF must be the exact sole attempt input", errors)
    require(attempt.get("selected_inputs") == [{
        "kind": "target_local_pdf", "material_id": local_source.get("material_id"),
        "path": local_source.get("path"), "sha256": local_source.get("sha256"),
    }], "target local PDF selected_inputs must bind the exact registered material", errors)

    if not isinstance(state, dict):
        errors.append("v7 target local PDF validation requires authoritative workflow state")
        return
    coordination = state.get("coordination")
    materials = coordination.get("materials") if isinstance(coordination, dict) else None
    material_id = local_source.get("material_id")
    material = materials.get(material_id) if isinstance(materials, dict) else None
    if not isinstance(material, dict):
        errors.append("target local PDF material is no longer registered")
        return
    target = state.get("target_patent")
    expected_publication = target.get("publication_number") if isinstance(target, dict) else None
    if result.get("status") == "success":
        require(
            FETCH_VALIDATOR.normalize_doc_id(result.get("doc_id")) == FETCH_VALIDATOR.normalize_doc_id(expected_publication)
            and result.get("task_id") == result.get("doc_id"),
            "target local PDF result identity must match the exact case publication number",
            errors,
        )
        local_attempts = [
            item for item in result.get("attempts", [])
            if isinstance(item, dict) and item.get("source") == "local_public_pdf"
        ]
        require(len(local_attempts) == 1, "target local PDF requires exactly one local_public_pdf identity attempt", errors)
        if len(local_attempts) == 1:
            local_attempt = local_attempts[0]
            require(local_attempt.get("status") == "success", "target local_public_pdf identity check must succeed", errors)
            require(local_attempt.get("source_copy_path") == local_source.get("path"), "target local_public_pdf must read the exact registered material path", errors)
            require(local_attempt.get("source_copy_sha256") == local_source.get("sha256"), "target local_public_pdf must preserve the registered material hash", errors)
            require(
                FETCH_VALIDATOR.normalize_doc_id(local_attempt.get("observed_publication_number"))
                == FETCH_VALIDATOR.normalize_doc_id(expected_publication),
                "target local PDF observed publication identity differs from the case target",
                errors,
            )
            require(
                isinstance(local_attempt.get("expected_title"), str)
                and bool(local_attempt.get("expected_title", "").strip())
                and local_attempt.get("observed_title") == local_attempt.get("expected_title"),
                "target local PDF title identity must be checked against the dispatched expected title",
                errors,
            )
    expected_path = material.get("path")
    expected_hash = material.get("sha256")
    require(material.get("material_id") == material_id == expected_hash, "target local PDF material ID must equal its registered SHA-256", errors)
    require(material.get("media_type") == "application/pdf", "target local PDF source must be a registered PDF", errors)
    require(local_source.get("path") == expected_path and local_source.get("sha256") == expected_hash, "target local PDF source differs from registered path/hash", errors)
    require(role_io.get("source") == {
        "provenance": material.get("source_type"),
        "source_material_id": material_id,
        "source_candidate_id": None,
        "source_round_id": material.get("source_round_id") if material.get("source_type") == "retrieval" else None,
    }, "target local PDF source provenance differs from registered material", errors)
    require(attempt.get("source") == role_io.get("source") and result.get("source") == role_io.get("source"), "target local PDF provenance differs from frozen registered material", errors)
    source_path = resolve_under(task_dir, expected_path, "registered target PDF", errors)
    if source_path is not None:
        try:
            raw = source_path.read_bytes()
        except OSError as exc:
            errors.append(f"registered target PDF cannot be read: {exc}")
        else:
            require(raw.startswith(b"%PDF-"), "registered target source bytes are not a PDF", errors)
            require(hashlib.sha256(raw).hexdigest() == expected_hash, "registered target PDF changed bytes", errors)

    local_parse_only = role_io.get("local_parse_only") is True
    require(type(role_io.get("local_parse_only", False)) is bool, "target local_parse_only must be boolean", errors)
    require(attempt.get("local_parse_only") is local_parse_only, "target local_parse_only differs from registered attempt metadata", errors)
    require(result.get("local_parse_only") is local_parse_only, "target local_parse_only differs from frozen attempt", errors)
    attempt_sources = {
        item.get("source") for item in result.get("attempts", []) if isinstance(item, dict)
    }
    if local_parse_only:
        require(not (attempt_sources & {"paddleocr_vl", "deepseek_ocr_2"}), "local_parse_only target Fetch cannot use remote OCR", errors)
    require(
        attempt_sources <= FETCH_VALIDATOR.LOCAL_TARGET_PUBLIC_PDF_SOURCES,
        "registered local target PDF cannot be replaced by online acquisition",
        errors,
    )


def validate_proactive_review_attempt(
    task_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    result: dict,
    task_info: dict | None,
    errors: list[str],
) -> None:
    """Validate the independent pre-review result for an active amendment."""
    claims_path = None
    claims_sha256 = None
    description_path = None
    description_sha256 = None
    if isinstance(task_info, dict):
        claims_source = task_info.get("claims_source")
        description_source = task_info.get("description_source")
        if isinstance(claims_source, dict):
            claims_path = claims_source.get("path", claims_source.get("fulltext_file"))
            claims_sha256 = claims_source.get("sha256", claims_source.get("fulltext_sha256"))
        if isinstance(description_source, dict):
            description_path = description_source.get("path", description_source.get("fulltext_file"))
            description_sha256 = description_source.get("sha256", description_source.get("fulltext_sha256"))
    review_errors = PROACTIVE_VALIDATOR.validate_review_result(
        task_dir,
        result,
        task_key=task_key,
        attempt_id=attempt_id,
        claims_path=claims_path,
        claims_sha256=claims_sha256,
        description_path=description_path,
        description_sha256=description_sha256,
        enforce_support_wording=attempt.get("status") != "superseded",
    )
    errors.extend(f"{result_path}: proactive review {error}" for error in review_errors)
    input_files = attempt.get("input_files")
    require(
        isinstance(input_files, list),
        f"{result_path}: proactive review input_files must be an array",
        errors,
    )
    if isinstance(input_files, list):
        expected_inputs = [claims_path, description_path]
        require(
            len(input_files) == 2
            and all(isinstance(item, str) for item in input_files)
            and set(input_files) == set(expected_inputs),
            f"{result_path}: proactive review input_files must be exactly claims and description sources",
            errors,
        )
        for expected, label in ((claims_path, "claims"), (description_path, "description")):
            if isinstance(expected, str):
                require(
                    input_files.count(expected) == 1,
                    f"{result_path}: proactive review input_files must contain selected {label} exactly once",
                    errors,
                )
        forbidden = {"reply_rounds", "previous_office_action", "applicant_statement", "notice_round"}
        require(
            not any(isinstance(path, str) and any(token in path for token in forbidden) for path in input_files),
            f"{result_path}: proactive review must not consume reply-round material",
            errors,
        )


def validate_review_support_documents(task_dir: Path, state: dict, errors: list[str]) -> list[dict]:
    """Validate selected review-support Fetch pointers outside prior-art documents."""
    state_path = task_dir / "workflow_state.json"
    support_documents = state.get("review_support_documents")
    if support_documents is None:
        return []
    require(isinstance(support_documents, dict), f"{state_path}: review_support_documents must be an object", errors)
    if not isinstance(support_documents, dict):
        return []
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    prior_art_documents = state.get("documents") if isinstance(state.get("documents"), dict) else {}
    selected_files: list[dict] = []
    seen_paths: set[str] = set()
    for support_doc_id, pointer in support_documents.items():
        label = f"{state_path}: review_support_documents[{support_doc_id!r}]"
        require(
            isinstance(support_doc_id, str)
            and FETCH_VALIDATOR.SUPPORT_DOC_ID_RE.fullmatch(support_doc_id) is not None,
            f"{label}: support_doc_id must be a lowercase safe slug",
            errors,
        )
        if not isinstance(pointer, dict):
            errors.append(f"{label}: selected pointer must be an object")
            continue
        required = {
            "classification", "title", "task_key", "selected_attempt", "result_file",
            "result_sha256", "fulltext_file", "fulltext_sha256",
        }
        require(required <= set(pointer), f"{label}: selected pointer fields are incomplete", errors)
        expected_task_key = f"fetch_support_{support_doc_id}"
        require(pointer.get("classification") == "review_support", f"{label}: classification must be review_support", errors)
        require(isinstance(pointer.get("title"), str) and bool(pointer["title"].strip()), f"{label}: title is required", errors)
        require(pointer.get("task_key") == expected_task_key, f"{label}: task_key mismatch", errors)
        task = tasks.get(expected_task_key) if isinstance(tasks, dict) else None
        selected_attempt = pointer.get("selected_attempt")
        require(
            isinstance(task, dict)
            and task.get("agent") == "fetch"
            and task.get("status") == "completed"
            and task.get("selected_attempt") == selected_attempt,
            f"{label}: must bind one completed selected Fetch task",
            errors,
        )
        attempts = task.get("attempts") if isinstance(task, dict) else None
        attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected_attempt), None) if isinstance(attempts, list) else None
        require(isinstance(attempt, dict) and attempt.get("status") in {"completed", "late_completed"}, f"{label}: selected Fetch attempt is invalid", errors)
        if not isinstance(attempt, dict):
            continue
        result_file = pointer.get("result_file")
        fulltext_file = pointer.get("fulltext_file")
        require(attempt.get("output_file") == result_file, f"{label}: result_file must equal selected Fetch output_file", errors)
        result_path = resolve_under(task_dir, result_file, f"{label}: result_file", errors)
        fulltext_path = resolve_under(task_dir, fulltext_file, f"{label}: fulltext_file", errors)
        if result_path is None or not result_path.is_file():
            errors.append(f"{label}: selected Fetch result is missing")
            continue
        result = load_json(result_path, errors)
        if not isinstance(result, dict):
            continue
        require(
            result.get("mode") == "review_support_document"
            and result.get("status") == "success"
            and result.get("support_doc_id") == support_doc_id
            and result.get("title") == pointer.get("title")
            and result.get("classification") == "review_support",
            f"{label}: selected Fetch result classification mismatch",
            errors,
        )
        require(result.get("file_path") == fulltext_file, f"{label}: fulltext_file mismatch", errors)
        require(pointer.get("result_sha256") == sha256_file(result_path), f"{label}: result_sha256 mismatch", errors)
        require(fulltext_path is not None and fulltext_path.is_file(), f"{label}: selected Markdown is missing", errors)
        if fulltext_path is not None and fulltext_path.is_file():
            require(fulltext_path.suffix.casefold() == ".md", f"{label}: selected artifact must be Markdown", errors)
            require(pointer.get("fulltext_sha256") == sha256_file(fulltext_path), f"{label}: fulltext_sha256 mismatch", errors)
            require(is_under(fulltext_path, (task_dir / str(attempt.get("attempt_dir"))).resolve()), f"{label}: selected Markdown must stay in its Fetch attempt", errors)
            require(isinstance(attempt.get("artifact_files"), list) and attempt["artifact_files"].count(fulltext_file) == 1, f"{label}: selected Markdown must be registered once in artifact_files", errors)
        require(isinstance(fulltext_file, str) and fulltext_file not in seen_paths, f"{label}: selected Markdown path is duplicated", errors)
        if isinstance(fulltext_file, str):
            seen_paths.add(fulltext_file)
        for doc_id, document in prior_art_documents.items():
            if isinstance(document, dict):
                require(
                    document.get("task_key") != expected_task_key
                    and document.get("f_result_file") != result_file
                    and document.get("fulltext_file") != fulltext_file,
                    f"{label}: review support must not appear in prior-art documents[{doc_id!r}]",
                    errors,
                )
        selected_files.append({
            "support_doc_id": support_doc_id,
            "title": pointer.get("title"),
            "path": fulltext_file,
            "sha256": pointer.get("fulltext_sha256"),
        })
    return selected_files


def normalize_claim_fragment(value: object) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)) if isinstance(value, str) else ""


_CLAIM_REFERENCE_RE = re.compile(
    r"^\s*(?:"
    r"(?:根据|如)权利要求[0-9、,，或和至到\-–\s]+所述(?:的)?"
    r"|(?:The|A|An)\s+[^,;:.]{1,160}?\s+(?:according\s+to|of)\s+"
    r"(?:any\s+(?:one\s+)?of\s+)?claims?\s+\d+"
    r"(?:\s*(?:,|or|and|to|-|–)\s*\d+)*"
    r")",
    re.IGNORECASE,
)
_ENGLISH_CLAIM_LINK_RE = re.compile(
    r"^[\s,;:.]*(?:wherein|characterized\s+(?:in\s+that|by))\b[\s,;:.]*",
    re.IGNORECASE,
)
_CHINESE_CLAIM_PREAMBLE_RE = re.compile(
    r"^\s*(?:(?:所述)?(?:一种|一项|一个)?(?:存储介质|方法|系统|装置|设备|介质|产品|程序)\s*[,，;；:：]?\s*)?"
    r"其特征在于\s*[,，;；:：]?\s*"
)
_CLAIM_COVERAGE_PUNCT_RE = re.compile(r"[，,；;。.!！:：、()（）\[\]【】{}<>《》\"'“”‘’/\\]")


def claim_coverage_signature(value: object) -> str:
    """Normalize only mechanically ignorable claim syntax for anchor coverage."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value)
    reference = _CLAIM_REFERENCE_RE.match(text)
    if reference:
        text = text[reference.end():]
        text = _CHINESE_CLAIM_PREAMBLE_RE.sub("", text, count=1)
    text = _ENGLISH_CLAIM_LINK_RE.sub("", text)
    text = _CLAIM_COVERAGE_PUNCT_RE.sub("", text)
    return re.sub(r"\s+", "", text)


def validate_feature_result(
    result_path: Path,
    result: dict,
    errors: list[str],
    task_info: dict | None = None,
    task_info_path: Path | None = None,
) -> None:
    version = result.get("retrieval_contract_version")
    require(
        version in {2, 3},
        f"{result_path}: Feature retrieval_contract_version must be 2 or 3",
        errors,
    )
    features = result.get("atomic_features")
    require(isinstance(features, list) and features, f"{result_path}: atomic_features must be a non-empty array", errors)
    # v3 is also used for a lightweight retrieval-only Feature payload.  The
    # claim-bound contract is selected explicitly by feature_scope/task_info;
    # otherwise retain the v3 retrieval material checks without requiring
    # claim provenance fields that are not present in this profile.
    claim_only = result.get("retrieval_contract_version") == 3 and (
        result.get("feature_scope") == "claim_only" or task_info is not None or task_info_path is not None
    )
    claims_by_number: dict[int, dict] = {}
    claims = task_info.get("claims") if isinstance(task_info, dict) else None
    if claim_only:
        require(result.get("feature_scope") == "claim_only", f"{result_path}: feature_scope must be claim_only", errors)
        require(set(result) <= CLAIM_ONLY_RESULT_KEYS, f"{result_path}: v3 feature contains non-claim-only fields", errors)
        require(result.get("task_info_file") == "task_info.json", f"{result_path}: v3 feature must bind root task_info.json", errors)
        routing_key = result.get("task_key")
        require(isinstance(routing_key, str) and (routing_key == "feature" or routing_key.startswith("feature:")), f"{result_path}: v3 feature task_key must be a feature routing key", errors)
        require(isinstance(result.get("task_info_sha256"), str) and SHA256_RE.fullmatch(result.get("task_info_sha256", "")) is not None, f"{result_path}: task_info_sha256 must be SHA-256", errors)
        require(isinstance(result.get("claims_sha256"), str) and SHA256_RE.fullmatch(result.get("claims_sha256", "")) is not None, f"{result_path}: claims_sha256 must be SHA-256", errors)
        require(isinstance(claims, list) and claims, f"{result_path}: task_info.claims must be a non-empty array", errors)
        if isinstance(task_info, dict):
            require(result.get("publication_number") == task_info.get("publication_number"), f"{result_path}: publication_number does not bind task_info", errors)
            require(result.get("task_id") == task_info.get("publication_number"), f"{result_path}: task_id must use canonical publication identity", errors)
            require(result.get("claims_sha256") == sha256_json(task_info.get("claims")), f"{result_path}: claims_sha256 does not bind task_info.claims", errors)
        if task_info_path is not None and task_info_path.is_file():
            require(result.get("task_info_sha256") == sha256_file(task_info_path), f"{result_path}: task_info_sha256 does not bind task_info.json bytes", errors)
        for claim in claims if isinstance(claims, list) else []:
            if not isinstance(claim, dict):
                errors.append(f"{result_path}: task_info claim must be an object")
                continue
            number = claim.get("claim_number")
            require(type(number) is int and number > 0, f"{result_path}: task_info claim_number must be a positive integer", errors)
            require(claim.get("type") in {"independent", "dependent"}, f"{result_path}: task_info claim {number!r} has invalid type", errors)
            require(isinstance(claim.get("category"), str) and bool(claim.get("category")), f"{result_path}: task_info claim {number!r} needs category", errors)
            require(isinstance(claim.get("text"), str) and bool(normalize_claim_fragment(claim.get("text"))), f"{result_path}: task_info claim {number!r} needs text", errors)
            if type(number) is int and number > 0:
                require(number not in claims_by_number, f"{result_path}: duplicate task_info claim {number}", errors)
                claims_by_number[number] = claim
    retrieval_fields_all = {"retrieval_priority", "retrieval_reason"}
    retrieval_annotations_present = any(
        isinstance(feature, dict) and bool(retrieval_fields_all & set(feature))
        for feature in (features if isinstance(features, list) else [])
    )
    for feature in features if isinstance(features, list) else []:
        if not isinstance(feature, dict):
            errors.append(f"{result_path}: atomic feature must be an object")
            continue
        if not claim_only and version != 3:
            variants = feature.get("translation_variants_en")
            require(
                isinstance(variants, list) and 2 <= len(variants) <= 5 and all(isinstance(item, str) and item.strip() for item in variants),
                f"{result_path}: feature {feature.get('id')!r} requires 2-5 translation_variants_en",
                errors,
            )
            continue
        unknown = set(feature) - CLAIM_ONLY_FEATURE_KEYS
        require(not unknown, f"{result_path}: feature {feature.get('id')!r} contains unsupported fields: {sorted(unknown)}", errors)
        if "retrieval_role_hint" in feature:
            role_hint = feature.get("retrieval_role_hint")
            require(
                isinstance(role_hint, str) and role_hint in V3_RETRIEVAL_ROLE_HINTS,
                f"{result_path}: feature {feature.get('id')!r} retrieval_role_hint must be one of semantic or carrier_candidate",
                errors,
            )
        retrieval_fields = retrieval_fields_all & set(feature)
        if retrieval_annotations_present:
            require(
                retrieval_fields == retrieval_fields_all,
                f"{result_path}: all v3 atomic features must provide retrieval_priority and retrieval_reason together",
                errors,
            )
            if retrieval_fields == retrieval_fields_all:
                require(
                    type(feature.get("retrieval_priority")) is int and feature.get("retrieval_priority") in V3_RETRIEVAL_PRIORITIES,
                    f"{result_path}: feature {feature.get('id')!r} retrieval_priority must be integer 1, 2, or 3",
                    errors,
                )
                require(
                    isinstance(feature.get("retrieval_reason"), str) and bool(feature["retrieval_reason"].strip()),
                    f"{result_path}: feature {feature.get('id')!r} retrieval_reason must be a non-empty string",
                    errors,
                )
        for field in ("feature_en", "feature_native_en"):
            if field in feature:
                require(isinstance(feature.get(field), str) and bool(feature[field].strip()), f"{result_path}: retrieval-only {field} must be a non-empty string", errors)
        for field in ("synonyms_cn", "key_terms_cn", "synonyms_en", "translation_variants_en", "key_terms_en"):
            if field in feature:
                values = feature.get(field)
                require(isinstance(values, list) and all(isinstance(item, str) and item.strip() for item in values), f"{result_path}: retrieval-only {field} must be a string array", errors)
        variants = feature.get("translation_variants_en")
        usable_variants = [item.strip() for item in variants if isinstance(item, str) and item.strip()] if isinstance(variants, list) else []
        require(bool(usable_variants), f"{result_path}: feature {feature.get('id')!r} requires at least one usable translation_variants_en", errors)
        if usable_variants:
            _advisory(
                isinstance(variants, list) and 2 <= len(variants) <= 5 and len(usable_variants) == len(variants),
                f"{result_path}: feature {feature.get('id')!r} requires 2-5 translation_variants_en as a recommendation; clean non-empty items are sufficient",
                errors,
            )
        native_values = feature.get("synonyms_en")
        native_usable = bool(feature.get("feature_native_en", "").strip()) if isinstance(feature.get("feature_native_en"), str) else False
        native_usable = native_usable or bool([item for item in native_values if isinstance(item, str) and item.strip()] if isinstance(native_values, list) else [])
        require(native_usable, f"{result_path}: feature {feature.get('id')!r} requires usable synonyms_en or feature_native_en for the native track", errors)
        synonyms_cn = feature.get("synonyms_cn")
        clean_synonyms_cn = [item.strip() for item in synonyms_cn if is_clean_cn_term(item, require_chinese=True)] if isinstance(synonyms_cn, list) else []
        key_terms_cn = feature.get("key_terms_cn")
        clean_key_terms_cn = [item.strip() for item in key_terms_cn if is_clean_cn_term(item, require_chinese=True)] if isinstance(key_terms_cn, list) else []
        feature_cn = feature.get("feature_cn")
        clean_feature_cn = is_clean_cn_term(feature_cn, require_chinese=True)
        require(bool(clean_synonyms_cn or clean_key_terms_cn or clean_feature_cn), f"{result_path}: feature {feature.get('id')!r} requires at least one usable Chinese material in synonyms_cn, key_terms_cn, or feature_cn", errors)
        _advisory(
            isinstance(synonyms_cn, list) and 2 <= len(synonyms_cn) <= 5 and len(clean_synonyms_cn) == len(synonyms_cn),
            f"{result_path}: feature {feature.get('id')!r} recommends 2-5 clean synonyms_cn items; a Chinese fallback is sufficient",
            errors,
        )
        _advisory(
            isinstance(key_terms_cn, list) and 2 <= len(key_terms_cn) <= 4 and len(clean_key_terms_cn) == len(key_terms_cn),
            f"{result_path}: feature {feature.get('id')!r} recommends 2-4 non-empty Chinese key_terms_cn with clean term syntax",
            errors,
        )
        if not claim_only:
            continue
    if claim_only:
        validate_claim_feature_semantics(result_path, result, task_info, errors, require_claim_feature_sets=True)


def validate_claim_feature_semantics(result_path: Path, result: dict, task_info: dict | None, errors: list[str], *, require_claim_feature_sets: bool = False) -> None:
    """Shared exact claim coverage and source-anchor gate for root and Reply."""
    claims = task_info.get("claims") if isinstance(task_info, dict) else None
    require(isinstance(claims, list) and bool(claims), f"{result_path}: claims context is required", errors)
    valid_claims = [item for item in claims if isinstance(item, dict) and type(item.get("claim_number")) is int and item["claim_number"] > 0] if isinstance(claims, list) else []
    numbers = [item["claim_number"] for item in valid_claims]
    require(isinstance(claims, list) and len(valid_claims) == len(claims) and len(numbers) == len(set(numbers)), f"{result_path}: claims must have unique positive integer numbers", errors)
    claims_by_number = {item["claim_number"]: item for item in valid_claims}
    features = result.get("atomic_features")
    require(isinstance(features, list) and bool(features), f"{result_path}: atomic_features must be non-empty", errors)
    features = features if isinstance(features, list) else []
    for feature in features:
        if not isinstance(feature, dict):
            errors.append(f"{result_path}: atomic feature must be an object")
            continue
        source_claim = feature.get("source_claim")
        claim = claims_by_number.get(source_claim)
        quote = normalize_claim_fragment(feature.get("claim_quote"))
        feature_cn = normalize_claim_fragment(feature.get("feature_cn"))
        require(isinstance(feature.get("id"), str) and feature.get("id"), f"{result_path}: feature id is required", errors)
        require(type(source_claim) is int, f"{result_path}: feature {feature.get('id')!r} source_claim must be an integer", errors)
        require(claim is not None, f"{result_path}: feature {feature.get('id')!r} references unknown source_claim {source_claim!r}", errors)
        require(bool(quote), f"{result_path}: feature {feature.get('id')!r} needs claim_quote", errors)
        require(feature_cn == quote, f"{result_path}: feature {feature.get('id')!r} feature_cn must equal claim_quote", errors)
        require(type(feature.get("is_essential")) is bool and feature.get("is_essential") is True, f"{result_path}: feature {feature.get('id')!r} must be essential", errors)
        if claim is not None:
            require(feature.get("source_claim_type") == claim.get("type"), f"{result_path}: feature {feature.get('id')!r} source_claim_type mismatch", errors)
            require(feature.get("source_claim_category") == claim.get("category"), f"{result_path}: feature {feature.get('id')!r} source_claim_category mismatch", errors)
            anchor = feature.get("claim_anchor")
            require(isinstance(anchor, dict), f"{result_path}: feature {feature.get('id')!r} claim_anchor must be an object", errors)
            if isinstance(anchor, dict):
                start = anchor.get("start")
                end = anchor.get("end")
                claim_text = claim.get("text") if isinstance(claim.get("text"), str) else ""
                require(type(start) is int and type(end) is int and 0 <= start < end <= len(claim_text), f"{result_path}: feature {feature.get('id')!r} claim_anchor range is invalid", errors)
                if type(start) is int and type(end) is int and 0 <= start < end <= len(claim_text):
                    require(
                        normalize_claim_fragment(claim_text[start:end]) == quote,
                        f"{result_path}: feature {feature.get('id')!r} claim_quote does not equal its claim_anchor",
                        errors,
                    )

    ids = [feature.get("id") for feature in features if isinstance(feature, dict)]
    string_ids = [item for item in ids if isinstance(item, str)]
    require(len(string_ids) == len(ids) and len(string_ids) == len(set(string_ids)), f"{result_path}: feature ids must be unique strings", errors)
    by_claim: dict[int, list[dict]] = {}
    for feature in features if isinstance(features, list) else []:
        if isinstance(feature, dict) and type(feature.get("source_claim")) is int:
            by_claim.setdefault(feature["source_claim"], []).append(feature)

    necessary_by_claim: dict[int, list[str]] = {}
    expected_sets: list[dict] = []
    for number, claim in sorted(claims_by_number.items()):
        own = by_claim.get(number, [])
        claim_text = claim.get("text") if isinstance(claim.get("text"), str) else ""
        previous_end = -1
        parts: list[str] = []
        for feature in own:
            anchor = feature.get("claim_anchor", {})
            start = anchor.get("start") if isinstance(anchor, dict) else None
            end = anchor.get("end") if isinstance(anchor, dict) else None
            if type(start) is not int or type(end) is not int:
                continue
            require(start >= previous_end, f"{result_path}: claim {number} feature anchors overlap or are out of order", errors)
            previous_end = end
            parts.append(claim_text[start:end])
        require(
            claim_coverage_signature("".join(parts)) == claim_coverage_signature(claim_text),
            f"{result_path}: claim {number} feature anchors do not cover the complete claim text",
            errors,
        )
        inherited: list[str] = []
        for parent in claim.get("depends_on", []) if isinstance(claim.get("depends_on"), list) else []:
            inherited.extend(necessary_by_claim.get(parent, []))
        necessary = list(dict.fromkeys([feature.get("id") for feature in own] + inherited))
        necessary_by_claim[number] = necessary
        expected_sets.append({
            "claim_number": number,
            "own_feature_ids": [feature.get("id") for feature in own],
            "inherited_feature_ids": list(dict.fromkeys(inherited)),
            "necessary_feature_ids": necessary,
        })
    if require_claim_feature_sets:
        require(result.get("claim_feature_sets") == expected_sets, f"{result_path}: claim_feature_sets must equal mechanically derived own/inherited feature sets", errors)


def validate_target_task_info_binding(
    task_dir: Path,
    state: dict,
    task_info: dict,
    errors: list[str],
) -> None:
    """Bind root task_info to the selected target Fetch bytes and claims."""
    state_path = task_dir / "workflow_state.json"
    target = state.get("target_patent")
    if not isinstance(target, dict):
        return
    result_rel = target.get("selected_result_file") or target.get("result_file")
    fulltext_rel = target.get("selected_fulltext_file") or target.get("fulltext_file")
    result_path = resolve_under(task_dir, result_rel, f"{state_path}: selected target result", errors)
    fulltext_path = resolve_under(task_dir, fulltext_rel, f"{state_path}: selected target fulltext", errors)
    if result_path is None or fulltext_path is None:
        return
    result = load_json(result_path, errors)
    if result is None:
        return
    declared_key = target.get("task_key")
    require(declared_key is None or declared_key in TARGET_TASK_KEYS, f"{state_path}: target_patent.task_key is invalid", errors)
    accepted_keys = {declared_key} if declared_key in TARGET_TASK_KEYS else TARGET_TASK_KEYS
    require(
        result.get("task_key") in accepted_keys,
        f"{result_path}: selected target task_key must be target_patent (fetch:target is legacy-only)",
        errors,
    )
    require(result.get("mode") == "target_patent", f"{result_path}: selected target mode must be target_patent", errors)
    require(result.get("status") == "success", f"{result_path}: selected target Fetch must be successful", errors)
    require(result.get("attempt_id") == target.get("selected_f_attempt"), f"{result_path}: selected target attempt mismatch", errors)
    require(result.get("file_path") == fulltext_rel, f"{result_path}: selected target fulltext pointer mismatch", errors)
    target_task = state.get("tasks", {}).get("target_patent") if isinstance(state.get("tasks"), dict) else None
    target_attempt = next((
        item for item in target_task.get("attempts", [])
        if isinstance(item, dict) and item.get("attempt_id") == target.get("selected_f_attempt")
    ), None) if isinstance(target_task, dict) else None
    if isinstance(target_attempt, dict) and target_attempt.get("contract_version") == 7:
        _validate_v7_target_local_pdf_binding(task_dir, target_attempt, result, errors, state)
    fetch_errors = FETCH_VALIDATOR.validate_result(
        result,
        "target_patent",
        result.get("task_key"),
        result.get("attempt_id"),
        result.get("file_path"),
        task_dir.resolve(),
        result_path,
        registered_attempt=target_attempt if isinstance(target_attempt, dict) else None,
        workflow_state=state,
    )
    errors.extend(f"{result_path}: fetch {error}" for error in fetch_errors)
    if _is_proactive_state(state):
        # In active-amendment mode the publication Fetch remains authoritative
        # for identity, dates, and description, but its claims must never be
        # copied into task_info.  The selected local amended-claims artifact
        # is the sole claims basis for every downstream stage.
        try:
            manifest_sources = TASK_INFO_BUILDER._proactive_manifest_sources(task_dir, state["review_basis"])
            TASK_INFO_BUILDER._assert_proactive_public_binding(
                task_dir,
                state,
                result,
                manifest_sources["public_text"],
            )
            (
                amended_result,
                amended_fulltext_path,
                amended_result_rel,
                amended_fulltext_rel,
                expected_claims,
            ) = TASK_INFO_BUILDER._selected_proactive_claims(task_dir, state)
        except (OSError, UnicodeError, ValueError) as exc:
            errors.append(f"{state_path}: selected amended claims are invalid: {exc}")
            return
        require(task_info.get("claims") == expected_claims, f"{task_dir / 'task_info.json'}: claims are not mechanically identical to selected amended claims", errors)
        claims_source = task_info.get("claims_source")
        require(isinstance(claims_source, dict), f"{task_dir / 'task_info.json'}: claims_source is required", errors)
        if isinstance(claims_source, dict):
            amended_raw = amended_fulltext_path.read_bytes()
            amended_sha = hashlib.sha256(amended_raw).hexdigest()
            expected_claim_source = TASK_INFO_BUILDER.claims_source_metadata(
                amended_raw.decode("utf-8"),
                expected_claims,
                str(amended_fulltext_rel),
                amended_sha,
                expected_claim_count=amended_result.get("claims_count"),
            )
            expected_claim_source.update({
                "source_type": "amended_claims",
                "basis": "selected_amended_claims",
                "path": str(amended_fulltext_rel),
                "sha256": amended_sha,
            })
            require(claims_source == expected_claim_source, f"{task_dir / 'task_info.json'}: claims_source evidence does not match selected amended claims", errors)
        description_sha = hashlib.sha256(fulltext_path.read_bytes()).hexdigest()
        expected_description = {
            "source_type": "public_text",
            "basis": "selected_public_text",
            "path": str(fulltext_rel),
            "sha256": description_sha,
            "fulltext_file": str(fulltext_rel),
            "fulltext_sha256": description_sha,
            "fulltext_char_count": result.get("char_count"),
            "extraction": "selected_target_fulltext",
        }
        require(task_info.get("description_source") == expected_description, f"{task_dir / 'task_info.json'}: description_source evidence does not match selected public text", errors)
        task_review_basis = task_info.get("review_basis")
        require(
            isinstance(task_review_basis, dict)
            and task_review_basis.get("article_33") == {"status": "not_reviewed"},
            f"{task_dir / 'task_info.json'}: Article 33 must be explicitly not_reviewed",
            errors,
        )
        expected_target_fetch = {
            "task_key": result.get("task_key"),
            "attempt_id": result.get("attempt_id"),
            "result_file": str(result_rel),
            "fulltext_file": str(fulltext_rel),
            "doc_id": result.get("doc_id"),
        }
        require(task_info.get("target_fetch") == expected_target_fetch, f"{task_dir / 'task_info.json'}: target_fetch binding does not match selected Fetch", errors)
        require(task_info.get("task_id") == result.get("doc_id"), f"{task_dir / 'task_info.json'}: task_id must be canonical publication identity", errors)
        require(task_info.get("publication_number") == result.get("doc_id"), f"{task_dir / 'task_info.json'}: publication_number mismatch", errors)
        require(
            "prior_art_cutoff_date" in state and state.get("prior_art_cutoff_date") == task_info.get("prior_art_cutoff_date"),
            f"{state_path}: prior_art_cutoff_date must exactly mirror task_info authoritative cutoff",
            errors,
        )
        return
    try:
        raw = fulltext_path.read_bytes()
        text_value = raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"{fulltext_path}: selected target fulltext unreadable: {exc}")
        return
    require(result.get("char_count") == len(text_value), f"{result_path}: selected target fulltext char_count mismatch", errors)
    source_claim_count = result.get("claims_count")
    claims_section = result.get("claims_section")
    try:
        expected_claims = TASK_INFO_BUILDER.extract_claims(
            text_value,
            expected_claim_count=source_claim_count if type(source_claim_count) is int else None,
        )
    except (TypeError, ValueError) as exc:
        errors.append(f"{fulltext_path}: complete claims section cannot be extracted: {exc}")
        return
    require(task_info.get("claims") == expected_claims, f"{task_dir / 'task_info.json'}: claims are not mechanically identical to selected target fulltext", errors)
    require(type(source_claim_count) is int and source_claim_count > 0, f"{result_path}: target claims_count is required", errors)
    require(isinstance(claims_section, dict), f"{result_path}: target claims_section is required", errors)
    if isinstance(claims_section, dict) and type(source_claim_count) is int and source_claim_count > 0:
        require(
            claims_section.get("status") == "complete"
            and claims_section.get("source") == "selected_fulltext"
            and claims_section.get("claim_count") == source_claim_count
            and claims_section.get("claim_numbers") == list(range(1, source_claim_count + 1))
            and claims_section.get("section_boundary") in {"heading", "eof"},
            f"{result_path}: target claims_section is incomplete",
            errors,
        )
    expected_source = TASK_INFO_BUILDER.claims_source_metadata(
        text_value,
        expected_claims,
        str(fulltext_rel),
        hashlib.sha256(raw).hexdigest(),
        expected_claim_count=source_claim_count if type(source_claim_count) is int else None,
    )
    require(task_info.get("claims_source") == expected_source, f"{task_dir / 'task_info.json'}: claims_source evidence does not match selected target fulltext", errors)
    expected_target_fetch = {
        "task_key": result.get("task_key"),
        "attempt_id": result.get("attempt_id"),
        "result_file": str(result_rel),
        "fulltext_file": str(fulltext_rel),
        "doc_id": result.get("doc_id"),
    }
    require(task_info.get("target_fetch") == expected_target_fetch, f"{task_dir / 'task_info.json'}: target_fetch binding does not match selected Fetch", errors)
    require(task_info.get("task_id") == result.get("doc_id"), f"{task_dir / 'task_info.json'}: task_id must be canonical publication identity", errors)
    require(task_info.get("publication_number") == result.get("doc_id"), f"{task_dir / 'task_info.json'}: publication_number mismatch", errors)
    require(
        "prior_art_cutoff_date" in state and state.get("prior_art_cutoff_date") == task_info.get("prior_art_cutoff_date"),
        f"{state_path}: prior_art_cutoff_date must exactly mirror task_info authoritative cutoff",
        errors,
    )


def _valid_id_list(value: object, valid_ids: set[str], label: str, errors: list[str]) -> list[str]:
    require(isinstance(value, list), f"{label} must be an array", errors)
    if not isinstance(value, list):
        return []
    strings = [item for item in value if isinstance(item, str)]
    require(len(strings) == len(value), f"{label} contains an invalid feature ID", errors)
    require(len(strings) == len(set(strings)), f"{label} must not contain duplicate IDs", errors)
    require(all(item in valid_ids for item in strings), f"{label} contains an invalid feature ID", errors)
    return strings


def validate_compare_feature_evidence(result_path: Path, feature: dict | None, matrix: object, fulltext_text: str | None, errors: list[str]) -> dict[str, str]:
    """Shared full-text evidence gate, independent of root/Reply namespaces."""
    require(isinstance(fulltext_text, str), f"{result_path}: selected fulltext bytes are required", errors)
    feature_items = feature.get("atomic_features") if isinstance(feature, dict) else None
    feature_ids = [item.get("id") for item in feature_items if isinstance(item, dict)] if isinstance(feature_items, list) else []
    valid_ids = {item for item in feature_ids if isinstance(item, str)}
    require(len(feature_ids) == len(valid_ids), f"{result_path}: selected Feature IDs must be unique", errors)
    require(isinstance(matrix, list) and len(matrix) == len(valid_ids), f"{result_path}: feature_matrix must have exactly one row per selected F", errors)
    matrix_ids = [row.get("feature_id") for row in matrix if isinstance(row, dict)] if isinstance(matrix, list) else []
    require(matrix_ids == feature_ids, f"{result_path}: feature_matrix must cover selected F in order exactly once", errors)
    rows_by_id = {
        row.get("feature_id"): row
        for row in matrix
        if isinstance(row, dict) and isinstance(row.get("feature_id"), str)
    } if isinstance(matrix, list) else {}
    by_feature = {
        item.get("id"): item
        for item in feature_items
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    } if isinstance(feature_items, list) else {}
    statuses: dict[str, str] = {}
    for row in matrix if isinstance(matrix, list) else []:
        if not isinstance(row, dict):
            errors.append(f"{result_path}: feature_matrix row must be an object")
            continue
        feature_id = row.get("feature_id")
        if not isinstance(feature_id, str) or feature_id not in valid_ids:
            errors.append(f"{result_path}: feature_matrix contains invalid feature ID {feature_id!r}")
            continue
        source = by_feature.get(feature_id, {})
        require(row.get("feature_text") == source.get("claim_quote"), f"{result_path}: feature_matrix {feature_id!r} feature_text must equal claim_quote byte-for-byte", errors)
        status = row.get("match_status")
        require(status in COMPARE_MATCH_STATUSES, f"{result_path}: feature_matrix {feature_id!r} match_status is invalid", errors)
        if status in COMPARE_MATCH_STATUSES:
            statuses[feature_id] = status
        reference = row.get("evidence_ref_feature_id")
        if reference is not None:
            require(isinstance(reference, str) and reference in valid_ids, f"{result_path}: feature_matrix {feature_id!r} evidence_ref_feature_id is invalid", errors)
            require(reference != feature_id, f"{result_path}: feature_matrix {feature_id!r} cannot self-reference evidence", errors)
            referenced = rows_by_id.get(reference) if isinstance(reference, str) else None
            require(
                isinstance(referenced, dict)
                and referenced.get("evidence_type") == "direct_quote"
                and isinstance(referenced.get("evidence_quote"), str)
                and bool(referenced.get("evidence_quote"))
                and referenced.get("evidence_ref_feature_id") is None,
                f"{result_path}: feature_matrix {feature_id!r} evidence_ref_feature_id must name an independent direct_quote row",
                errors,
            )
        evidence_type = row.get("evidence_type")
        evidence_quote = row.get("evidence_quote")
        location = row.get("disclosure_location")
        reason = row.get("reason")
        require(evidence_type in {"direct_quote", "faithful_summary", "none"}, f"{result_path}: feature_matrix {feature_id!r} evidence_type is invalid", errors)
        require(isinstance(evidence_quote, str), f"{result_path}: feature_matrix {feature_id!r} evidence_quote must be a string", errors)
        require(isinstance(location, str), f"{result_path}: feature_matrix {feature_id!r} disclosure_location must be a string", errors)
        require(isinstance(reason, str) and bool(reason.strip()), f"{result_path}: feature_matrix {feature_id!r} reason must be non-empty", errors)
        if status in {"full", "equivalent"}:
            require(evidence_type == "direct_quote", f"{result_path}: feature_matrix {feature_id!r} full/equivalent requires direct_quote evidence", errors)
            require(bool(location.strip()) if isinstance(location, str) else False, f"{result_path}: feature_matrix {feature_id!r} disclosure_location is required", errors)
            require(bool(evidence_quote.strip()) if isinstance(evidence_quote, str) else False, f"{result_path}: feature_matrix {feature_id!r} evidence_quote is required", errors)
            if isinstance(evidence_quote, str) and fulltext_text is not None:
                require(evidence_quote in fulltext_text, f"{result_path}: feature_matrix {feature_id!r} evidence_quote is not present in selected Fetch fulltext", errors)
        elif status == "partial":
            require(evidence_type in {"direct_quote", "faithful_summary"}, f"{result_path}: feature_matrix {feature_id!r} partial requires direct_quote or faithful_summary evidence", errors)
            require(bool(location.strip()) if isinstance(location, str) else False, f"{result_path}: feature_matrix {feature_id!r} disclosure_location is required", errors)
            require(bool(evidence_quote.strip()) if isinstance(evidence_quote, str) else False, f"{result_path}: feature_matrix {feature_id!r} evidence_quote is required", errors)
            if evidence_type == "direct_quote" and isinstance(evidence_quote, str) and fulltext_text is not None:
                require(evidence_quote in fulltext_text, f"{result_path}: feature_matrix {feature_id!r} direct_quote is not present in selected Fetch fulltext", errors)
        elif status == "missing":
            require(evidence_type == "none", f"{result_path}: feature_matrix {feature_id!r} missing requires evidence_type=none", errors)
            require(evidence_quote == "", f"{result_path}: feature_matrix {feature_id!r} missing evidence_quote must be empty", errors)
            require(reference is None, f"{result_path}: feature_matrix {feature_id!r} missing cannot reference evidence", errors)

    return statuses


def validate_compare_result(
    result_path: Path,
    result: dict,
    errors: list[str],
    task_info: dict | None = None,
    feature: dict | None = None,
    *,
    expected_task_key: str | None = None,
    selected_task_info_sha256: str | None = None,
    selected_feature_path: str | None = None,
    selected_feature_sha256: str | None = None,
    selected_fulltext_file: str | None = None,
    selected_fulltext_sha256: str | None = None,
    selected_doc_id: str | None = None,
    selected_fulltext_path: Path | None = None,
    expected_output_file: str | None = None,
    expected_source_round_id: object = None,
    expected_search_goal: object = None,
    expected_d_result_file: object = None,
    expected_h_result_file: object = None,
    expected_doc_type: str | None = None,
    expected_external_doc_id: object = None,
    expected_source: Mapping[str, Any] | None = None,
    expected_purpose: str | None = None,
    expected_history_metadata: Mapping[str, Any] | None = None,
) -> None:
    """Validate one Compare result against the selected claim-only Feature."""
    require(isinstance(task_info, dict), f"{result_path}: Compare requires selected task_info", errors)
    require(isinstance(feature, dict), f"{result_path}: Compare requires selected Feature", errors)
    if expected_history_metadata is not None:
        WEB_HISTORY.history_metadata_equal(
            result.get("history_metadata"),
            expected_history_metadata,
            label=f"{result_path}: Compare history_metadata",
            errors=errors,
        )
        require(
            result.get("web_history_contract_version") == expected_history_metadata.get("web_history_contract_version"),
            f"{result_path}: Compare web_history_contract_version must bind selected Fetch",
            errors,
        )
        require(
            result.get("archive_evidence") == expected_history_metadata.get("archive_evidence"),
            f"{result_path}: Compare archive_evidence must bind selected Fetch",
            errors,
        )
    if expected_task_key is not None:
        require(result.get("task_key") == expected_task_key, f"{result_path}: Compare task_key mismatch", errors)
    if isinstance(task_info, dict):
        require(result.get("task_id") == task_info.get("publication_number"), f"{result_path}: Compare task_id must use canonical publication identity", errors)
        require(result.get("task_info_file") == "task_info.json", f"{result_path}: Compare must bind task_info.json", errors)
        require(result.get("claims_sha256") == sha256_json(task_info.get("claims")), f"{result_path}: Compare claims_sha256 mismatch", errors)
    require(isinstance(result.get("task_info_sha256"), str) and SHA256_RE.fullmatch(result.get("task_info_sha256", "")) is not None, f"{result_path}: Compare task_info_sha256 must be SHA-256", errors)
    if selected_task_info_sha256 is not None:
        require(result.get("task_info_sha256") == selected_task_info_sha256, f"{result_path}: Compare task_info_sha256 does not bind task_info.json bytes", errors)
    require(isinstance(result.get("feature_result_file"), str), f"{result_path}: Compare feature_result_file is required", errors)
    require(isinstance(result.get("feature_result_sha256"), str) and SHA256_RE.fullmatch(result.get("feature_result_sha256", "")) is not None, f"{result_path}: Compare feature_result_sha256 must be SHA-256", errors)
    if selected_feature_path is not None:
        require(result.get("feature_result_file") == selected_feature_path, f"{result_path}: Compare must bind selected Feature path", errors)
    if selected_feature_sha256 is not None:
        require(result.get("feature_result_sha256") == selected_feature_sha256, f"{result_path}: Compare Feature hash mismatch", errors)
    require(isinstance(result.get("selected_fulltext_file"), str), f"{result_path}: Compare selected_fulltext_file is required", errors)
    require(isinstance(result.get("selected_fulltext_sha256"), str) and SHA256_RE.fullmatch(result.get("selected_fulltext_sha256", "")) is not None, f"{result_path}: Compare selected_fulltext_sha256 must be SHA-256", errors)
    if selected_fulltext_file is not None:
        require(result.get("selected_fulltext_file") == selected_fulltext_file, f"{result_path}: Compare fulltext pointer mismatch", errors)
    if selected_fulltext_sha256 is not None:
        require(result.get("selected_fulltext_sha256") == selected_fulltext_sha256, f"{result_path}: Compare fulltext hash mismatch", errors)
    fulltext_text: str | None = None
    require(
        isinstance(selected_fulltext_path, Path) and selected_fulltext_path.is_file(),
        f"{result_path}: Compare selected Fetch fulltext bytes are required for evidence validation",
        errors,
    )
    if isinstance(selected_fulltext_path, Path) and selected_fulltext_path.is_file():
        try:
            fulltext_text = selected_fulltext_path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            errors.append(f"{result_path}: selected Fetch fulltext is unreadable for evidence validation: {exc}")
    require(isinstance(result.get("doc_id"), str) and result.get("doc_id"), f"{result_path}: Compare doc_id is required", errors)
    if selected_doc_id is not None:
        require(result.get("doc_id") == selected_doc_id, f"{result_path}: Compare doc_id must bind selected Fetch", errors)
    if expected_output_file is not None:
        require(result.get("a_result_file") == expected_output_file, f"{result_path}: Compare a_result_file must bind registered output_file", errors)
        require(result.get("source_round_id") == expected_source_round_id, f"{result_path}: Compare source_round_id must bind selected source", errors)
        require(result.get("search_goal") == expected_search_goal, f"{result_path}: Compare search_goal must bind selected source", errors)
        require(result.get("d_result_file") == expected_d_result_file, f"{result_path}: Compare d_result_file must bind selected source", errors)
        require(result.get("h_result_file") == expected_h_result_file, f"{result_path}: Compare h_result_file must bind selected source", errors)
        require(result.get("doc_type") == expected_doc_type, f"{result_path}: Compare doc_type must bind selected Fetch", errors)
        require(result.get("external_doc_id") == expected_external_doc_id, f"{result_path}: Compare external_doc_id must bind selected Fetch", errors)
        if expected_source is not None:
            require(result.get("source") == expected_source, f"{result_path}: v7 Compare source must bind selected Fetch provenance", errors)
            require(result.get("purpose") == expected_purpose, f"{result_path}: v7 Compare purpose must bind selected Fetch", errors)

    feature_items = feature.get("atomic_features") if isinstance(feature, dict) else None
    feature_ids = [item.get("id") for item in feature_items if isinstance(item, dict)] if isinstance(feature_items, list) else []
    valid_ids = {item for item in feature_ids if isinstance(item, str)}
    require(len(feature_ids) == len(valid_ids), f"{result_path}: selected Feature IDs must be unique", errors)
    matrix = result.get("feature_matrix")
    statuses = validate_compare_feature_evidence(result_path, feature, matrix, fulltext_text, errors)

    claim_list = task_info.get("claims") if isinstance(task_info, dict) else None
    require(isinstance(claim_list, list) and claim_list, f"{result_path}: Compare requires task_info claims", errors)
    claim_sets = feature.get("claim_feature_sets") if isinstance(feature, dict) else None
    require(isinstance(claim_sets, list), f"{result_path}: Compare requires Feature claim_feature_sets", errors)
    sets_by_claim: dict[object, dict] = {}
    for item in claim_sets if isinstance(claim_sets, list) else []:
        if isinstance(item, dict):
            number = item.get("claim_number")
            if not isinstance(number, int):
                errors.append(f"{result_path}: Compare claim_feature_set claim_number is invalid")
                continue
            require(number not in sets_by_claim, f"{result_path}: duplicate Compare claim_feature_set {number!r}", errors)
            sets_by_claim[number] = item
    claim_results = result.get("claim_results")
    expected_claim_numbers = [
        claim.get("claim_number") for claim in claim_list
        if isinstance(claim, dict)
    ] if isinstance(claim_list, list) else []
    require(
        isinstance(claim_results, list) and [
            item.get("claim_number") for item in claim_results if isinstance(item, dict)
        ] == expected_claim_numbers,
        f"{result_path}: Compare claim_results must cover claims in order",
        errors,
    )
    derived_claim_results: list[dict] = []
    for claim_number in expected_claim_numbers:
        claim_set = sets_by_claim.get(claim_number)
        necessary_value = claim_set.get("necessary_feature_ids") if isinstance(claim_set, dict) else None
        require(
            isinstance(necessary_value, list)
            and all(isinstance(item, str) and item in valid_ids for item in necessary_value),
            f"{result_path}: Compare claim {claim_number} necessary_feature_ids are invalid",
            errors,
        )
        necessary = [item for item in necessary_value if isinstance(item, str) and item in valid_ids] if isinstance(necessary_value, list) else []
        derived_claim_results.append({
            "claim_number": claim_number,
            "necessary_feature_ids": necessary,
            "matched_feature_ids": [item for item in necessary if statuses.get(item) == "full"],
            "equivalent_feature_ids": [item for item in necessary if statuses.get(item) == "equivalent"],
            "partially_matched_feature_ids": [item for item in necessary if statuses.get(item) == "partial"],
            "unmatched_feature_ids": [item for item in necessary if statuses.get(item) == "missing"],
        })
    require(claim_results == derived_claim_results, f"{result_path}: Compare claim_results must derive from feature_matrix and inherited F sets", errors)
    global_lists = {
        "matched_features": [],
        "equivalent_features": [],
        "partially_matched_features": [],
        "unmatched_features": [],
    }
    field_map = {
        "matched_features": "matched_feature_ids",
        "equivalent_features": "equivalent_feature_ids",
        "partially_matched_features": "partially_matched_feature_ids",
        "unmatched_features": "unmatched_feature_ids",
    }
    for claim_result in derived_claim_results:
        for global_field, claim_field in field_map.items():
            for feature_id in claim_result[claim_field]:
                if feature_id not in global_lists[global_field]:
                    global_lists[global_field].append(feature_id)
    for field, expected in (
        ("matched_features", global_lists["matched_features"]),
        ("equivalent_features", global_lists["equivalent_features"]),
        ("partially_matched_features", global_lists["partially_matched_features"]),
        ("unmatched_features", global_lists["unmatched_features"]),
    ):
        require(result.get(field) == expected, f"{result_path}: {field} must be derived from claim_results", errors)
    for field in ("missing_features", "difference_features", "distinguishing_features_if_d1", "gap_features_for_search"):
        if field in result:
            values = _valid_id_list(result.get(field), valid_ids, f"{result_path}: {field}", errors)
            require(
                set(values) <= set(global_lists["unmatched_features"] + global_lists["partially_matched_features"]),
                f"{result_path}: {field} contains a feature that Compare did not mark missing/partial",
                errors,
            )


def selected_compare_document_groups(task_dir: Path, state: dict, compares: list[tuple[dict, str, str]], errors: list[str]) -> list[dict]:
    try:
        return GAP.V7.compare_document_groups(task_dir, state, compares)
    except (ValueError, OSError, TypeError, json.JSONDecodeError) as exc:
        errors.append(f"{task_dir}: selected Compare identity grouping failed: {exc}")
        return []


def validate_compare_identity_resolution(
    result: dict, compares: list[tuple[dict, str, str]], groups: list[dict],
    errors: list[str], label: str,
) -> list[tuple[dict, str, str]]:
    """Select one entire matrix per identity, checking every status conflict.

    Raw Compare paths remain bound above this boundary. This function never
    unions feature coverage or infers that one occurrence improves another.
    """
    duplicates = [group for group in groups if len(group["occurrences"]) > 1]
    if duplicates or "compare_document_groups" in result:
        require(result.get("compare_document_groups") == groups, f"{label}: compare_document_groups must bind all selected Compare occurrences", errors)
    resolutions = result.get("compare_identity_resolutions", [])
    require(isinstance(resolutions, list), f"{label}: compare_identity_resolutions must be an array", errors)
    resolutions = resolutions if isinstance(resolutions, list) else []
    require([item.get("doc_id") if isinstance(item, dict) else None for item in resolutions] == [group["doc_id"] for group in duplicates], f"{label}: compare_identity_resolutions must cover each repeated verified document exactly once", errors)
    by_path = {path: (compare, path, digest) for compare, path, digest in compares}
    by_id = {item.get("doc_id"): item for item in resolutions if isinstance(item, dict) and isinstance(item.get("doc_id"), str)}
    resolved = []
    for group in groups:
        occurrences = group["occurrences"]
        if len(occurrences) == 1:
            resolved.append(by_path[occurrences[0]["compare_result_file"]])
            continue
        resolution = by_id.get(group["doc_id"], {})
        require(set(resolution) == {"doc_id", "compare_result_file", "rationale", "conflicts"}, f"{label}: identity resolution fields are invalid", errors)
        chosen_path = resolution.get("compare_result_file")
        paths = [item["compare_result_file"] for item in occurrences]
        require(isinstance(chosen_path, str) and chosen_path in paths, f"{label}: identity resolution must select an occurrence of {group['doc_id']}", errors)
        require(isinstance(resolution.get("rationale"), str) and bool(resolution["rationale"].strip()), f"{label}: identity resolution requires a rationale reviewing all occurrences", errors)
        chosen = by_path.get(chosen_path) if isinstance(chosen_path, str) else None
        if chosen is None:
            continue
        matrices = [{row["feature_id"]: row.get("match_status") for row in by_path[path][0].get("feature_matrix", []) if isinstance(row, dict) and isinstance(row.get("feature_id"), str)} for path in paths]
        chosen_matrix = {row["feature_id"]: row.get("match_status") for row in chosen[0].get("feature_matrix", []) if isinstance(row, dict) and isinstance(row.get("feature_id"), str)}
        conflicts = [feature_id for feature_id in chosen_matrix if len({matrix.get(feature_id) for matrix in matrices}) > 1]
        rows = resolution.get("conflicts")
        require(isinstance(rows, list) and [row.get("feature_id") if isinstance(row, dict) else None for row in rows] == conflicts, f"{label}: identity resolution conflicts must explain every differing feature status", errors)
        for row in rows if isinstance(rows, list) else []:
            require(isinstance(row, dict), f"{label}: identity conflict must be an object", errors)
            if not isinstance(row, dict):
                continue
            require(set(row) == {"feature_id", "selected_match_status", "rationale"}, f"{label}: identity conflict fields are invalid", errors)
            require(row.get("selected_match_status") == chosen_matrix.get(row.get("feature_id")), f"{label}: identity conflict status must bind the chosen entire matrix", errors)
            require(isinstance(row.get("rationale"), str) and bool(row["rationale"].strip()), f"{label}: identity conflict requires an evidence-based rationale", errors)
        # Keep the group's stable logical ID even when equivalent DOI source
        # occurrences had distinct logical NPL IDs. Original IDs remain above.
        resolved.append(({**chosen[0], "doc_id": group["doc_id"]}, chosen[1], chosen[2]))
    return resolved


def validate_judge_result(
    result_path: Path,
    result: dict,
    errors: list[str],
    task_info: dict | None,
    feature: dict | None,
    compares: list[tuple[dict, str, str]],
    *,
    expected_task_key: str | None = None,
    selected_task_info_sha256: str | None = None,
    selected_feature_path: str | None = None,
    selected_feature_sha256: str | None = None,
    expected_history_evidence: list[dict[str, Any]] | None = None,
    eligible_prior_art_doc_ids: set[str] | None = None,
    expected_compare_document_groups: list[dict] | None = None,
) -> None:
    """Validate Judge references and per-claim conclusions without inventing them."""
    require(isinstance(task_info, dict), f"{result_path}: Judge requires selected task_info", errors)
    require(isinstance(feature, dict), f"{result_path}: Judge requires selected Feature", errors)
    if expected_task_key is not None:
        require(result.get("task_key") == expected_task_key, f"{result_path}: Judge task_key mismatch", errors)
    if isinstance(task_info, dict):
        require(result.get("task_id") == task_info.get("publication_number"), f"{result_path}: Judge task_id must use canonical publication identity", errors)
        require(result.get("task_info_file") == "task_info.json", f"{result_path}: Judge must bind task_info.json", errors)
        require(result.get("claims_sha256") == sha256_json(task_info.get("claims")), f"{result_path}: Judge claims_sha256 mismatch", errors)
    require(isinstance(result.get("task_info_sha256"), str) and SHA256_RE.fullmatch(result.get("task_info_sha256", "")) is not None, f"{result_path}: Judge task_info_sha256 must be SHA-256", errors)
    if selected_task_info_sha256 is not None:
        require(result.get("task_info_sha256") == selected_task_info_sha256, f"{result_path}: Judge task_info_sha256 does not bind task_info.json bytes", errors)
    require(result.get("feature_result_file") == selected_feature_path, f"{result_path}: Judge must bind selected Feature path", errors)
    require(result.get("feature_result_sha256") == selected_feature_sha256, f"{result_path}: Judge Feature hash mismatch", errors)
    compare_ids = [compare.get("doc_id") for compare, _path, _sha256 in compares]
    compare_paths = [path for _compare, path, _sha256 in compares]
    require(result.get("compare_result_files") == compare_paths, f"{result_path}: Judge compare_result_files must equal selected validated Compare paths", errors)
    require(result.get("compare_result_sha256s") == [sha256 for _compare, _path, sha256 in compares], f"{result_path}: Judge compare_result_sha256s must bind Compare file bytes", errors)
    if expected_compare_document_groups is not None:
        compares = validate_compare_identity_resolution(result, compares, expected_compare_document_groups, errors, str(result_path))
        compare_ids = [compare.get("doc_id") for compare, _path, _sha256 in compares]
        if eligible_prior_art_doc_ids is not None:
            selected_paths = {path for _compare, path, _digest in compares}
            eligible_prior_art_doc_ids = {
                group["doc_id"] for group in expected_compare_document_groups
                if any(item["compare_result_file"] in selected_paths and item["eligible_prior_art"] for item in group["occurrences"])
            }
    if expected_history_evidence is not None:
        if expected_history_evidence:
            require(
                result.get("historical_evidence") == expected_history_evidence,
                f"{result_path}: Judge historical_evidence must derive from selected Compare history metadata",
                errors,
            )
        elif "historical_evidence" in result:
            require(
                result.get("historical_evidence") == [],
                f"{result_path}: Judge historical_evidence must be empty when selected Compare has no history",
                errors,
            )

    feature_items = feature.get("atomic_features") if isinstance(feature, dict) else []
    feature_ids = [item.get("id") for item in feature_items if isinstance(item, dict)] if isinstance(feature_items, list) else []
    valid_feature_ids = {item for item in feature_ids if isinstance(item, str)}
    require(len(feature_ids) == len(valid_feature_ids), f"{result_path}: selected Feature IDs must be unique", errors)
    claim_sets = feature.get("claim_feature_sets") if isinstance(feature, dict) else []
    necessary_by_claim = {
        item.get("claim_number"): item.get("necessary_feature_ids")
        for item in claim_sets if isinstance(item, dict)
    } if isinstance(claim_sets, list) else {}
    compare_coverage: dict[str, set[str]] = {}
    for compare, _path, _sha256 in compares:
        covered = {
            row.get("feature_id")
            for row in compare.get("feature_matrix", [])
            if isinstance(row, dict)
            and row.get("match_status") in {"full", "equivalent"}
            and isinstance(row.get("feature_id"), str)
        }
        compare_coverage[str(compare.get("doc_id"))] = {item for item in covered if isinstance(item, str)}
    all_compare_ids = [item for item in compare_ids if isinstance(item, str)]
    eligible_ids = set(all_compare_ids) if eligible_prior_art_doc_ids is None else eligible_prior_art_doc_ids
    require(len(all_compare_ids) == len(set(all_compare_ids)), f"{result_path}: selected Compare doc_id values must be unique", errors)
    common_knowledge_id = "COMMON_KNOWLEDGE"
    common_evidence = result.get("common_knowledge_evidence", [])
    common_evidence_ids: set[str] = set()
    common_entries: list[dict] = []
    require(isinstance(common_evidence, list), f"{result_path}: common_knowledge_evidence must be an array", errors)
    seen_common_features: set[str] = set()
    for item in common_evidence if isinstance(common_evidence, list) else []:
        if not isinstance(item, dict):
            errors.append(f"{result_path}: common_knowledge_evidence entry must be an object")
            continue
        feature_id = item.get("feature_id")
        ck_type = item.get("ck_type")
        evidence = item.get("evidence")
        basic_valid = (
            isinstance(feature_id, str)
            and feature_id in valid_feature_ids
            and feature_id not in seen_common_features
            and ck_type in {"obvious", "documented"}
            and isinstance(item.get("reasoning"), str)
            and bool(item["reasoning"].strip())
        )
        require(isinstance(feature_id, str) and feature_id in valid_feature_ids, f"{result_path}: common_knowledge_evidence has invalid feature ID", errors)
        if isinstance(feature_id, str):
            require(feature_id not in seen_common_features, f"{result_path}: common_knowledge_evidence must contain one entry per feature", errors)
            seen_common_features.add(feature_id)
        require(ck_type in {"obvious", "documented"}, f"{result_path}: common_knowledge_evidence ck_type is invalid", errors)
        require(isinstance(item.get("reasoning"), str) and bool(item["reasoning"].strip()), f"{result_path}: common_knowledge_evidence reasoning is required", errors)
        if ck_type == "documented":
            documented_valid = (
                isinstance(evidence, list)
                and 1 <= len(evidence) <= 3
                and all(isinstance(doc_id, str) and bool(doc_id.strip()) for doc_id in evidence)
                and len(evidence) == len(set(evidence))
                and all(doc_id in set(all_compare_ids) for doc_id in evidence)
            )
            require(
                documented_valid,
                f"{result_path}: documented COMMON_KNOWLEDGE evidence must be 1-3 unique selected Compare doc_ids",
                errors,
            )
            if documented_valid:
                require(set(evidence) <= eligible_ids, f"{result_path}: documented COMMON_KNOWLEDGE cannot use an undated or ineligible document", errors)
            basic_valid = basic_valid and documented_valid
        elif ck_type == "obvious":
            obvious_valid = isinstance(evidence, str) and bool(evidence.strip())
            require(obvious_valid, f"{result_path}: obvious COMMON_KNOWLEDGE evidence must name a non-empty textbook or standard source", errors)
            basic_valid = basic_valid and obvious_valid
        else:
            basic_valid = False
        if basic_valid and isinstance(feature_id, str):
            common_evidence_ids.add(feature_id)
            common_entries.append(item)
    claim_results = result.get("claim_results")
    require(isinstance(claim_results, list) and isinstance(task_info, dict) and len(claim_results) == len(task_info.get("claims", [])), f"{result_path}: claim_results must cover every claim exactly once", errors)
    actual_claim_numbers = [item.get("claim_number") for item in claim_results if isinstance(item, dict)] if isinstance(claim_results, list) else []
    expected_claim_numbers = [claim.get("claim_number") for claim in task_info.get("claims", []) if isinstance(claim, dict)] if isinstance(task_info, dict) else []
    require(actual_claim_numbers == expected_claim_numbers, f"{result_path}: claim_results claim numbers must be ordered and complete", errors)
    derived_results: list[dict] = []
    for claim_result, claim_number in zip(claim_results if isinstance(claim_results, list) else [], expected_claim_numbers):
        if not isinstance(claim_result, dict):
            errors.append(f"{result_path}: claim_result must be an object")
            continue
        require(set(claim_result) <= {"claim_number", "claims_allowable", "rejection_type", "missing_features", "compare_doc_ids", "combination_analysis"}, f"{result_path}: claim_result contains unsupported fields", errors)
        necessary = necessary_by_claim.get(claim_number)
        require(isinstance(necessary, list), f"{result_path}: missing necessary_feature_ids for claim {claim_number}", errors)
        if not isinstance(necessary, list):
            necessary = []
        else:
            require(all(isinstance(item, str) for item in necessary), f"{result_path}: claim {claim_number} necessary_feature_ids must contain strings", errors)
            necessary = [item for item in necessary if isinstance(item, str)]
        refs = _valid_id_list(claim_result.get("compare_doc_ids"), set(all_compare_ids), f"{result_path}: claim {claim_number} compare_doc_ids", errors)
        require(set(refs) <= eligible_ids, f"{result_path}: claim {claim_number} cannot adopt an undated or ineligible document as prior art", errors)
        rejection_type = claim_result.get("rejection_type")
        require(rejection_type in JUDGE_REJECTION_TYPES, f"{result_path}: claim {claim_number} rejection_type is invalid", errors)
        covered = set().union(*(compare_coverage.get(doc_id, set()) for doc_id in refs)) if refs else set()
        missing: list[str]
        if rejection_type == "no_prior_art":
            require(not refs, f"{result_path}: no_prior_art claim {claim_number} cannot adopt Compare documents", errors)
            missing = list(necessary)
        elif rejection_type == "novelty":
            require(len(refs) == 1, f"{result_path}: novelty claim {claim_number} must adopt exactly one Compare", errors)
            require(bool(refs) and set(necessary) <= compare_coverage.get(refs[0], set()), f"{result_path}: novelty claim {claim_number} needs one Compare covering all necessary F", errors)
            missing = []
        elif rejection_type == "inventive_step":
            analysis = claim_result.get("combination_analysis")
            require(isinstance(analysis, dict), f"{result_path}: inventive_step claim {claim_number} needs combination_analysis", errors)
            if not isinstance(analysis, dict):
                analysis = {}
            d1 = analysis.get("d1_doc_id")
            d1_coverage = compare_coverage.get(d1, set()) if isinstance(d1, str) else set()
            secondary_ids = analysis.get("secondary_doc_ids")
            d1_missing = analysis.get("d1_missing_features")
            coverage_rows = analysis.get("secondary_feature_coverage")
            hint = analysis.get("motivation_hint")
            require(d1 in refs, f"{result_path}: claim {claim_number} D1 must be an adopted Compare", errors)
            require(isinstance(secondary_ids, list) and secondary_ids, f"{result_path}: claim {claim_number} needs a secondary document or COMMON_KNOWLEDGE", errors)
            require(isinstance(d1_missing, list), f"{result_path}: claim {claim_number} d1_missing_features must be an array", errors)
            require(isinstance(coverage_rows, list), f"{result_path}: claim {claim_number} secondary_feature_coverage must be an array", errors)
            require(isinstance(hint, dict), f"{result_path}: claim {claim_number} needs motivation_hint evidence", errors)
            if not isinstance(secondary_ids, list):
                secondary_ids = []
            if not isinstance(coverage_rows, list):
                coverage_rows = []
            if not isinstance(d1_missing, list):
                d1_missing = []
            secondary_strings = [item for item in secondary_ids if isinstance(item, str)]
            require(
                len(secondary_strings) == len(secondary_ids)
                and len(secondary_strings) == len(set(secondary_strings))
                and all(item in set(all_compare_ids) | {common_knowledge_id} for item in secondary_strings),
                f"{result_path}: claim {claim_number} secondary_doc_ids are invalid or duplicated",
                errors,
            )
            require(
                d1_missing == [item for item in necessary if item not in d1_coverage],
                f"{result_path}: claim {claim_number} d1_missing_features must derive from D1 matrix",
                errors,
            )
            secondary_compare_ids = [item for item in secondary_ids if item != common_knowledge_id]
            require(
                all(isinstance(item, str) and item in refs and item != d1 for item in secondary_compare_ids),
                f"{result_path}: claim {claim_number} secondary Compare IDs are invalid",
                errors,
            )
            require(common_knowledge_id not in secondary_ids or bool(common_evidence_ids), f"{result_path}: COMMON_KNOWLEDGE requires validated evidence entries", errors)
            expected_rows = []
            row_ids: list[str] = []
            for row in coverage_rows if isinstance(coverage_rows, list) else []:
                if not isinstance(row, dict):
                    errors.append(f"{result_path}: claim {claim_number} secondary_feature_coverage row must be an object")
                    continue
                doc_id = row.get("doc_id")
                feature_list = row.get("feature_ids")
                require(doc_id in secondary_ids, f"{result_path}: claim {claim_number} secondary coverage doc_id is not adopted", errors)
                if doc_id == common_knowledge_id:
                    expected_features = [item for item in necessary if item in common_evidence_ids]
                elif not isinstance(doc_id, str):
                    expected_features = []
                else:
                    expected_features = [item for item in necessary if item in compare_coverage.get(doc_id, set())]
                necessary_ids = {item for item in necessary if isinstance(item, str)}
                values = _valid_id_list(feature_list, necessary_ids, f"{result_path}: claim {claim_number} secondary coverage {doc_id!r}.feature_ids", errors)
                require(values == expected_features, f"{result_path}: claim {claim_number} secondary coverage is not bound to evidence", errors)
                expected_rows.append({"doc_id": doc_id, "feature_ids": expected_features})
                if isinstance(doc_id, str):
                    row_ids.append(doc_id)
            require(row_ids == secondary_ids, f"{result_path}: claim {claim_number} secondary coverage must list each adopted secondary source once", errors)
            combined = set(d1_coverage)
            combined.update(feature_id for row in expected_rows for feature_id in row["feature_ids"])
            missing = [feature_id for feature_id in necessary if feature_id not in combined]
            require(not missing, f"{result_path}: inventive_step claim {claim_number} has an uncovered necessary F", errors)
            if isinstance(hint, dict):
                evidence = hint.get("evidence")
                require(isinstance(evidence, list) and evidence, f"{result_path}: claim {claim_number} motivation_hint.evidence is required", errors)
                for item in evidence if isinstance(evidence, list) else []:
                    require(isinstance(item, dict), f"{result_path}: claim {claim_number} motivation evidence must be an object", errors)
                    if isinstance(item, dict):
                        require(item.get("source_id") in set(refs) | {common_knowledge_id}, f"{result_path}: claim {claim_number} motivation evidence source is not adopted", errors)
                        require(isinstance(item.get("location"), str) and bool(item["location"].strip()), f"{result_path}: claim {claim_number} motivation evidence location is required", errors)
                        if item.get("source_id") == common_knowledge_id:
                            require(item.get("feature_id") in common_evidence_ids, f"{result_path}: claim {claim_number} COMMON_KNOWLEDGE motivation must name a validated common feature", errors)
                require(isinstance(hint.get("conclusion"), str) and bool(hint["conclusion"].strip()), f"{result_path}: claim {claim_number} motivation_hint.conclusion is required", errors)
        else:
            missing = [feature_id for feature_id in necessary if feature_id not in covered]
            require(bool(missing), f"{result_path}: none claim {claim_number} must retain an uncovered necessary F", errors)
        derived = {
            "claim_number": claim_number,
            "claims_allowable": rejection_type in {"no_prior_art", "none"},
            "rejection_type": rejection_type,
            "missing_features": missing,
        }
        derived["compare_doc_ids"] = refs
        if rejection_type == "inventive_step":
            derived["combination_analysis"] = claim_result.get("combination_analysis")
        require(claim_result == derived, f"{result_path}: claim {claim_number} conclusion is not derived from validated Compare coverage", errors)
        derived_results.append(derived)

    adopted_compare_ids = {
        doc_id
        for claim_result in derived_results
        for doc_id in claim_result["compare_doc_ids"]
    }
    valid_common_evidence_ids: set[str] = set()
    for item in common_entries:
        feature_id = item["feature_id"]
        if item["ck_type"] == "documented":
            independent = all(doc_id not in adopted_compare_ids for doc_id in item["evidence"])
            require(
                independent,
                f"{result_path}: documented COMMON_KNOWLEDGE evidence cannot reuse a Compare adopted by this Judge",
                errors,
            )
            if independent:
                valid_common_evidence_ids.add(feature_id)
        else:
            valid_common_evidence_ids.add(feature_id)
    for claim_result in derived_results:
        analysis = claim_result.get("combination_analysis")
        if not isinstance(analysis, dict):
            continue
        for row in analysis.get("secondary_feature_coverage", []):
            if isinstance(row, dict) and row.get("doc_id") == common_knowledge_id:
                values = row.get("feature_ids")
                require(
                    isinstance(values, list) and all(item in valid_common_evidence_ids for item in values),
                    f"{result_path}: COMMON_KNOWLEDGE coverage must use independently validated feature evidence",
                    errors,
                )
        hint = analysis.get("motivation_hint")
        if isinstance(hint, dict):
            for item in hint.get("evidence", []) if isinstance(hint.get("evidence"), list) else []:
                if isinstance(item, dict) and item.get("source_id") == common_knowledge_id:
                    require(
                        item.get("feature_id") in valid_common_evidence_ids,
                        f"{result_path}: COMMON_KNOWLEDGE motivation must bind independently validated feature evidence",
                        errors,
                    )

    global_missing: list[str] = []
    for claim_result in derived_results:
        for feature_id in claim_result["missing_features"]:
            if feature_id not in global_missing:
                global_missing.append(feature_id)
    types = [item["rejection_type"] for item in derived_results]
    if not types or all(item == "no_prior_art" for item in types):
        global_type = "no_prior_art"
    elif "novelty" in types:
        global_type = "novelty"
    elif "inventive_step" in types:
        global_type = "inventive_step"
    else:
        global_type = "none"
    expected_global = {
        "claims_allowable": all(item["claims_allowable"] for item in derived_results),
        "rejection_type": global_type,
        "missing_features": global_missing,
    }
    is_provisional = result.get("legal_conclusion_ready") is False and result.get("conclusion_status") in {"provisional", "indeterminate", "insufficient_coverage"}
    if is_provisional:
        require(result.get("claims_allowable") is None, f"{result_path}: provisional global claims_allowable must be null", errors)
        require(result.get("rejection_type") in {None, "none"}, f"{result_path}: provisional global rejection_type must be null or none", errors)
        require(result.get("missing_features") == expected_global["missing_features"], f"{result_path}: global missing_features must derive from claim_results", errors)
    else:
        require(result.get("claims_allowable") == expected_global["claims_allowable"], f"{result_path}: global claims_allowable must derive from claim_results", errors)
        require(result.get("rejection_type") == expected_global["rejection_type"], f"{result_path}: global rejection_type must derive from claim_results", errors)
        require(result.get("missing_features") == expected_global["missing_features"], f"{result_path}: global missing_features must derive from claim_results", errors)
    closest = result.get("closest_prior_art_id")
    if global_type == "no_prior_art":
        require(closest is None, f"{result_path}: no_prior_art cannot name a closest prior art", errors)
    elif global_type in {"novelty", "inventive_step"}:
        require(closest in all_compare_ids, f"{result_path}: closest_prior_art_id must reference a selected validated Compare", errors)
        require(closest in eligible_ids, f"{result_path}: closest_prior_art_id must be temporally eligible prior art", errors)
    secondary = _valid_id_list(result.get("secondary_prior_art_ids"), set(all_compare_ids) | {common_knowledge_id}, f"{result_path}: secondary_prior_art_ids", errors)
    require(set(secondary) - {common_knowledge_id} <= eligible_ids, f"{result_path}: secondary_prior_art_ids contain an undated or ineligible document", errors)
    require(closest not in secondary, f"{result_path}: closest_prior_art_id cannot also be secondary", errors)
    if global_type == "no_prior_art":
        require(not secondary, f"{result_path}: no_prior_art cannot name secondary prior art", errors)
    else:
        require(
            set(secondary) <= adopted_compare_ids | {common_knowledge_id},
            f"{result_path}: secondary_prior_art_ids must be adopted by claim_results",
            errors,
        )
        if global_type in {"novelty", "inventive_step"}:
            require(closest in adopted_compare_ids, f"{result_path}: closest_prior_art_id must be adopted by a claim_result", errors)


def _selected_attempt_result(
    task_dir: Path,
    state: dict,
    agent: str,
    errors: list[str],
    *,
    multiple: bool = False,
) -> list[tuple[str, dict, Path]]:
    results: list[tuple[str, dict, Path]] = []
    tasks = state.get("tasks")
    for task_key, task in tasks.items() if isinstance(tasks, dict) else []:
        if not isinstance(task_key, str) or not isinstance(task, dict) or task.get("agent") != agent:
            continue
        if task.get("reply_round_id") is not None or task_key.startswith("reply-"):
            continue
        selected = task.get("selected_attempt")
        attempts = task.get("attempts")
        if not isinstance(selected, str) or not isinstance(attempts, list):
            continue
        matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected]
        require(len(matches) == 1, f"{task_dir / 'workflow_state.json'}: {task_key!r} selected attempt must be unique", errors)
        if len(matches) != 1:
            continue
        output = resolve_under(task_dir, matches[0].get("output_file"), f"{task_dir / 'workflow_state.json'}: {task_key!r} selected output", errors)
        if output is None:
            continue
        result = load_json(output, errors)
        if result is not None:
            results.append((task_key, result, output))
    if not multiple and len(results) > 1:
        errors.append(f"{task_dir / 'workflow_state.json'}: multiple selected root {agent} results")
    return results


def validate_superseded_feature_attempt(
    task_dir: Path,
    state_path: Path,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    result_path: Path | None,
    errors: list[str],
) -> None:
    """Audit a historical Feature without rebinding it to current claims.

    A superseded Feature may legitimately describe an older claims basis, so
    it must not be sent through ``validate_feature_result`` with the current
    ``task_info.json``.  Its immutable filesystem and content bindings still
    need a full audit: the result stays in its registered attempt directory,
    carries the registered hash, and (for root Feature results) has the
    content-addressed selection snapshot that preserves the old bytes.
    """

    label = f"{state_path}: superseded Feature {task_key!r}/{attempt_id}"
    output_file = attempt.get("output_file")
    try:
        secure_attempt_dir, secure_output = SECURITY.validate_root_selected_attempt(
            task_dir,
            task_key,
            attempt_id,
            attempt.get("attempt_dir"),
            output_file,
            label=label,
        )
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: immutable result path is unsafe: {exc}")
        return

    if result_path is not None:
        require(
            result_path == secure_output,
            f"{label}: output_file does not resolve to the registered attempt result",
            errors,
        )
    require(
        secure_attempt_dir.is_dir(),
        f"{label}: attempt_dir is missing or not a directory",
        errors,
    )

    result_hash = attempt.get("result_sha256")
    require(
        isinstance(result_hash, str) and SHA256_RE.fullmatch(result_hash) is not None,
        f"{label}: result_sha256 must be a SHA-256",
        errors,
    )
    try:
        result_snapshot = SECURITY.read_relative(task_dir, output_file, f"{label} result")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: result is not safely readable: {exc}")
        return
    if isinstance(result_hash, str) and SHA256_RE.fullmatch(result_hash) is not None:
        require(
            result_snapshot.digest == result_hash,
            f"{label}: result_sha256 mismatch",
            errors,
        )
    try:
        payload = SECURITY.parse_json(result_snapshot, f"{label} result")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: result JSON is invalid: {exc}")
    else:
        require(payload.get("task_key") == task_key, f"{label}: task_key mismatch", errors)
        require(payload.get("attempt_id") == attempt_id, f"{label}: attempt_id mismatch", errors)

    snapshot_file = attempt.get("result_snapshot_file")
    expected_snapshot = (
        f".reply-snapshots/{result_hash}.json"
        if isinstance(result_hash, str) and SHA256_RE.fullmatch(result_hash) is not None
        else None
    )
    require(
        isinstance(snapshot_file, str) and expected_snapshot is not None and snapshot_file == expected_snapshot,
        f"{label}: result_snapshot_file must be the content-addressed result snapshot",
        errors,
    )
    if not isinstance(snapshot_file, str) or expected_snapshot is None or snapshot_file != expected_snapshot:
        return
    try:
        snapshot = SECURITY.read_relative(task_dir, snapshot_file, f"{label} snapshot")
    except SECURITY.SecurityError as exc:
        errors.append(f"{label}: result snapshot is unsafe: {exc}")
        return
    require(snapshot.digest == result_hash, f"{label}: result snapshot hash mismatch", errors)
    require(snapshot.data == result_snapshot.data, f"{label}: result snapshot bytes differ from result", errors)


def _selected_fetch_fulltext(
    task_dir: Path,
    state: dict,
    fetch_task_key: object,
    errors: list[str],
    *,
    include_history: bool = False,
) -> tuple[dict, Path, str, str, str, Path] | tuple[dict, Path, str, str, str, Path, dict | None] | None:
    state_path = task_dir / "workflow_state.json"
    tasks = state.get("tasks")
    task = tasks.get(fetch_task_key) if isinstance(tasks, dict) and isinstance(fetch_task_key, str) else None
    require(isinstance(fetch_task_key, str), f"{state_path}: Compare source_fetch_task_key is required", errors)
    require(isinstance(task, dict) and task.get("agent") == "fetch", f"{state_path}: Compare source_fetch_task_key must select a Fetch task", errors)
    if not isinstance(task, dict):
        return None
    selected = task.get("selected_attempt")
    attempts = task.get("attempts")
    matches = [item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected] if isinstance(attempts, list) else []
    require(isinstance(selected, str) and len(matches) == 1, f"{state_path}: selected Fetch attempt for {fetch_task_key!r} is invalid", errors)
    if len(matches) != 1:
        return None
    attempt = matches[0]
    result_path = resolve_under(task_dir, attempt.get("output_file"), f"{state_path}: selected Fetch result", errors)
    if result_path is None:
        return None
    fetched = load_json(result_path, errors)
    if fetched is None:
        return None
    require(fetched.get("status") == "success", f"{result_path}: Compare source Fetch must be successful", errors)
    fulltext_file = fetched.get("file_path")
    fulltext = resolve_under(task_dir, fulltext_file, f"{result_path}: selected Fetch fulltext", errors)
    require(isinstance(fulltext_file, str) and fulltext is not None and fulltext.is_file(), f"{result_path}: selected Fetch fulltext is missing", errors)
    if not isinstance(fulltext_file, str) or fulltext is None or not fulltext.is_file():
        return None
    doc_id = fetched.get("doc_id")
    require(isinstance(doc_id, str) and doc_id, f"{result_path}: selected Fetch doc_id is required", errors)
    if not isinstance(doc_id, str) or not doc_id:
        return None
    # A WebSearch candidate enters the legal comparison chain only through a
    # state-bound exact external_document Fetch.  Keep the historical
    # external_document path unchanged when it has no Web binding.
    if fetched.get("mode") == "external_document" and "web_search_binding" in fetched:
        before = len(errors)
        WEB_FALLBACK.validate_web_bound_fetch(
            task_dir,
            state,
            result_path,
            str(fetch_task_key),
            fetched,
            errors,
        )
        if len(errors) != before:
            return None
    history_metadata: dict | None = None
    strict_history_dispatch = (
        fetched.get("mode") == "external_document"
        and attempt.get("history_dispatch_version") == WEB_HISTORY.HISTORY_DISPATCH_VERSION
    )
    if fetched.get("mode") == "external_document" and (WEB_HISTORY.history_enabled(fetched) or strict_history_dispatch):
        selected_attempt_dir = resolve_under(
            task_dir,
            attempt.get("attempt_dir"),
            f"{state_path}: selected Fetch attempt directory",
            errors,
        )
        if selected_attempt_dir is None:
            return None
        before = len(errors)
        history_projection: dict[str, Any] | None = None
        if strict_history_dispatch:
            history_projection = WEB_HISTORY.validate_history_dispatch(
                task_dir,
                state,
                task,
                attempt,
                result=fetched,
                errors=errors,
            )
            if isinstance(history_projection, dict) and isinstance(state.get("prior_art_cutoff_date"), str):
                history_projection = WEB_HISTORY.derive_post_fetch_history_dispatch(
                    history_projection,
                    fetched,
                    prior_art_cutoff_date=state["prior_art_cutoff_date"],
                    label=f"{result_path}: postFetch",
                    errors=errors,
                )
        expected_query = history_projection.get("historical_query") if isinstance(history_projection, dict) else None
        trigger = history_projection.get("historical_trigger") if isinstance(history_projection, dict) else None
        high_only = (
            strict_history_dispatch
            and isinstance(trigger, Mapping)
            and trigger.get("high_relevance") is True
            and trigger.get("page_claim_before_cutoff") is not True
        )
        if strict_history_dispatch or WEB_HISTORY.history_enabled(fetched):
            WEB_HISTORY.validate_history_fetch(
                task_dir,
                selected_attempt_dir,
                result_path,
                fetched,
                state,
                attempt=attempt,
                expected_query=expected_query if isinstance(expected_query, Mapping) else None,
                require_receipt=isinstance(expected_query, Mapping),
                require_selected=high_only and fetched.get("status") == "success",
                errors=errors,
            )
        if WEB_HISTORY.history_enabled(fetched):
            history_metadata = WEB_HISTORY.history_downstream_metadata(
                task_dir,
                selected_attempt_dir,
                result_path,
                fetched,
                state,
                attempt=attempt,
                errors=errors,
            )
        if len(errors) != before:
            return None
    base = fetched, result_path, fulltext_file, sha256_file(fulltext), doc_id, fulltext
    return (*base, history_metadata) if include_history else base


def _compare_source_expectations(
    task_dir: Path,
    state: dict,
    fetched: dict,
    errors: list[str],
    compare_attempt: dict | None = None,
) -> dict | None:
    if fetched.get("mode") == "candidate_document":
        source = fetched.get("source")
        if not isinstance(source, Mapping) or source.get("provenance") not in {"user", "material_citation", "retrieval"}:
            errors.append(f"{task_dir / 'workflow_state.json'}: v7 Compare source provenance is invalid")
            return None
        purpose = fetched.get("purpose")
        if purpose not in {"document_review", "novelty_search", "gap_search", "common_knowledge_evidence"}:
            errors.append(f"{task_dir / 'workflow_state.json'}: v7 Compare source purpose is invalid")
            return None
        return {
            "source_round_id": source.get("source_round_id"),
            "search_goal": None if purpose == "document_review" else purpose,
            "d_result_file": None,
            "h_result_file": None,
            "doc_type": fetched.get("doc_type"),
            "external_doc_id": None,
            "source": dict(source),
            "purpose": purpose,
        }
    if fetched.get("mode") == "external_document" and isinstance(fetched.get("web_search_binding"), Mapping):
        binding = fetched["web_search_binding"]
        bound_file = binding.get("result_file")
        bound_path = resolve_under(
            task_dir,
            bound_file,
            f"{task_dir / 'workflow_state.json'}: WebSearch source result",
            errors,
        )
        web_result = load_json(bound_path, errors) if bound_path is not None and bound_path.is_file() else None
        require(isinstance(web_result, dict), f"{task_dir / 'workflow_state.json'}: WebSearch Compare source result is missing", errors)
        if not isinstance(web_result, dict):
            return None
        require(web_result.get("source") == "web", f"{bound_path}: WebSearch Compare source must have source=web", errors)
        require(web_result.get("provider_status") == "success" and web_result.get("outcome") == "accepted", f"{bound_path}: WebSearch Compare source must be accepted", errors)
        require(web_result.get("round_id") == binding.get("round_id"), f"{bound_path}: WebSearch Compare round binding mismatch", errors)
        require(web_result.get("task_key") and web_result.get("attempt_id"), f"{bound_path}: WebSearch Compare source identity is incomplete", errors)
        return {
            "source_round_id": web_result.get("round_id"),
            "search_goal": web_result.get("search_goal"),
            "d_result_file": bound_file,
            "h_result_file": None,
            "doc_type": "external_document",
            "external_doc_id": fetched.get("external_doc_id"),
        }
    if fetched.get("mode") == "comparative_docs":
        legacy_direct = (
            isinstance(compare_attempt, dict)
            and compare_attempt.get("contract_version") == 7
            and fetched.get("search_goal") == "user_provided"
            and fetched.get("source_round_id") in {None, "user_provided"}
            and fetched.get("input_origin") in {"user_publication_id", "user_local_pdf"}
            and fetched.get("d_result_file") is None
        )
        return {
            "source_round_id": None if legacy_direct else fetched.get("source_round_id"),
            "search_goal": None if legacy_direct else fetched.get("search_goal"),
            "d_result_file": fetched.get("d_result_file"),
            "h_result_file": None,
            "doc_type": "patent",
            "external_doc_id": None,
            **({"source": {"provenance": "user", "source_material_id": None, "source_candidate_id": compare_attempt.get("candidate_id"), "source_round_id": None}, "purpose": "document_review"} if legacy_direct else {}),
        }
    if fetched.get("mode") != "paper_doi":
        errors.append(f"{task_dir / 'workflow_state.json'}: Compare selected Fetch mode is invalid")
        return None

    doc_id, external_doc_id = fetched.get("doc_id"), fetched.get("external_doc_id")
    matches: list[tuple[dict, Path, dict]] = []
    for _task_key, pscreen, path in _selected_attempt_result(task_dir, state, "pscreen", errors, multiple=True):
        for field in ("need_fulltext", "optional_fulltext"):
            for item in pscreen.get(field, []) if isinstance(pscreen.get(field), list) else []:
                if (
                    isinstance(item, dict)
                    and item.get("doc_id") == doc_id
                    and item.get("external_doc_id") == external_doc_id
                ):
                    matches.append((pscreen, path, item))
    require(len(matches) == 1, f"{task_dir / 'workflow_state.json'}: paper Compare must bind exactly one selected pscreen candidate", errors)
    if len(matches) != 1:
        return None
    pscreen, path, item = matches[0]
    require(item.get("source_round_id") == pscreen.get("round_id"), f"{path}: paper candidate source_round_id mismatch", errors)
    return {
        "source_round_id": item.get("source_round_id"),
        "search_goal": pscreen.get("paper_search_goal"),
        "d_result_file": None,
        "h_result_file": str(path.relative_to(task_dir)),
        "doc_type": "scholar_paper",
        "external_doc_id": external_doc_id,
    }


def _validate_root_compare_namespace(
    task_key: str,
    attempt_id: str,
    attempt: dict,
    fetched: dict,
    errors: list[str],
    label: str,
) -> str | None:
    doc_id = fetched.get("doc_id")
    if not isinstance(doc_id, str) or not doc_id:
        errors.append(f"{label}: selected Fetch doc_id is invalid")
        return None
    if attempt.get("contract_version") == 7:
        candidate_id = attempt.get("candidate_id")
        if not isinstance(candidate_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", candidate_id) is None:
            errors.append(f"{label}: v7 Compare candidate_id is invalid")
            return None
        expected_task_key = f"compare_candidate_{candidate_id}"
        expected_dir = f"attempts/{expected_task_key.replace(':', '_')}/{attempt_id}"
        expected_output = f"{expected_dir}/result.json"
        require(task_key == expected_task_key, f"{label}: v7 Compare task_key candidate namespace mismatch", errors)
        require(attempt.get("attempt_dir") == expected_dir, f"{label}: v7 Compare attempt_dir candidate namespace mismatch", errors)
        require(attempt.get("output_file") == expected_output, f"{label}: v7 Compare output_file candidate namespace mismatch", errors)
        return expected_output
    if fetched.get("mode") == "paper_doi":
        external_doc_id = fetched.get("external_doc_id")
        expected_task_key = f"compare_NPL_{external_doc_id}"
        require(
            isinstance(external_doc_id, str) and bool(external_doc_id)
            and doc_id == f"NPL:{external_doc_id}",
            f"{label}: paper Compare document namespace mismatch",
            errors,
        )
    elif fetched.get("mode") == "comparative_docs":
        expected_task_key = f"compare_{doc_id}"
        require(not doc_id.startswith("NPL:"), f"{label}: patent Compare cannot use NPL namespace", errors)
    elif fetched.get("mode") == "external_document" and isinstance(fetched.get("web_search_binding"), Mapping):
        external_doc_id = fetched.get("external_doc_id")
        expected_task_key = f"compare_NPL_{external_doc_id}"
        require(
            isinstance(external_doc_id, str)
            and WEB_FALLBACK.WEB_EXTERNAL_DOC_ID_RE.fullmatch(external_doc_id) is not None
            and doc_id == f"NPL:{external_doc_id}",
            f"{label}: WebSearch Compare document namespace mismatch",
            errors,
        )
    else:
        errors.append(f"{label}: selected Fetch mode is invalid")
        return None
    try:
        doc_id_fs = REPLY_VALIDATOR.recheck_task_key_fs(doc_id)
    except (TypeError, ValueError) as exc:
        errors.append(f"{label}: invalid Compare doc_id filesystem mapping: {exc}")
        return None
    if fetched.get("mode") == "external_document" and isinstance(fetched.get("web_search_binding"), Mapping):
        # Web slugs are already restricted to a lowercase filesystem-safe
        # token, so the Web-bound root namespace is stable without embedding
        # the colon from the logical NPL doc_id in a path.
        expected_dir = f"attempts/{expected_task_key}/{attempt_id}"
    else:
        expected_dir = f"attempts/compare_{doc_id_fs}/{attempt_id}"
    expected_output = f"{expected_dir}/result.json"
    require(task_key == expected_task_key, f"{label}: Compare task_key document namespace mismatch", errors)
    require(attempt.get("attempt_dir") == expected_dir, f"{label}: Compare attempt_dir document namespace mismatch", errors)
    require(attempt.get("output_file") == expected_output, f"{label}: Compare output_file document namespace mismatch", errors)
    return expected_output


def validate_selected_compare_chain(
    task_dir: Path,
    state: dict,
    task_info: dict,
    errors: list[str],
) -> tuple[dict, Path, str, list[tuple[dict, str, str]]] | None:
    feature_results = _selected_attempt_result(task_dir, state, "feature", errors)
    if len(feature_results) != 1:
        return None
    _feature_key, feature, feature_path = feature_results[0]
    require(
        feature.get("retrieval_contract_version") == 3 and feature.get("feature_scope") == "claim_only",
        f"{feature_path}: selected Feature for Compare/Judge must be v3 claim_only",
        errors,
    )
    if feature.get("retrieval_contract_version") != 3 or feature.get("feature_scope") != "claim_only":
        return None
    feature_hash = sha256_file(feature_path)
    task_info_hash = sha256_file(task_dir / "task_info.json")
    compare_results = _selected_attempt_result(task_dir, state, "compare", errors, multiple=True)
    compare_records: list[tuple[dict, str, str]] = []
    for compare_key, compare, compare_path in compare_results:
        before = len(errors)
        compare_task = state.get("tasks", {}).get(compare_key) if isinstance(state.get("tasks"), dict) else None
        fetch_binding = _selected_fetch_fulltext(
            task_dir,
            state,
            compare_task.get("source_fetch_task_key") if isinstance(compare_task, dict) else None,
            errors,
            include_history=True,
        )
        fetched, _fetch_path, expected_fulltext_file, expected_fulltext_hash, expected_doc_id, expected_fulltext_path = (
            fetch_binding[:6] if fetch_binding is not None else (None, None, None, None, None, None)
        )
        selected_fetch_attempt = None
        if isinstance(fetched, dict):
            fetched_task = state.get("tasks", {}).get(fetched.get("task_key")) if isinstance(state.get("tasks"), dict) else None
            if isinstance(fetched_task, dict) and isinstance(fetched_task.get("attempts"), list):
                selected_fetch_attempt = next(
                    (
                        item for item in fetched_task["attempts"]
                        if isinstance(item, dict) and item.get("attempt_id") == fetched.get("attempt_id")
                    ),
                    None,
                )
        expected_history_metadata = (
            fetch_binding[6]
            if fetch_binding is not None
            and len(fetch_binding) > 6
            and isinstance(selected_fetch_attempt, dict)
            and selected_fetch_attempt.get("history_dispatch_version") == WEB_HISTORY.HISTORY_DISPATCH_VERSION
            else None
        )
        attempt = None
        if isinstance(compare_task, dict) and isinstance(compare_task.get("attempts"), list):
            attempt = next(
                (item for item in compare_task["attempts"] if isinstance(item, dict) and item.get("attempt_id") == compare.get("attempt_id")),
                None,
            )
        expected_output = _validate_root_compare_namespace(
            compare_key,
            compare.get("attempt_id"),
            attempt if isinstance(attempt, dict) else {},
            fetched if isinstance(fetched, dict) else {},
            errors,
            str(compare_path),
        ) if isinstance(compare.get("attempt_id"), str) else None
        source = _compare_source_expectations(task_dir, state, fetched, errors, attempt if isinstance(attempt, dict) else None) if isinstance(fetched, dict) else None
        validate_compare_result(
            compare_path,
            compare,
            errors,
            task_info,
            feature,
            expected_task_key=compare_key,
            selected_task_info_sha256=task_info_hash,
            selected_feature_path=str(feature_path.relative_to(task_dir)),
            selected_feature_sha256=feature_hash,
            selected_fulltext_file=expected_fulltext_file,
            selected_fulltext_sha256=expected_fulltext_hash,
            selected_doc_id=expected_doc_id,
            selected_fulltext_path=expected_fulltext_path,
            expected_output_file=expected_output,
            expected_source_round_id=source.get("source_round_id") if isinstance(source, dict) else None,
            expected_search_goal=source.get("search_goal") if isinstance(source, dict) else None,
            expected_d_result_file=source.get("d_result_file") if isinstance(source, dict) else None,
            expected_h_result_file=source.get("h_result_file") if isinstance(source, dict) else None,
            expected_doc_type=source.get("doc_type") if isinstance(source, dict) else None,
            expected_external_doc_id=source.get("external_doc_id") if isinstance(source, dict) else None,
            expected_source=source.get("source") if isinstance(source, dict) else None,
            expected_purpose=source.get("purpose") if isinstance(source, dict) else None,
            expected_history_metadata=expected_history_metadata,
        )
        if len(errors) == before:
            compare_records.append((compare, str(compare_path.relative_to(task_dir)), sha256_file(compare_path)))
    return feature, feature_path, feature_hash, compare_records


def _v7_eligible_prior_art_doc_ids(
    task_dir: Path,
    state: dict,
    task_info: dict,
    compares: list[tuple[dict, str, str]],
    errors: list[str],
) -> set[str]:
    """Separate readable Compare inputs from documents eligible for legal use."""
    cutoff = task_info.get("prior_art_cutoff_date")
    eligible: set[str] = set()
    tasks = state.get("tasks")
    for compare, _path, _hash in compares:
        doc_id = compare.get("doc_id")
        if not isinstance(doc_id, str):
            continue
        compare_task = tasks.get(compare.get("task_key")) if isinstance(tasks, dict) else None
        fetch_key = compare_task.get("source_fetch_task_key") if isinstance(compare_task, dict) else None
        fetch_task = tasks.get(fetch_key) if isinstance(tasks, dict) and isinstance(fetch_key, str) else None
        attempts = fetch_task.get("attempts") if isinstance(fetch_task, dict) else None
        selected_id = fetch_task.get("selected_attempt") if isinstance(fetch_task, dict) else None
        fetch_attempt = next(
            (item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == selected_id),
            None,
        ) if isinstance(attempts, list) else None
        if not isinstance(fetch_attempt, dict):
            continue
        result_file = resolve_under(task_dir, fetch_attempt.get("output_file"), "selected Fetch temporal source", errors)
        fetched = load_json(result_file, errors) if result_file is not None else None
        if not isinstance(fetched, dict):
            continue
        if fetch_attempt.get("contract_version") == 7:
            if result_file is None or fetch_attempt.get("result_sha256") != sha256_file(result_file):
                errors.append(f"{task_dir / 'workflow_state.json'}: v7 selected Fetch result hash changed before Judge")
                continue
        if fetched.get("mode") != "candidate_document":
            eligible.add(doc_id)
            continue
        identity = fetched.get("identity_check")
        date = fetched.get("publication_date")
        if (
            not isinstance(identity, dict) or identity.get("status") != "verified"
            or fetched.get("publication_date_status") != "verified"
            or not _v3_date(date) or not _v3_date(cutoff) or date >= cutoff
            or (fetched.get("doc_type") == "external" and not isinstance(fetched.get("archive_evidence"), dict))
        ):
            continue
        eligible.add(doc_id)
    return eligible


def validate_selected_judge_chain(
    task_dir: Path,
    state: dict,
    task_info: dict,
    errors: list[str],
) -> None:
    judge_results = _selected_attempt_result(task_dir, state, "judge", errors)
    compare_results = _selected_attempt_result(task_dir, state, "compare", errors, multiple=True)
    feature_results = _selected_attempt_result(task_dir, state, "feature", errors)
    if (judge_results or compare_results) and not (
        len(feature_results) == 1
        and feature_results[0][1].get("retrieval_contract_version") == 3
        and feature_results[0][1].get("feature_scope") == "claim_only"
    ):
        errors.append(
            f"{task_dir / 'workflow_state.json'}: selected root Compare/Judge requires exactly one selected v3 claim_only root Feature"
        )
    chain = validate_selected_compare_chain(task_dir, state, task_info, errors)
    if chain is None or len(judge_results) != 1:
        return
    feature, feature_path, feature_hash, compare_records = chain
    _judge_key, judge, judge_path = judge_results[0]
    expected_history_evidence: list[dict[str, Any]] = []
    for compare, compare_path, _compare_sha in compare_records:
        metadata = compare.get("history_metadata")
        if isinstance(metadata, dict):
            expected_history_evidence.append({
                "compare_result_file": compare_path,
                "history_metadata": metadata,
            })
    validate_judge_result(
        judge_path,
        judge,
        errors,
        task_info,
        feature,
        compare_records,
        expected_task_key=_judge_key,
        selected_task_info_sha256=sha256_file(task_dir / "task_info.json"),
        selected_feature_path=str(feature_path.relative_to(task_dir)),
        selected_feature_sha256=feature_hash,
        expected_history_evidence=expected_history_evidence,
        eligible_prior_art_doc_ids=_v7_eligible_prior_art_doc_ids(task_dir, state, task_info, compare_records, errors),
        expected_compare_document_groups=selected_compare_document_groups(task_dir, state, compare_records, errors),
    )


def _v3_keys(value: object, required: set[str], optional: set[str], label: str, errors: list[str]) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{label}: must be an object")
        return False
    missing = sorted(required - set(value))
    unknown = sorted(set(value) - required - optional)
    require(not missing, f"{label}: missing {', '.join(missing)}", errors)
    extension_unknown = [item for item in unknown if item.startswith("x_") or item.startswith("extension_")]
    hard_unknown = [item for item in unknown if item not in extension_unknown]
    if extension_unknown:
        errors.append(f"{label}: unknown fields {', '.join(extension_unknown)}")
    if hard_unknown:
        errors.append(f"{label}: unknown fields {', '.join(hard_unknown)}")
    return not missing


def _v3_date(value: object) -> bool:
    try:
        return isinstance(value, str) and DATE_RE.fullmatch(value) is not None and datetime.strptime(value, "%Y%m%d") is not None
    except ValueError:
        return False


def _v3_pbdt_upper_bound(cutoff: object) -> str | None:
    if not _v3_date(cutoff):
        return None
    upper_bound = (datetime.strptime(cutoff, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    return upper_bound if upper_bound >= "19000101" else None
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
        value = _strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJSONKey) as exc:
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
V3_TERM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_*\u3400-\u9fff])(?:\$W[0-9]+|\$SEN|W/2|SENTENCE)(?![A-Za-z0-9_*\u3400-\u9fff])"
    r"|[A-Za-z][A-Za-z0-9]*(?:\*)?|[\u3400-\u9fff]+"
)
V3_W2_TOKEN, V3_SENTENCE_TOKEN = "@op:w2", "@op:sentence"
V3_CANONICAL_PROXIMITY_RE = re.compile(r"\$(?:SEN|W[0-9]+)(?![A-Za-z0-9_*])")
V3_DOLLAR_OPERATOR_RE = re.compile(r"\$[A-Za-z][A-Za-z0-9_/*]*")


def _v3_operator_marker(value: str) -> str | None:
    if value in {"$W2", "W/2"}:
        return V3_W2_TOKEN
    if value in {"$SEN", "SENTENCE"}:
        return V3_SENTENCE_TOKEN
    if value.startswith("$W") and value[2:].isdigit():
        return f"@op:w{value[2:]}"
    return None


def _v3_is_operator_marker(value: str) -> bool:
    return value.startswith("@op:")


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
            token_value = token.group()
            if _v3_operator_marker(token_value) is None:
                tokens.append(token_value.casefold())
            index = token.end()
        else:
            index += 1
    return tokens
def _v3_term_in_tacd(term: str, tacd_text: list[str]) -> bool:
    wanted = _v3_tokens(term)
    if not wanted or any("*" in token and not token.endswith("*") for token in wanted): return False
    return any(
        all(actual[start + offset] == token for offset, token in enumerate(wanted))
        for text in tacd_text
        for actual in [_v3_tokens(text)]
        for start in range(max(0, len(actual) - len(wanted) + 1))
    )


def _v3_marked_tokens(text: str) -> list[tuple[str, int]]:
    return [
        (_v3_operator_marker(match.group()) or match.group().casefold(), match.start())
        for match in V3_TERM_TOKEN_RE.finditer(text)
    ]


def _v3_term_span(tokens: list[str], wanted: list[str], start: int = 0) -> tuple[int, int] | None:
    words = [(index, token) for index, token in enumerate(tokens) if not _v3_is_operator_marker(token)]
    for offset in range(len(words) - len(wanted) + 1):
        if words[offset][0] < start:
            continue
        if all(words[offset + index][1] == token for index, token in enumerate(wanted)):
            return words[offset][0], words[offset + len(wanted) - 1][0]
    return None


def _v3_group_spans(query: dict) -> tuple[list[str], dict[str, tuple[int, int]]] | None:
    text = " ".join(_v3_tacd_text(str(query.get("query_text", ""))))
    marked = _v3_marked_tokens(text)
    tokens = [token for token, _ in marked]
    spans: dict[str, tuple[int, int]] = {}
    cursor = 0
    for group in query.get("term_groups", []) if isinstance(query.get("term_groups"), list) else []:
        if not isinstance(group, dict):
            return None
        target = group.get("target_feature_id")
        terms = group.get("terms")
        if not isinstance(target, str) or not isinstance(terms, list):
            return None
        group_spans: list[tuple[int, int]] = []
        for term in terms:
            wanted = _v3_term_tokens(term) if isinstance(term, str) else []
            span = _v3_term_span(tokens, wanted, cursor) if wanted else None
            if span is None:
                return None
            group_spans.append(span)
            cursor = span[1] + 1
        if not group_spans:
            return None
        spans[target] = (min(start for start, _ in group_spans), max(end for _, end in group_spans))
    return tokens, spans


def _v3_term_tokens(term: str) -> list[str]:
    return [token.casefold() for token in V3_TERM_TOKEN_RE.findall(term)]


def _v3_token_matches_declared(actual: str, declared: str) -> bool:
    return actual == declared


def _v3_tacd_provenance_closed(tacd_text: list[str], declared_terms: list[str]) -> bool:
    declared = [token for term in declared_terms for token in _v3_term_tokens(term)]
    syntax = {"and", "or", "not"}
    for text in tacd_text:
        for token, _ in _v3_marked_tokens(text):
            if _v3_is_operator_marker(token) or token in syntax:
                continue
            if not any(_v3_token_matches_declared(token, item) for item in declared):
                return False
    return True


def _v3_groups_have_w2(query: dict) -> bool:
    marked = _v3_group_spans(query)
    if marked is None:
        return False
    tokens, spans = marked
    for group in query.get("term_groups", []) if isinstance(query.get("term_groups"), list) else []:
        terms = group.get("terms") if isinstance(group, dict) else None
        target = group.get("target_feature_id") if isinstance(group, dict) else None
        if not isinstance(terms, list) or not isinstance(target, str) or target not in spans:
            return False
        source = group.get("source") if isinstance(group, dict) else None
        requires_term_w2 = isinstance(source, str) and source.rpartition(".")[2] in V3_W2_TERM_FIELDS
        start, end = spans[target]
        group_words = [index for index in range(start, end + 1) if not _v3_is_operator_marker(tokens[index])]
        if len(terms) > 1 and any(V3_W2_TOKEN not in tokens[left + 1:right] for left, right in zip(group_words, group_words[1:])):
            return False
        if requires_term_w2:
            for term in terms:
                wanted = _v3_term_tokens(term)
                if len(wanted) > 1:
                    span = _v3_term_span(tokens, wanted, start)
                    word_positions = [index for index in range(span[0], span[1] + 1) if not _v3_is_operator_marker(tokens[index])] if span else []
                    if span is None or any(V3_W2_TOKEN not in tokens[left + 1:right] for left, right in zip(word_positions, word_positions[1:])):
                        return False
    return True


def _v3_feature_relation_is_explicit(query: dict) -> bool:
    scope = query.get("scope") if isinstance(query, dict) else None
    targets = scope.get("target_feature_ids") if isinstance(scope, dict) else None
    grouped = _v3_group_spans(query)
    if not isinstance(targets, list) or len(targets) < 2 or grouped is None or not _v3_groups_have_w2(query):
        return False
    tokens, spans = grouped
    if any(target not in spans for target in targets):
        return False
    sen_positions = {index for index, token in enumerate(tokens) if token == V3_SENTENCE_TOKEN}
    expected_positions: set[int] = set()
    for left, right in zip(targets, targets[1:]):
        between = {
            index
            for index in range(spans[left][1] + 1, spans[right][0])
            if tokens[index] == V3_SENTENCE_TOKEN
        }
        if len(between) != 1:
            return False
        expected_positions.update(between)
    return len(sen_positions) == len(targets) - 1 and sen_positions == expected_positions


def _v3_canonical_relation_is_grouped(query: dict) -> bool:
    scope = query.get("scope") if isinstance(query, dict) else None
    targets = scope.get("target_feature_ids") if isinstance(scope, dict) else None
    if not isinstance(targets, list) or len(targets) < 2:
        return True
    text = " ".join(_v3_tacd_text(str(query.get("query_text", "")))).strip()
    components: list[tuple[str, str]] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "(":
            if depth == 0:
                outside = text[start:index].strip()
                if outside:
                    components.append(("text", outside))
                start = index
            depth += 1
        elif char == ")":
            if depth == 0:
                return False
            depth -= 1
            if depth == 0:
                components.append(("group", text[start:index + 1].strip()))
                start = index + 1
    if depth != 0:
        return False
    tail = text[start:].strip()
    if tail:
        components.append(("text", tail))
    return len(components) == 2 * len(targets) - 1 and all(
        kind == "group" if index % 2 == 0 else kind == "text" and value == "$SEN"
        for index, (kind, value) in enumerate(components)
    )


def _v3_int64(value: object) -> bool:
    return type(value) is int and 0 <= value < (1 << 63)


def _v3_safe_target_suffix(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_") or "target"


def _v3_normalize_patsnap_search_data(data: object) -> dict | None:
    if data == {}:
        return {"results": [], "result_count": 0, "total_search_result_count": 0}
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("results"), list)
        or not _v3_int64(data.get("result_count"))
        or not _v3_int64(data.get("total_search_result_count"))
    ):
        return None
    return data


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


def _m4_round_task_keys(round_state: object, agent: str) -> list[str]:
    """Return the state-owned task keys for one round and agent.

    Historical rounds keep their scalar ``screen_task_key``.  The bounded
    parallel Screen policy owns an ordered list instead; keeping this lookup
    in one place prevents callers from silently treating the second batch as
    an unrelated round.
    """
    if not isinstance(round_state, dict):
        return []
    if agent == "screen" and round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        keys = round_state.get("screen_task_keys")
        return list(keys) if isinstance(keys, list) and all(isinstance(item, str) and item for item in keys) else []
    field = "search_task_key" if agent == "search" else "screen_task_key" if agent == "screen" else None
    value = round_state.get(field) if field is not None else None
    return [value] if isinstance(value, str) and value else []


def _m4_screen_batch_index(
    round_state: object,
    task_key: object,
    result_path: Path,
    errors: list[str],
) -> tuple[int, list[str]] | None:
    """Validate and resolve a parallel Screen task's deterministic slice."""
    if not isinstance(round_state, dict) or round_state.get("epo_candidate_policy") != EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        return None
    keys = round_state.get("screen_task_keys")
    valid = (
        isinstance(keys, list)
        and 1 <= len(keys) <= 4
        and all(isinstance(item, str) and item for item in keys)
        and len(keys) == len(set(keys))
        and isinstance(task_key, str)
        and task_key in keys
    )
    require(valid, f"{result_path}: screen_batches_320_v1 requires one to four unique screen_task_keys including this task", errors)
    if not valid:
        return None
    return keys.index(task_key), list(keys)


def _m4_authoritative_round(
    state: dict,
    task_key: str,
    agent: str,
    result_path: Path,
    result: dict,
    errors: list[str],
) -> tuple[str, dict] | None:
    rounds = state.get("rounds")
    field = "search_task_key" if agent == "search" else "screen_task_key" if agent == "screen" else None
    if not isinstance(rounds, dict) or field is None:
        errors.append(f"{result_path}: state.rounds/{field or agent} is required for authoritative round binding")
        return None
    matches = [
        (round_id, round_state)
        for round_id, round_state in rounds.items()
        if isinstance(round_state, dict) and task_key in _m4_round_task_keys(round_state, agent)
    ]
    require(len(matches) == 1, f"{result_path}: {task_key!r} must have exactly one authoritative round task mapping", errors)
    if len(matches) != 1:
        return None
    round_id, round_state = matches[0]
    require(isinstance(result.get("round_id"), str) and result.get("round_id") == round_id, f"{result_path}: result.round_id must equal the authoritative round id", errors)
    return round_id, round_state


def _m4_candidate_policy(
    attempt: dict,
    round_state: dict,
    result: dict,
    result_path: Path,
    errors: list[str],
) -> str | None:
    """Derive the explicit Search candidate-window policy from state markers."""
    attempt_policy = attempt.get("epo_candidate_policy") if isinstance(attempt, dict) else None
    round_policy = round_state.get("epo_candidate_policy") if isinstance(round_state, dict) else None
    result_policy = result.get("epo_candidate_policy") if isinstance(result, dict) else None
    if attempt_policy is None and round_policy is None and result_policy is None:
        return None
    policies = (attempt_policy, round_policy, result_policy)
    valid = all(policy in EPO_CANDIDATE_POLICIES for policy in policies) and len(set(policies)) == 1
    require(
        valid,
        f"{result_path}: epo_candidate_policy must be one recognized policy and identical on the authoritative Search attempt, round, and result",
        errors,
    )
    return attempt_policy if valid else None


def _v7_closed_zero_search_receipt(
    task_dir: Path, state: dict, task_key: str, task: dict, attempt: dict,
    round_state: dict, result_path: Path, result: dict, provider_calls: int,
    errors: list[str],
) -> bool:
    """Verify an explicit empty-source close without counting a business round."""
    if state.get("contract_version") != 7 or round_state.get("status") != "completed":
        return False
    receipt = round_state.get("no_candidates_receipt")
    try:
        if (not isinstance(receipt, dict) or task.get("agent") != "search"
                or task.get("search_source") != "patent" or task.get("status") != "completed"
                or task.get("selected_attempt") != attempt.get("attempt_id")
                or attempt.get("contract_version") != 7 or attempt.get("status") != "completed"
                or state.get("tasks", {}).get(task_key) != task
                or round_state.get("source") != "patent" or round_state.get("search_task_key") != task_key
                or round_state.get("screen_task_keys") not in (None, [])
                or round_state.get("screen_task_key") is not None):
            raise ValueError("empty closure is not bound to its current selected v7 Search")
        round_id = result.get("round_id")
        if task.get("round_id") != round_id or attempt.get("round_id") != round_id:
            raise ValueError("empty closure belongs to another source round")
        relative, full, digest = GAP.V7._regular_case_file(task_dir, attempt.get("output_file"), "closed zero-result Search")
        if (full != result_path or digest != attempt.get("result_sha256")
                or json.loads(full.read_text(encoding="utf-8")) != result):
            raise ValueError("empty closure selected result identity/hash changed")
        artifacts = attempt.get("retrieval_artifacts")
        if (not isinstance(artifacts, list) or not artifacts
                or any(not isinstance(item, dict) or set(item) != {"path", "sha256"} for item in artifacts)
                or attempt.get("artifact_files") != [item["path"] for item in artifacts]
                or len({item["path"] for item in artifacts}) != len(artifacts)):
            raise ValueError("empty closure lacks its registered raw receipt set")
        expected = {"task_key": task_key, "attempt_id": attempt["attempt_id"],
                    "result_file": relative, "result_sha256": digest,
                    "retrieval_artifacts": artifacts, "provider_calls_used": provider_calls}
        if receipt != expected:
            raise ValueError("empty closure receipt differs from selected evidence and provider accounting")
        decisions = state.get("coordination", {}).get("decisions", [])
        matching = [item for item in decisions if isinstance(item, dict)
                    and item.get("kind") == "close_round" and item.get("round_id") == round_id
                    and item.get("disposition") == "no_candidates" and item.get("no_candidates_receipt") == receipt
                    and isinstance(item.get("reason"), str) and item["reason"].strip()]
        if len(matching) != 1:
            raise ValueError("empty closure lacks one exact recorded close decision")
        if (attempt.get("provider_calls_used") != provider_calls
                or attempt.get("provider_calls_accounted") != provider_calls
                or attempt.get("provider_calls_unresolved", 0) != 0):
            raise ValueError("empty closure provider-call settlement is inconsistent")
        provider_paths: set[str] = set()
        for item in artifacts:
            _relative, raw_path, raw_digest = GAP.V7._regular_case_file(task_dir, item["path"], "closed zero-result raw receipt")
            if raw_digest != item["sha256"]:
                raise ValueError("empty closure raw receipt changed bytes")
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            if GAP.is_local_retrieval_diagnostic(raw):
                GAP.validate_local_retrieval_diagnostic(raw)
            else:
                provider_paths.add(item["path"])
        query_paths = [query.get("evidence_file") for query in result.get("search_queries", {}).get("epo", [])]
        if len(query_paths) != len(set(query_paths)) or set(query_paths) != provider_paths:
            raise ValueError("empty closure provider receipts do not match its zero-result query windows")
        keys = {key for key, value in state.get("tasks", {}).items()
                if isinstance(value, dict) and value.get("round_id") == round_id}
        if (any(isinstance(value, dict) and value.get("agent") == "screen" and value.get("round_id") == round_id
                for value in state.get("tasks", {}).values())
                or any(isinstance(marker, dict) and marker.get("task_key") in keys
                       for marker in state.get("running_tasks", []))
                or any(isinstance(candidate, dict) and candidate.get("source_round_id") == round_id
                       for candidate in state.get("coordination", {}).get("candidates", {}).values())):
            raise ValueError("empty closure cannot discard runtime, screening, or candidate work")
        # Closing is strict-current in coordinator_action. Later validation
        # retains the immutable receipt even after a checked route replacement.
        GAP.V7.validate_frozen_io(task_dir, state, attempt, require_current_selection=False)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        errors.append(f"{result_path}: invalid no_candidates closure receipt: {exc}")
        return False
    return True


def _m4_validate_v4_state_counters(
    result_path: Path,
    result: dict,
    attempt: dict,
    round_state: dict,
    provider_calls_used: int,
    substantive_completed: bool,
    errors: list[str],
    *,
    closed_zero_source: bool = False,
) -> None:
    """Bind any recorded v4 ledger counters to the validated Search evidence."""
    expected = {
        "provider_calls_used": provider_calls_used,
        "completed_substantive_rounds": 1 if substantive_completed else 0,
    }
    for label, owner in (("attempt", attempt), ("round", round_state)):
        if not isinstance(owner, dict):
            continue
        for field, value in expected.items():
            if field in owner:
                require(
                    type(owner.get(field)) is int and owner.get(field) == value,
                    f"{result_path}: v4 {label} {field} must equal validated Search evidence ({value})",
                    errors,
                )
    if not substantive_completed and isinstance(round_state, dict):
        # A failed/zero Search cannot be turned into a completed business round
        # by editing the state flags or terminal status.
        for field in ("business_round_completed", "substantive_round_completed"):
            if field in round_state:
                require(
                    round_state.get(field) is False,
                    f"{result_path}: v4 round {field} must be false for failed/zero Search evidence",
                    errors,
                )
        if round_state.get("status") == "completed" and not closed_zero_source:
            errors.append(
                f"{result_path}: v4 round status cannot be completed for failed/zero Search evidence"
            )


def _m4_round_task_registered(state: dict, task_key: str, agent: str) -> bool:
    field = "search_task_key" if agent == "search" else "screen_task_key" if agent == "screen" else None
    rounds = state.get("rounds")
    return field is not None and isinstance(rounds, dict) and any(
        isinstance(round_state, dict) and task_key in _m4_round_task_keys(round_state, agent)
        for round_state in rounds.values()
    )


def _m4_gap_completion_claimed(state: dict) -> bool:
    pointer = state.get("current_patent_gap_round_id")
    rounds = state.get("rounds")
    current = rounds.get(pointer) if isinstance(rounds, dict) and isinstance(pointer, str) else None
    if not isinstance(current, dict):
        routes = state.get("gap_source_routes")
        if (state.get("contract_version", 0) >= 7 and isinstance(routes, dict) and routes
                and all(isinstance(route, dict) and isinstance(route.get("source_order"), list)
                        for route in routes.values())):
            # Contract-7 routes may complete through Paper or Web before any
            # patent round exists. Their own source-bound witnesses are
            # validated by validate_gap_source_routes; the legacy M4 pointer
            # gate applies only when a patent route round was actually opened.
            return False
        # Sources can fail before any patent round is registered. Only this
        # explicit terminal failure permits completion without a round pointer.
        patent_gap_round_exists = isinstance(rounds, dict) and any(
            isinstance(round_state, dict)
            and round_state.get("source") == "patent"
            and round_state.get("search_goal") == "gap_search"
            for round_state in rounds.values()
        )
        routes = state.get("gap_source_routes")
        if not patent_gap_round_exists and isinstance(routes, dict) and routes and all(
            isinstance(route, dict)
            and route.get("status") == "completed"
            and route.get("completion_reason") in {"both_sources_terminated", "all_sources_terminated"}
            and isinstance(route.get("source_progress"), dict)
            and all(route["source_progress"].get(source) in {"failed", "blocked"}
                    for source in ("paper", "patent"))
            and (
                route.get("completion_reason") == "both_sources_terminated"
                or route["source_progress"].get("web") in {"completed", "failed", "blocked", "not_needed"}
            )
            for route in routes.values()
        ):
            return False
        loops = state.get("search_loops")
        gap_loop = loops.get("gap_search") if isinstance(loops, dict) else None
        if isinstance(gap_loop, dict) and gap_loop.get("status") == "completed":
            return True
        routes = state.get("gap_source_routes")
        return isinstance(routes, dict) and any(
            isinstance(route, dict) and (
                route.get("status") == "completed"
                or route.get("completion_reason") is not None
                or isinstance(route.get("source_progress"), dict) and route["source_progress"].get("patent") == "completed"
            )
            for route in routes.values()
        )
    if current.get("retrieval_contract_version") == 4 and (
        current.get("business_round_completed") is False
        or current.get("substantive_round_completed") is False
    ):
        # A valid EPO execution with zero/failed/no-actionable output is a
        # checkpoint, never a completed business round.
        return False
    if current.get("status") in {"completed", "abandoned"}:
        return True
    routes = state.get("gap_source_routes")
    route_id = current.get("gap_route_id")
    route = routes.get(route_id) if isinstance(routes, dict) and isinstance(route_id, str) else None
    return isinstance(route, dict) and (
        route.get("status") == "completed"
        or route.get("completion_reason") is not None
        or isinstance(route.get("source_progress"), dict) and route["source_progress"].get("patent") == "completed"
    )


def _m4_current_gap_pointer(
    task_dir: Path,
    state: dict,
    result_path: Path,
    require_closed: bool,
    errors: list[str],
) -> tuple[str, dict] | None:
    pointer = state.get("current_patent_gap_round_id")
    require(isinstance(pointer, str) and M4_ROUND_ID_RE.fullmatch(pointer) is not None and pointer != "round_000", f"{result_path}: contract-5 selected patent gap requires a canonical state-owned current_patent_gap_round_id", errors)
    rounds = state.get("rounds")
    current = rounds.get(pointer) if isinstance(rounds, dict) and isinstance(pointer, str) else None
    if not isinstance(current, dict):
        errors.append(f"{result_path}: current_patent_gap_round_id must point to one state.rounds entry")
        return None
    require(current.get("source") == "patent" and current.get("search_goal") == "gap_search" and current.get("retrieval_contract_version") in {3, 4} and isinstance(current.get("gap_route_id"), str) and bool(current.get("gap_route_id")), f"{result_path}: current patent gap pointer targets an invalid round entry (v3/v4 required)", errors)
    tasks = state.get("tasks")
    for agent, field in (("search", "search_task_key"), ("screen", "screen_task_key")):
        if agent == "screen" and current.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
            task_keys = _m4_round_task_keys(current, agent)
            # A new bounded Search round is registered before its Search
            # result exists, so the coordinator cannot know the candidate
            # count (and therefore cannot register Screen batches) yet.
            # Keep this open pre-plan state valid both before Search is
            # selected and after selection while the coordinator is about to
            # run --plan; still reject an explicitly supplied empty/invalid
            # key list and require full batch registration once the round is
            # closed.
            if (
                "screen_task_keys" not in current
                and current.get("screen_task_key") is None
                and not require_closed
            ):
                continue
            require(
                1 <= len(task_keys) <= 4 and len(task_keys) == len(set(task_keys)),
                f"{result_path}: screen_batches_320_v1 current round requires one to four unique screen_task_keys",
                errors,
            )
        else:
            scalar_key = current.get(field)
            if agent == "screen" and not require_closed and scalar_key is None:
                continue
            if agent == "screen" and require_closed:
                require(
                    isinstance(scalar_key, str) and bool(scalar_key),
                    f"{result_path}: current round screen_task_key is required when the patent gap round is closed",
                    errors,
                )
            task_keys = [scalar_key] if isinstance(scalar_key, str) and scalar_key else []
        for task_key in task_keys:
            matches = [
                round_id
                for round_id, value in rounds.items()
                if isinstance(value, dict) and task_key in _m4_round_task_keys(value, agent)
            ]
            require(
                isinstance(task_key, str) and len(matches) == 1 and matches[0] == pointer,
                f"{result_path}: current round {field} must have one authoritative reverse binding",
                errors,
            )
            task = tasks.get(task_key) if isinstance(tasks, dict) and isinstance(task_key, str) else None
            selected = task.get("selected_attempt") if isinstance(task, dict) else None
            attempt = next((item for item in task.get("attempts", []) if isinstance(item, dict) and item.get("attempt_id") == selected), None) if isinstance(task, dict) and isinstance(selected, str) else None
            output = resolve_under(task_dir, attempt.get("output_file"), f"{result_path}: current {agent} selected output", errors) if isinstance(attempt, dict) else None
            loaded = load_json(output, errors) if output is not None else None
            require(isinstance(task, dict) and task.get("agent") == agent, f"{result_path}: current {agent} task must be registered", errors)
            if require_closed or selected is not None:
                expected_version = current.get("retrieval_contract_version") if isinstance(current, dict) else None
                require(isinstance(selected, str) and isinstance(attempt, dict) and attempt.get("status") in {"completed", "late_completed"} and isinstance(loaded, dict) and loaded.get("retrieval_contract_version") == expected_version and loaded.get("task_key") == task_key and loaded.get("attempt_id") == selected and loaded.get("round_id") == pointer and loaded.get("search_goal") == "gap_search", f"{result_path}: current {agent} task must be selected and bound to the state v3/v4 pointer", errors)
    return pointer, current


def _m4_patsnap_tracks(query: dict) -> set[str]:
    scope = query.get("scope") if isinstance(query, dict) else None
    if not isinstance(scope, dict) or scope.get("language") != "en":
        return set()
    tracks: set[str] = set()
    expression = query.get("expression_source")
    sources = {
        group.get("source", "").rsplit(".", 1)[-1]
        for group in query.get("term_groups", [])
        if isinstance(group, dict) and isinstance(group.get("source"), str)
    }
    if expression == "translation_variants_en" and sources == {"translation_variants_en"}:
        tracks.add("machine_translation_track")
    if expression in {"feature_native_en", "synonyms_en", "feature_native_en+synonyms_en"} and sources <= {"feature_native_en", "synonyms_en"} and sources:
        tracks.add("native_expression_track")
    if (
        scope.get("purpose") == "gap_technical_relation"
        and len(scope.get("target_feature_ids", [])) > 1
        and _v3_feature_relation_is_explicit(query)
    ):
        tracks.add("functional_chain_track")
    return tracks


def _m4_epo_track(purpose: object) -> str | None:
    return next((track for track, expected in M4_TRACK_PURPOSES.items() if purpose == expected), None)


def _m4_effective_truncated_query_ids(queries: object, policy: str | None) -> list[str]:
    """Return query IDs whose provider coverage still leaves results unread.

    A later ``start_position`` raw may finish a CQL that an earlier raw
    reported as truncated.  For the 320-document batching policy, evaluate
    contiguous provider-position coverage per CQL before exposing diagnostic
    truncation.  Historical bounded-window diagnostics retain their exact
    per-query behavior.
    """
    values = [item for item in queries if isinstance(item, dict)] if isinstance(queries, list) else []
    if policy != EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        return sorted(
            item.get("query_id")
            for item in values
            if item.get("truncated") is True and isinstance(item.get("query_id"), str)
        )
    groups: dict[tuple[object, object], list[dict]] = {}
    for item in values:
        groups.setdefault((item.get("cql"), item.get("cutoff")), []).append(item)
    pending: set[str] = set()
    for group in groups.values():
        intervals: list[tuple[int, int, dict]] = []
        total_values: list[int] = []
        for item in group:
            start = item.get("start_position", 1)
            end = item.get("retrieved_through")
            total = item.get("total_results")
            if type(start) is int and start >= 1 and type(end) is int and end >= start - 1:
                intervals.append((start, end, item))
            if type(total) is int and total >= 0:
                total_values.append(total)
        intervals.sort(key=lambda value: (value[0], value[1]))
        covered_to = 0
        for start, end, _item in intervals:
            if start > covered_to + 1:
                break
            covered_to = max(covered_to, end)
        total = max(total_values, default=0)
        complete = bool(intervals) and intervals[0][0] <= 1 and covered_to >= total
        if complete:
            continue
        for item in group:
            query_id = item.get("query_id")
            if not isinstance(query_id, str):
                continue
            if item.get("truncated") is True or item.get("start_position", 1) > 1:
                pending.add(query_id)
    return sorted(pending)


def _m4_query_diagnostics(
    by_query: dict[str, dict],
    states: dict[str, dict],
    result: dict,
) -> dict[str, object]:
    attempted: set[str] = set()
    accepted: set[str] = set()
    claim_scope = False
    accepted_queries: list[dict] = []
    for query_id, query in by_query.items():
        tracks = _m4_patsnap_tracks(query)
        attempted.update(tracks)
        if states.get(query_id, {}).get("last_accepted") is not None:
            accepted.update(tracks)
            accepted_queries.append(query)
    epo_queries = result.get("search_queries", {}).get("epo", []) if isinstance(result.get("search_queries"), dict) else []
    for query in epo_queries if isinstance(epo_queries, list) else []:
        if not isinstance(query, dict):
            continue
        track = _m4_epo_track(query.get("purpose"))
        if track is not None:
            attempted.add(track)
            if query.get("accepted") is True:
                accepted.add(track)
        if query.get("accepted") is True:
            accepted_queries.append(query)
    claim_scope = any(query.get("purpose") == "claim_scope_recall" for query in accepted_queries)
    narrowing_sets = [
        {item.strip() for item in query.get("mandatory_terms_not_in_feature", []) if isinstance(item, str) and item.strip()}
        if isinstance(query.get("mandatory_terms_not_in_feature"), list) else set()
        for query in accepted_queries
    ]
    narrowing = sorted(set.intersection(*narrowing_sets)) if narrowing_sets else []
    diagnostics = {
        "attempted_tracks": sorted(attempted),
        "accepted_tracks": sorted(accepted),
        "claim_scope_recall_query_present": claim_scope,
        "narrowing_terms_required_by_all_accepted_queries": narrowing,
    }
    if result.get("epo_candidate_policy") in {
        EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }:
        truncated_query_ids = _m4_effective_truncated_query_ids(epo_queries, result.get("epo_candidate_policy"))
        diagnostics.update({
            "truncated_query_ids": truncated_query_ids,
            "truncated": bool(truncated_query_ids),
        })
    unavailable_positions = [
        {
            "query_id": query.get("query_id"),
            "positions": list(query.get("unavailable_positions")),
        }
        for query in epo_queries if isinstance(query, dict)
        and isinstance(query.get("query_id"), str)
        and isinstance(query.get("unavailable_positions"), list)
        and query.get("unavailable_positions")
    ]
    if unavailable_positions:
        diagnostics["unavailable_positions"] = unavailable_positions
    return diagnostics


def _m4_validate_query_diagnostics(result_path: Path, result: dict, expected: dict[str, object], errors: list[str]) -> None:
    label = f"{result_path}: query_diagnostics"
    if not _v3_keys(result.get("query_diagnostics"), set(expected), set(), label, errors):
        return
    actual = result.get("query_diagnostics")
    require(actual == expected, f"{label}: diagnostics must equal Search provenance-derived authoritative values", errors)


def _v3_route_context(
    task_dir: Path,
    state: dict,
    result_path: Path,
    result: dict,
    feature_ids: set[str],
    task_key: str,
    round_id: str,
    round_state: dict,
    errors: list[str],
) -> tuple[str, set[str], set[str]] | None:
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
    retrieval_targets = result.get("retrieval_target_feature_ids")
    valid_retrieval_targets = is_unique_string_list(retrieval_targets) and set(retrieval_targets) <= set(targets)
    require(valid_retrieval_targets, f"{result_path}: retrieval_target_feature_ids must be a non-empty unique route subset", errors)
    if not valid_retrieval_targets:
        return None
    require(feature_ids.issuperset(set(targets)), f"{result_path}: route target is absent from Feature", errors)
    require(round_state.get("search_goal") == "gap_search" and round_state.get("gap_route_id") == route_id and round_state.get("search_task_key") == task_key and round_state.get("source") == "patent" and round_id == result.get("round_id"), f"{result_path}: route/round pointer mismatch", errors)
    return cutoff, set(targets), set(retrieval_targets)
def _v3_validate_query(result_path: Path, query: object, feature_map: dict[str, dict], route_id: str, route_targets: set[str], errors: list[str]) -> dict | None:
    label = f"{result_path}: patsnap query"
    if not _v3_keys(query, {"query_id", "scope", "query_text", "expression_source", "term_groups"}, {"narrow_syntax_exception_reason"}, label, errors): return None
    query_id, scope = query.get("query_id"), query.get("scope")
    if not isinstance(query_id, str) or not query_id or not _v3_keys(scope, {"gap_route_id", "language", "purpose", "target_feature_ids"}, set(), f"{label} {query_id!r} scope", errors): return None
    language, purpose, target_ids = scope.get("language"), scope.get("purpose"), scope.get("target_feature_ids")
    require(scope.get("gap_route_id") == route_id and type(language) is str and language in {"zh", "en"} and type(purpose) is str and purpose in V3_PURPOSES, f"{label} {query_id!r}: scope is invalid", errors)
    valid_target_ids = is_unique_string_list(target_ids) and set(target_ids) <= route_targets
    require(valid_target_ids, f"{label} {query_id!r}: target_feature_ids are invalid", errors)
    if valid_target_ids and len(target_ids) > 3:
        errors.append(f"{label} {query_id!r}: more than three semantic targets; consider splitting anchor+gap queries")
    if valid_target_ids and target_ids != sorted(target_ids):
        errors.append(f"{label} {query_id!r}: target_feature_ids ordering differs but the ID set is unchanged")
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
    expected_expression = "+".join(field for field in allowed if field in used)
    require(seen == set(target_ids), f"{label} {query_id!r}: term groups must cover every target_feature_id", errors)
    if seen == set(target_ids) and expression != expected_expression:
        errors.append(f"{label} {query_id!r}: expression_source label mismatch with term-group sources")
    raw = text.strip()
    require(len(raw) <= V3_PATSNAP_QUERY_MAX_CHARS, f"{label} {query_id!r}: query plus PBDT cutoff must be at most {V3_PATSNAP_MAX_QUERY_CHARS} characters", errors)
    tacd_text = _v3_tacd_text(raw)
    declared_terms = [term for group in groups if isinstance(group, dict) and isinstance(group.get("terms"), list) for term in group["terms"] if isinstance(term, str)]
    require(tacd_text and all(_v3_term_in_tacd(term, tacd_text) for term in declared_terms), f"{label} {query_id!r}: terms must occur in real TACD", errors)
    require(_v3_tacd_provenance_closed(tacd_text, declared_terms), f"{label} {query_id!r}: TACD contains an undeclared technical term", errors)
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
    operator_tokens = {token for token, _ in _v3_marked_tokens(" ".join(tacd_text))}
    has_sen, has_w2 = V3_SENTENCE_TOKEN in operator_tokens, V3_W2_TOKEN in operator_tokens
    invalid_dollar = [match.group() for match in V3_DOLLAR_OPERATOR_RE.finditer(raw) if V3_CANONICAL_PROXIMITY_RE.fullmatch(match.group()) is None]
    require(not invalid_dollar, f"{label} {query_id!r}: malformed dollar proximity operator", errors)
    canonical_sen = "$SEN" in " ".join(tacd_text)
    if len(target_ids) > 1 and canonical_sen:
        require(_v3_canonical_relation_is_grouped(query), f"{label} {query_id!r}: each canonical $SEN feature group must be parenthesized", errors)
    relation_explicit = _v3_feature_relation_is_explicit(query)
    multiword = any(isinstance(group, dict) and isinstance(group.get("terms"), list) and (len(group["terms"]) > 1 or any(isinstance(term, str) and any(char.isspace() for char in term) for term in group["terms"])) for group in groups)
    if multiword:
        require(_v3_groups_have_w2(query), f"{label} {query_id!r}: every declared multi-word term/group requires its own $W2", errors)
    if len(target_ids) == 1:
        require(not has_sen, f"{label} {query_id!r}: single feature queries must contain zero $SEN", errors)
    elif len(target_ids) > 1:
        require(len(target_ids) <= V3_PATSNAP_MAX_TARGETS, f"{label} {query_id!r}: a P002 query may contain at most {V3_PATSNAP_MAX_TARGETS} target features", errors)
        require(relation_explicit, f"{label} {query_id!r}: $SEN must connect every feature group", errors)
    if exception == "single_target_feature_no_sen":
        require(len(target_ids) == 1 and not has_sen, f"{label} {query_id!r}: invalid single-target exception", errors)
    if exception == "single_word_group_no_w2":
        require(not multiword and not has_w2, f"{label} {query_id!r}: invalid single-word exception", errors)
    return query
def _v3_receipt(request: dict, response: dict, recorded_at: str | None = None) -> str:
    query_value = request.get("query", {})
    if recorded_at is not None and isinstance(query_value, dict):
        query = "&".join(f"{key}={query_value[key]}" for key in sorted(query_value))
    else:
        query = ""
    values = [request.get("method", ""), request.get("path", ""), query, request.get("body", ""), request.get("output_file", ""), request.get("call_role", ""), str(request.get("probe", False)).lower(), str(response.get("http_status", 0)), response.get("body", ""), response.get("error", "")]
    if recorded_at is not None:
        values.append(recorded_at if isinstance(recorded_at, str) else "")
    return hashlib.sha256("".join(f"{len(value.encode('utf-8'))}:{value}" for value in values).encode("utf-8")).hexdigest()


def _v3_inherited_evidence_bindings(
    task_dir: Path,
    state: dict,
    task_key: str,
    attempt_id: str,
    attempt: dict,
    result_path: Path,
    result: dict,
    errors: list[str],
) -> dict[str, tuple[Path, dict, dict]]:
    """Resolve explicitly selected probe evidence from earlier attempts."""
    manifest = result.get("inherited_evidence")
    if manifest is None:
        return {}
    label = f"{result_path}: inherited_evidence"
    if not _v3_keys(manifest, {"schema_version", "task_key", "attempt_id", "entries"}, set(), label, errors):
        return {}
    require(
        manifest.get("schema_version") == "patsnap-inherited-evidence-v1"
        and manifest.get("task_key") == task_key
        and manifest.get("attempt_id") == attempt_id,
        f"{label}: identity/schema is invalid",
        errors,
    )
    entries = manifest.get("entries")
    require(isinstance(entries, list) and bool(entries), f"{label}: entries must be a non-empty array", errors)
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) else None
    attempts = task.get("attempts") if isinstance(task, dict) and task.get("agent") == "search" else None
    current_index = next(
        (index for index, item in enumerate(attempts or []) if isinstance(item, dict) and item.get("attempt_id") == attempt_id),
        None,
    )
    require(current_index is not None, f"{label}: current Search attempt is not registered", errors)
    if not isinstance(entries, list) or current_index is None or not isinstance(attempts, list):
        return {}
    current_inputs = attempt.get("input_files")
    require(isinstance(current_inputs, list), f"{label}: current attempt input_files must be an array", errors)
    selected_inputs = set(current_inputs) if isinstance(current_inputs, list) else set()
    bindings: dict[str, tuple[Path, dict, dict]] = {}
    terminal = {"failed", "interrupted", "completed", "late_completed", "superseded"}
    for index, entry in enumerate(entries):
        entry_label = f"{label}.entries[{index}]"
        if not _v3_keys(entry, V3_INHERITED_EVIDENCE_KEYS, set(), entry_label, errors):
            continue
        source_task_key = entry.get("source_task_key")
        source_attempt_id = entry.get("source_attempt_id")
        evidence_file = entry.get("evidence_file")
        digest = entry.get("sha256")
        valid_identity = (
            source_task_key == task_key
            and isinstance(source_attempt_id, str)
            and isinstance(evidence_file, str)
            and bool(evidence_file)
            and isinstance(digest, str)
            and SHA256_RE.fullmatch(digest) is not None
            and isinstance(entry.get("query_id"), str)
            and bool(entry["query_id"])
            and entry.get("role") == "probe"
        )
        require(valid_identity, f"{entry_label}: identity/hash/role is invalid", errors)
        if not valid_identity:
            continue
        source_index = next(
            (item_index for item_index, item in enumerate(attempts) if isinstance(item, dict) and item.get("attempt_id") == source_attempt_id),
            None,
        )
        require(source_index is not None and source_index < current_index, f"{entry_label}: source attempt must precede the current attempt", errors)
        if source_index is None or source_index >= current_index:
            continue
        source_attempt = attempts[source_index]
        require(source_attempt.get("status") in terminal, f"{entry_label}: source attempt is not terminal", errors)
        registered = source_attempt.get("artifact_files")
        require(isinstance(registered, list) and evidence_file in registered, f"{entry_label}: source evidence is not a registered artifact", errors)
        require(evidence_file in selected_inputs, f"{entry_label}: source evidence is not selected in current input_files", errors)
        source_attempt_dir = resolve_under(task_dir, source_attempt.get("attempt_dir"), f"{entry_label}: source attempt_dir", errors)
        evidence_path = resolve_under(task_dir, evidence_file, f"{entry_label}: evidence_file", errors)
        if source_attempt_dir is None or evidence_path is None:
            continue
        require(source_attempt_dir.is_dir(), f"{entry_label}: source attempt directory is missing", errors)
        require(is_under(evidence_path, source_attempt_dir / "evidence"), f"{entry_label}: evidence must stay under source attempt/evidence", errors)
        require(evidence_path.is_file() and not evidence_path.is_symlink(), f"{entry_label}: evidence file is missing or unsafe", errors)
        if not source_attempt_dir.is_dir() or not is_under(evidence_path, source_attempt_dir / "evidence") or not evidence_path.is_file() or evidence_path.is_symlink():
            continue
        require(evidence_file not in bindings, f"{entry_label}: evidence_file is duplicated", errors)
        if evidence_file not in bindings:
            bindings[evidence_file] = (source_attempt_dir, source_attempt, entry)
    return bindings


def _v3_evidence(task_dir: Path, attempt_dir: Path, attempt: dict, call: dict, query: dict, cutoff: str, result_path: Path, errors: list[str], identities: set, expected_sha256: str | None = None) -> dict | None:
    label = f"{result_path}: evidence call {call.get('evidence_file')!r}"
    require(isinstance(attempt.get("artifact_files"), list) and call.get("evidence_file") in attempt["artifact_files"], f"{label}: evidence_file is not registered", errors)
    path = resolve_under(task_dir, call.get("evidence_file"), label, errors)
    if path is None or not is_under(path, attempt_dir / "evidence"):
        errors.append(f"{label}: evidence must stay under its registered attempt/evidence")
        return None
    loaded = _v3_read_json(path, label, errors)
    if loaded is None: return None
    raw, evidence = loaded
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        errors.append(f"{label}: inherited evidence SHA-256 mismatch")
        return None
    receipt = evidence.get("call_receipt") if isinstance(evidence, dict) else None
    if not isinstance(evidence, dict) or not _v3_keys(evidence, V3_EVIDENCE_KEYS, set(), label, errors) or not isinstance(receipt, str): return None
    schema = evidence.get("evidence_schema_version")
    require(evidence.get("schema_version") == "patsnap-mcp-evidence-v1" and type(schema) is int and schema in {2, 3} and evidence.get("provider") == "patsnap" and evidence.get("tool") == "search_patents", f"{label}: evidence identity/schema is invalid", errors)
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
    if _v3_receipt(request, response, evidence.get("recorded_at") if schema == 3 else None) != receipt:
        errors.append(f"{label}: call_receipt mismatch")
    identity = (("raw", hashlib.sha256(raw).hexdigest()), ("receipt", receipt))
    if any(item in identities for item in identity):
        errors.append(f"{label}: evidence inode/raw bytes/receipt reused")
    identities.update(identity)
    body = request.get("body")
    try:
        body_value = _strict_json_loads(body) if isinstance(body, str) else None
    except (json.JSONDecodeError, _DuplicateJSONKey) as exc:
        errors.append(f"{label}: request.body invalid JSON: {exc}")
        body_value = None
    if not _v3_keys(body_value, {"query_text", "limit", "offset"}, set(), f"{label}: request.body", errors): return None
    pbdt_upper_bound = _v3_pbdt_upper_bound(cutoff)
    require(pbdt_upper_bound is not None, f"{label}: prior_art_cutoff_date cannot produce a valid PBDT upper bound", errors)
    if pbdt_upper_bound is None:
        return None
    expected = query["query_text"].strip() + f" AND PBDT:[* TO {pbdt_upper_bound}]"
    require(len(expected) <= V3_PATSNAP_MAX_QUERY_CHARS, f"{label}: normalized query plus cutoff exceeds the PatSnap {V3_PATSNAP_MAX_QUERY_CHARS}-character limit", errors)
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
        return {"path": call["evidence_file"], "role": call["role"], "error": "transport", "query_id": call["query_id"], "recorded_at": evidence["recorded_at"], "evidence_schema_version": schema} if response.get("error") else None
    if status < 200 or status >= 300:
        return {"path": call["evidence_file"], "role": call["role"], "error": "http", "query_id": call["query_id"], "recorded_at": evidence["recorded_at"], "evidence_schema_version": schema}
    body = response.get("body", "")
    try:
        envelope = _strict_json_loads(body) if isinstance(body, str) else None
    except (json.JSONDecodeError, _DuplicateJSONKey) as exc:
        errors.append(f"{label}: response body invalid JSON: {exc}")
        envelope = None
    data = _v3_normalize_patsnap_search_data(envelope.get("data") if isinstance(envelope, dict) else None)
    valid = isinstance(envelope, dict) and type(envelope.get("status")) is bool and envelope.get("status") is True and type(envelope.get("error_code")) is int and envelope.get("error_code") == 0
    if not valid or data is None:
        return {"path": call["evidence_file"], "role": call["role"], "error": "provider", "query_id": call["query_id"], "recorded_at": evidence["recorded_at"], "evidence_schema_version": schema}
    return {"path": call["evidence_file"], "role": call["role"], "query_id": call["query_id"], "total": data["total_search_result_count"], "limit": limit, "normalized_query": expected, "query_sha256": evidence["query_sha256"], "pub_date_before": evidence["pub_date_before"], "recorded_at": evidence["recorded_at"], "evidence_schema_version": schema}


def _m4_normalize(value: object, *, patent_number: bool = False) -> str | None:
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        return None
    value = unicodedata.normalize("NFKC", value).strip().casefold()
    if patent_number:
        value = "".join(char for char in value if char.isalnum())
    else:
        value = re.sub(r"\s+", "", value)
    return value or None


def _m4_alias(item: dict, fields: tuple[str, ...], label: str, errors: list[str], *, patent_number: bool) -> tuple[object, str] | None | bool:
    values = []
    for field in fields:
        if field not in item or item[field] in (None, ""):
            continue
        normalized = _m4_normalize(item[field], patent_number=patent_number)
        if normalized is None:
            errors.append(f"{label}: {field} is invalid")
            return False
        values.append((item[field], normalized))
    if not values:
        return None
    normalized_values = {normalized for _, normalized in values}
    if len(normalized_values) > 1:
        kind = "pn" if patent_number else "patent_id"
        errors.append(f"{label}: ambiguous {kind} aliases")
        return False
    return values[0]


def _m4_identity(item: object, label: str, errors: list[str]) -> dict | None:
    if not isinstance(item, dict):
        errors.append(f"{label}: candidate must be an object")
        return None
    patent_id = _m4_alias(item, M4_ID_FIELDS, label, errors, patent_number=False)
    pn = _m4_alias(item, M4_PN_FIELDS, label, errors, patent_number=True)
    if patent_id is False or pn is False:
        return None
    if patent_id is not None:
        raw_id, normalized_id = patent_id
        return {
            "key": f"patent_id:{normalized_id}",
            "kind": "patent_id",
            "value": raw_id,
            "patent_id": raw_id,
            "pn": pn[0] if pn is not None else None,
        }
    if pn is None:
        errors.append(f"{label}: candidate needs patent_id or pn")
        return None
    raw_pn, normalized_pn = pn
    return {"key": f"pn:{normalized_pn}", "kind": "pn", "value": raw_pn, "patent_id": None, "pn": raw_pn}


def _m4_identity_for_kind(identity: dict, kind: str, label: str, errors: list[str]) -> str | None:
    field = "patent_id" if kind == "patent_id" else "pn"
    normalized = _m4_normalize(identity.get(field), patent_number=kind == "pn")
    if normalized is None:
        errors.append(f"{label}: response is missing requested {kind}")
        return None
    return f"{kind}:{normalized}"


def _m4_provider_results(evidence: dict, label: str, errors: list[str]) -> list[dict] | None:
    response = evidence.get("response") if isinstance(evidence, dict) else None
    if not isinstance(response, dict) or type(response.get("http_status")) is not int:
        errors.append(f"{label}: response identity/schema is invalid")
        return None
    if response["http_status"] < 200 or response["http_status"] >= 300:
        errors.append(f"{label}: P011 response must be successful")
        return None
    body = response.get("body")
    try:
        envelope = _strict_json_loads(body) if isinstance(body, str) else None
    except (json.JSONDecodeError, _DuplicateJSONKey) as exc:
        errors.append(f"{label}: response body invalid JSON: {exc}")
        envelope = None
    valid = (
        isinstance(envelope, dict)
        and type(envelope.get("status")) is bool
        and envelope.get("status") is True
        and type(envelope.get("error_code")) is int
        and envelope.get("error_code") == 0
    )
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not valid or not isinstance(data, list):
        errors.append(f"{label}: P011 response schema is invalid")
        return None
    identities = []
    valid_identities = True
    for index, item in enumerate(data):
        item_label = f"{label}: response[{index}]"
        require(isinstance(item, dict), f"{item_label}: bibliography item must be an object", errors)
        bibliography = item.get("bibliographic_data") if isinstance(item, dict) else None
        abstracts_present = isinstance(bibliography, dict) and "abstracts" in bibliography
        abstracts = bibliography.get("abstracts") if abstracts_present else []
        require(isinstance(bibliography, dict), f"{item_label}: bibliographic_data must be an object", errors)
        require(not abstracts_present or abstracts is None or isinstance(abstracts, list), f"{item_label}: bibliographic_data.abstracts must be an array or unavailable", errors)
        has_text = False
        for abstract_index, abstract in enumerate(abstracts if isinstance(abstracts, list) else []):
            abstract_label = f"{item_label}.abstracts[{abstract_index}]"
            require(isinstance(abstract, dict), f"{abstract_label}: abstract must be an object", errors)
            if not isinstance(abstract, dict):
                continue
            if "lang" in abstract:
                require(isinstance(abstract.get("lang"), str), f"{abstract_label}: lang must be a string", errors)
            if "text" in abstract:
                require(isinstance(abstract.get("text"), str), f"{abstract_label}: text must be a string", errors)
                if isinstance(abstract.get("text"), str) and abstract["text"].strip():
                    has_text = True
        identity = _m4_identity(item, item_label, errors)
        if identity is None:
            valid_identities = False
        else:
            identity["has_abstract"] = has_text
            identities.append(identity)
    return identities if valid_identities else None


def _m4_load_artifact(path: Path, label: str, identities: set, errors: list[str]) -> tuple[bytes, object] | None:
    loaded = _v3_read_json(path, label, errors)
    if loaded is None:
        return None
    raw, value = loaded
    raw_identity = ("raw", hashlib.sha256(raw).hexdigest())
    if raw_identity in identities:
        errors.append(f"{label}: raw evidence/log bytes were replayed")
    identities.add(raw_identity)
    return raw, value


def _m4_provenance(value: object, label: str, errors: list[str]) -> tuple[str, str, str, int] | None:
    if not _v3_keys(value, M4_PROVENANCE_KEYS, set(), label, errors):
        return None
    language, query_id, evidence_file, result_index = value.get("language"), value.get("query_id"), value.get("evidence_file"), value.get("result_index")
    valid = language in {"zh", "en"} and isinstance(query_id, str) and bool(query_id) and isinstance(evidence_file, str) and bool(evidence_file) and type(result_index) is int and result_index >= 0
    require(valid, f"{label}: provenance identity is invalid", errors)
    return (language, query_id, evidence_file, result_index) if valid else None


def _m4_alias_maps(occurrences: list[dict], label: str, errors: list[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]] | None:
    pn_to_ids: dict[str, set[str]] = {}
    id_to_pns: dict[str, set[str]] = {}
    for occurrence in occurrences:
        identity = occurrence["identity"]
        pn = _m4_normalize(identity.get("pn"), patent_number=True)
        patent_id = _m4_normalize(identity.get("patent_id"))
        if pn and patent_id:
            pn_to_ids.setdefault(pn, set()).add(patent_id)
            id_to_pns.setdefault(patent_id, set()).add(pn)
    ambiguous = False
    for pn, patent_ids in pn_to_ids.items():
        if len(patent_ids) > 1:
            errors.append(f"{label}: normalized pn {pn!r} maps to multiple patent_id aliases")
            ambiguous = True
    for patent_id, pns in id_to_pns.items():
        if len(pns) > 1:
            errors.append(f"{label}: patent_id {patent_id!r} maps to multiple normalized pn aliases")
            ambiguous = True
    return None if ambiguous else (pn_to_ids, id_to_pns)


def _m4_canonical_key(identity: dict, pn_to_ids: dict[str, set[str]]) -> str:
    patent_id = _m4_normalize(identity.get("patent_id"))
    pn = _m4_normalize(identity.get("pn"), patent_number=True)
    if patent_id:
        return f"patent_id:{patent_id}"
    mapped_ids = pn_to_ids.get(pn, set()) if pn else set()
    if len(mapped_ids) == 1:
        return f"patent_id:{next(iter(mapped_ids))}"
    return f"pn:{pn}"


def _m4_canonical_key_from_kind_key(key: str, pn_to_ids: dict[str, set[str]]) -> str:
    kind, value = key.split(":", 1)
    if kind == "patent_id":
        return f"patent_id:{value}"
    mapped_ids = pn_to_ids.get(value, set())
    if len(mapped_ids) == 1:
        return f"patent_id:{next(iter(mapped_ids))}"
    return key


def _m4_screen_candidate_aliases(candidates: dict[str, dict], label: str, errors: list[str]) -> dict[str, str] | None:
    aliases: dict[str, str] = {}
    valid = True

    def add(alias: object, key: str) -> None:
        nonlocal valid
        if not isinstance(alias, str) or not alias:
            return
        existing = aliases.get(alias)
        if existing is not None and existing != key:
            errors.append(f"{label}: Screen candidate identity alias is ambiguous")
            valid = False
            return
        aliases[alias] = key

    for key, candidate in candidates.items():
        add(key, key)
        identity = candidate.get("identity") if isinstance(candidate, dict) else None
        if not isinstance(identity, dict):
            continue
        for field, prefix, patent_number in (("patent_id", "patent_id:", False), ("pn", "pn:", True)):
            raw = identity.get(field)
            normalized = _m4_normalize(raw, patent_number=patent_number)
            if normalized is None:
                continue
            add(raw, key)
            add(normalized, key)
            add(f"{prefix}{normalized}", key)
    return aliases if valid else None


def _m4_screen_canonical_doc_id(value: object, aliases: dict[str, str] | None, label: str, errors: list[str]) -> str | None:
    if not isinstance(value, str) or not value:
        errors.append(f"{label}: doc_id must be a non-empty string")
        return None
    if aliases is None:
        return value

    matches: set[str] = set()
    for alias in (value, _m4_normalize(value), _m4_normalize(value, patent_number=True)):
        if alias is not None and alias in aliases:
            matches.add(aliases[alias])
    if ":" in value:
        prefix, suffix = value.split(":", 1)
        prefix = prefix.casefold()
        if prefix in {"patent_id", "pn"}:
            normalized = _m4_normalize(suffix, patent_number=prefix == "pn")
            if normalized is not None:
                alias = f"{prefix}:{normalized}"
                if alias in aliases:
                    matches.add(aliases[alias])
    if len(matches) == 1:
        return next(iter(matches))
    if not matches:
        errors.append(f"{label}: doc_id is not bound to a ranked candidate identity")
    else:
        errors.append(f"{label}: doc_id is bound to multiple ranked candidate identities")
    return None


def _m4_p011_response_map(
    requested: list[str],
    response_items: list[dict],
    pn_to_ids: dict[str, set[str]],
    label: str,
    errors: list[str],
) -> dict[str, dict] | None:
    response_keys = [_m4_canonical_key(item["identity"], pn_to_ids) for item in response_items]
    valid = True
    if len(requested) != len(set(requested)):
        errors.append(f"{label}: P011 request identities are duplicated")
        valid = False
    if len(response_keys) != len(set(response_keys)):
        errors.append(f"{label}: P011 response identities are duplicated")
        valid = False
    if len(response_keys) != len(requested) or set(response_keys) != set(requested):
        errors.append(f"{label}: P011 response identity set does not exactly match the request")
        valid = False
    return {key: item for key, item in zip(response_keys, response_items)} if valid else None


def _m4_framed_sha256(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(str(len(encoded)).encode("ascii"))
        digest.update(b":")
        digest.update(encoded)
    return digest.hexdigest()


def _m4_reject_current_retired_bibliography(attempt_dir: Path, result_path: Path, errors: list[str]) -> None:
    """Reject retired PatSnap bibliography artifacts in the selected current attempt."""
    for path in sorted(attempt_dir.rglob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            value = _strict_json_loads(path.read_bytes())
        except (OSError, json.JSONDecodeError, _DuplicateJSONKey):
            continue
        if not isinstance(value, dict):
            continue
        request = value.get("request")
        if value.get("tool") == "get_simple_bibliography" or isinstance(request, dict) and request.get("path") == "/basic-patent-data/simple-bibliography":
            errors.append(f"{result_path}: current attempt contains retired bibliography evidence {path}")


def _m4_v2_publication(value: object) -> str | None:
    try:
        return CONVERTER.normalize_publication_number(value)
    except CONVERTER.ConversionError:
        return None


def _m4_canonical_epo_status(status: object) -> object:
    return "provider_no_record" if status == "publication_not_found" else status


def _m4_v2_result_publication(item: object, label: str, errors: list[str]) -> str | None:
    if not isinstance(item, dict):
        errors.append(f"{label}: P002 result must be an object")
        return None
    values = []
    for field in M4_PN_FIELDS:
        if field not in item:
            continue
        normalized = _m4_v2_publication(item.get(field))
        if normalized is None:
            errors.append(f"{label}: {field} is not a determinate publication number")
            continue
        values.append(normalized)
    if not values:
        errors.append(f"{label}: publication number is required")
        return None
    if len(set(values)) != 1:
        errors.append(f"{label}: publication number aliases disagree")
        return None
    return values[0]


def _m4_v2_receipt(evidence: dict) -> str:
    copy = json.loads(json.dumps(evidence, ensure_ascii=False))
    copy["call_receipt"] = ""
    encoded = json.dumps(copy, ensure_ascii=False, separators=(",", ":"))
    encoded = encoded.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    return _m4_framed_sha256("epo-patent-abstracts-evidence-v1", encoded)


def _m4_xml_local_name(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _m4_xml_text(element: ET.Element | None) -> str:
    return "".join(element.itertext()).strip() if element is not None else ""


def _m4_xml_canonical_text(element: ET.Element | None) -> str:
    return " ".join(_m4_xml_text(element).split()) if element is not None else ""


def _m4_v2_publication_date(value: object, cutoff: str | None = None) -> str:
    if not _v3_date(value):
        raise ValueError("EPO publication date must be a real YYYYMMDD date")
    if cutoff is not None and (not _v3_date(cutoff) or value >= cutoff):
        raise ValueError("EPO publication date must be strictly before the cutoff")
    return value


def _m4_v2_docdb(publication_number: str) -> str:
    match = M4_V2_PUBLICATION_RE.fullmatch(publication_number)
    if match is None:
        raise ValueError(f"invalid publication number for DOCDB conversion: {publication_number!r}")
    return f"{match.group(1)}.{match.group(2)}.{match.group(3)}"


def _m4_v2_parse_epo_abstract_xml(body: str, cutoff: str | None = None) -> list[dict]:
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, TypeError) as exc:
        raise ValueError("EPO response body is not valid XML") from exc

    expected_document_tag = f"{{{M4_V2_EPO_EXCHANGE_NS}}}exchange-document"
    documents = []
    for element in root.iter():
        if _m4_xml_local_name(element.tag) != "exchange-document":
            continue
        if element.tag != expected_document_tag:
            raise ValueError("EPO exchange-document has an unexpected namespace")
        documents.append(element)

    parsed = []
    for document in documents:
        publication_references = [item for item in document.iter() if _m4_xml_local_name(item.tag) == "publication-reference"]
        if len(publication_references) != 1:
            raise ValueError("EPO response document has an ambiguous publication-reference")
        docdb_ids = [
            item
            for item in publication_references[0]
            if _m4_xml_local_name(item.tag) == "document-id" and item.attrib.get("document-id-type") == "docdb"
        ]
        if len(docdb_ids) != 1:
            raise ValueError("EPO response document has no unambiguous docdb publication identifier")
        values = {
            _m4_xml_local_name(item.tag): _m4_xml_text(item)
            for item in docdb_ids[0]
            if _m4_xml_local_name(item.tag) in {"country", "doc-number", "kind", "date"}
        }
        publication_number = _m4_v2_publication(
            f"{values.get('country', '')}{values.get('doc-number', '')}{values.get('kind', '')}"
        )
        if publication_number is None:
            raise ValueError("EPO response document has an invalid docdb publication identifier")

        language = ""
        abstract = ""
        for abstract_element in (item for item in document.iter() if _m4_xml_local_name(item.tag) == "abstract"):
            paragraphs = [
                _m4_xml_canonical_text(item)
                for item in abstract_element.iter()
                if _m4_xml_local_name(item.tag) == "p" and _m4_xml_canonical_text(item)
            ]
            text = " ".join(paragraphs)
            candidate_language = abstract_element.attrib.get("lang", "").strip()
            if not language or candidate_language.casefold() == "en":
                language, abstract = candidate_language, text
            if candidate_language.casefold() == "en":
                break
        title = next(
            (_m4_xml_text(item) for item in document.iter() if _m4_xml_local_name(item.tag) == "invention-title" and _m4_xml_text(item)),
            "",
        )
        raw_date = _m4_xml_text(next((item for item in docdb_ids[0] if _m4_xml_local_name(item.tag) == "date"), None))
        if not _v3_date(raw_date):
            date, date_unavailable = raw_date, True
        else:
            date, date_unavailable = _m4_v2_publication_date(raw_date, cutoff), False
        parsed.append({
            "publication_number": publication_number,
            "abstract": abstract,
            "abstract_language": language,
            "title": title,
            "publication_date": date,
            "publication_date_unavailable": date_unavailable,
        })
    return parsed


def _m4_v2_merge_epo_abstract(existing: dict, duplicate: dict) -> dict:
    if existing.get("publication_number") != duplicate.get("publication_number"):
        raise ValueError("EPO duplicate publications do not match")
    merged = dict(existing)
    current_abstract = str(existing.get("abstract", "")).strip()
    current_language = str(existing.get("abstract_language", "")).strip()
    incoming_abstract = str(duplicate.get("abstract", "")).strip()
    incoming_language = str(duplicate.get("abstract_language", "")).strip()
    if (not current_abstract and incoming_abstract) or (
        incoming_abstract
        and incoming_language.casefold() == "en"
        and current_language.casefold() != "en"
    ):
        merged["abstract"] = incoming_abstract
        merged["abstract_language"] = incoming_language
    else:
        merged["abstract"] = current_abstract
        merged["abstract_language"] = current_language
    current_title = str(existing.get("title", "")).strip()
    incoming_title = str(duplicate.get("title", "")).strip()
    merged["title"] = current_title or incoming_title
    current = str(existing.get("publication_date", "")).strip()
    incoming = str(duplicate.get("publication_date", "")).strip()
    current_valid = existing.get("publication_date_unavailable") is not True and bool(current)
    incoming_valid = duplicate.get("publication_date_unavailable") is not True and bool(incoming)
    if current_valid and incoming_valid and current != incoming:
        raise ValueError("EPO duplicate publications have conflicting metadata")
    if current_valid:
        merged["publication_date"], merged["publication_date_unavailable"] = current, False
    elif incoming_valid:
        merged["publication_date"], merged["publication_date_unavailable"] = incoming, False
    else:
        merged["publication_date"] = current or incoming
        merged["publication_date_unavailable"] = True
    return merged


def _m4_v2_project_epo_batches(batches: object, expected_numbers: list[str], cutoff: str | None = None) -> list[dict]:
    if not isinstance(batches, list):
        raise ValueError("EPO batches must be an array")
    flattened: list[str] = []
    by_publication: dict[str, dict] = {}
    for batch_index, batch in enumerate(batches):
        if not isinstance(batch, dict):
            raise ValueError(f"EPO batch[{batch_index}] is not an object")
        numbers = batch.get("publication_numbers")
        docdb_numbers = batch.get("docdb_numbers")
        request_body = batch.get("request_body")
        response = batch.get("response")
        if (
            not isinstance(numbers, list)
            or not 1 <= len(numbers) <= 100
            or any(not isinstance(value, str) for value in numbers)
            or not isinstance(docdb_numbers, list)
            or docdb_numbers != [_m4_v2_docdb(value) for value in numbers]
            or not isinstance(request_body, str)
            or request_body != "\n".join(docdb_numbers)
            or not isinstance(response, dict)
            or type(response.get("http_status")) is not int
            or not 200 <= response["http_status"] < 300
            or not isinstance(response.get("body"), str)
        ):
            raise ValueError(f"EPO batch[{batch_index}] request/body binding is invalid")
        normalized_numbers = [_m4_v2_publication(value) for value in numbers]
        if any(value is None for value in normalized_numbers):
            raise ValueError(f"EPO batch[{batch_index}] contains an invalid publication number")
        if normalized_numbers != numbers:
            raise ValueError(f"EPO batch[{batch_index}] publication numbers are not normalized")
        parsed = _m4_v2_parse_epo_abstract_xml(response["body"], cutoff)
        batch_set = set(numbers)
        batch_by_publication: dict[str, dict] = {}
        for item in parsed:
            publication_number = item["publication_number"]
            if publication_number not in batch_set:
                raise ValueError(f"EPO batch[{batch_index}] contains an unbound publication")
            if publication_number in by_publication:
                raise ValueError(f"EPO abstract response contains a duplicate publication")
            if publication_number in batch_by_publication:
                batch_by_publication[publication_number] = _m4_v2_merge_epo_abstract(
                    batch_by_publication[publication_number], item
                )
            else:
                batch_by_publication[publication_number] = item
        by_publication.update(batch_by_publication)
        flattened.extend(numbers)
    if flattened != expected_numbers:
        raise ValueError("EPO batches do not cover the requested input order")

    projected = []
    for requested in expected_numbers:
        item = by_publication.get(requested)
        if item is None:
            projected.append({"requested_publication_number": requested, "status": "provider_no_record"})
            continue
        if item.get("publication_date_unavailable") is True:
            projected.append({
                "requested_publication_number": requested,
                "status": "publication_date_unavailable",
                "publication_number": item["publication_number"],
            })
            continue
        result = {
            "requested_publication_number": requested,
            "status": "found" if item["abstract"].strip() else "abstract_unavailable",
            "publication_number": item["publication_number"],
        }
        for field in ("abstract", "abstract_language", "title", "publication_date"):
            if item[field].strip():
                result[field] = item[field]
        projected.append(result)
    return projected


def _m4_validate_p011(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    relative: str,
    identities: set,
    result_path: Path,
    errors: list[str],
) -> dict | None:
    label = f"{result_path}: P011 evidence {relative!r}"
    require(isinstance(attempt.get("artifact_files"), list) and relative in attempt["artifact_files"], f"{label}: evidence_file is not registered", errors)
    path = resolve_under(task_dir, relative, label, errors)
    if path is None or not is_under(path, attempt_dir / "evidence"):
        errors.append(f"{label}: P011 evidence must stay under current attempt/evidence")
        return None
    loaded = _m4_load_artifact(path, label, identities, errors)
    if loaded is None:
        return None
    _, evidence = loaded
    receipt = evidence.get("call_receipt") if isinstance(evidence, dict) else None
    if not isinstance(evidence, dict) or not _v3_keys(evidence, M4_P011_EVIDENCE_KEYS, M4_P011_EVIDENCE_OPTIONAL_KEYS, label, errors) or not isinstance(receipt, str):
        return None
    schema = evidence.get("evidence_schema_version")
    require(evidence.get("schema_version") == "patsnap-mcp-evidence-v1" and type(schema) is int and schema == 3 and evidence.get("provider") == "patsnap" and evidence.get("tool") == "get_simple_bibliography", f"{label}: evidence identity/schema is invalid", errors)
    require(_v3_recorded_at(evidence.get("recorded_at")), f"{label}: recorded_at is invalid", errors)
    request, response = evidence.get("request"), evidence.get("response")
    if not _v3_keys(request, M4_P011_REQUEST_KEYS, set(), f"{label}: request", errors) or not _v3_keys(response, set(), {"http_status", "body", "error"}, f"{label}: response", errors):
        return None
    if not all(isinstance(request.get(field), str) for field in ("method", "path", "output_file", "call_role")) or not isinstance(request.get("query"), dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in request["query"].items()) or not isinstance(response.get("http_status"), int) or any(field in response and not isinstance(response[field], str) for field in ("body", "error")):
        errors.append(f"{label}: request types are invalid")
        return None
    require(request.get("method") == "GET" and request.get("path") == "/basic-patent-data/simple-bibliography" and request.get("call_role") == "bibliography" and evidence.get("call_role") == "bibliography" and request.get("output_file") == str(path), f"{label}: request role/output binding is invalid", errors)
    require(_v3_receipt(request, response, evidence.get("recorded_at")) == receipt, f"{label}: call_receipt mismatch", errors)
    query = request["query"]
    fields = [field for field in ("patent_id", "patent_number") if field in query]
    require(set(query) <= {"patent_id", "patent_number"} and len(fields) == 1, f"{label}: request must use exactly one identity query field", errors)
    if set(query) - {"patent_id", "patent_number"} or len(fields) != 1:
        return None
    kind = "patent_id" if fields[0] == "patent_id" else "pn"
    requested_values = [value.strip() for value in query[fields[0]].split(",")]
    requested_keys = [f"{kind}:{_m4_normalize(value, patent_number=kind == 'pn')}" for value in requested_values]
    valid_values = bool(requested_values) and all(value and not key.endswith(":None") for value, key in zip(requested_values, requested_keys))
    require(valid_values and len(requested_keys) == len(set(requested_keys)), f"{label}: request identities are invalid or duplicated", errors)
    data = _m4_provider_results(evidence, label, errors)
    if data is None or not valid_values:
        return None
    response_keys: list[str] = []
    response_items: list[dict] = []
    for index, identity in enumerate(data):
        field = "patent_id" if kind == "patent_id" else "pn"
        key = _m4_identity_for_kind(identity, kind, f"{label}: response[{index}]", errors) if identity.get(field) is not None else None
        if key is not None:
            response_keys.append(key)
        response_items.append({
            "response_index": index,
            "kind_key": key,
            "has_abstract": identity.get("has_abstract") is True,
            "identity": {
                "patent_id": _m4_normalize(identity.get("patent_id")),
                "pn": _m4_normalize(identity.get("pn"), patent_number=True),
            },
        })
    require(len(response_keys) == len(set(response_keys)), f"{label}: response identities are duplicated", errors)
    require(len(response_items) == len(requested_keys), f"{label}: response item count does not exactly match request", errors)
    if len(response_items) != len(requested_keys):
        return None
    identities.add(("receipt", receipt))
    return {"path": relative, "kind": kind, "requested": requested_keys, "response_keys": response_keys, "response_items": response_items, "recorded_at": evidence["recorded_at"]}


def _m4_validate_enrichment(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    result_path: Path,
    result: dict,
    queries: dict[str, dict],
    accepted_query_ids: set[str],
    calls: list[dict],
    records: list[dict],
    identities: set,
    errors: list[str],
) -> dict | None:
    manifest = result.get("enrichment_manifest")
    if not _v3_keys(manifest, M4_MANIFEST_KEYS, set(), f"{result_path}: enrichment_manifest", errors):
        return None
    log_relative, p011_files = manifest.get("enriched_candidate_log"), manifest.get("p011_evidence_files")
    require(isinstance(log_relative, str) and bool(log_relative) and is_unique_string_list(p011_files, nonempty=False), f"{result_path}: enrichment_manifest pointers are invalid", errors)
    if not isinstance(log_relative, str) or not is_unique_string_list(p011_files, nonempty=False):
        return None
    log_path = resolve_under(task_dir, log_relative, f"{result_path}: enriched_candidate_log", errors)
    if log_path is None or not is_under(log_path, attempt_dir) or is_under(log_path, attempt_dir / "evidence"):
        errors.append(f"{result_path}: enriched_candidate_log must be a new artifact outside evidence")
        return None
    require(isinstance(attempt.get("artifact_files"), list) and log_relative in attempt["artifact_files"], f"{result_path}: enriched_candidate_log is not registered", errors)

    query_languages = {query_id: query.get("scope", {}).get("language") for query_id, query in queries.items()}
    materialize_calls = [call for call in calls if call.get("role") == "materialize" and call.get("query_id") in queries]
    by_query = {query_id: [call for call in materialize_calls if call.get("query_id") == query_id] for query_id in queries}
    materialize_shape = all(len(items) == (1 if query_id in accepted_query_ids else 0) for query_id, items in by_query.items())
    require(materialize_shape, f"{result_path}: M4 requires exactly one materialize per accepted P002 query and none for unaccepted queries", errors)
    if not materialize_shape:
        return None
    last_call = calls[-1] if calls else None
    require(isinstance(last_call, dict) and query_languages.get(last_call.get("query_id")) == "en", f"{result_path}: all Chinese P002 calls must finish before the final English P002 call and P011", errors)

    p002_records = [record for record in records if record.get("query_id") in queries and record.get("role") in {"probe", "materialize"}]
    require(p002_records and all(record.get("evidence_schema_version") == 3 and not record.get("error") and _v3_recorded_at(record.get("recorded_at")) for record in p002_records), f"{result_path}: current M4 enrichment requires schema3 successful P002 evidence", errors)
    p002_times = [datetime.fromisoformat(record["recorded_at"].replace("Z", "+00:00")) for record in p002_records if _v3_recorded_at(record.get("recorded_at"))]

    raw_occurrences: list[dict] = []
    for query_id, query in queries.items():
        if query_id not in accepted_query_ids:
            continue
        call = by_query[query_id][0]
        relative = call.get("evidence_file")
        path = resolve_under(task_dir, relative, f"{result_path}: P002 source {relative!r}", errors)
        if path is None or not is_under(path, attempt_dir / "evidence"):
            errors.append(f"{result_path}: P002 materialize evidence must stay under current attempt/evidence")
            continue
        loaded = _v3_read_json(path, f"{result_path}: P002 source {relative!r}", errors) if path else None
        if loaded is None:
            continue
        _, evidence = loaded
        body = evidence.get("response", {}).get("body") if isinstance(evidence, dict) and isinstance(evidence.get("response"), dict) else None
        try:
            envelope = _strict_json_loads(body) if isinstance(body, str) else None
        except (json.JSONDecodeError, _DuplicateJSONKey):
            envelope = None
        response = evidence.get("response") if isinstance(evidence, dict) else None
        require(isinstance(response, dict) and type(response.get("http_status")) is int and 200 <= response["http_status"] < 300 and isinstance(envelope, dict) and envelope.get("status") is True and type(envelope.get("error_code")) is int and envelope.get("error_code") == 0, f"{result_path}: P002 materialize response is not a successful provider response", errors)
        data = _v3_normalize_patsnap_search_data(envelope.get("data") if isinstance(envelope, dict) else None)
        raw_results = data.get("results") if data is not None else None
        if not isinstance(raw_results, list):
            errors.append(f"{result_path}: P002 materialize {relative!r} results are invalid")
            continue
        for index, item in enumerate(raw_results):
            identity = _m4_identity(item, f"{result_path}: P002 {relative!r} results[{index}]", errors)
            if identity is None:
                continue
            raw_occurrences.append({"language": query_languages[query_id], "query_id": query_id, "evidence_file": relative, "result_index": index, "identity": identity})

    p011_records = []
    p011_occurrences: list[dict] = []
    previous_p011_time: datetime | None = None
    for relative in p011_files:
        record = _m4_validate_p011(task_dir, attempt_dir, attempt, relative, identities, result_path, errors)
        if record is not None:
            p011_records.append(record)
            current = datetime.fromisoformat(record["recorded_at"].replace("Z", "+00:00"))
            if p002_times:
                require(current > max(p002_times), f"{result_path}: P011 evidence must follow all bilingual P002 evidence", errors)
            require(previous_p011_time is None or current > previous_p011_time, f"{result_path}: P011 batch recorded_at must be strictly increasing", errors)
            previous_p011_time = current
            p011_occurrences.extend({"identity": item["identity"]} for item in record["response_items"])
    require(len(p011_records) == len(p011_files), f"{result_path}: every manifest P011 evidence file must validate", errors)

    alias_maps = _m4_alias_maps(raw_occurrences + p011_occurrences, str(result_path), errors)
    if alias_maps is None:
        return None
    pn_to_ids, _ = alias_maps
    occurrences: dict[str, list[dict]] = {}
    first_order: list[str] = []
    for occurrence in raw_occurrences:
        identity = occurrence["identity"]
        key = _m4_canonical_key(identity, pn_to_ids)
        occurrence["canonical_key"] = key
        if key not in occurrences:
            occurrences[key] = []
            first_order.append(key)
        occurrences[key].append(occurrence)

    loaded_log = _m4_load_artifact(log_path, f"{result_path}: enriched_candidate_log", identities, errors)
    if loaded_log is None:
        return None
    _, log = loaded_log
    if not isinstance(log, dict) or not _v3_keys(log, M4_LOG_KEYS, set(), f"{result_path}: enriched_candidate_log", errors) or log.get("schema_version") != "patsnap-enriched-candidate-log-v1" or not isinstance(log.get("candidates"), list):
        errors.append(f"{result_path}: enriched_candidate_log schema is invalid")
        return None
    candidates = log["candidates"]
    candidate_by_key: dict[str, dict] = {}
    for index, candidate in enumerate(candidates):
        label = f"{result_path}: enriched candidate[{index}]"
        if not _v3_keys(candidate, M4_CANDIDATE_KEYS, set(), label, errors):
            continue
        key = candidate.get("candidate_key")
        require(isinstance(key, str) and key in occurrences and key not in candidate_by_key, f"{label}: candidate_key is not a unique P002 identity", errors)
        if isinstance(key, str) and key in occurrences and key not in candidate_by_key:
            candidate_by_key[key] = candidate
    require([candidate.get("candidate_key") for candidate in candidates if isinstance(candidate, dict)] == first_order, f"{result_path}: enriched candidate order is not deterministic P002 order", errors)
    require(set(candidate_by_key) == set(occurrences), f"{result_path}: enriched candidates omit or add P002 identities", errors)

    for key, candidate in candidate_by_key.items():
        label = f"{result_path}: enriched candidate {key!r}"
        identity = candidate.get("identity")
        require(isinstance(identity, dict) and bool(identity) and set(identity) <= M4_LOG_IDENTITY_KEYS, f"{label}: identity may contain only patent_id/pn", errors)
        log_identity = _m4_identity(identity, f"{label} identity", errors)
        require(log_identity is not None and _m4_canonical_key(log_identity, pn_to_ids) == key, f"{label}: identity does not match candidate_key", errors)
        expected_occurrences = occurrences[key]
        if log_identity is not None:
            for field in ("patent_id", "pn"):
                if identity.get(field) is not None:
                    expected = next((item["identity"].get(field) for item in expected_occurrences if item["identity"].get(field) is not None), None)
                    require(expected is not None and _m4_normalize(identity[field], patent_number=field == "pn") == _m4_normalize(expected, patent_number=field == "pn"), f"{label}: identity field {field} is not bound to P002 bytes", errors)
        primary = _m4_provenance(candidate.get("primary_provenance"), f"{label} primary_provenance", errors)
        supplemental = candidate.get("supplemental_provenance")
        require(isinstance(supplemental, list), f"{label}: supplemental_provenance must be an array", errors)
        supplemental_refs = []
        for item_index, item in enumerate(supplemental if isinstance(supplemental, list) else []):
            ref = _m4_provenance(item, f"{label} supplemental_provenance[{item_index}]", errors)
            if ref is not None:
                supplemental_refs.append(ref)
        expected_primary = next((item for item in expected_occurrences if item["language"] == "zh"), expected_occurrences[0])
        expected_refs = [(item["language"], item["query_id"], item["evidence_file"], item["result_index"]) for item in expected_occurrences]
        expected_supplemental = [ref for ref in expected_refs if ref != (expected_primary["language"], expected_primary["query_id"], expected_primary["evidence_file"], expected_primary["result_index"])]
        require(primary == (expected_primary["language"], expected_primary["query_id"], expected_primary["evidence_file"], expected_primary["result_index"]), f"{label}: primary provenance must prefer Chinese P002", errors)
        require(supplemental_refs == expected_supplemental, f"{label}: supplemental provenance is incomplete or reordered", errors)

    expected_keys = list(candidate_by_key)
    actual_keys: list[str] = []
    response_refs: dict[str, tuple[str, int]] = {}
    abstract_unavailable_keys: set[str] = set()
    for record in p011_records:
        requested = [_m4_canonical_key_from_kind_key(key, pn_to_ids) for key in record["requested"]]
        response_by_key = _m4_p011_response_map(requested, record["response_items"], pn_to_ids, str(result_path), errors)
        if response_by_key is None:
            continue
        actual_keys.extend(requested)
        for key in requested:
            item = response_by_key[key]
            response_refs[key] = (record["path"], item["response_index"])
            if not item.get("has_abstract"):
                abstract_unavailable_keys.add(key)
    require(actual_keys == expected_keys, f"{result_path}: P011 batches must cover deduplicated candidates exactly once in order", errors)
    require(all(len(record["requested"]) <= 100 for record in p011_records), f"{result_path}: P011 batch exceeds 100 candidates", errors)
    if expected_keys:
        require(bool(p011_files) and len(response_refs) == len(expected_keys), f"{result_path}: P011 enrichment is incomplete", errors)
    else:
        require(not p011_files, f"{result_path}: empty deduplicated input must not have P011 batches", errors)
    for key, candidate in candidate_by_key.items():
        reference = candidate.get("p011")
        if not _v3_keys(reference, M4_P011_REF_KEYS, set(), f"{result_path}: enriched candidate {key!r} p011", errors):
            continue
        path, index = reference.get("evidence_file"), reference.get("response_index")
        require((path, index) == response_refs.get(key), f"{result_path}: P011 response identity is not bound to candidate {key!r}", errors)
    require(set(p011_files) == {record["path"] for record in p011_records}, f"{result_path}: P011 manifest pointers are not exact", errors)
    return {"log": log, "candidates": candidate_by_key, "p011": p011_records, "p002_calls": calls, "abstract_unavailable_keys": sorted(abstract_unavailable_keys)}


def _m4_validate_enrichment_v2(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    result_path: Path,
    result: dict,
    queries: dict[str, dict],
    accepted_query_ids: set[str],
    calls: list[dict],
    records: list[dict],
    identities: set,
    errors: list[str],
) -> dict | None:
    label = str(result_path)
    manifest = result.get("enrichment_manifest")
    if not _v3_keys(manifest, M4_V2_MANIFEST_KEYS, set(), f"{label}: enrichment_manifest", errors):
        return None
    log_relative = manifest.get("enriched_candidate_log")
    handoff_relative = manifest.get("publication_number_handoff")
    epo_relative = manifest.get("epo_abstract_evidence_file")
    require(all(isinstance(value, str) and value for value in (log_relative, handoff_relative, epo_relative)), f"{label}: v2 enrichment pointers are invalid", errors)
    registered = set(attempt.get("artifact_files", [])) if isinstance(attempt.get("artifact_files"), list) else set()
    if not all(isinstance(value, str) and value in registered for value in (log_relative, handoff_relative, epo_relative)):
        errors.append(f"{label}: v2 enrichment pointers must be registered current-attempt artifacts")
        return None
    log_path = resolve_under(task_dir, log_relative, f"{label}: enriched_candidate_log", errors) if isinstance(log_relative, str) else None
    handoff_path = resolve_under(task_dir, handoff_relative, f"{label}: publication_number_handoff", errors) if isinstance(handoff_relative, str) else None
    epo_path = resolve_under(task_dir, epo_relative, f"{label}: epo_abstract_evidence_file", errors) if isinstance(epo_relative, str) else None
    if log_path is None or handoff_path is None or epo_path is None:
        return None
    require(is_under(log_path, attempt_dir) and not is_under(log_path, attempt_dir / "evidence"), f"{label}: v2 enriched log must be outside evidence", errors)
    require(is_under(handoff_path, attempt_dir) and not is_under(handoff_path, attempt_dir / "evidence"), f"{label}: publication handoff must be inside attempt and outside evidence", errors)
    require(is_under(epo_path, attempt_dir / "evidence"), f"{label}: EPO abstract evidence must stay under current attempt/evidence", errors)

    materialize_calls = [call for call in calls if call.get("role") == "materialize" and call.get("query_id") in accepted_query_ids]
    require(len(materialize_calls) == len(accepted_query_ids), f"{label}: v2 enrichment requires one materialize per accepted P002 query", errors)
    query_languages = {query_id: query.get("scope", {}).get("language") for query_id, query in queries.items()}
    raw_occurrences: list[dict] = []
    for call in materialize_calls:
        relative = call.get("evidence_file")
        path = resolve_under(task_dir, relative, f"{label}: P002 materialize source", errors) if isinstance(relative, str) else None
        if path is None or not is_under(path, attempt_dir / "evidence"):
            errors.append(f"{label}: P002 materialize evidence must stay under current attempt/evidence")
            continue
        loaded = _v3_read_json(path, f"{label}: P002 source {relative!r}", errors)
        if loaded is None:
            continue
        _, evidence = loaded
        response = evidence.get("response") if isinstance(evidence, dict) else None
        body = response.get("body") if isinstance(response, dict) else None
        try:
            envelope = _strict_json_loads(body) if isinstance(body, str) else None
        except (json.JSONDecodeError, _DuplicateJSONKey):
            envelope = None
        data = _v3_normalize_patsnap_search_data(envelope.get("data") if isinstance(envelope, dict) else None)
        require(isinstance(response, dict) and type(response.get("http_status")) is int and 200 <= response["http_status"] < 300 and isinstance(envelope, dict) and envelope.get("status") is True and envelope.get("error_code") == 0 and data is not None, f"{label}: P002 materialize response is invalid", errors)
        raw_results = data.get("results") if data is not None else None
        if not isinstance(raw_results, list):
            errors.append(f"{label}: P002 materialize {relative!r} results are invalid")
            continue
        for index, item in enumerate(raw_results):
            identity_errors: list[str] = []
            identity = _m4_identity(item, f"{label}: P002 {relative!r} results[{index}]", identity_errors)
            publication_number = _m4_v2_result_publication(item, f"{label}: P002 {relative!r} results[{index}]", identity_errors)
            errors.extend(identity_errors)
            if identity is not None and publication_number is not None:
                raw_occurrences.append({
                    "language": query_languages.get(call.get("query_id")),
                    "query_id": call.get("query_id"),
                    "evidence_file": relative,
                    "result_index": index,
                    "identity": identity,
                    "publication_number": publication_number,
                    "item": item,
                })

    try:
        projected_candidates = CONVERTER.expected_candidates(raw_occurrences)
    except CONVERTER.ConversionError as exc:
        errors.append(f"{label}: P002 handoff projection is invalid: {exc}")
        projected_candidates = []

    def provenance_key(value: dict) -> tuple[str, str, str, int]:
        return tuple(value[field] for field in ("language", "query_id", "evidence_file", "result_index"))

    occurrence_by_provenance = {
        provenance_key({field: occurrence[field] for field in M4_PROVENANCE_KEYS}): occurrence
        for occurrence in raw_occurrences
    }
    expected_candidates = []
    expected_by_key: dict[str, dict] = {}
    first_order: list[str] = []
    for projected in projected_candidates:
        references = [projected["primary_provenance"], *projected["supplemental_provenance"]]
        retained = [occurrence_by_provenance.get(provenance_key(reference)) for reference in references]
        require(all(occurrence is not None for occurrence in retained), f"{label}: P002 handoff projection references unknown provenance", errors)
        retained = [occurrence for occurrence in retained if occurrence is not None]
        if not retained:
            continue
        try:
            identity = CONVERTER.identity_for_candidate(projected, retained)
        except CONVERTER.ConversionError as exc:
            errors.append(f"{label}: P002 handoff candidate identity is invalid: {exc}")
            continue
        candidate = {**projected, "identity": identity}
        expected_candidates.append(candidate)
        expected_by_key[candidate["candidate_key"]] = candidate
        first_order.append(candidate["candidate_key"])

    loaded_handoff = _m4_load_artifact(handoff_path, f"{label}: publication_number_handoff", identities, errors)
    if loaded_handoff is None:
        return None
    _, handoff = loaded_handoff
    if not isinstance(handoff, dict) or not _v3_keys(handoff, M4_V2_HANDOFF_KEYS, set(), f"{label}: publication_number_handoff", errors) or handoff.get("schema_version") != "patsnap-publication-number-handoff-v1" or not isinstance(handoff.get("candidates"), list):
        errors.append(f"{label}: publication_number_handoff schema is invalid")
        return None
    handoff_projection = []
    for index, candidate in enumerate(handoff["candidates"]):
        item_label = f"{label}: publication_number_handoff.candidates[{index}]"
        if not _v3_keys(candidate, {"candidate_key", "publication_number", "primary_provenance", "supplemental_provenance"}, set(), item_label, errors):
            continue
        publication_number = _m4_v2_publication(candidate.get("publication_number"))
        require(publication_number is not None, f"{item_label}: publication_number is invalid", errors)
        primary = _m4_provenance(candidate.get("primary_provenance"), f"{item_label}.primary_provenance", errors)
        supplemental = candidate.get("supplemental_provenance")
        require(isinstance(supplemental, list), f"{item_label}: supplemental_provenance must be an array", errors)
        supplemental_refs = []
        for ref_index, ref in enumerate(supplemental if isinstance(supplemental, list) else []):
            parsed = _m4_provenance(ref, f"{item_label}.supplemental_provenance[{ref_index}]", errors)
            if parsed is not None:
                supplemental_refs.append(parsed)
        handoff_projection.append({
            "candidate_key": candidate.get("candidate_key"),
            "publication_number": publication_number,
            "primary_provenance": primary,
            "supplemental_provenance": supplemental_refs,
        })
    expected_projection = [{
        "candidate_key": candidate["candidate_key"],
        "publication_number": candidate["publication_number"],
        "primary_provenance": (candidate["primary_provenance"]["language"], candidate["primary_provenance"]["query_id"], candidate["primary_provenance"]["evidence_file"], candidate["primary_provenance"]["result_index"]),
        "supplemental_provenance": [(ref["language"], ref["query_id"], ref["evidence_file"], ref["result_index"]) for ref in candidate["supplemental_provenance"]],
    } for candidate in expected_candidates]
    actual_projection = [{
        "candidate_key": candidate["candidate_key"],
        "publication_number": candidate["publication_number"],
        "primary_provenance": candidate["primary_provenance"],
        "supplemental_provenance": candidate["supplemental_provenance"],
    } for candidate in handoff_projection]
    require(len(actual_projection) == len(expected_projection), f"{label}: handoff candidate count is not P002-derived", errors)
    for index, (actual, expected) in enumerate(zip(actual_projection, expected_projection)):
        require(actual["candidate_key"] == expected["candidate_key"] and actual["publication_number"] == expected["publication_number"] and actual["primary_provenance"] == expected["primary_provenance"] and actual["supplemental_provenance"] == expected["supplemental_provenance"], f"{label}: handoff candidate[{index}] is not an exact immutable P002 handoff", errors)

    loaded_epo = _m4_load_artifact(epo_path, f"{label}: EPO abstract evidence", identities, errors)
    if loaded_epo is None:
        return None
    _, epo = loaded_epo
    if not isinstance(epo, dict) or not _v3_keys(epo, M4_V2_EPO_KEYS, set(), f"{label}: EPO abstract evidence", errors):
        return None
    require(epo.get("schema_version") == "epo-patent-abstracts-evidence-v1" and epo.get("evidence_schema_version") == 1 and epo.get("provider") == "epo" and epo.get("tool") == "get_patent_abstracts" and _v3_recorded_at(epo.get("recorded_at")) and isinstance(epo.get("call_receipt"), str) and re.fullmatch(r"[0-9a-f]{64}", epo.get("call_receipt", "")) is not None, f"{label}: EPO abstract evidence identity/schema is invalid", errors)
    p002_times = [
        datetime.fromisoformat(record["recorded_at"].replace("Z", "+00:00"))
        for record in records
        if _v3_recorded_at(record.get("recorded_at"))
    ]
    if p002_times and _v3_recorded_at(epo.get("recorded_at")):
        require(
            datetime.fromisoformat(epo["recorded_at"].replace("Z", "+00:00")) > max(p002_times),
            f"{label}: EPO abstract evidence must follow all bilingual P002 evidence",
            errors,
        )
    require(_m4_v2_receipt(epo) == epo.get("call_receipt"), f"{label}: EPO abstract evidence call_receipt mismatch", errors)
    request = epo.get("request")
    if not _v3_keys(request, M4_V2_EPO_REQUEST_KEYS, set(), f"{label}: EPO abstract request", errors):
        return None
    cutoff = result.get("prior_art_cutoff_date")
    require(_v3_date(cutoff), f"{label}: prior_art_cutoff_date is invalid", errors)
    require(request.get("method") == "POST" and request.get("path") == "/published-data/publication/docdb/biblio" and request.get("content_type") == "text/plain" and request.get("accept") == "application/exchange+xml" and request.get("output_file") == str(epo_path) and request.get("publication_numbers") == [candidate["publication_number"] for candidate in expected_candidates], f"{label}: EPO abstract request is not bound to handoff order", errors)
    batches = epo.get("batches")
    require(isinstance(batches, list), f"{label}: EPO batches must be an array", errors)
    batch_numbers: list[str] = []
    for index, batch in enumerate(batches if isinstance(batches, list) else []):
        item_label = f"{label}: EPO batch[{index}]"
        if not _v3_keys(batch, M4_V2_EPO_BATCH_KEYS, set(), item_label, errors):
            continue
        numbers, docdb, body, response = batch.get("publication_numbers"), batch.get("docdb_numbers"), batch.get("request_body"), batch.get("response")
        require(isinstance(numbers, list) and 1 <= len(numbers) <= 100 and all(isinstance(value, str) for value in numbers) and isinstance(docdb, list) and len(docdb) == len(numbers) and all(isinstance(value, str) for value in docdb) and isinstance(body, str) and body == "\n".join(docdb), f"{item_label}: EPO batch size/body is invalid", errors)
        if isinstance(numbers, list):
            batch_numbers.extend(numbers)
        if not _v3_keys(response, {"http_status", "body"}, set(), f"{item_label}.response", errors):
            continue
        require(type(response.get("http_status")) is int and 200 <= response["http_status"] < 300 and isinstance(response.get("body"), str), f"{item_label}.response is invalid", errors)
    require(batch_numbers == request.get("publication_numbers"), f"{label}: EPO batches do not cover handoff order exactly", errors)
    raw_projection = None
    try:
        raw_projection = _m4_v2_project_epo_batches(batches, request.get("publication_numbers", []), cutoff)
    except (TypeError, ValueError, ET.ParseError) as exc:
        errors.append(f"{label}: EPO batch evidence cannot be projected deterministically: {exc}")

    results = epo.get("results")
    require(isinstance(results, list) and len(results) == len(expected_candidates), f"{label}: EPO result count must equal handoff count", errors)
    if isinstance(results, list):
        require(
            [item.get("requested_publication_number") if isinstance(item, dict) else None for item in results] == request.get("publication_numbers"),
            f"{label}: EPO results must follow caller input order",
            errors,
        )
        if raw_projection is not None:
            def canonical_epo_status_projection(items: list[dict]) -> list[dict]:
                normalized: list[dict] = []
                for item in items:
                    value = dict(item)
                    if value.get("status") == "publication_not_found":
                        value["status"] = "provider_no_record"
                    normalized.append(value)
                return normalized
            require(canonical_epo_status_projection(results) == canonical_epo_status_projection(raw_projection), f"{label}: EPO results are not the exact raw XML input-order projection", errors)
    result_by_publication: dict[str, tuple[int, dict]] = {}
    unavailable_keys: set[str] = set()
    for index, item in enumerate(results if isinstance(results, list) else []):
        item_label = f"{label}: EPO results[{index}]"
        if not _v3_keys(item, {"requested_publication_number", "status"}, M4_V2_EPO_RESULT_KEYS - {"requested_publication_number", "status"}, item_label, errors):
            continue
        requested = _m4_v2_publication(item.get("requested_publication_number"))
        status = item.get("status")
        require(requested is not None and status in {"found", "abstract_unavailable", "publication_date_unavailable", "provider_no_record", "publication_not_found"}, f"{item_label}: EPO result identity/status is invalid", errors)
        if requested is None:
            continue
        require(requested not in result_by_publication, f"{item_label}: duplicate EPO requested publication", errors)
        if requested not in {candidate["publication_number"] for candidate in expected_candidates}:
            errors.append(f"{item_label}: EPO result is extra to the handoff")
            continue
        result_by_publication[requested] = (index, item)
        if status in {"abstract_unavailable", "publication_date_unavailable", "provider_no_record", "publication_not_found"}:
            unavailable_keys.add(next(candidate["candidate_key"] for candidate in expected_candidates if candidate["publication_number"] == requested))
        if status in {"found", "abstract_unavailable"}:
            actual = _m4_v2_publication(item.get("publication_number"))
            require(actual == requested, f"{item_label}: EPO actual publication is not the requested publication", errors)
            require(isinstance(cutoff, str) and _v3_date(item.get("publication_date")) and item["publication_date"] < cutoff, f"{item_label}: EPO publication_date must be real and strictly before the cutoff", errors)
            if status == "found":
                require(isinstance(item.get("abstract"), str) and item["abstract"].strip(), f"{item_label}: found result must have a non-empty abstract", errors)
            else:
                require(not item.get("abstract") or not str(item.get("abstract")).strip(), f"{item_label}: unavailable result must not carry a non-empty abstract", errors)
        if status == "publication_date_unavailable":
            actual = _m4_v2_publication(item.get("publication_number"))
            require(actual == requested, f"{item_label}: EPO date-unavailable result publication does not match the request", errors)
            require(not any(item.get(field) for field in ("abstract", "abstract_language", "title", "publication_date")), f"{item_label}: date-unavailable result must not carry abstract/title/date", errors)

    loaded_log = _m4_load_artifact(log_path, f"{label}: enriched_candidate_log", identities, errors)
    if loaded_log is None:
        return None
    _, log = loaded_log
    if not isinstance(log, dict) or not _v3_keys(log, M4_V2_LOG_KEYS, set(), f"{label}: enriched_candidate_log", errors) or log.get("schema_version") != "patsnap-enriched-candidate-log-v2" or not isinstance(log.get("candidates"), list):
        errors.append(f"{label}: v2 enriched candidate log schema is invalid")
        return None
    candidate_by_key: dict[str, dict] = {}
    for index, candidate in enumerate(log["candidates"]):
        item_label = f"{label}: enriched v2 candidate[{index}]"
        if not _v3_keys(candidate, M4_V2_CANDIDATE_KEYS, set(), item_label, errors):
            continue
        key = candidate.get("candidate_key")
        require(isinstance(key, str) and key in expected_by_key and key not in candidate_by_key, f"{item_label}: candidate_key is not P002-derived or duplicated", errors)
        if isinstance(key, str) and key in expected_by_key and key not in candidate_by_key:
            candidate_by_key[key] = candidate
    require([candidate.get("candidate_key") for candidate in log["candidates"] if isinstance(candidate, dict)] == first_order, f"{label}: v2 candidate order is not P002 order", errors)
    require(set(candidate_by_key) == set(expected_by_key), f"{label}: v2 candidates omit or add P002 identities", errors)
    for key, candidate in candidate_by_key.items():
        expected = expected_by_key[key]
        item_label = f"{label}: enriched v2 candidate {key!r}"
        identity = candidate.get("identity")
        require(isinstance(identity, dict) and set(identity) <= M4_LOG_IDENTITY_KEYS and identity == expected["identity"], f"{item_label}: identity is not bound to P002", errors)
        require(_m4_v2_publication(candidate.get("publication_number")) == expected["publication_number"], f"{item_label}: publication_number is not bound to handoff", errors)
        require(candidate.get("primary_provenance") == expected["primary_provenance"] and candidate.get("supplemental_provenance") == expected["supplemental_provenance"], f"{item_label}: PatSnap provenance changed", errors)
        reference = candidate.get("epo_abstract")
        if not _v3_keys(reference, M4_V2_EPO_REF_KEYS, set(), f"{item_label}.epo_abstract", errors):
            continue
        result_ref = result_by_publication.get(expected["publication_number"])
        require(
            result_ref is not None
            and reference.get("evidence_file") == epo_relative
            and reference.get("response_index") == result_ref[0]
            and _m4_canonical_epo_status(reference.get("status")) == _m4_canonical_epo_status(result_ref[1].get("status")),
            f"{item_label}: EPO abstract pointer is not exact",
            errors,
        )
    require(len(result_by_publication) == len(expected_candidates), f"{label}: EPO results must include one status for every handoff publication", errors)
    return {"log": log, "candidates": candidate_by_key, "epo": epo, "p002_calls": calls, "abstract_unavailable_keys": sorted(unavailable_keys)}


def _m4_validate_epo_fallback(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    result_path: Path,
    result: dict,
    identities: set,
    errors: list[str],
) -> list[tuple[str, str, str, int, str]] | None:
    search_queries = result.get("search_queries")
    epo_queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    require(isinstance(epo_queries, list), f"{result_path}: selected EPO fallback requires search_queries.epo", errors)
    if not isinstance(epo_queries, list):
        return None
    accepted_ids: set[str] = set()
    expected: list[tuple[str, str, str, int, str]] = []
    valid = True
    for index, query in enumerate(epo_queries):
        label = f"{result_path}: EPO fallback query[{index}]"
        if not isinstance(query, dict):
            errors.append(f"{label}: query must be an object")
            valid = False
            continue
        if query.get("accepted") is not True:
            continue
        query_id = query.get("query_id")
        require(isinstance(query_id, str) and bool(query_id) and query_id not in accepted_ids, f"{label}: accepted EPO query_id must be unique and non-empty", errors)
        if not isinstance(query_id, str) or not query_id or query_id in accepted_ids:
            valid = False
            continue
        accepted_ids.add(query_id)
        pointers = [field for field in M4_EPO_POINTER_FIELDS if isinstance(query.get(field), str) and query[field]]
        require(len(pointers) == 1, f"{label}: accepted EPO query needs exactly one log_file/evidence_file pointer", errors)
        if len(pointers) != 1:
            valid = False
            continue
        relative = query[pointers[0]]
        require(isinstance(attempt.get("artifact_files"), list) and relative in attempt["artifact_files"], f"{label}: raw EPO output is not registered in Search attempt", errors)
        path = resolve_under(task_dir, relative, label, errors)
        if path is None or not is_under(path, attempt_dir / "evidence"):
            errors.append(f"{label}: raw EPO output must stay under the Search attempt/evidence directory")
            valid = False
            continue
        loaded = _m4_load_artifact(path, label, identities, errors)
        if loaded is None:
            valid = False
            continue
        raw_bytes, output = loaded
        if not _v3_keys(output, M4_EPO_OUTPUT_KEYS, {"provider_response"}, f"{label}: SearchOutput", errors):
            valid = False
            continue
        request = output.get("request")
        if not _v3_keys(request, M4_EPO_REQUEST_KEYS, M4_EPO_REQUEST_OPTIONAL_KEYS, f"{label}: SearchOutput.request", errors):
            valid = False
            continue
        cql = query.get("cql")
        cutoff = query.get("cutoff")
        max_results = query.get("max_results")
        query_total = query.get("total_results")
        query_keywords = query.get("original_keywords")
        raw_sha256 = query.get("raw_sha256")
        request_valid = (
            isinstance(cql, str) and bool(cql.strip())
            and _v3_date(cutoff)
            and type(max_results) is int and 1 <= max_results <= 80
            and type(query_total) is int and 1 <= query_total <= 80
            and isinstance(query_keywords, str) and bool(query_keywords.strip())
            and isinstance(raw_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", raw_sha256) is not None
            and type(output.get("evidence_schema_version")) is int and output["evidence_schema_version"] == M4_EPO_SCHEMA_VERSION
            and isinstance(output.get("query_id"), str) and output["query_id"] == query_id
            and output.get("query_id") == output.get("query_sha256")
            and all(isinstance(request.get(field), str) for field in ("original_keywords", "normalized_cql", "cutoff", "output_path"))
            and type(request.get("max_results")) is int
        )
        require(request_valid, f"{label}: accepted query/raw request metadata types are invalid", errors)
        if not request_valid:
            valid = False
            continue
        query_hash = _m4_framed_sha256("epo-search-query-v1", request["normalized_cql"])
        request_hash = _m4_framed_sha256(
            "epo-search-request-v1",
            request["original_keywords"],
            request["normalized_cql"],
            request["cutoff"],
            str(request["max_results"]),
            request["output_path"],
        )
        binding_valid = (
            request["original_keywords"] == query_keywords
            and request["normalized_cql"] == cql
            and request["cutoff"] == cutoff
            and request["max_results"] == max_results
            and request["output_path"] == str(path)
            and output.get("query_sha256") == query_hash
            and output.get("request_sha256") == request_hash
            and hashlib.sha256(raw_bytes).hexdigest() == raw_sha256
        )
        require(binding_valid, f"{label}: accepted EPO query is not bound to tool-owned request/hash/path", errors)
        if not binding_valid:
            valid = False
            continue
        results = output.get("results")
        total_results = output.get("total_results")
        range_value = output.get("range")
        result_set_valid = isinstance(results, list) and 1 <= len(results) <= 80 and type(total_results) is int and 1 <= total_results <= 80 and len(results) <= total_results and total_results == query_total and range_value == f"1-{len(results)}"
        require(result_set_valid, f"{label}: raw EPO SearchOutput must bind accepted total and contain a real 1..80 result set", errors)
        if not result_set_valid:
            valid = False
            continue
        seen_candidates: set[str] = set()
        for result_index, item in enumerate(results):
            item_label = f"{label}: results[{result_index}]"
            if not _v3_keys(item, M4_EPO_RESULT_KEYS, {"publication_date"}, item_label, errors):
                valid = False
                continue
            candidate_key = item.get("id")
            item_valid = (
                isinstance(item.get("id"), str)
                and item["id"].strip()
                and all(isinstance(item.get(field), str) for field in ("title", "abstract"))
                and type(item.get("rank")) is int and item["rank"] == result_index + 1
                and ("publication_date" not in item or isinstance(item.get("publication_date"), str))
            )
            require(item_valid, f"{item_label}: EPO result identity/title/abstract types are invalid", errors)
            if not item_valid:
                valid = False
                continue
            if not isinstance(candidate_key, str) or not candidate_key.strip() or candidate_key in seen_candidates:
                valid = False
                continue
            seen_candidates.add(candidate_key)
            expected.append(("epo", query_id, candidate_key, result_index + 1, relative))
    return expected if valid else None


def _m4_validate_v2_bounded_window(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    round_state: dict,
    result_path: Path,
    result: dict,
    errors: list[str],
    expected_cutoff: str | None = None,
) -> set[str] | None:
    """Validate an opt-in EPO candidate window carried by a legacy-shaped v2 result.

    ``bounded_window_v1`` keeps the original 80-result/hash contract.  The
    newer ``screen_batches_320_v1`` policy uses the same v2 output shape but
    derives provider-call usage from each raw output and permits a 320-result
    accepted union.
    """
    marker_present = any(
        isinstance(owner, dict) and owner.get("epo_candidate_policy") is not None
        for owner in (attempt, round_state, result)
    )
    if not marker_present:
        return None
    policy = _m4_candidate_policy(attempt, round_state, result, result_path, errors)
    if policy not in EPO_CANDIDATE_POLICIES:
        return None
    screen_batches = policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES

    search_queries = result.get("search_queries")
    epo_queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    require(isinstance(epo_queries, list) and bool(epo_queries), f"{result_path}: bounded v2 EPO policy requires search_queries.epo", errors)
    if not isinstance(epo_queries, list):
        return None
    require(len(epo_queries) <= V4_MAX_EPO_CALLS, f"{result_path}: bounded v2 EPO call budget cannot exceed 6 calls", errors)
    api_calls = result.get("api_calls")
    require(
        isinstance(api_calls, dict) and type(api_calls.get("epo_search")) is int,
        f"{result_path}: {policy} v2 api_calls.epo_search must be an integer",
        errors,
    )
    require(
        isinstance(expected_cutoff, str) and _v3_date(expected_cutoff),
        f"{result_path}: bounded v2 policy requires an authoritative prior-art cutoff",
        errors,
    )
    cutoff = result.get("prior_art_cutoff_date")
    require(
        isinstance(cutoff, str)
        and isinstance(expected_cutoff, str)
        and cutoff == expected_cutoff,
        f"{result_path}: bounded v2 result cutoff must equal the authoritative prior-art cutoff",
        errors,
    )

    identities: set = set()
    accepted_candidate_ids: set[str] = set()
    truncated_records: list[dict] = []
    provider_calls_used = 0
    for index, query in enumerate(epo_queries):
        label = f"{result_path}: bounded v2 EPO query[{index}]"
        if not isinstance(query, dict):
            errors.append(f"{label}: query must be an object")
            continue
        pointers = [field for field in M4_EPO_POINTER_FIELDS if isinstance(query.get(field), str) and query[field]]
        require(len(pointers) == 1, f"{label}: bounded v2 query needs exactly one log_file/evidence_file pointer", errors)
        if len(pointers) != 1:
            continue
        relative = query[pointers[0]]
        require(
            isinstance(attempt.get("artifact_files"), list) and relative in attempt["artifact_files"],
            f"{label}: raw EPO output is not registered in Search attempt",
            errors,
        )
        path = resolve_under(task_dir, relative, label, errors)
        if path is None or not is_under(path, attempt_dir / "evidence"):
            errors.append(f"{label}: raw EPO output must stay under the Search attempt/evidence directory")
            continue

        canonical_query = dict(query)
        canonical_query["evidence_file"] = relative
        call = {"evidence_file": relative}
        record = _v4_epo_raw_call(
            task_dir,
            attempt_dir,
            attempt,
            result_path,
            call,
            canonical_query,
            expected_cutoff if isinstance(expected_cutoff, str) else "",
            identities,
            errors,
            policy,
        )
        if record is None:
            continue
        provider_calls_used += record["provider_calls_used"]
        if record["accepted"]:
            accepted_candidate_ids.update(record["candidate_ids"])
        truncated_records.append(record)

    truncated_query_ids = _m4_effective_truncated_query_ids(truncated_records, policy)
    if screen_batches:
        require(
            isinstance(api_calls, dict)
            and api_calls.get("epo_search") == provider_calls_used
            and provider_calls_used <= V4_MAX_EPO_CALLS,
            f"{result_path}: {policy} v2 api_calls.epo_search must equal raw provider_calls_used and stay within 6",
            errors,
        )
    else:
        require(
            isinstance(api_calls, dict) and api_calls.get("epo_search") == len(epo_queries),
            f"{result_path}: bounded v2 api_calls.epo_search must equal the EPO query count",
            errors,
        )
    require(
        len(accepted_candidate_ids) <= (M4_SCREEN_BATCH_MAX if screen_batches else 80),
        f"{result_path}: {policy} accepted EPO candidate union exceeds the {(M4_SCREEN_BATCH_MAX if screen_batches else 80)}-document round budget",
        errors,
    )
    expected_unavailable_positions = [
        {"query_id": record["query_id"], "positions": record["unavailable_positions"]}
        for record in truncated_records if record.get("unavailable_positions")
    ]
    diagnostics = result.get("query_diagnostics")
    if expected_unavailable_positions:
        require(
            isinstance(diagnostics, dict)
            and diagnostics.get("unavailable_positions") == expected_unavailable_positions,
            f"{result_path}: bounded v2 query_diagnostics must preserve unavailable provider positions",
            errors,
        )
    elif isinstance(diagnostics, dict):
        require(
            "unavailable_positions" not in diagnostics,
            f"{result_path}: bounded v2 query_diagnostics cannot invent unavailable provider positions",
            errors,
        )
    if isinstance(diagnostics, dict):
        require(
            diagnostics.get("truncated_query_ids") == truncated_query_ids
            and diagnostics.get("truncated") is bool(truncated_query_ids),
            f"{result_path}: bounded v2 query_diagnostics must record the returned-window truncation",
            errors,
        )
    else:
        summary = result.get("summary")
        summary_valid = (
            isinstance(summary, dict)
            and summary.get("truncated") is bool(truncated_query_ids)
        )
        require(summary_valid, f"{result_path}: bounded v2 result must record truncation in query_diagnostics or summary", errors)
    return accepted_candidate_ids


def _m4_candidate_id(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for field in ("candidate_key", "id", "doc_id", "publication_number", "pn"):
            candidate_id = value.get(field)
            if isinstance(candidate_id, str) and candidate_id.strip():
                return candidate_id.strip()
    return None


def _m4_authoritative_search_candidates(
    task_dir: Path,
    search_result: dict,
    search_attempt_dir: Path,
    result_path: Path,
    errors: list[str],
) -> tuple[list[str], dict[str, dict]] | None:
    """Read candidate content and order from accepted Search raw evidence."""
    records: dict[str, dict] = {}
    search_queries = search_result.get("search_queries")
    epo_queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    for query in epo_queries if isinstance(epo_queries, list) else []:
        if not isinstance(query, dict) or query.get("accepted") is not True:
            continue
        pointer = next((query.get(field) for field in M4_EPO_POINTER_FIELDS if isinstance(query.get(field), str) and query.get(field)), None)
        path = resolve_under(task_dir, pointer, f"{result_path}: ordered EPO candidate evidence", errors) if pointer else None
        if path is None or not is_under(path, search_attempt_dir / "evidence"):
            continue
        raw = load_json(path, errors)
        for item in raw.get("results", []) if isinstance(raw, dict) else []:
            candidate_id = _m4_candidate_id(item)
            if not candidate_id or candidate_id in records or not isinstance(item, dict):
                continue
            record = {
                "candidate_key": candidate_id,
                "id": candidate_id,
                "title": item.get("title"),
                "abstract": item.get("abstract"),
                "rank": item.get("rank"),
                "query_id": query.get("query_id"),
                "evidence_file": pointer,
            }
            for field in M4_SCREEN_CANDIDATE_OPTIONAL_KEYS:
                if field in item:
                    record[field] = item[field]
            records[candidate_id] = record

    authoritative_ids = list(records)
    ordered_field = "orderedPN" if "orderedPN" in search_result else "ordered_pn" if "ordered_pn" in search_result else None
    if ordered_field is not None:
        declared = search_result.get(ordered_field)
        declared_ids: list[str] = []
        require(isinstance(declared, list), f"{result_path}: {ordered_field} must be an array when present", errors)
        for index, item in enumerate(declared if isinstance(declared, list) else []):
            candidate_id = _m4_candidate_id(item)
            require(
                isinstance(candidate_id, str) and bool(candidate_id),
                f"{result_path}: {ordered_field}[{index}] must carry a publication number",
                errors,
            )
            if isinstance(candidate_id, str) and candidate_id:
                require(
                    candidate_id not in declared_ids,
                    f"{result_path}: {ordered_field} contains duplicate candidate {candidate_id!r}",
                    errors,
                )
                if candidate_id not in declared_ids:
                    declared_ids.append(candidate_id)
        require(
            declared_ids == authoritative_ids,
            f"{result_path}: {ordered_field} must exactly match the ordered accepted Search raw candidates",
            errors,
        )
        if declared_ids != authoritative_ids:
            return None
    return authoritative_ids, records


def _m4_v2_ordered_candidate_ids(
    task_dir: Path,
    attempt_dir: Path,
    search_attempt: dict,
    search_result: dict,
    result_path: Path,
    errors: list[str],
) -> list[str]:
    """Read the authoritative accepted raw PN sequence used for Screen batches."""
    candidates = _m4_authoritative_search_candidates(
        task_dir, search_result, attempt_dir, result_path, errors,
    )
    return candidates[0] if candidates is not None else []


def _m4_validate_v2_screen_candidates(
    task_dir: Path,
    result_path: Path,
    state: dict,
    screen_attempt: dict,
    result: dict,
    errors: list[str],
    *,
    round_state: dict | None = None,
) -> None:
    """Bind a bounded v2 Screen's business partitions to selected Search raw IDs.

    v2 keeps its historical output shape and therefore has no v4 ranking list.
    For the opt-in bounded policy, the selected Search evidence is the sole
    candidate universe: every accepted raw EPO ID must occur exactly once in
    one of the six v2 business partitions, and full-text queues may only refer
    to that universe.  Markerless historical v2 results intentionally bypass
    this check.
    """
    rounds = state.get("rounds") if isinstance(state, dict) else None
    if round_state is None:
        round_id = result.get("round_id")
        screen_task_key = result.get("task_key")
        matches = [
            value
            for value in (rounds.values() if isinstance(rounds, dict) else [])
            if isinstance(value, dict)
            and value.get("screen_task_key") == screen_task_key
        ]
        if len(matches) == 1:
            round_state = matches[0]
        elif isinstance(rounds, dict) and isinstance(round_id, str) and isinstance(rounds.get(round_id), dict):
            round_state = rounds[round_id]
        else:
            round_state = {}

    round_marker = round_state.get("epo_candidate_policy") if isinstance(round_state, dict) else None
    screen_marker = screen_attempt.get("epo_candidate_policy") if isinstance(screen_attempt, dict) else None
    result_marker = result.get("epo_candidate_policy") if isinstance(result, dict) else None
    marker_present = any(value is not None for value in (round_marker, screen_marker, result_marker))

    tasks = state.get("tasks") if isinstance(state, dict) else None
    search_task_key = round_state.get("search_task_key") if isinstance(round_state, dict) else None
    search_task = tasks.get(search_task_key) if isinstance(tasks, dict) and isinstance(search_task_key, str) else None
    selected_search_attempt_id = search_task.get("selected_attempt") if isinstance(search_task, dict) else None
    search_attempts = search_task.get("attempts") if isinstance(search_task, dict) else None
    search_attempt_matches = [
        item
        for item in (search_attempts if isinstance(search_attempts, list) else [])
        if isinstance(item, dict) and item.get("attempt_id") == selected_search_attempt_id
    ]
    search_attempt = search_attempt_matches[0] if len(search_attempt_matches) == 1 else None
    search_marker = search_attempt.get("epo_candidate_policy") if isinstance(search_attempt, dict) else None

    if not marker_present and search_marker is None:
        return
    require(
        isinstance(round_state, dict) and bool(round_state),
        f"{result_path}: bounded v2 Screen requires an authoritative Search/Screen round",
        errors,
    )
    require(
        isinstance(round_state, dict) and result.get("task_key") in _m4_round_task_keys(round_state, "screen"),
        f"{result_path}: bounded v2 Screen task is not an authoritative task for this round",
        errors,
    )
    require(
        isinstance(search_task_key, str) and isinstance(search_task, dict) and search_task.get("agent") == "search",
        f"{result_path}: bounded v2 Screen cannot resolve the authoritative Search task",
        errors,
    )
    require(
        len(search_attempt_matches) == 1 and isinstance(search_attempt, dict)
        and search_attempt.get("status") in {"completed", "late_completed"},
        f"{result_path}: bounded v2 Screen selected Search attempt is not completed",
        errors,
    )
    if not isinstance(search_attempt, dict) or len(search_attempt_matches) != 1:
        return

    search_output_file = search_attempt.get("output_file")
    search_path = resolve_under(task_dir, search_output_file, f"{result_path}: selected Search output", errors)
    search_attempt_dir = resolve_under(task_dir, search_attempt.get("attempt_dir"), f"{result_path}: selected Search attempt_dir", errors)
    search_result = load_json(search_path, errors) if search_path is not None else None
    if search_path is None or search_attempt_dir is None or not isinstance(search_result, dict):
        return
    require(
        search_result.get("retrieval_contract_version") == 2
        and search_result.get("task_key") == search_task_key
        and search_result.get("attempt_id") == selected_search_attempt_id
        and search_result.get("round_id") == result.get("round_id")
        and search_result.get("search_goal") in {"novelty_search", "common_knowledge_evidence"},
        f"{result_path}: bounded v2 Screen selected Search result identity/goal is invalid",
        errors,
    )
    accepted_candidate_ids = _m4_validate_v2_bounded_window(
        task_dir,
        search_attempt_dir,
        search_attempt,
        round_state if isinstance(round_state, dict) else {},
        search_path,
        search_result,
        errors,
        state.get("prior_art_cutoff_date") if isinstance(state.get("prior_art_cutoff_date"), str) else None,
    )
    if accepted_candidate_ids is None:
        return
    if round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        authoritative_candidates = _m4_authoritative_search_candidates(
            task_dir,
            search_result,
            search_attempt_dir,
            result_path,
            errors,
        )
        if authoritative_candidates is None:
            return
        ordered_ids, expected_candidates = authoritative_candidates
        require(
            set(ordered_ids) == accepted_candidate_ids,
            f"{result_path}: ordered Search raw candidates must equal the accepted Search candidate set",
            errors,
        )
        batch_index = _m4_validate_screen_batch_input(
            task_dir,
            result_path,
            state,
            screen_attempt,
            round_state,
            result.get("round_id"),
            result.get("task_key"),
            expected_ids=ordered_ids,
            expected_candidates=expected_candidates,
            expected_input_metadata={
                "search_task_key": search_task_key,
                "search_attempt_id": selected_search_attempt_id,
                "screen_task_key": result.get("task_key"),
                "screen_attempt_id": screen_attempt.get("attempt_id"),
                "search_result_file": search_output_file,
                **({"search_diagnostics": search_result["query_diagnostics"]}
                   if isinstance(search_result.get("query_diagnostics"), dict)
                   and search_result["query_diagnostics"].get("unavailable_positions") else {}),
            },
            attempt_dir=(
                resolve_under(task_dir, screen_attempt.get("attempt_dir"), f"{result_path}: Screen attempt_dir", errors)
                if isinstance(screen_attempt, dict) else None
            ),
            errors=errors,
        )
        if batch_index is None:
            return
        start = batch_index * M4_SCREEN_BATCH_SIZE
        accepted_candidate_ids = set(ordered_ids[start:start + M4_SCREEN_BATCH_SIZE])

    if round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        availability_gap = bool(
            isinstance(search_result.get("query_diagnostics"), dict)
            and search_result["query_diagnostics"].get("unavailable_positions")
        )
        if availability_gap:
            require(
                result.get("coverage_gap_exists") is True,
                f"{result_path}: unavailable provider positions require coverage_gap_exists=true",
                errors,
            )
            if "coverage_complete" in result:
                require(
                    result.get("coverage_complete") is False,
                    f"{result_path}: unavailable provider positions require coverage_complete=false",
                    errors,
                )

    def partition_ids(field: str) -> list[str]:
        value = result.get(field)
        require(isinstance(value, list), f"{result_path}: bounded v2 Screen {field} must be an array", errors)
        values: list[str] = []
        for index, item in enumerate(value if isinstance(value, list) else []):
            label = f"{result_path}: {field}[{index}]"
            if field == "duplicate_doc_ids":
                candidate_id = item
            else:
                candidate_id = item.get("doc_id") if isinstance(item, dict) else None
            require(
                isinstance(candidate_id, str) and bool(candidate_id),
                f"{label}: bounded v2 Screen partition item must carry a non-empty doc_id",
                errors,
            )
            if isinstance(candidate_id, str) and candidate_id:
                values.append(candidate_id)
        require(
            len(values) == len(set(values)),
            f"{result_path}: bounded v2 Screen {field} contains duplicate candidate IDs",
            errors,
        )
        return values

    partition_fields = (
        "high_relevance",
        "low_relevance",
        "not_relevant",
        "duplicate_doc_ids",
        "unassessed",
        "excluded_results",
    )
    partition_values = {field: partition_ids(field) for field in partition_fields}
    all_partition_ids = [candidate_id for values in partition_values.values() for candidate_id in values]
    require(
        len(all_partition_ids) == len(set(all_partition_ids)),
        f"{result_path}: bounded v2 Screen candidate partitions must be mutually exclusive",
        errors,
    )
    actual_candidate_ids = set(all_partition_ids)
    require(
        actual_candidate_ids == accepted_candidate_ids,
        f"{result_path}: bounded v2 Screen partitions must exactly cover selected Search accepted raw candidates",
        errors,
    )

    fulltext_ids: list[str] = []
    for field in ("need_fulltext", "optional_fulltext"):
        value = result.get(field)
        require(isinstance(value, list), f"{result_path}: bounded v2 Screen {field} must be an array", errors)
        for index, item in enumerate(value if isinstance(value, list) else []):
            label = f"{result_path}: {field}[{index}]"
            candidate_id = item.get("doc_id") if isinstance(item, dict) else None
            require(
                isinstance(candidate_id, str) and candidate_id in accepted_candidate_ids,
                f"{label}: bounded v2 Screen fulltext candidate is outside the selected Search raw candidate set",
                errors,
            )
            if isinstance(candidate_id, str):
                fulltext_ids.append(candidate_id)
    require(
        len(fulltext_ids) == len(set(fulltext_ids)),
        f"{result_path}: bounded v2 Screen fulltext queues contain duplicate candidate IDs",
        errors,
    )


def _v3_probe_state(state: dict, record: dict) -> None:
    total = record["total"]
    if total == 0:
        state.update(over=0, cap=100, last_accepted=None)
        return
    if state["cap"] == 100:
        if 0 < total <= 100:
            state["over"] = 0
            state["last_accepted"] = record
            return
        state["last_accepted"] = None
        state["over"] += 1
        if state["over"] >= 2:
            state["cap"] = 150
        return
    if 0 < total <= 150:
        state["last_accepted"] = record
    else:
        state["last_accepted"] = None


def _v3_patsnap_track(query: dict) -> str | None:
    scope = query.get("scope") if isinstance(query, dict) else None
    if not isinstance(scope, dict):
        return None
    if scope.get("language") == "zh":
        return "zh"
    expression = query.get("expression_source")
    if expression == "translation_variants_en":
        return "machine"
    if expression in {"feature_native_en", "synonyms_en", "feature_native_en+synonyms_en"}:
        return "native"
    return None


def _v3_relation_target_batches(route_targets: set[str] | list[str]) -> list[list[str]]:
    """Partition authoritative targets into deterministic, executable relation batches."""
    remaining = sorted(route_targets)
    if len(remaining) <= V3_RELATION_BATCH_SIZE:
        return [remaining] if remaining else []
    batches: list[list[str]] = []
    while len(remaining) > V3_RELATION_BATCH_SIZE:
        size = 2 if len(remaining) == V3_RELATION_BATCH_SIZE + 1 else V3_RELATION_BATCH_SIZE
        batches.append(remaining[:size])
        remaining = remaining[size:]
    if remaining:
        batches.append(remaining)
    return batches


def _v3_validate_relation_suite(query_by_id: dict[str, dict], route_targets: set[str]) -> list[str]:
    """Require one zh/machine/native relation triplet per deterministic target batch."""
    if len(route_targets) <= 1:
        return []
    relation_queries = [
        query
        for query in query_by_id.values()
        if query.get("scope", {}).get("purpose") == "gap_technical_relation"
    ]
    expected_batches = [tuple(batch) for batch in _v3_relation_target_batches(route_targets)]
    by_batch: dict[tuple[str, ...], list[dict]] = {batch: [] for batch in expected_batches}
    errors: list[str] = []
    for query in relation_queries:
        targets = query.get("scope", {}).get("target_feature_ids")
        key = tuple(targets) if isinstance(targets, list) else ()
        if key in by_batch:
            by_batch[key].append(query)
        else:
            errors.append("P002 relation query target batch is not the deterministic route partition")
    if len(relation_queries) != len(expected_batches) * 3:
        errors.append("P002 relation suite must contain exactly three tracks per target batch")
    for batch, queries in by_batch.items():
        if len(queries) != 3:
            errors.append(f"P002 relation batch {list(batch)!r} must contain zh, machine, and native tracks")
            continue
        tracks = {_v3_patsnap_track(query) for query in queries}
        if tracks != {"zh", "machine", "native"}:
            errors.append(f"P002 relation batch {list(batch)!r} must contain zh, machine, and native tracks")
    return errors


def _v3_validate_expansion_prerequisite(
    query_by_id: dict[str, dict],
    calls: list[dict],
    records: list[dict],
    states: dict[str, dict],
    route_targets: set[str],
) -> list[str]:
    """Enforce the same-attempt relation-zero gate for compiler expansions."""
    expansion_ids = [
        query_id
        for query_id, query in query_by_id.items()
        if query.get("query_id", "").startswith("patsnap_expansion_")
    ]
    if not expansion_ids:
        return []

    errors: list[str] = []

    def require_local(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    relation_ids = [
        query_id
        for query_id, query in query_by_id.items()
        if query.get("scope", {}).get("purpose") == "gap_technical_relation"
    ]
    relation_batches = _v3_relation_target_batches(route_targets)
    expected_relation_count = len(relation_batches) * 3
    require_local(len(relation_ids) == expected_relation_count, "P002 expansion requires all three tracks for every relation target batch")
    require_local(len(expansion_ids) == 3, "P002 expansion requires all three proximity queries")
    errors.extend(_v3_validate_relation_suite(query_by_id, route_targets))

    expansion_targets = [set(query_by_id[qid].get("scope", {}).get("target_feature_ids", [])) for qid in expansion_ids]
    expanded_target_union = set().union(*expansion_targets) if expansion_targets else set()
    require_local(all(len(targets) == 1 for targets in expansion_targets) and len(expanded_target_union) == 1 and expanded_target_union <= route_targets, "P002 expansion must select one route target")

    relation_tracks = {_v3_patsnap_track(query_by_id[qid]) for qid in relation_ids}
    expansion_tracks = {_v3_patsnap_track(query_by_id[qid]) for qid in expansion_ids}
    require_local(relation_tracks == {"zh", "machine", "native"}, "P002 relation queries must contain zh, machine, and native tracks")
    require_local(expansion_tracks == {"zh", "machine", "native"}, "P002 expansion queries must contain zh, machine, and native tracks")

    relation_calls = [(index, call) for index, call in enumerate(calls) if call.get("query_id") in relation_ids]
    expansion_calls = [(index, call) for index, call in enumerate(calls) if call.get("query_id") in expansion_ids]
    require_local(len(relation_calls) == expected_relation_count and all(call.get("role") == "probe" for _, call in relation_calls), "P002 relation phase must probe every relation track")
    require_local(bool(expansion_calls) and (not relation_calls or max(index for index, _ in relation_calls) < min(index for index, _ in expansion_calls)), "P002 expansion must follow the relation phase")

    relation_records = [record for record in records if record.get("query_id") in relation_ids]
    require_local(
        len(relation_records) == expected_relation_count
        and all(record.get("role") == "probe" and not record.get("error") and record.get("total") == 0 for record in relation_records),
        "P002 expansion requires every relation track to be a typed-zero probe",
    )
    require_local(all(states.get(query_id, {}).get("last_accepted") is None for query_id in relation_ids), "P002 relation phase must not materialize or accept before expansion")
    return errors


def _v3_validate_patsnap_call_order(query_by_id: dict[str, dict], calls: list[dict]) -> list[str]:
    errors: list[str] = []
    last_phase, last_track = 0, -1
    track_order = {"zh": 0, "machine": 1, "native": 2}
    for call in calls:
        query = query_by_id.get(call.get("query_id"))
        if query is None:
            continue
        phase = 1 if query.get("query_id", "").startswith("patsnap_expansion_") else 0
        track = track_order.get(_v3_patsnap_track(query), 3)
        if (phase, track) < (last_phase, last_track):
            errors.append("P002 calls must be ordered zh, machine, native within each phase")
        last_phase, last_track = phase, track
    return errors


def validate_search_v3_attempt(task_dir: Path, attempt_dir: Path, result_path: Path, task_key: str, attempt_id: str, task: dict, attempt: dict, state: dict, result: dict, errors: list[str], *, require_enrichment: bool = False) -> tuple[list[tuple[str, str, str, int, str]], dict | None, dict[str, int], dict[str, object]] | None:
    label = str(result_path)
    if not _v3_keys(result, V3_RESULT_REQUIRED_KEYS, V3_RESULT_OPTIONAL_KEYS, label, errors): return None
    require(type(result.get("retrieval_contract_version")) is int and result.get("retrieval_contract_version") == 3 and result.get("task_key") == task_key and result.get("attempt_id") == attempt_id and result.get("search_goal") == "gap_search", f"{label}: Search v3 identity/goal is invalid", errors)
    m4_binding = isinstance(state.get("contract_version"), int) and state.get("contract_version") >= 5
    binding = _m4_authoritative_round(state, task_key, "search", result_path, result, errors) if m4_binding else None
    if m4_binding and binding is None:
        return None
    round_id, round_state = binding if binding is not None else (result.get("round_id"), {})
    if m4_binding and round_id == state.get("current_patent_gap_round_id"):
        _m4_reject_current_retired_bibliography(attempt_dir, result_path, errors)
    require(isinstance(round_state, dict) and type(round_state.get("retrieval_contract_version")) is int and round_state.get("retrieval_contract_version") == 3, f"{label}: Search v3 requires the explicit round migration marker 3", errors)
    if not isinstance(round_state, dict) or round_state.get("retrieval_contract_version") != 3:
        return None
    if not isinstance(result.get("round_id"), str) or not isinstance(result.get("gap_route_id"), str):
        errors.append(f"{label}: round_id/gap_route_id must be strings")
        return None
    features = _v3_feature_context(task_dir, state, result_path, result, task, attempt_id, errors)
    route = _v3_route_context(task_dir, state, result_path, result, set(features or {}), task_key, round_id, round_state, errors) if features is not None else None
    if features is None or route is None: return None
    cutoff, route_targets, retrieval_targets = route
    queries, calls = result.get("patsnap_queries"), result.get("patsnap_calls")
    require(isinstance(queries, list) and bool(queries) and isinstance(calls, list) and bool(calls), f"{label}: patsnap_queries/calls must be non-empty arrays", errors)
    if not isinstance(queries, list) or not isinstance(calls, list): return None
    by_query = {}
    for query in queries:
        valid = _v3_validate_query(result_path, query, features, result["gap_route_id"], retrieval_targets, errors)
        if valid is not None:
            require(valid["query_id"] not in by_query, f"{label}: query_id is duplicated", errors)
            by_query[valid["query_id"]] = valid
    target_union = set().union(*(set(query["scope"]["target_feature_ids"]) for query in by_query.values()))
    require(target_union == retrieval_targets, f"{label}: query target union must equal retrieval_target_feature_ids", errors)
    errors.extend(_v3_validate_relation_suite(by_query, retrieval_targets))
    states = {qid: {"cap": 100, "over": 0, "last_accepted": None} for qid in by_query}
    identities, records = set(), []
    inherited = _v3_inherited_evidence_bindings(
        task_dir, state, task_key, attempt_id, attempt, result_path, result, errors,
    )
    used_inherited: set[str] = set()
    for call in calls:
        if not _v3_keys(call, {"query_id", "role", "evidence_file"}, set(), f"{label}: patsnap_call", errors): continue
        qid, role, evidence_file = call.get("query_id"), call.get("role"), call.get("evidence_file")
        if not (isinstance(qid, str) and qid in by_query and isinstance(role, str) and role in {"probe", "materialize"} and isinstance(evidence_file, str) and evidence_file):
            errors.append(f"{label}: patsnap_call identity/role is invalid")
            continue
        source = inherited.get(evidence_file)
        expected_sha256 = None
        if source is None:
            evidence_attempt_dir, evidence_attempt = attempt_dir, attempt
        else:
            evidence_attempt_dir, evidence_attempt, entry = source
            require(entry.get("query_id") == qid and entry.get("role") == role, f"{label}: inherited evidence call does not match its manifest entry", errors)
            used_inherited.add(evidence_file)
            expected_sha256 = entry["sha256"]
        record = _v3_evidence(
            task_dir,
            evidence_attempt_dir,
            evidence_attempt,
            call,
            by_query[qid],
            cutoff,
            result_path,
            errors,
            identities,
            expected_sha256,
        )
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
    require(used_inherited == set(inherited), f"{label}: inherited evidence manifest must exactly match used calls", errors)
    errors.extend(_v3_validate_patsnap_call_order(by_query, calls))
    errors.extend(_v3_validate_expansion_prerequisite(by_query, calls, records, states, retrieval_targets))
    for qid, qstate in states.items():
        require(any(record.get("query_id") == qid and record.get("role") == "probe" for record in records), f"{label}: query {qid!r} has no probe call", errors)
    languages = {by_query[record["query_id"]]["scope"]["language"] for record in records if record["query_id"] in by_query}
    require(languages == {"zh", "en"}, f"{label}: both zh and en tracks are required", errors)
    accepted = [qstate["last_accepted"] for qstate in states.values() if qstate["last_accepted"] is not None]
    accepted_query_ids = {query_id for query_id, qstate in states.items() if qstate["last_accepted"] is not None}
    caps = {query_id: qstate["cap"] for query_id, qstate in states.items()}
    accepted_feature_ids: set[str] = set()
    for query_id, qstate in states.items():
        if qstate["last_accepted"] is not None:
            accepted_feature_ids.update(by_query[query_id]["scope"]["target_feature_ids"])
    for query in result.get("search_queries", {}).get("epo", []) if isinstance(result.get("search_queries"), dict) else []:
        if isinstance(query, dict) and query.get("accepted") is True:
            basis_ids = query.get("basis_feature_ids")
            require(is_unique_string_list(basis_ids), f"{label}: accepted EPO query basis must be a unique string array", errors)
            accepted_feature_ids.update(feature_id for feature_id in basis_ids if isinstance(feature_id, str) and feature_id in target_union)
    query_diagnostics = _m4_query_diagnostics(by_query, states, result)
    if require_enrichment or "query_diagnostics" in result:
        _m4_validate_query_diagnostics(result_path, result, query_diagnostics, errors)
    diagnostics = {
        "features": features,
        "route_targets": route_targets,
        "retrieval_targets": retrieval_targets,
        "accepted_feature_ids": accepted_feature_ids,
        **query_diagnostics,
    }
    fallback_keys = {key for key in ("fallback_reason", "fallback_source_files", "search_queries", "query_diversity") if key in result}
    if require_enrichment and accepted:
        require(not any(record.get("error") for record in records), f"{label}: accepted PatSnap enrichment cannot follow P002 errors", errors)
        require(not fallback_keys and "enrichment_manifest" in result, f"{label}: selected accepted PatSnap requires enrichment_manifest and no EPO fallback fields", errors)
        if "enrichment_manifest" not in result:
            return [], None, caps, diagnostics
        enrichment = _m4_validate_enrichment_v2(task_dir, attempt_dir, attempt, result_path, result, by_query, accepted_query_ids, calls, records, identities, errors) if isinstance(result.get("enrichment_manifest"), dict) and "publication_number_handoff" in result["enrichment_manifest"] else _m4_validate_enrichment(task_dir, attempt_dir, attempt, result_path, result, by_query, accepted_query_ids, calls, records, identities, errors)
        return [], enrichment, caps, diagnostics
    if accepted and not require_enrichment:
        require(not any(record.get("error") and states[record["query_id"]]["last_accepted"] is None for record in records), f"{label}: query with provider error has no accepted probe", errors)
        require(not fallback_keys, f"{label}: accepted PatSnap cannot contain fallback/EPO fields", errors)
        enrichment = None
        if "enrichment_manifest" in result:
            enrichment = _m4_validate_enrichment_v2(task_dir, attempt_dir, attempt, result_path, result, by_query, accepted_query_ids, calls, records, identities, errors) if isinstance(result.get("enrichment_manifest"), dict) and "publication_number_handoff" in result["enrichment_manifest"] else _m4_validate_enrichment(task_dir, attempt_dir, attempt, result_path, result, by_query, accepted_query_ids, calls, records, identities, errors)
        return [], enrichment, caps, diagnostics
    require("enrichment_manifest" not in result, f"{label}: EPO fallback cannot contain enrichment_manifest", errors)
    reason, sources = result.get("fallback_reason"), result.get("fallback_source_files")
    require(isinstance(reason, str) and isinstance(sources, list), f"{label}: no accepted result needs fallback_reason/source_files", errors)
    if not isinstance(reason, str) or not isinstance(sources, list): return [], None, caps, diagnostics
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
    epo_expected = []
    if require_enrichment:
        epo_expected = _m4_validate_epo_fallback(task_dir, attempt_dir, attempt, result_path, result, identities, errors)
        if epo_expected is None:
            return [], None, caps, diagnostics
    return epo_expected, None, caps, diagnostics


def _v4_epo_failure_class(value: object) -> str | None:
    """Classify an EPO provider failure without treating zero results as one."""
    if not isinstance(value, dict):
        return None
    explicit = value.get("failure_class")
    if isinstance(explicit, str) and explicit in {"provider_failure", "transport_failure", "service_failure"}:
        return explicit
    marker = value.get("error_type")
    marker_text = marker.casefold() if isinstance(marker, str) else ""
    error = value.get("error")
    if isinstance(error, dict):
        nested = error.get("type") or error.get("kind") or error.get("class")
        if isinstance(nested, str):
            marker_text = f"{marker_text} {nested.casefold()}"
        if isinstance(error.get("message"), str):
            marker_text = f"{marker_text} {error['message'].casefold()}"
    elif isinstance(error, str):
        marker_text = f"{marker_text} {error.casefold()}"
    status = value.get("http_status")
    if isinstance(status, int) and (status < 200 or status >= 300):
        return "service_failure"
    if any(token in marker_text for token in ("transport", "timeout", "connection", "network")):
        return "transport_failure"
    if any(token in marker_text for token in ("service", "http", "gateway", "rate_limit")):
        return "service_failure"
    if any(token in marker_text for token in ("provider", "payload", "schema", "decode", "error")):
        return "provider_failure"
    status_value = value.get("status")
    if isinstance(status_value, str) and status_value in {
        "provider_failure", "transport_failure", "service_failure",
    }:
        return status_value
    return None


def _v4_runtime_failure_projection(attempt: object) -> dict | None:
    """Project the one coordinator-recorded runtime failure retained by v4."""
    if not isinstance(attempt, dict) or not isinstance(attempt.get("failure"), dict):
        return None
    failure = attempt["failure"]
    if failure.get("error_code") != V4_RUNTIME_FAILURE_CODE:
        return None
    return {
        "error_code": V4_RUNTIME_FAILURE_CODE,
        "failure_origin": "runtime",
        "preserved_valid_evidence": failure.get("preserved_valid_evidence"),
        "provider_calls_used": failure.get("provider_calls_used"),
    }


def _v4_validate_runtime_failure_receipt(value: object, label: str, errors: list[str]) -> dict | None:
    """Validate a local receipt without treating it as provider/EPO evidence."""
    if value is None:
        return None
    require(isinstance(value, dict), f"{label}: runtime_failure must be an object", errors)
    if not isinstance(value, dict):
        return None
    if not _v3_keys(value, V4_RUNTIME_FAILURE_KEYS, set(), label, errors):
        return dict(value)
    require(
        value.get("error_code") == V4_RUNTIME_FAILURE_CODE,
        f"{label}: runtime_failure.error_code is invalid",
        errors,
    )
    require(
        value.get("failure_origin") == "runtime",
        f"{label}: runtime_failure.failure_origin must be runtime",
        errors,
    )
    require(
        value.get("preserved_valid_evidence") is True,
        f"{label}: runtime_failure must preserve valid evidence",
        errors,
    )
    require(
        type(value.get("provider_calls_used")) is int and value.get("provider_calls_used") >= 0,
        f"{label}: runtime_failure.provider_calls_used must be a non-negative integer",
        errors,
    )
    return dict(value)


def _v4_registered_attempt(state: object, task_key: str, attempt_id: str) -> dict | None:
    """Find the authoritative attempt in state, including its live status."""
    if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
        return None
    task = state["tasks"].get(task_key)
    attempts = task.get("attempts") if isinstance(task, dict) else None
    if not isinstance(attempts, list):
        return None
    return next(
        (
            item for item in attempts
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ),
        None,
    )


def _v4_epo_query_track(query: dict) -> str | None:
    purpose = query.get("purpose")
    return _m4_epo_track(purpose)


def _m4_validate_unavailable_positions(
    output: dict,
    label: str,
    *,
    start_position: int,
    coverage_end: int,
    result_count: int,
    total_results: int,
    errors: list[str],
) -> list[int]:
    """Validate provider positions explicitly marked unavailable by OPS.

    The positions are absolute provider positions, not candidate ranks.  They
    are optional for backward compatibility, but when present they must be a
    non-empty, strictly increasing list inside the provider window.  A missing
    publication number never becomes a synthetic candidate; the count check
    only proves that the provider slot was covered.
    """
    if "unavailable_positions" not in output:
        return []
    positions = output.get("unavailable_positions")
    valid = isinstance(positions, list) and bool(positions) and all(type(item) is int and item > 0 for item in positions)
    require(
        valid,
        f"{label}: unavailable_positions must be a non-empty array of positive integers",
        errors,
    )
    if not valid:
        return []
    canonical = list(positions)
    strictly_increasing = canonical == sorted(set(canonical))
    require(
        strictly_increasing,
        f"{label}: unavailable_positions must be strictly increasing and unique",
        errors,
    )
    in_window = all(start_position <= item <= coverage_end for item in canonical)
    require(
        in_window,
        f"{label}: unavailable_positions must stay inside provider positions {start_position}-{coverage_end}",
        errors,
    )
    covered_span = coverage_end - start_position + 1 if coverage_end >= start_position else 0
    require(
        result_count + len(canonical) <= covered_span,
        f"{label}: results plus unavailable_positions exceed covered provider positions",
        errors,
    )
    if result_count == 0:
        require(
            len(canonical) == covered_span,
            f"{label}: an all-unavailable page must mark every covered provider position",
            errors,
        )
    require(
        total_results > 0,
        f"{label}: unavailable_positions cannot accompany a zero provider total",
        errors,
    )
    return canonical


def _v4_epo_raw_call(
    task_dir: Path,
    attempt_dir: Path,
    attempt: dict,
    result_path: Path,
    call: dict,
    query: dict,
    cutoff: str,
    identities: set,
    errors: list[str],
    candidate_policy: str | None = None,
) -> dict | None:
    """Validate one immutable EPO SearchOutput and return derived call facts."""
    label = f"{result_path}: EPO call {call.get('evidence_file')!r}"
    screen_batches = candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES
    relative = call.get("evidence_file")
    require(
        isinstance(relative, str) and bool(relative)
        and isinstance(attempt.get("artifact_files"), list)
        and relative in attempt["artifact_files"],
        f"{label}: evidence_file is not a registered artifact",
        errors,
    )
    path = resolve_under(task_dir, relative, label, errors)
    if path is None or not is_under(path, attempt_dir / "evidence"):
        errors.append(f"{label}: evidence must stay under the current Search attempt/evidence")
        return None
    loaded = _m4_load_artifact(path, label, identities, errors)
    if loaded is None:
        return None
    raw, output = loaded
    if not isinstance(output, dict):
        errors.append(f"{label}: SearchOutput must be an object")
        return None
    schema = output.get("evidence_schema_version")
    require(
        type(schema) is int and schema == M4_EPO_SCHEMA_VERSION,
        f"{label}: EPO evidence version mismatch; expected evidence_schema_version 3",
        errors,
    )
    if type(schema) is not int or schema != M4_EPO_SCHEMA_VERSION:
        return None
    request = output.get("request")
    require(isinstance(request, dict), f"{label}: EPO SearchOutput.request must be an object", errors)
    if not isinstance(request, dict):
        return None
    request_fields = ("original_keywords", "normalized_cql", "cutoff", "max_results", "output_path")
    require(
        all(isinstance(request.get(field), str) for field in request_fields[:2] + request_fields[2:3] + request_fields[4:])
        and type(request.get("max_results")) is int,
        f"{label}: EPO request metadata types are invalid",
        errors,
    )
    if not (
        isinstance(request.get("original_keywords"), str)
        and isinstance(request.get("normalized_cql"), str)
        and isinstance(request.get("cutoff"), str)
        and isinstance(request.get("output_path"), str)
        and type(request.get("max_results")) is int
    ):
        return None
    max_results = request["max_results"]
    normalized_cql = request["normalized_cql"]
    original_keywords = request["original_keywords"]
    start_position = request.get("start_position", 1)
    if screen_batches:
        require(
            type(start_position) is int and start_position >= 1,
            f"{label}: screen_batches_320_v1 start_position must be a positive integer",
            errors,
        )
        if type(start_position) is not int or start_position < 1:
            start_position = 1
    elif "start_position" in request:
        require(
            type(start_position) is int and start_position == 1,
            f"{label}: legacy EPO evidence cannot use a non-default start_position",
            errors,
        )
    require(
        request["cutoff"] == cutoff and _v3_date(request["cutoff"])
        and 1 <= max_results <= (M4_SCREEN_QUERY_MAX if screen_batches else 80)
        and request["output_path"] == str(path),
        f"{label}: EPO request cutoff/limit/output binding is invalid",
        errors,
    )
    query_id = output.get("query_id")
    provider_calls_used = output.get("provider_calls_used", 1)
    continuation_error = output.get("continuation_error")
    retrieved_through = output.get("retrieved_through")
    if screen_batches:
        # The first 100-result provider request is always present.  A
        # continuation contributes the second provider call; old one-call
        # evidence may omit the field and defaults to one for compatibility.
        require(
            type(provider_calls_used) is int and 1 <= provider_calls_used <= 2,
            f"{label}: screen_batches_320_v1 provider_calls_used must be 1 or 2",
            errors,
        )
        require(
            continuation_error is None or (isinstance(continuation_error, str) and bool(continuation_error.strip())),
            f"{label}: continuation_error must be a non-empty string when present",
            errors,
        )
        if provider_calls_used == 1:
            require(
                continuation_error is None,
                f"{label}: provider_calls_used=1 cannot carry continuation_error",
                errors,
            )
        if continuation_error is not None:
            require(
                output.get("status") == "partial" and provider_calls_used == 2,
                f"{label}: continuation_error requires status=partial and provider_calls_used=2",
                errors,
            )
        elif output.get("status") == "partial":
            require(
                False,
                f"{label}: status=partial requires continuation_error",
                errors,
            )
    elif type(provider_calls_used) is not int or provider_calls_used < 1:
        provider_calls_used = 1
    else:
        # Legacy raw files do not carry this field; the historical contract
        # counts one provider call per raw output.
        provider_calls_used = 1
    query_hash = _m4_framed_sha256("epo-search-query-v1", normalized_cql)
    request_hash = _m4_framed_sha256(
        "epo-search-request-v1", original_keywords, normalized_cql,
        request["cutoff"], str(max_results), request["output_path"],
    )
    if screen_batches:
        # This policy intentionally binds identity to the explicit query/raw
        # paths and normalized CQL.  Provider-generated hashes are retained
        # when present but are not a gate, because the merged continuation raw
        # is the authoritative evidence object.
        hash_binding_valid = isinstance(query_id, str) and bool(query_id)
    else:
        hash_binding_valid = (
            isinstance(query_id, str) and query_id == query_hash
            and output.get("query_sha256") == query_hash
            and output.get("request_sha256") == request_hash
            and hashlib.sha256(raw).hexdigest() == query.get("raw_sha256")
        )
    require(hash_binding_valid, f"{label}: EPO query/request/raw hash binding is invalid", errors)
    require(
        query.get("query_id") == query_id
        and query.get("cql") == normalized_cql
        and query.get("original_keywords") == original_keywords
        and query.get("cutoff") == cutoff
        and query.get("max_results") == max_results
        and (not screen_batches or query.get("start_position", 1) == start_position)
        and query.get("evidence_file") == relative,
        f"{label}: canonical query is not bound to the EPO request",
        errors,
    )
    if not hash_binding_valid:
        return None

    failure_class = _v4_epo_failure_class(output)
    if failure_class is not None:
        outcome = failure_class
        require(
            isinstance(output.get("results"), list)
            and output.get("results") == []
            and output.get("total_results") == 0
            and output.get("range") == "1-0"
            and query.get("total_results") == 0,
            f"{label}: failed EPO SearchOutput must carry the typed empty result shape",
            errors,
        )
        require(query.get("accepted") is False, f"{label}: failed EPO call cannot be accepted", errors)
        require(
            "unavailable_positions" not in output and "unavailable_positions" not in query,
            f"{label}: failed EPO call cannot carry unavailable_positions from a successful page",
            errors,
        )
        if candidate_policy in {
            EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
            EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
        }:
            require(
                query.get("returned_results") == 0 and query.get("truncated") is False,
                f"{label}: candidate-window failure must derive returned_results=0 and truncated=false",
                errors,
            )
        if screen_batches:
            require(
                query.get("provider_calls_used") == provider_calls_used
                and query.get("retrieved_through") == (retrieved_through if isinstance(retrieved_through, int) else 0),
                f"{label}: failed EPO query must bind provider_calls_used/retrieved_through",
                errors,
            )
        if query.get("status") is not None:
            require(query.get("status") == "failed", f"{label}: failed EPO query status must be failed", errors)
        if query.get("outcome") is not None:
            require(query.get("outcome") == outcome, f"{label}: failed EPO query outcome is inconsistent", errors)
        if screen_batches and max_results > 100:
            require(
                type(retrieved_through) is int and retrieved_through == 0,
                f"{label}: failed screen-batches EPO call must record retrieved_through=0",
                errors,
            )
        return {
            "query_id": query_id,
            "cql": normalized_cql,
            "cutoff": request["cutoff"],
            "start_position": start_position if screen_batches else 1,
            "evidence_file": relative,
            "accepted": False,
            "outcome": outcome,
            "status": "failed",
            "total_results": 0,
            "candidate_ids": [],
            "unavailable_candidate_ids": [],
            "unavailable_positions": [],
            "failure_class": failure_class,
            "returned_results": 0,
            "truncated": False,
            "provider_calls_used": provider_calls_used,
            "continuation_error": continuation_error,
            "retrieved_through": retrieved_through if isinstance(retrieved_through, int) else 0,
        }

    required_output = {"evidence_schema_version", "query_id", "request", "results", "total_results", "range"}
    if not screen_batches:
        required_output.update({"query_sha256", "request_sha256"})
    require(required_output <= set(output), f"{label}: successful EPO SearchOutput is incomplete", errors)
    results = output.get("results")
    total_results = output.get("total_results")
    range_value = output.get("range")
    require(
        isinstance(results, list) and type(total_results) is int and total_results >= 0,
        f"{label}: EPO SearchOutput result fields are invalid",
        errors,
    )
    if not isinstance(results, list) or type(total_results) is not int or total_results < 0:
        return None
    if screen_batches:
        require(
            len(results) <= max_results <= M4_SCREEN_QUERY_MAX
            and total_results >= len(results),
            f"{label}: screen_batches_320_v1 returned count must be <= request.max_results <= 160 and total_results must cover it",
            errors,
        )
    if screen_batches:
        if max_results > 100:
            require(
                type(retrieved_through) is int,
                f"{label}: screen_batches_320_v1 raw output must record retrieved_through when max_results exceeds 100",
                errors,
            )
        if type(retrieved_through) is not int:
            retrieved_through = min(
                total_results,
                (start_position - 1) + max_results if start_position > 1 else max_results,
            )
        position_floor = (start_position - 1) + len(results)
        if not results:
            position_floor = min(start_position - 1, total_results)
        require(
            0 <= retrieved_through <= total_results
            and retrieved_through >= position_floor,
            f"{label}: retrieved_through must cover the returned candidates and stay within total_results",
            errors,
        )
        if continuation_error is not None:
            require(
                retrieved_through == start_position - 1 + 100,
                f"{label}: continuation_error must preserve the first 100 provider positions for this start_position",
                errors,
            )
    coverage_end = (
        retrieved_through
        if screen_batches and isinstance(retrieved_through, int)
        else min(total_results, start_position + max_results - 1)
    )
    unavailable_positions = _m4_validate_unavailable_positions(
        output,
        label,
        start_position=start_position,
        coverage_end=coverage_end,
        result_count=len(results),
        total_results=total_results,
        errors=errors,
    )
    expected_range = f"1-{len(results)}" if results else "1-0"
    require(range_value == expected_range, f"{label}: EPO SearchOutput.range is invalid", errors)
    candidate_ids: list[str] = []
    unavailable_ids: list[str] = []
    for index, item in enumerate(results):
        item_label = f"{label}: results[{index}]"
        require(isinstance(item, dict), f"{item_label}: result must be an object", errors)
        if not isinstance(item, dict):
            continue
        candidate_id = item.get("id")
        require(
            isinstance(candidate_id, str) and bool(candidate_id.strip())
            and isinstance(item.get("title"), str)
            and ("abstract" not in item or isinstance(item.get("abstract"), str))
            and type(item.get("rank")) is int and item.get("rank") == index + 1,
            f"{item_label}: EPO result identity/title/abstract/rank is invalid",
            errors,
        )
        if not isinstance(candidate_id, str) or not candidate_id.strip() or type(item.get("rank")) is not int:
            continue
        if screen_batches:
            # Candidate identity is the publication number only.  Title,
            # abstract, and provider metadata never participate in dedup.
            candidate_id = candidate_id.strip()
        if candidate_id in candidate_ids:
            errors.append(f"{item_label}: duplicate EPO candidate id")
            continue
        candidate_ids.append(candidate_id)
        if not isinstance(item.get("abstract"), str) or not item.get("abstract", "").strip():
            unavailable_ids.append(candidate_id)
    valid_total = (
        len(results) <= total_results
        and (
            total_results == 0 and not results
            or candidate_policy in {
                EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
                EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
            }
            and 1 <= len(results) <= max_results <= (M4_SCREEN_QUERY_MAX if screen_batches else 80)
            or candidate_policy not in {
                EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
                EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
            }
            and 1 <= total_results <= 80
            and bool(results)
        )
        and len(results) <= (M4_SCREEN_QUERY_MAX if screen_batches else 80)
    )
    if total_results == 0 and not results:
        outcome = "zero_results"
    elif unavailable_positions and total_results > 0 and not results:
        outcome = "unavailable_results"
    else:
        outcome = "accepted" if valid_total else "over_limit"
    accepted = outcome == "accepted"
    returned_results = len(results)
    truncated = total_results > (retrieved_through if screen_batches else returned_results)
    if candidate_policy in {
        EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }:
        require(
            query.get("returned_results") == returned_results
            and query.get("truncated") is truncated,
            f"{label}: candidate-window returned_results/truncated must be mechanically derived from raw SearchOutput",
            errors,
        )
    if screen_batches:
        require(
            query.get("provider_calls_used") == provider_calls_used,
            f"{label}: canonical query provider_calls_used must equal raw SearchOutput",
            errors,
        )
        require(
            query.get("retrieved_through") == retrieved_through,
            f"{label}: canonical query retrieved_through must equal raw SearchOutput",
            errors,
        )
        if continuation_error is not None:
            require(
                query.get("continuation_error") == continuation_error,
                f"{label}: canonical query continuation_error must equal raw SearchOutput",
                errors,
            )
    if "unavailable_positions" in output:
        require(
            query.get("unavailable_positions") == unavailable_positions,
            f"{label}: canonical query unavailable_positions must equal raw SearchOutput",
            errors,
        )
    else:
        require(
            "unavailable_positions" not in query,
            f"{label}: canonical query cannot invent unavailable_positions absent from raw SearchOutput",
            errors,
        )
    require(query.get("accepted") is accepted, f"{label}: query.accepted does not match EPO result count", errors)
    if query.get("status") is not None:
        expected_status = "partial" if continuation_error is not None or (accepted and unavailable_positions) else "completed"
        require(query.get("status") == expected_status, f"{label}: successful EPO query status must be {expected_status}", errors)
    if query.get("outcome") is not None:
        require(query.get("outcome") == outcome, f"{label}: EPO query outcome is inconsistent", errors)
    require(query.get("total_results") == total_results, f"{label}: query.total_results is not bound to SearchOutput", errors)
    return {
        "query_id": query_id,
        "cql": normalized_cql,
        "cutoff": request["cutoff"],
        "start_position": start_position if screen_batches else 1,
        "evidence_file": relative,
        "accepted": accepted,
        "outcome": outcome,
        "status": "partial" if continuation_error is not None or (accepted and unavailable_positions) else "completed",
        "total_results": total_results,
        "candidate_ids": candidate_ids,
        "unavailable_candidate_ids": unavailable_ids,
        "unavailable_positions": unavailable_positions,
        "failure_class": None,
        "returned_results": returned_results,
        "truncated": truncated,
        "provider_calls_used": provider_calls_used,
        "continuation_error": continuation_error,
        "retrieved_through": retrieved_through if screen_batches else returned_results,
    }


def validate_search_v4_attempt(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    task: dict,
    attempt: dict,
    state: dict,
    result: dict,
    errors: list[str],
) -> tuple[list[tuple[str, str, str, int, str]], None, dict[str, int], dict[str, object]] | None:
    """Validate the EPO-only v4 gap Search contract."""
    label = str(result_path)
    if not _v3_keys(result, V4_RESULT_REQUIRED_KEYS, V4_RESULT_OPTIONAL_KEYS, label, errors):
        return None
    require(
        type(result.get("retrieval_contract_version")) is int
        and result.get("retrieval_contract_version") == 4
        and result.get("task_key") == task_key
        and result.get("attempt_id") == attempt_id
        and result.get("search_goal") == "gap_search",
        f"{label}: Search v4 identity/goal is invalid (version mismatch)",
        errors,
    )
    runtime_failure_value = result.get("runtime_failure")
    runtime_failure = _v4_validate_runtime_failure_receipt(
        runtime_failure_value,
        f"{label}: runtime_failure",
        errors,
    )
    runtime_failure_present = isinstance(runtime_failure_value, dict)
    registered_attempt = _v4_registered_attempt(state, task_key, attempt_id)
    registered_runtime_failure = _v4_runtime_failure_projection(registered_attempt)
    if registered_runtime_failure is not None:
        registered_failure = registered_attempt.get("failure") if isinstance(registered_attempt, dict) else None
        if isinstance(registered_attempt, dict) and registered_attempt.get("status") == "running":
            require(
                isinstance(registered_failure, dict)
                and registered_failure.get("preserved_valid_evidence") is True
                and (
                    "failure_origin" not in registered_failure
                    or registered_failure.get("failure_origin") == "runtime"
                )
                and type(registered_failure.get("provider_calls_used")) is int
                and registered_failure.get("provider_calls_used") >= 0,
                f"{label}: registered EPO_EMPTY_ARGUMENT_EOF failure must preserve valid runtime evidence and provider count",
                errors,
            )
            require(
                runtime_failure_present,
                f"{label}: registered EPO_EMPTY_ARGUMENT_EOF failure requires a runtime_failure receipt",
                errors,
            )
        if runtime_failure_value is not None:
            require(
                runtime_failure == registered_runtime_failure,
                f"{label}: runtime_failure receipt does not match the registered runtime failure",
                errors,
            )
    elif runtime_failure_value is not None:
        errors.append(f"{label}: runtime_failure is not bound to a registered EPO runtime failure")
    if runtime_failure_present:
        require(
            result.get("failure_reason") == V4_RUNTIME_FAILURE_CODE,
            f"{label}: runtime_failure requires failure_reason={V4_RUNTIME_FAILURE_CODE}",
            errors,
        )
    m4_binding = isinstance(state.get("contract_version"), int) and state.get("contract_version") >= 5
    binding = _m4_authoritative_round(state, task_key, "search", result_path, result, errors) if m4_binding else None
    if m4_binding and binding is None:
        return None
    round_id, round_state = binding if binding is not None else (result.get("round_id"), {})
    require(
        isinstance(round_state, dict) and type(round_state.get("retrieval_contract_version")) is int
        and round_state.get("retrieval_contract_version") == 4,
        f"{label}: Search v4 requires the explicit round migration marker 4",
        errors,
    )
    if not isinstance(round_state, dict) or round_state.get("retrieval_contract_version") != 4:
        return None
    has_candidate_policy_marker = any(
        isinstance(owner, dict) and owner.get("epo_candidate_policy") is not None
        for owner in (attempt, round_state, result)
    )
    candidate_policy = _m4_candidate_policy(attempt, round_state, result, result_path, errors)
    if has_candidate_policy_marker and candidate_policy is None:
        return None
    if not isinstance(result.get("round_id"), str) or not isinstance(result.get("gap_route_id"), str):
        errors.append(f"{label}: round_id/gap_route_id must be strings")
        return None
    features = _v3_feature_context(task_dir, state, result_path, result, task, attempt_id, errors)
    if features is None:
        return None
    feature_ref = result.get("input_feature")
    feature_path = resolve_under(task_dir, feature_ref.get("result_file"), f"{label}: input_feature.result_file", errors) if isinstance(feature_ref, dict) else None
    loaded_feature = _v3_read_json(feature_path, f"{label}: input_feature", errors) if feature_path else None
    if loaded_feature is None or not isinstance(loaded_feature[1], dict):
        return None
    feature_result = loaded_feature[1]
    require(
        feature_result.get("retrieval_contract_version") == 3
        and feature_result.get("feature_scope") == "claim_only",
        f"{label}: v4 Search requires a selected claim-only Feature v3 result",
        errors,
    )
    route = _v3_route_context(task_dir, state, result_path, result, set(features), task_key, round_id, round_state, errors)
    if route is None:
        return None
    cutoff, route_targets, retrieval_targets = route
    search_queries = result.get("search_queries")
    epo_queries = search_queries.get("epo") if isinstance(search_queries, dict) else None
    require(isinstance(epo_queries, list) and bool(epo_queries), f"{label}: search_queries.epo must be a non-empty array", errors)
    calls = result.get("epo_calls")
    require(isinstance(calls, list) and bool(calls), f"{label}: epo_calls must be a non-empty array", errors)
    if not isinstance(epo_queries, list) or not isinstance(calls, list):
        return None
    require(len(calls) <= V4_MAX_EPO_CALLS, f"{label}: EPO call budget cannot exceed 6 calls", errors)
    if len(calls) > V4_MAX_EPO_CALLS:
        return None
    query_by_id: dict[str, dict] = {}
    # The direct EPO schema keeps the provider-independent semantic handoff
    # small: track provenance is carried by ``purpose`` and term-group
    # sources rather than by a second expression label.  The historical
    # Search result validator still checks the expression-track invariants,
    # so add its derived compatibility label only to this in-memory
    # projection.  It must never be written back into the canonical v4
    # result or accepted from the semantic handoff.
    semantic_projection_queries = []
    for item in epo_queries:
        if not isinstance(item, dict):
            semantic_projection_queries.append(item)
            continue
        purpose = item.get("purpose")
        expression_source = {
            "machine_translation_proximity": "translation_variants_en",
            "native_expression_proximity": "feature_native_en+synonyms_en",
            "functional_chain": "atomic_features",
        }.get(purpose, "gap_semantic")
        projection = dict(item)
        projection["expression_source"] = expression_source
        semantic_projection_queries.append(projection)
    semantic_projection = {
        "search_goal": "gap_search",
        "search_queries": {"epo": semantic_projection_queries},
        "query_diversity": {
            "machine_translation_track_attempted": any(isinstance(item, dict) and item.get("purpose") == "machine_translation_proximity" for item in epo_queries),
            "native_expression_track_attempted": any(isinstance(item, dict) and item.get("purpose") == "native_expression_proximity" for item in epo_queries),
            "functional_chain_track_attempted": any(isinstance(item, dict) and item.get("purpose") == "functional_chain" for item in epo_queries),
            "claim_scope_recall_query_present": any(isinstance(item, dict) and item.get("purpose") == "claim_scope_recall" and item.get("accepted") is True for item in epo_queries),
            "narrowing_terms_required_by_all_accepted_queries": [],
        },
    }
    if candidate_policy is not None:
        semantic_projection["epo_candidate_policy"] = candidate_policy
    semantic_errors: list[str] = []
    validate_search_result(result_path, semantic_projection, semantic_errors)
    errors.extend(semantic_errors)
    for index, query in enumerate(epo_queries):
        qlabel = f"{label}: search_queries.epo[{index}]"
        if not isinstance(query, dict):
            continue
        query_required_keys = {
            "query_id", "purpose", "basis_feature_ids", "term_groups",
            "mandatory_terms_not_in_feature", "cql", "accepted", "original_keywords",
            "cutoff", "max_results", "total_results", "evidence_file", "raw_sha256",
            "status", "outcome",
        }
        if candidate_policy in {
            EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
            EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
        }:
            query_required_keys.update({"returned_results", "truncated"})
            query_optional_keys = {"unavailable_positions"}
        else:
            query_optional_keys = set()
        if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
            query_required_keys.discard("raw_sha256")
            query_required_keys.update({"provider_calls_used", "retrieved_through", "start_position"})
        if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
            # Go may retain legacy hash fields for diagnostics, but the new
            # policy deliberately does not make them a validation gate.
            query_optional_keys.update({"raw_sha256", "continuation_error", "unavailable_positions"})
        require(
            _v3_keys(
                query,
                query_required_keys,
                query_optional_keys,
                qlabel,
                errors,
            ),
            f"{qlabel}: canonical v4 EPO query fields are incomplete",
            errors,
        )
        query_id = query.get("query_id")
        require(isinstance(query_id, str) and bool(query_id) and query_id not in query_by_id, f"{qlabel}: query_id must be unique and non-empty", errors)
        basis = query.get("basis_feature_ids")
        require(is_unique_string_list(basis) and set(basis) <= set(retrieval_targets), f"{qlabel}: basis_feature_ids must stay inside retrieval targets", errors)
        purpose = query.get("purpose")
        require(
            isinstance(purpose, str) and purpose in V4_QUERY_PURPOSES,
            f"{qlabel}: query purpose is invalid (observed={purpose!r}; allowed={sorted(V4_QUERY_PURPOSES)!r})",
            errors,
        )
        if isinstance(query_id, str) and query_id and query_id not in query_by_id:
            query_by_id[query_id] = query
    require(set(query_by_id) == {call.get("query_id") for call in calls if isinstance(call, dict)}, f"{label}: epo_calls must cover each canonical EPO query exactly", errors)
    if len(query_by_id) != len(calls):
        errors.append(f"{label}: epo_calls must not repeat a query")
    identities: set = set()
    records: list[dict] = []
    for index, call in enumerate(calls):
        clabel = f"{label}: epo_calls[{index}]"
        if not _v3_keys(call, V4_CALL_REQUIRED_KEYS, V4_CALL_OPTIONAL_KEYS, clabel, errors):
            continue
        require(call.get("role") == "search", f"{clabel}: v4 EPO call role must be search", errors)
        qid = call.get("query_id")
        query = query_by_id.get(qid) if isinstance(qid, str) else None
        require(isinstance(query, dict), f"{clabel}: call query_id is not a canonical query", errors)
        if not isinstance(query, dict):
            continue
        record = _v4_epo_raw_call(task_dir, attempt_dir, attempt, result_path, call, query, cutoff, identities, errors, candidate_policy)
        if record is not None:
            records.append(record)
    require(len(records) == len(calls), f"{label}: every EPO call must have one valid SearchOutput", errors)
    if len(records) != len(calls):
        return None
    record_by_id = {record["query_id"]: record for record in records}
    accepted_records = [record for record in records if record["accepted"]]
    if candidate_policy in {
        EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }:
        accepted_candidate_ids = {
            candidate_id
            for record in accepted_records
            for candidate_id in record["candidate_ids"]
        }
        require(
            len(accepted_candidate_ids) <= (M4_SCREEN_BATCH_MAX if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES else 80),
            f"{label}: {candidate_policy} accepted EPO candidate union exceeds the {(M4_SCREEN_BATCH_MAX if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES else 80)}-document round budget",
            errors,
        )
    failure_records = [record for record in records if record["failure_class"] is not None]
    zero_records = [record for record in records if record["outcome"] == "zero_results"]
    continuation_records = [record for record in records if record.get("continuation_error") is not None]
    availability_records = [record for record in records if record.get("unavailable_positions")]
    top_accepted = bool(accepted_records)
    if (failure_records or continuation_records or availability_records) and accepted_records:
        top_outcome = "accepted"
        top_status = "partial"
    elif runtime_failure_present and accepted_records:
        top_outcome = "accepted"
        top_status = "partial"
    elif accepted_records:
        top_outcome = "accepted"
        top_status = "completed"
    elif failure_records or continuation_records:
        if continuation_records:
            top_outcome = "partial_failure"
            top_status = "partial"
        else:
            classes = {record["failure_class"] for record in failure_records}
            top_outcome = next(iter(classes)) if len(classes) == 1 else "partial_failure"
            top_status = "failed"
    elif runtime_failure_present:
        top_outcome = "provider_failure"
        top_status = "failed"
    elif availability_records and all(
        record["outcome"] in {"unavailable_results", "zero_results"}
        for record in records
    ):
        top_outcome = "unavailable_results"
        top_status = "completed"
    elif zero_records and len(zero_records) == len(records):
        top_outcome = "zero_results"
        top_status = "completed"
    else:
        top_outcome = "over_limit"
        top_status = "completed"
    require(result.get("accepted") is top_accepted, f"{label}: top-level accepted is inconsistent with EPO calls", errors)
    require(result.get("status") == top_status, f"{label}: top-level status is inconsistent with EPO calls", errors)
    require(result.get("outcome") == top_outcome, f"{label}: top-level outcome is inconsistent with EPO calls", errors)
    expected_provider_calls = sum(record["provider_calls_used"] for record in records) if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES else len(calls)
    if candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        require(expected_provider_calls <= V4_MAX_EPO_CALLS, f"{label}: screen_batches_320_v1 provider call budget cannot exceed 6", errors)
    require(result.get("provider_calls_used") == expected_provider_calls, f"{label}: provider_calls_used must equal validated EPO provider calls", errors)
    require(result.get("business_round_completed") is top_accepted, f"{label}: business_round_completed must be false without accepted results", errors)
    require(result.get("substantive_round_completed") is top_accepted, f"{label}: substantive_round_completed must be false without accepted results", errors)
    closed_zero_source = (
        candidate_policy == EPO_CANDIDATE_POLICY_SCREEN_BATCHES
        and top_status == "completed" and top_outcome == "zero_results" and not top_accepted
        and bool(zero_records) and len(zero_records) == len(records)
        and _v7_closed_zero_search_receipt(
            task_dir, state, task_key, task, attempt, round_state,
            result_path, result, expected_provider_calls, errors,
        )
    )
    _m4_validate_v4_state_counters(
        result_path,
        result,
        attempt,
        round_state,
        expected_provider_calls,
        top_accepted,
        errors,
        closed_zero_source=closed_zero_source,
    )
    diagnostics = _m4_query_diagnostics(query_by_id, {qid: {"last_accepted": record_by_id[qid] if record_by_id[qid]["accepted"] else None} for qid in query_by_id}, result)
    _m4_validate_query_diagnostics(result_path, result, diagnostics, errors)
    candidate_seen: set[tuple[str, str]] = set()
    screen_candidate_seen: set[str] = set()
    expected: list[tuple[str, str, str, int, str]] = []
    unavailable_ids: set[str] = set()
    for record in records:
        # A document may be returned by more than one accepted query.  Keep
        # each (query, candidate) occurrence bound to its raw evidence, then
        # expose the first occurrence to Screen's business-level partition.
        if record["accepted"]:
            for rank, candidate_id in enumerate(record["candidate_ids"], start=1):
                occurrence = (record["query_id"], candidate_id)
                require(occurrence not in candidate_seen, f"{label}: duplicate EPO candidate occurrence", errors)
                candidate_seen.add(occurrence)
                if candidate_id not in screen_candidate_seen:
                    screen_candidate_seen.add(candidate_id)
                    expected.append(("epo", record["query_id"], candidate_id, rank, record["evidence_file"]))
                    # Screen consumes the first deterministic occurrence.  A
                    # later duplicate with a missing abstract must not erase
                    # the complete evidence attached to that first ranking;
                    # if the first occurrence is unavailable, the candidate
                    # remains unavailable even when a later duplicate has
                    # text, because the ranking is still bound to the first
                    # raw occurrence.
                    if candidate_id in record["unavailable_candidate_ids"]:
                        unavailable_ids.add(candidate_id)
    diagnostics["route_targets"] = sorted(route_targets)
    diagnostics["retrieval_targets"] = sorted(retrieval_targets)
    diagnostics["accepted_feature_ids"] = sorted({feature_id for query in epo_queries if isinstance(query, dict) and query.get("accepted") is True for feature_id in query.get("basis_feature_ids", []) if isinstance(feature_id, str)})
    diagnostics["unavailable_candidate_ids"] = sorted(unavailable_ids)
    return expected, None, {record["query_id"]: 80 for record in records}, diagnostics
def query_terms(query: dict) -> set[str]:
    terms: set[str] = set()
    for group in query.get("term_groups") if isinstance(query.get("term_groups"), list) else []:
        if isinstance(group, dict):
            values = group.get("terms")
            terms.update(str(term).strip().lower() for term in (values if isinstance(values, list) else []) if str(term).strip())
    return terms
def normalized_words(value: str) -> set[str]:
    return {word.rstrip("*") for word in re.findall(r"[a-z0-9]+\*?", value.lower())}
def term_used_in_cql(term: str, cql: str) -> bool:
    cql_words = re.findall(r"[a-z0-9]+\*?", cql.lower())
    return all(any(word == declared or word.endswith("*") and declared.startswith(word[:-1]) for word in cql_words) for declared in normalized_words(term))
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
        if isinstance(query.get("basis_feature_ids"), list) and len(query["basis_feature_ids"]) > 3:
            _advisory(False, f"{result_path}: query {purpose!r} has more than three semantic basis features", errors)
        require(bool(query.get("term_groups")), f"{result_path}: query {purpose!r} needs term_groups", errors)
        for group in query.get("term_groups", []) if isinstance(query.get("term_groups"), list) else []:
            terms = group.get("terms") if isinstance(group, dict) else None
            require(isinstance(group, dict) and is_unique_string_list(terms) and bool(group.get("source")), f"{result_path}: query {purpose!r} has invalid term_group", errors)
            if isinstance(group, dict) and isinstance(query.get("cql"), str):
                for term in terms if isinstance(terms, list) else []:
                    require(
                        term_used_in_cql(str(term), query["cql"]),
                        f"{result_path}: query {purpose!r} declares term {term!r} but does not use it in cql",
                        errors,
                    )

    modern_window_policy = result.get("epo_candidate_policy") in {
        EPO_CANDIDATE_POLICY_BOUNDED_WINDOW,
        EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
    }
    track_presence_check = _advisory if result.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES else require
    for purpose, source in EXPRESSION_PURPOSES.items():
        track_presence_check(purpose in by_purpose, f"{result_path}: missing {purpose} query", errors)
        for query in by_purpose.get(purpose, []):
            _advisory(query.get("expression_source") == source, f"{result_path}: {purpose} expression_source must use {source}", errors)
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
    for query in by_purpose.get("functional_chain", []):
        track_presence_check(
            query.get("expression_source") == "atomic_features",
            f"{result_path}: functional_chain must use claim-bound atomic_features, not technical_problem",
            errors,
        )

    if result.get("search_goal") == "novelty_search":
        track_presence_check("functional_chain" in by_purpose, f"{result_path}: novelty_search missing functional_chain query", errors)

    machine_terms = set().union(*(query_terms(q) for q in by_purpose.get("machine_translation_proximity", [])))
    native_terms = set().union(*(query_terms(q) for q in by_purpose.get("native_expression_proximity", [])))
    if machine_terms and native_terms:
        distinct_check = _advisory if modern_window_policy else require
        distinct_check(machine_terms != native_terms, f"{result_path}: machine and native tracks use identical core terms", errors)
        distinct_check(bool(machine_terms - native_terms), f"{result_path}: machine track lacks distinct translation terms", errors)
        distinct_check(bool(native_terms - machine_terms), f"{result_path}: native track lacks distinct native terms", errors)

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


def _m4_validate_screen_business(
    task_dir: Path,
    result_path: Path,
    result: dict,
    errors: list[str],
    *,
    candidate_aliases: dict[str, str] | None = None,
    selected_feature_ids: set[str] | None = None,
    accepted_feature_ids: set[str] | None = None,
    attempted_tracks: set[str] | None = None,
    accepted_tracks: set[str] | None = None,
    query_diagnostics: dict[str, object] | None = None,
    new_profile: bool = False,
    retrieval_feature_ids: set[str] | None = None,
    accepted_result_paths: set[Path] | None = None,
) -> None:
    label = str(result_path)
    _advisory(isinstance(result.get("is_valid_round"), bool), f"{label}: is_valid_round must be boolean", errors)
    require(isinstance(result.get("re_search_needed"), bool), f"{label}: re_search_needed must be boolean", errors)
    if new_profile:
        for field in ("has_actionable_candidates", "coverage_complete"):
            _advisory(isinstance(result.get(field), bool), f"{label}: {field} must be boolean in the new validation profile", errors)
    coverage = result.get("coverage_observations")
    require(isinstance(coverage, dict), f"{label}: v3 coverage_observations is required", errors)
    if not isinstance(coverage, dict):
        return
    for field in (
        "machine_translation_track_attempted", "machine_translation_track_accepted",
        "native_expression_track_attempted", "native_expression_track_accepted",
        "functional_chain_track_attempted", "functional_chain_track_accepted",
        "claim_scope_recall_query_present",
    ):
        require(isinstance(coverage.get(field), bool), f"{label}: coverage_observations.{field} must be boolean", errors)
    for field in ("covered_feature_ids", "unsearched_essential_feature_ids", "gap_features_for_search", "narrowing_terms_required_by_all_accepted_queries", "ungrounded_covered_feature_ids"):
        require(is_unique_string_list(coverage.get(field), nonempty=False), f"{label}: coverage_observations.{field} must be a unique string array", errors)
    covered_feature_ids = set(coverage.get("covered_feature_ids", [])) if isinstance(coverage.get("covered_feature_ids"), list) else set()
    if selected_feature_ids is not None:
        require(covered_feature_ids <= selected_feature_ids, f"{label}: covered_feature_ids must be selected Feature v3 IDs", errors)
    if selected_feature_ids is not None and retrieval_feature_ids is not None:
        require(retrieval_feature_ids <= selected_feature_ids, f"{label}: retrieval target IDs must be selected Feature v3 IDs", errors)
    if accepted_feature_ids is not None and retrieval_feature_ids is not None:
        require(covered_feature_ids <= accepted_feature_ids, f"{label}: covered_feature_ids must be covered by accepted Search query targets", errors)
    if attempted_tracks is not None and accepted_tracks is not None:
        require(accepted_tracks <= attempted_tracks, f"{label}: accepted Search tracks must be a subset of attempted tracks", errors)
        for track in M4_TRACK_PURPOSES:
            attempted = coverage.get(f"{track}_attempted") is True
            accepted = coverage.get(f"{track}_accepted") is True
            require(attempted == (track in attempted_tracks), f"{label}: {track}_attempted is not bound to Search provenance", errors)
            require(accepted == (track in accepted_tracks), f"{label}: {track}_accepted is not bound to Search provenance", errors)
            require(not accepted or attempted, f"{label}: {track}_accepted cannot be true without an attempted track", errors)
    if query_diagnostics is not None:
        require(coverage.get("claim_scope_recall_query_present") is query_diagnostics.get("claim_scope_recall_query_present"), f"{label}: claim_scope_recall_query_present is not bound to Search diagnostics", errors)
        require(coverage.get("narrowing_terms_required_by_all_accepted_queries") == query_diagnostics.get("narrowing_terms_required_by_all_accepted_queries"), f"{label}: narrowing_terms_required_by_all_accepted_queries is not bound to Search diagnostics", errors)
    availability_gap = bool(
        isinstance(query_diagnostics, dict)
        and query_diagnostics.get("unavailable_positions")
    )
    if availability_gap:
        require(
            result.get("coverage_gap_exists") is True,
            f"{label}: unavailable provider positions require coverage_gap_exists=true",
            errors,
        )
        if "coverage_complete" in result:
            require(
                result.get("coverage_complete") is False,
                f"{label}: unavailable provider positions require coverage_complete=false",
                errors,
            )

    rankings = result.get("candidate_rankings")
    require(isinstance(rankings, list), f"{label}: candidate_rankings must be an array", errors)
    ranked_ids = [
        item["candidate_key"]
        for item in rankings if isinstance(item, dict) and isinstance(item.get("candidate_key"), str) and item["candidate_key"]
    ] if isinstance(rankings, list) else []
    require(not rankings or ranked_ids, f"{label}: non-empty candidate_rankings needs candidate_key values", errors)
    ranked_set = set(ranked_ids)

    def ids(field: str) -> list[str]:
        value = result.get(field)
        require(isinstance(value, list), f"{label}: {field} must be an array", errors)
        values = list(value) if isinstance(value, list) else []
        require(is_unique_string_list(values, nonempty=False), f"{label}: {field} doc_ids must be unique strings", errors)
        canonical = [
            item
            for index, value in enumerate(values)
            if (item := _m4_screen_canonical_doc_id(value, candidate_aliases, f"{label}: {field}[{index}]", errors)) is not None
        ]
        require(len(canonical) == len(values), f"{label}: {field} doc_ids must be bound to ranked candidates", errors)
        require(is_unique_string_list(canonical, nonempty=False), f"{label}: {field} doc_ids must identify unique candidates", errors)
        return canonical

    high = result.get("high_relevance")
    low = result.get("low_relevance")
    not_relevant = result.get("not_relevant")
    for field, value in (("high_relevance", high), ("low_relevance", low), ("not_relevant", not_relevant)):
        require(isinstance(value, list), f"{label}: {field} must be an array", errors)
    high_ids: list[str] = []
    low_ids: list[str] = []
    high_matched_features: set[str] = set()
    for field, value, minimum, maximum, target in (("high_relevance", high, 0.8, 1.0, high_ids), ("low_relevance", low, 0.4, 0.8, low_ids)):
        for index, item in enumerate(value if isinstance(value, list) else []):
            item_label = f"{label}: {field}[{index}]"
            required = {"doc_id", "doc_type", "title", "relevance_score", "matched_features", "unmatched_features", "technical_field_match", "reason"}
            if not _v3_keys(item, required, {"target_feature_signal"}, item_label, errors):
                continue
            if "target_feature_signal" in item:
                require(isinstance(item.get("target_feature_signal"), str), f"{item_label}: target_feature_signal must be a string", errors)
            score = item.get("relevance_score")
            valid_score = isinstance(score, (int, float)) and not isinstance(score, bool) and minimum <= score <= maximum and (field != "low_relevance" or score < maximum)
            require(isinstance(item.get("doc_id"), str) and bool(item["doc_id"]) and item.get("doc_type") == "patent" and isinstance(item.get("title"), str) and isinstance(item.get("matched_features"), list) and isinstance(item.get("unmatched_features"), list) and isinstance(item.get("technical_field_match"), bool) and isinstance(item.get("reason"), str) and bool(item["reason"].strip()) and valid_score, f"{item_label}: relevance classification is invalid", errors)
            matched = item.get("matched_features") if isinstance(item, dict) else None
            unmatched = item.get("unmatched_features") if isinstance(item, dict) else None
            require(is_unique_string_list(matched, nonempty=False), f"{item_label}: matched_features must be unique strings", errors)
            require(is_unique_string_list(unmatched, nonempty=False), f"{item_label}: unmatched_features must be unique strings", errors)
            if isinstance(matched, list) and isinstance(unmatched, list):
                require(not set(matched) & set(unmatched), f"{item_label}: matched_features and unmatched_features must be mutually exclusive", errors)
                if selected_feature_ids is not None:
                    require(set(matched) <= selected_feature_ids and set(unmatched) <= selected_feature_ids, f"{item_label}: matched/unmatched features must be selected Feature v3 IDs", errors)
                if field == "high_relevance":
                    high_matched_features.update(matched)
            if isinstance(item.get("doc_id"), str):
                canonical = _m4_screen_canonical_doc_id(item["doc_id"], candidate_aliases, item_label, errors)
                target.append(canonical if canonical is not None else item["doc_id"])
    not_ids: list[str] = []
    for index, item in enumerate(not_relevant if isinstance(not_relevant, list) else []):
        item_label = f"{label}: not_relevant[{index}]"
        if _v3_keys(item, {"doc_id"}, set(), item_label, errors) and isinstance(item.get("doc_id"), str) and item["doc_id"]:
            canonical = _m4_screen_canonical_doc_id(item["doc_id"], candidate_aliases, item_label, errors)
            not_ids.append(canonical if canonical is not None else item["doc_id"])
    classified = set(high_ids) | set(low_ids) | set(not_ids)
    require(len(classified) == len(high_ids) + len(low_ids) + len(not_ids), f"{label}: classification arrays must be mutually exclusive", errors)
    actionable = bool(high_ids or low_ids or result.get("need_fulltext") or result.get("optional_fulltext"))
    if result.get("retrieval_contract_version") in {3, 4}:
        _advisory(result.get("is_valid_round") is bool(high_ids or low_ids), f"{label}: is_valid_round is independent of actionable candidates; use has_actionable_candidates", errors)
        if "has_actionable_candidates" in result:
            _advisory(result.get("has_actionable_candidates") is actionable, f"{label}: has_actionable_candidates must be derived from ranked candidates", errors)
        unavailable = result_has_unavailable_evidence(result) or availability_gap or bool(result.get("coverage_gap_exists") is True or result.get("search_gap_exists") is True)
        coverage_complete = not bool(coverage.get("unsearched_essential_feature_ids") or coverage.get("ungrounded_covered_feature_ids") or coverage.get("narrowing_terms_required_by_all_accepted_queries") or unavailable)
        if "coverage_complete" in result:
            _advisory(result.get("coverage_complete") is coverage_complete, f"{label}: coverage_complete must be derived from coverage observations", errors)
    else:
        require(result.get("is_valid_round") is bool(high_ids or low_ids), f"{label}: is_valid_round must equal bool(high_relevance or low_relevance)", errors)
    for field, values in (("high_relevance", high_ids), ("low_relevance", low_ids), ("not_relevant", not_ids)):
        require(is_unique_string_list(values, nonempty=False), f"{label}: {field} doc_ids must be unique", errors)

    duplicate_ids = ids("duplicate_doc_ids")
    unassessed = result.get("unassessed", [])
    require(isinstance(unassessed, list), f"{label}: unassessed must be an array", errors)
    unassessed_ids: list[str] = []
    for index, item in enumerate(unassessed if isinstance(unassessed, list) else []):
        item_label = f"{label}: unassessed[{index}]"
        if _v3_keys(item, {"doc_id", "reason"}, set(), item_label, errors) and isinstance(item.get("doc_id"), str) and isinstance(item.get("reason"), str) and item["reason"] in UNAVAILABLE_EVIDENCE_REASONS:
            canonical = _m4_screen_canonical_doc_id(item["doc_id"], candidate_aliases, item_label, errors)
            if canonical is not None:
                unassessed_ids.append(canonical)
        else:
            require(False, f"{item_label}: unassessed reason must identify unavailable evidence", errors)
    require(is_unique_string_list(unassessed_ids, nonempty=False), f"{label}: unassessed doc_ids must be unique strings", errors)
    require(not set(unassessed_ids) & classified, f"{label}: unavailable candidates cannot be classified as high/low/not_relevant", errors)
    excluded = result.get("excluded_results")
    require(isinstance(excluded, list), f"{label}: excluded_results must be an array", errors)
    excluded_ids: list[str] = []
    for index, item in enumerate(excluded if isinstance(excluded, list) else []):
        item_label = f"{label}: excluded_results[{index}]"
        if _v3_keys(item, {"doc_id", "reason"}, set(), item_label, errors) and isinstance(item.get("doc_id"), str) and isinstance(item.get("reason"), str) and item["doc_id"] and item["reason"]:
            canonical = _m4_screen_canonical_doc_id(item["doc_id"], candidate_aliases, item_label, errors)
            excluded_ids.append(canonical if canonical is not None else item["doc_id"])
    require(is_unique_string_list(excluded_ids, nonempty=False), f"{label}: excluded_results doc_ids must be unique strings", errors)
    new_ids = ids("new_candidate_doc_ids")
    new_set = set(new_ids)
    duplicate_set, excluded_set = set(duplicate_ids), set(excluded_ids)
    all_groups = [high_ids, low_ids, not_ids, duplicate_ids, excluded_ids, unassessed_ids]
    all_partition_ids = [item for group in all_groups for item in group]
    require(len(set(all_partition_ids)) == len(all_partition_ids), f"{label}: high/low/not/duplicate/excluded candidates must be mutually exclusive", errors)
    require(set(all_partition_ids) == ranked_set, f"{label}: every ranked candidate must enter exactly one business result class", errors)
    require(new_set == classified, f"{label}: new_candidate_doc_ids must equal high/low/not candidates exactly", errors)
    require(new_set <= ranked_set and duplicate_set <= ranked_set and excluded_set <= ranked_set, f"{label}: business candidates must come from candidate_rankings", errors)

    if selected_feature_ids is not None and accepted_feature_ids is not None:
        retrieval_ids = retrieval_feature_ids if retrieval_feature_ids is not None else selected_feature_ids
        expected_covered = high_matched_features & retrieval_ids
        expected_unsearched = retrieval_ids - accepted_feature_ids
        if retrieval_feature_ids is not None:
            expected_covered &= accepted_feature_ids
        else:
            expected_unsearched = selected_feature_ids - (accepted_feature_ids | expected_covered)
        expected_gap = retrieval_ids - expected_covered
        require(covered_feature_ids == expected_covered, f"{label}: covered_feature_ids must equal high-relevance matched features intersected with accepted targets", errors)
        expected_unsearched_sorted = sorted(expected_unsearched)
        expected_gap_sorted = sorted(expected_gap)
        if coverage.get("unsearched_essential_feature_ids") != expected_unsearched_sorted:
            if set(coverage.get("unsearched_essential_feature_ids", [])) == expected_unsearched:
                errors.append(f"{label}: unsearched_essential_feature_ids ordering differs but the ID set is unchanged")
            else:
                require(False, f"{label}: unsearched_essential_feature_ids is not derived from selected/accepted targets", errors)
        if coverage.get("gap_features_for_search") != expected_gap_sorted:
            if set(coverage.get("gap_features_for_search", [])) == expected_gap:
                errors.append(f"{label}: gap_features_for_search ordering differs but the ID set is unchanged")
            else:
                require(False, f"{label}: gap_features_for_search is not derived from selected/covered features", errors)
        require(result.get("re_search_needed") is (bool(expected_gap)), f"{label}: re_search_needed is inconsistent with uncovered features", errors)

    fulltext_ids: list[str] = []
    queue_ids = {"need_fulltext": [], "optional_fulltext": []}
    result_paths = accepted_result_paths or {result_path.resolve()}
    for field in ("need_fulltext", "optional_fulltext"):
        value = result.get(field)
        require(isinstance(value, list), f"{label}: {field} must be an array", errors)
        for index, item in enumerate(value if isinstance(value, list) else []):
            item_label = f"{label}: {field}[{index}]"
            required = {"doc_id", "doc_type", "source_round_id", "search_goal", "d_result_file"}
            if not _v3_keys(item, required, set(), item_label, errors):
                continue
            canonical = _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, item_label, errors)
            pointer = resolve_under(task_dir, item.get("d_result_file"), f"{item_label}: d_result_file", errors)
            valid = isinstance(item.get("doc_id"), str) and item["doc_id"] and canonical is not None and item.get("doc_type") == "patent" and item.get("source_round_id") == result.get("round_id") and item.get("search_goal") == result.get("search_goal") and pointer in result_paths
            require(valid, f"{item_label}: fulltext pointer is not bound to this Screen result", errors)
            if canonical is not None:
                fulltext_ids.append(canonical)
                queue_ids[field].append(canonical)
    require(is_unique_string_list(fulltext_ids, nonempty=False) and set(fulltext_ids) <= (set(new_ids) | set(unassessed_ids)) and not set(fulltext_ids) & (set(duplicate_ids) | set(excluded_ids)), f"{label}: fulltext queues are incomplete, duplicated, or out of scope", errors)
    need_ids = queue_ids["need_fulltext"]
    optional_ids = queue_ids["optional_fulltext"]
    require(not set(need_ids) & set(optional_ids), f"{label}: need_fulltext and optional_fulltext must be mutually exclusive", errors)
    require(isinstance(result.get("summary"), str) and bool(result["summary"].strip()), f"{label}: summary is required", errors)
    if selected_feature_ids is not None and isinstance(result.get("re_search_needed"), bool):
        if new_profile:
            expected_summary = "Further search is recommended for undisclosed features." if result["re_search_needed"] else "No further search direction is required for this selected gap round."
        else:
            expected_summary = "Coverage incomplete; re-search is required." if result["re_search_needed"] else "Coverage complete for this selected gap round."
        _advisory(result.get("summary") == expected_summary, f"{label}: summary must be the canonical completion statement for re_search_needed", errors)
    if result.get("re_search_needed") is True:
        suggestion = result.get("re_search_suggestion")
        require(isinstance(suggestion, dict) and isinstance(suggestion.get("reason"), str) and isinstance(suggestion.get("keyword_adjustment"), str), f"{label}: re_search_suggestion is required when re_search_needed=true", errors)


def _m4_search_context(task_dir: Path, state: dict, result_path: Path, result: dict, errors: list[str]) -> tuple[Path, Path, dict, dict, dict, str] | None:
    pointer = result.get("input_search")
    if not _v3_keys(pointer, {"task_key", "attempt_id", "result_file", "sha256"}, set(), f"{result_path}: input_search", errors):
        return None
    if not all(isinstance(pointer.get(field), str) and pointer[field] for field in ("task_key", "attempt_id", "result_file")) or not isinstance(pointer.get("sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", pointer["sha256"]) is None:
        errors.append(f"{result_path}: input_search identity/hash is invalid")
        return None
    tasks = state.get("tasks")
    search_task = tasks.get(pointer["task_key"]) if isinstance(tasks, dict) else None
    attempts = search_task.get("attempts") if isinstance(search_task, dict) and search_task.get("agent") == "search" else None
    search_attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == pointer["attempt_id"]), None) if isinstance(attempts, list) else None
    require(isinstance(search_attempt, dict), f"{result_path}: input_search attempt is not registered", errors)
    if not isinstance(search_task, dict) or not isinstance(search_attempt, dict):
        return None
    m4_binding = isinstance(state.get("contract_version"), int) and state.get("contract_version") >= 5
    screen_binding = _m4_authoritative_round(state, result.get("task_key"), "screen", result_path, result, errors) if m4_binding else None
    search_binding = _m4_authoritative_round(state, pointer["task_key"], "search", result_path, {"round_id": result.get("round_id")}, errors) if m4_binding else None
    if m4_binding and (screen_binding is None or search_binding is None):
        return None
    if screen_binding is not None and search_binding is not None:
        require(screen_binding[0] == search_binding[0], f"{result_path}: Screen and Search must share the authoritative round", errors)
    require(search_task.get("selected_attempt") == pointer["attempt_id"], f"{result_path}: input_search must reference selected Search attempt", errors)
    require(search_attempt.get("status") in {"completed", "late_completed"} and search_attempt.get("output_file") == pointer["result_file"], f"{result_path}: input_search pointer is not frozen", errors)
    search_path = resolve_under(task_dir, pointer["result_file"], f"{result_path}: input_search.result_file", errors)
    search_attempt_dir = resolve_under(task_dir, search_attempt.get("attempt_dir"), f"{result_path}: input_search.attempt_dir", errors)
    loaded = _v3_read_json(search_path, f"{result_path}: input_search", errors) if search_path else None
    if loaded is None or search_attempt_dir is None:
        return None
    raw, search_result = loaded
    require(hashlib.sha256(raw).hexdigest() == pointer["sha256"], f"{result_path}: input_search.sha256 mismatch", errors)
    round_id, round_state = search_binding if search_binding is not None else (result.get("round_id"), {})
    expected_version = result.get("retrieval_contract_version")
    require(expected_version in {3, 4}, f"{result_path}: Screen input_search retrieval version is invalid", errors)
    require(isinstance(search_result, dict) and search_result.get("retrieval_contract_version") == expected_version and search_result.get("search_goal") == "gap_search" and search_result.get("round_id") == round_id, f"{result_path}: input_search must be the current Search v3/v4 gap result", errors)
    require(
        isinstance(round_state, dict)
        and type(round_state.get("retrieval_contract_version")) is int
        and round_state.get("retrieval_contract_version") == expected_version
        and round_state.get("search_task_key") == pointer["task_key"]
        and result.get("task_key") in _m4_round_task_keys(round_state, "screen"),
        f"{result_path}: input_search round marker/search/screen task pointers are invalid",
        errors,
    )
    return search_path, search_attempt_dir, search_result, search_attempt, search_task, pointer["task_key"]


def _m4_validate_screen_batch_input(
    task_dir: Path,
    result_path: Path,
    state: dict,
    screen_attempt: dict,
    round_state: dict,
    round_id: str,
    task_key: str,
    *,
    expected_rankings: list[tuple[str, str, str, int, str]] | None = None,
    expected_ids: list[str] | None = None,
    expected_candidates: dict[str, dict] | None = None,
    expected_input_metadata: dict[str, object] | None = None,
    attempt_dir: Path | None = None,
    errors: list[str],
) -> int | None:
    """Bind a new-policy Screen attempt to its deterministic <=80 input slice."""
    batch_info = _m4_screen_batch_index(round_state, task_key, result_path, errors)
    if batch_info is None:
        return None
    batch_index, screen_task_keys = batch_info
    if expected_rankings is not None:
        full_ids = [item[2] for item in expected_rankings]
    else:
        full_ids = list(expected_ids or [])
    require(
        bool(full_ids) and len(full_ids) <= M4_SCREEN_BATCH_MAX and len(full_ids) == len(set(full_ids)),
        f"{result_path}: screen_batches_320_v1 Search sequence must contain 1..320 unique candidates",
        errors,
    )
    batch_count = (len(full_ids) + M4_SCREEN_BATCH_SIZE - 1) // M4_SCREEN_BATCH_SIZE if full_ids else 0
    require(
        len(screen_task_keys) == batch_count,
        f"{result_path}: screen_batches_320_v1 must register exactly ceil(unique_candidates/80) Screen tasks",
        errors,
    )
    start = batch_index * M4_SCREEN_BATCH_SIZE
    expected_end = min(start + M4_SCREEN_BATCH_SIZE, len(full_ids))
    expected_batch_ids = full_ids[start:expected_end]

    input_files = screen_attempt.get("input_files") if isinstance(screen_attempt, dict) else None
    candidate_files = [
        relative for relative in (input_files if isinstance(input_files, list) else [])
        if isinstance(relative, str) and Path(relative).name == "candidate_input.json"
    ]
    require(
        len(candidate_files) == 1,
        f"{result_path}: screen_batches_320_v1 Screen attempt must register exactly one candidate_input.json",
        errors,
    )
    if len(candidate_files) != 1:
        return None
    candidate_path = resolve_under(task_dir, candidate_files[0], f"{result_path}: candidate_input", errors)
    if candidate_path is None:
        return None
    if attempt_dir is not None:
        require(
            is_under(candidate_path, attempt_dir),
            f"{result_path}: candidate_input.json must be inside the Screen attempt directory",
            errors,
        )
    candidate_input = load_json(candidate_path, errors)
    if not isinstance(candidate_input, dict):
        return None
    require(
        candidate_input.get("schema_version") == "screen-candidate-input-v1"
        and candidate_input.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES
        and candidate_input.get("round_id") == round_id
        and candidate_input.get("screen_task_key") == task_key
        and candidate_input.get("batch_index") == batch_index
        and candidate_input.get("batch_count") == batch_count
        and candidate_input.get("total_candidate_count") == len(full_ids)
        and candidate_input.get("candidate_count") == len(expected_batch_ids),
        f"{result_path}: candidate_input metadata is not bound to the authoritative Screen batch",
        errors,
    )
    if isinstance(expected_input_metadata, dict):
        for field, expected in expected_input_metadata.items():
            require(
                candidate_input.get(field) == expected,
                f"{result_path}: candidate_input.{field} is not bound to the authoritative Search/Screen attempt",
                errors,
            )
    candidate_rankings = candidate_input.get("candidate_rankings")
    candidates = candidate_input.get("candidates")
    require(
        isinstance(candidate_rankings, list) and isinstance(candidates, list)
        and len(candidate_rankings) == len(expected_batch_ids)
        and len(candidates) == len(expected_batch_ids),
        f"{result_path}: candidate_input must contain the complete assigned candidate slice",
        errors,
    )
    if not isinstance(candidate_rankings, list) or not isinstance(candidates, list):
        return None

    actual_ids: list[str] = []
    for index, item in enumerate(candidate_rankings):
        label = f"{result_path}: candidate_input.candidate_rankings[{index}]"
        require(isinstance(item, dict), f"{label} must be an object", errors)
        candidate_id = item.get("candidate_key") if isinstance(item, dict) else None
        require(isinstance(candidate_id, str) and candidate_id, f"{label}.candidate_key is required", errors)
        if isinstance(candidate_id, str) and candidate_id:
            actual_ids.append(candidate_id)
    require(actual_ids == expected_batch_ids, f"{result_path}: candidate_input ranking IDs do not match the fixed Search slice", errors)

    if expected_rankings is not None:
        expected_batch = expected_rankings[start:expected_end]
        actual_rankings: list[tuple[str, str, str, int, str]] = []
        for index, item in enumerate(candidate_rankings):
            label = f"{result_path}: candidate_input.candidate_rankings[{index}]"
            if not isinstance(item, dict):
                continue
            actual_rankings.append((item.get("provider"), item.get("query_id"), item.get("candidate_key"), item.get("rank"), item.get("evidence_file")))
            if index < len(expected_batch):
                require(
                    actual_rankings[-1] == expected_batch[index],
                    f"{label}: ranking provenance/rank is not bound to the ordered Search sequence",
                    errors,
                )
            else:
                require(
                    False,
                    f"{label}: ranking is outside the assigned Search candidate slice",
                    errors,
                )

    candidate_ids: list[str] = []
    for index, item in enumerate(candidates):
        label = f"{result_path}: candidate_input.candidates[{index}]"
        require(isinstance(item, dict), f"{label} must be an object", errors)
        candidate_id = item.get("candidate_key") if isinstance(item, dict) else None
        if not isinstance(candidate_id, str) and isinstance(item, dict):
            candidate_id = item.get("id") or item.get("doc_id")
        require(
            isinstance(candidate_id, str) and candidate_id == expected_batch_ids[index]
            if index < len(expected_batch_ids) else False,
            f"{label}: candidate identity is not bound to the fixed Search slice",
            errors,
        )
        require(
            isinstance(item, dict) and isinstance(item.get("title"), str) and isinstance(item.get("abstract"), str),
            f"{label}: candidate title and complete abstract are required",
            errors,
        )
        if isinstance(item, dict):
            require(
                _v3_keys(
                    item,
                    M4_SCREEN_CANDIDATE_REQUIRED_KEYS,
                    M4_SCREEN_CANDIDATE_OPTIONAL_KEYS,
                    label,
                    errors,
                ),
                f"{label}: candidate content/provenance fields are incomplete",
                errors,
            )
            expected_candidate = expected_candidates.get(candidate_id) if isinstance(expected_candidates, dict) and isinstance(candidate_id, str) else None
            require(
                isinstance(expected_candidate, dict),
                f"{label}: candidate is not present in authoritative Search raw evidence",
                errors,
            )
            if isinstance(expected_candidate, dict):
                for field in M4_SCREEN_CANDIDATE_REQUIRED_KEYS | M4_SCREEN_CANDIDATE_OPTIONAL_KEYS:
                    if field in expected_candidate:
                        require(
                            item.get(field) == expected_candidate.get(field),
                            f"{label}.{field} is not bound to authoritative Search raw evidence",
                            errors,
                        )
                    elif field in item:
                        require(
                            False,
                            f"{label}.{field} is not present in authoritative Search raw evidence",
                            errors,
                        )
        if isinstance(candidate_id, str):
            candidate_ids.append(candidate_id)
    require(candidate_ids == expected_batch_ids, f"{result_path}: candidate_input candidates do not match candidate_rankings", errors)
    return batch_index


def validate_screen_v3_attempt(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    task: dict,
    attempt: dict,
    state: dict,
    result: dict,
    errors: list[str],
    search_validation_cache: dict[tuple[str, str, bool], object] | None = None,
    *,
    new_profile: bool = False,
    preflight: bool = False,
) -> None:
    label = str(result_path)
    if not _v3_keys(result, M4_SCREEN_REQUIRED_KEYS, M4_SCREEN_OPTIONAL_KEYS, label, errors):
        return
    require(type(result.get("retrieval_contract_version")) is int and result.get("retrieval_contract_version") == 3 and result.get("task_key") == task_key and result.get("attempt_id") == attempt_id and result.get("search_goal") == "gap_search", f"{label}: Screen v3 identity/goal is invalid", errors)
    context = _m4_search_context(task_dir, state, result_path, result, errors)
    if context is None:
        return
    search_path, search_attempt_dir, search_result, search_attempt, search_task, search_task_key = context
    cache_key = (search_task_key, search_attempt["attempt_id"], True)
    if search_validation_cache is not None and cache_key in search_validation_cache:
        search_validation = search_validation_cache[cache_key]
    else:
        search_errors = len(errors)
        search_validation = validate_search_v3_attempt(
            task_dir,
            search_attempt_dir,
            search_path,
            search_task_key,
            search_attempt["attempt_id"],
            search_task,
            search_attempt,
            state,
            search_result,
            errors,
            require_enrichment=True,
        )
        if search_validation_cache is not None:
            search_validation_cache[cache_key] = search_validation if len(errors) == search_errors else None
    if search_validation is None:
        return
    epo_expected, chain, caps, diagnostics = search_validation
    candidate_aliases = _m4_screen_candidate_aliases(chain["candidates"], label, errors) if isinstance(chain, dict) else None
    if isinstance(chain, dict) and candidate_aliases is None:
        return
    accepted_result_paths = {result_path.resolve()}
    if preflight:
        output_path = resolve_under(
            task_dir,
            attempt.get("output_file"),
            f"{label}: attempt output_file",
            errors,
        )
        if output_path is not None:
            accepted_result_paths = {output_path}
    _m4_validate_screen_business(
        task_dir,
        result_path,
        result,
        errors,
        candidate_aliases=candidate_aliases,
        selected_feature_ids=set(diagnostics["route_targets"]),
        accepted_feature_ids=set(diagnostics["accepted_feature_ids"]),
        attempted_tracks=set(diagnostics["attempted_tracks"]),
        accepted_tracks=set(diagnostics["accepted_tracks"]),
        query_diagnostics=diagnostics,
        new_profile=new_profile,
        retrieval_feature_ids=set(diagnostics["retrieval_targets"]),
        accepted_result_paths=accepted_result_paths,
    )
    validate_screen_result(result_path, result, errors)

    manifest = search_result.get("enrichment_manifest")
    rankings = result.get("candidate_rankings")
    require(isinstance(rankings, list), f"{label}: candidate_rankings must be an array", errors)
    registered = set(search_attempt.get("artifact_files", [])) if isinstance(search_attempt.get("artifact_files"), list) else set()

    if isinstance(manifest, dict):
        log_pointer = result.get("enriched_candidate_log")
        if not _v3_keys(log_pointer, {"result_file", "sha256"}, set(), f"{label}: enriched_candidate_log", errors):
            return
        log_relative = manifest.get("enriched_candidate_log")
        require(log_pointer.get("result_file") == log_relative and isinstance(log_pointer.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", log_pointer["sha256"]) is not None, f"{label}: Screen must read the Search-selected enriched candidate log", errors)
        log_path = resolve_under(task_dir, log_pointer.get("result_file"), f"{label}: enriched_candidate_log.result_file", errors)
        loaded_log = _v3_read_json(log_path, f"{label}: enriched_candidate_log", errors) if log_path else None
        if loaded_log is None:
            return
        raw_log, _ = loaded_log
        require(hashlib.sha256(raw_log).hexdigest() == log_pointer.get("sha256"), f"{label}: enriched_candidate_log.sha256 mismatch", errors)
        if chain is None:
            return
        expected: list[tuple[str, str, str, int, str]] = []
        for candidate_key, candidate in chain["candidates"].items():
            refs = [candidate.get("primary_provenance")] + (candidate.get("supplemental_provenance") if isinstance(candidate.get("supplemental_provenance"), list) else [])
            for ref in refs:
                if isinstance(ref, dict):
                    expected.append(("patsnap", ref.get("query_id"), candidate_key, ref.get("result_index", -1) + 1, ref.get("evidence_file")))
        require(len(expected) == len(set(expected)), f"{label}: enriched provenance contains duplicate ranking identities", errors)
        actual: list[tuple[str, str, str, int, str]] = []
        for index, ranking in enumerate(rankings if isinstance(rankings, list) else []):
            item_label = f"{label}: candidate_rankings[{index}]"
            if not _v3_keys(ranking, M4_RANKING_KEYS, set(), item_label, errors):
                continue
            provider, query_id, candidate_key, rank, evidence_file = ranking.get("provider"), ranking.get("query_id"), ranking.get("candidate_key"), ranking.get("rank"), ranking.get("evidence_file")
            valid = provider == "patsnap" and isinstance(query_id, str) and isinstance(candidate_key, str) and type(rank) is int and isinstance(evidence_file, str) and evidence_file in registered
            require(valid, f"{item_label}: accepted PatSnap ranking must be PatSnap-only and registered", errors)
            if not valid:
                continue
            cap = caps.get(query_id)
            require(cap is not None and rank <= cap and rank == next((item[3] for item in expected if item[1] == query_id and item[2] == candidate_key and item[4] == evidence_file), -1), f"{item_label}: ranking is not bound to exact P002 result_index/cap", errors)
            actual.append(("patsnap", query_id, candidate_key, rank, evidence_file))
        require(actual == expected, f"{label}: PatSnap rankings must exactly cover every enriched P002 provenance in deterministic order", errors)
        unavailable = set(chain.get("abstract_unavailable_keys", []))
        unavailable_excluded = {
            canonical
            for index, item in enumerate(result.get("excluded_results", []))
            if isinstance(item, dict)
            and item.get("reason") in {"evidence_unavailable", "abstract_unavailable", "publication_date_unavailable", "provider_no_record"}
            and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: excluded_results[{index}]", errors)) is not None
        }
        explicit_unassessed = {
            canonical
            for index, item in enumerate(result.get("unassessed", []))
            if isinstance(item, dict)
            and item.get("reason") in UNAVAILABLE_EVIDENCE_REASONS
            and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: unassessed[{index}]", errors)) is not None
        }
        high_relevant_ids = {
            canonical
            for index, item in enumerate(result.get("high_relevance", []))
            if isinstance(item, dict)
            and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: high_relevance[{index}]", errors)) is not None
        }
        low_relevant_ids = {
            canonical
            for index, item in enumerate(result.get("low_relevance", []))
            if isinstance(item, dict)
            and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: low_relevance[{index}]", errors)) is not None
        }
        not_relevant_ids = {
            canonical
            for index, item in enumerate(result.get("not_relevant", []))
            if isinstance(item, dict)
            and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: not_relevant[{index}]", errors)) is not None
        }
        unavailable_classified = unavailable & (high_relevant_ids | low_relevant_ids | not_relevant_ids)
        require(
            not unavailable_classified,
            f"{label}: candidates without an EPO abstract cannot be classified as high/low/not_relevant",
            errors,
        )
        require(
            unavailable <= unavailable_excluded | explicit_unassessed,
            f"{label}: unavailable EPO candidates require an explicit unavailable exclusion or unassessed partition",
            errors,
        )
        return

    require("enriched_candidate_log" not in result, f"{label}: EPO fallback Screen must not contain an enriched candidate log pointer", errors)
    actual: list[tuple[str, str, str, int, str]] = []
    for index, ranking in enumerate(rankings if isinstance(rankings, list) else []):
        item_label = f"{label}: candidate_rankings[{index}]"
        if not _v3_keys(ranking, M4_RANKING_KEYS, set(), item_label, errors):
            continue
        provider, query_id, candidate_key, rank, evidence_file = ranking.get("provider"), ranking.get("query_id"), ranking.get("candidate_key"), ranking.get("rank"), ranking.get("evidence_file")
        valid = provider == "epo" and isinstance(query_id, str) and isinstance(candidate_key, str) and type(rank) is int and 1 <= rank <= 80 and isinstance(evidence_file, str) and evidence_file in registered
        require(valid, f"{item_label}: EPO fallback must be EPO-only with rank 1..80 and Search evidence provenance", errors)
        if valid:
            actual.append(("epo", query_id, candidate_key, rank, evidence_file))
    require(epo_expected is not None and actual == epo_expected, f"{label}: EPO rankings must exactly cover accepted raw SearchOutput results in order", errors)


def validate_screen_v4_attempt(
    task_dir: Path,
    attempt_dir: Path,
    result_path: Path,
    task_key: str,
    attempt_id: str,
    task: dict,
    attempt: dict,
    state: dict,
    result: dict,
    errors: list[str],
    search_validation_cache: dict[tuple[str, str, bool], object] | None = None,
    *,
    new_profile: bool = False,
    preflight: bool = False,
) -> None:
    """Validate Screen v4, which consumes only the EPO Search v4 contract."""
    label = str(result_path)
    if not _v3_keys(result, M4_SCREEN_REQUIRED_KEYS, M4_SCREEN_OPTIONAL_KEYS, label, errors):
        return
    require(
        type(result.get("retrieval_contract_version")) is int
        and result.get("retrieval_contract_version") == 4
        and result.get("task_key") == task_key
        and result.get("attempt_id") == attempt_id
        and result.get("search_goal") == "gap_search",
        f"{label}: Screen v4 identity/goal is invalid (version mismatch)",
        errors,
    )
    context = _m4_search_context(task_dir, state, result_path, result, errors)
    if context is None:
        return
    search_path, search_attempt_dir, search_result, search_attempt, search_task, search_task_key = context
    cache_key = (search_task_key, search_attempt["attempt_id"], True)
    if search_validation_cache is not None and cache_key in search_validation_cache:
        search_validation = search_validation_cache[cache_key]
    else:
        candidate_window_policy = search_result.get("epo_candidate_policy") in EPO_CANDIDATE_POLICIES
        search_error_count = len(_hard_validation_errors(errors)) if candidate_window_policy else len(errors)
        search_validation = validate_search_v4_attempt(
            task_dir,
            search_attempt_dir,
            search_path,
            search_task_key,
            search_attempt["attempt_id"],
            search_task,
            search_attempt,
            state,
            search_result,
            errors,
        )
        if search_validation_cache is not None:
            current_error_count = len(_hard_validation_errors(errors)) if candidate_window_policy else len(errors)
            search_validation_cache[cache_key] = search_validation if current_error_count == search_error_count else None
    if search_validation is None:
        return
    epo_expected, _chain, caps, diagnostics = search_validation
    screen_expected = epo_expected
    screen_diagnostics = diagnostics
    screen_round_state = {}
    rounds = state.get("rounds") if isinstance(state, dict) else None
    if isinstance(rounds, dict) and isinstance(result.get("round_id"), str) and isinstance(rounds.get(result["round_id"]), dict):
        screen_round_state = rounds[result["round_id"]]
    if screen_round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
        authoritative_candidates = _m4_authoritative_search_candidates(
            task_dir,
            search_result,
            search_attempt_dir,
            result_path,
            errors,
        )
        if authoritative_candidates is None:
            return
        authoritative_ids, expected_candidates = authoritative_candidates
        require(
            authoritative_ids == [item[2] for item in epo_expected],
            f"{result_path}: Screen candidate source must equal the validated Search raw sequence",
            errors,
        )
        batch_index = _m4_validate_screen_batch_input(
            task_dir,
            result_path,
            state,
            attempt,
            screen_round_state,
            result.get("round_id"),
            task_key,
            expected_rankings=epo_expected,
            expected_candidates=expected_candidates,
            expected_input_metadata={
                "search_task_key": search_task_key,
                "search_attempt_id": search_attempt.get("attempt_id"),
                "screen_task_key": task_key,
                "screen_attempt_id": attempt_id,
                "search_result_file": search_attempt.get("output_file"),
                **({"search_diagnostics": search_result["query_diagnostics"]}
                   if diagnostics.get("unavailable_positions") else {}),
            },
            attempt_dir=attempt_dir,
            errors=errors,
        )
        if batch_index is None:
            return
        start = batch_index * M4_SCREEN_BATCH_SIZE
        screen_expected = epo_expected[start:start + M4_SCREEN_BATCH_SIZE]
        screen_ids = {item[2] for item in screen_expected}
        screen_diagnostics = dict(diagnostics)
        screen_diagnostics["unavailable_candidate_ids"] = [
            candidate_id
            for candidate_id in diagnostics.get("unavailable_candidate_ids", [])
            if candidate_id in screen_ids
        ]
    candidate_aliases = {
        candidate_key: candidate_key
        for _provider, _query_id, candidate_key, _rank, _evidence in screen_expected
    }
    accepted_result_paths = {result_path.resolve()}
    if preflight:
        output_path = resolve_under(task_dir, attempt.get("output_file"), f"{label}: attempt output_file", errors)
        if output_path is not None:
            accepted_result_paths = {output_path}
    _m4_validate_screen_business(
        task_dir,
        result_path,
        result,
        errors,
        candidate_aliases=candidate_aliases,
        selected_feature_ids=set(screen_diagnostics["route_targets"]),
        accepted_feature_ids=set(screen_diagnostics["accepted_feature_ids"]),
        attempted_tracks=set(screen_diagnostics["attempted_tracks"]),
        accepted_tracks=set(screen_diagnostics["accepted_tracks"]),
        query_diagnostics=screen_diagnostics,
        new_profile=new_profile,
        retrieval_feature_ids=set(screen_diagnostics["retrieval_targets"]),
        accepted_result_paths=accepted_result_paths,
    )
    validate_screen_result(result_path, result, errors)

    rankings = result.get("candidate_rankings")
    registered = set(search_attempt.get("artifact_files", [])) if isinstance(search_attempt.get("artifact_files"), list) else set()
    actual: list[tuple[str, str, str, int, str]] = []
    for index, ranking in enumerate(rankings if isinstance(rankings, list) else []):
        item_label = f"{label}: candidate_rankings[{index}]"
        if not _v3_keys(ranking, M4_RANKING_KEYS, set(), item_label, errors):
            continue
        provider = ranking.get("provider")
        query_id = ranking.get("query_id")
        candidate_key = ranking.get("candidate_key")
        rank = ranking.get("rank")
        evidence_file = ranking.get("evidence_file")
        rank_limit = M4_SCREEN_BATCH_MAX if screen_round_state.get("epo_candidate_policy") == EPO_CANDIDATE_POLICY_SCREEN_BATCHES else 80
        valid = (
            provider == "epo"
            and isinstance(query_id, str)
            and isinstance(candidate_key, str)
            and type(rank) is int
            and 1 <= rank <= rank_limit
            and isinstance(evidence_file, str)
            and evidence_file in registered
        )
        require(valid, f"{item_label}: EPO v4 ranking must use registered Search evidence and rank 1..{rank_limit}", errors)
        if valid:
            actual.append(("epo", query_id, candidate_key, rank, evidence_file))
    require(actual == screen_expected, f"{label}: EPO v4 rankings must exactly cover the assigned Search candidate slice in order", errors)

    unavailable = set(screen_diagnostics.get("unavailable_candidate_ids", []))
    unavailable_excluded = {
        canonical
        for index, item in enumerate(result.get("excluded_results", []))
        if isinstance(item, dict)
        and item.get("reason") in {"evidence_unavailable", "abstract_unavailable", "publication_date_unavailable", "provider_no_record"}
        and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: excluded_results[{index}]", errors)) is not None
    }
    explicit_unassessed = {
        canonical
        for index, item in enumerate(result.get("unassessed", []))
        if isinstance(item, dict)
        and item.get("reason") in UNAVAILABLE_EVIDENCE_REASONS
        and (canonical := _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: unassessed[{index}]", errors)) is not None
    }
    classified = set()
    for field in ("high_relevance", "low_relevance", "not_relevant"):
        for index, item in enumerate(result.get(field, [])):
            if isinstance(item, dict):
                canonical = _m4_screen_canonical_doc_id(item.get("doc_id"), candidate_aliases, f"{label}: {field}[{index}]", errors)
                if canonical is not None:
                    classified.add(canonical)
    require(not unavailable & classified, f"{label}: candidates without an EPO abstract cannot be classified as high/low/not_relevant", errors)
    require(unavailable <= unavailable_excluded | explicit_unassessed, f"{label}: missing EPO abstracts require unassessed or unavailable exclusion", errors)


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

    gap_exists = _coverage_gap_exists(state, str(state_path), errors)
    work_pending = _search_work_pending(state, str(state_path), errors)
    if gap_exists is True and (gap_started or judge_started):
        require(bool(routes), f"{state_path}: gap search or judge started before gap_source_routes resolved", errors)
    if work_pending is True:
        require(bool(routes), f"{state_path}: search_work_pending=true requires at least one gap_source_route", errors)

    global_priority = state.get("search_source_priority", {})
    route_ids = set(routes)
    valid_gap_source_files = set(gap_source_files) if isinstance(gap_source_files, list) else set()
    GAP.validate_supersession_links(state, errors)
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
        if status == "superseded":
            require(
                state.get("contract_version", 0) >= 7 and isinstance(route.get("source_order"), list),
                f"{label} only a paired contract-7 route may be superseded",
                errors,
            )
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
        if state.get("contract_version", 0) >= 6 and "remaining_feature_ids" in route:
            remaining_feature_ids = route.get("remaining_feature_ids")
            require(
                is_unique_string_list(remaining_feature_ids, nonempty=False)
                and isinstance(target_feature_ids, list)
                and set(remaining_feature_ids) <= set(target_feature_ids),
                f"{label} remaining_feature_ids must be a unique subset of target_feature_ids",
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
            # Contract-7 routes freeze their own source order.  The global
            # priority is retained only for older routes without that order.
            if isinstance(global_priority, dict) and not (
                state.get("contract_version", 0) >= 7
                and isinstance(route.get("source_order"), list)
            ):
                require(
                    preferred == global_priority.get("preferred")
                    and fallback == global_priority.get("fallback"),
                    f"{label} low confidence must use search_source_priority",
                    errors,
                )

        require(isinstance(progress, dict), f"{label} source_progress must be an object", errors)
        if not isinstance(progress, dict):
            continue
        expected_progress_sources = {"paper", "patent", "web"} if state.get("contract_version", 0) >= 6 else {"paper", "patent"}
        require(
            set(progress) == expected_progress_sources,
            f"{label} source_progress must contain {', '.join(sorted(expected_progress_sources))}",
            errors,
        )
        for source in sorted(expected_progress_sources):
            require(
                progress.get(source) in GAP_SOURCE_PROGRESS_STATUSES,
                f"{label} {source} source_progress is invalid",
                errors,
            )

        if state.get("contract_version", 0) >= 7 and isinstance(route.get("source_order"), list):
            GAP.validate_route_state(state_path.parent, state, route_id, route, errors)
            continue

        preferred_progress = progress.get(preferred)
        fallback_progress = progress.get(fallback)
        web_progress = progress.get("web")
        if completion_reason != "user_instruction_skip_search":
            require(preferred_progress != "not_needed", f"{label} preferred source cannot be not_needed", errors)
        if fallback_progress not in {None, "not_started", "not_needed"}:
            require(
                preferred_progress in GAP_SOURCE_TERMINAL_STATUSES,
                f"{label} fallback {fallback} started before preferred {preferred} source terminated",
                errors,
            )
        if state.get("contract_version", 0) >= 6 and web_progress not in {None, "not_started", "not_needed"}:
            require(
                preferred_progress in GAP_SOURCE_TERMINAL_STATUSES
                and fallback_progress in GAP_SOURCE_TERMINAL_STATUSES,
                f"{label} web fallback started before paper and patent sources terminated",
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
                if state.get("contract_version", 0) >= 6:
                    require(
                        web_progress == "not_needed",
                        f"{label} covered_by_preferred_source requires web not_needed",
                        errors,
                    )
                    if "remaining_feature_ids" in route:
                        require(
                            route.get("remaining_feature_ids") == [],
                            f"{label} covered_by_preferred_source requires an empty remaining_feature_ids projection",
                            errors,
                        )
            elif completion_reason == "both_sources_terminated":
                require(
                    preferred_progress in GAP_SOURCE_TERMINAL_STATUSES
                    and fallback_progress in GAP_SOURCE_TERMINAL_STATUSES,
                    f"{label} both_sources_terminated requires both sources terminal",
                    errors,
                )
                if state.get("contract_version", 0) >= 6:
                    require(
                        web_progress in {"not_started", "not_needed"},
                        f"{label} both_sources_terminated cannot complete after WebSearch started",
                        errors,
                    )
            elif completion_reason == "all_sources_terminated":
                require(
                    state.get("contract_version", 0) >= 6
                    and preferred_progress in GAP_SOURCE_TERMINAL_STATUSES
                    and fallback_progress in GAP_SOURCE_TERMINAL_STATUSES
                    and web_progress in GAP_SOURCE_TERMINAL_STATUSES,
                    f"{label} all_sources_terminated requires all three sources terminal",
                    errors,
                )
        else:
            require(completion_reason is None, f"{label} unfinished route cannot have completion_reason", errors)

    if state.get("contract_version", 0) >= 7 and any(
        isinstance(route, dict) and isinstance(route.get("source_order"), list)
        for route in routes.values()
    ):
        route_gap, route_pending = GAP._all_route_flags(state, state_path.parent)
        if route_gap:
            require(gap_exists is True, f"{state_path}: residual v7 route features require coverage_gap_exists=true", errors)
        if route_pending:
            require(work_pending is True, f"{state_path}: active v7 source routes require search_work_pending=true", errors)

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

    if judge_started and gap_exists is True:
        require(bool(routes), f"{state_path}: judge started without a resolved gap route", errors)
        for route_id, route in routes.items():
            if isinstance(route, dict) and route.get("status") == "superseded":
                continue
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
    gap_exists = _coverage_gap_exists(state, str(state_path), errors)
    require(
        type(gap_exists) is bool,
        f"{state_path}: coverage_gap_exists or legacy search_gap_exists must be boolean",
        errors,
    )
    gap_source_files = state.get("search_gap_source_files")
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


def _validate_task_workspace_hard(task_dir: Path) -> list[str]:
    task_dir = task_dir.resolve()
    errors: list[str] = []
    state_path = task_dir / "workflow_state.json"
    state = load_json(state_path, errors)
    if state is None:
        return errors

    task_info_path = task_dir / "task_info.json"
    root_task_info: dict | None = None
    target = state.get("target_patent")
    target_selected = isinstance(target, dict) and isinstance(target.get("selected_f_attempt"), str)
    proactive_state = _is_proactive_state(state)
    if proactive_state:
        proactive_errors = PROACTIVE_VALIDATOR.validate_state(
            task_dir,
            state,
            require_selected_claims=target_selected or (task_dir / "task_info.json").is_file(),
        )
        errors.extend(f"{state_path}: {error}" for error in proactive_errors)
    require(
        not target_selected or task_info_path.is_file(),
        f"{task_info_path}: required after selecting target Fetch; run scripts/build_task_info.py",
        errors,
    )
    if task_info_path.is_file():
        task_info = load_json(task_info_path, errors)
        if task_info is not None:
            root_task_info = task_info
            errors.extend(
                f"{task_info_path}: {error}"
                for error in TASK_INFO_BUILDER.validate_task_info(task_info)
            )
            if target_selected:
                validate_target_task_info_binding(task_dir, state, task_info, errors)

    require(state.get("contract_version", 0) >= 4, f"{state_path}: contract_version 4 migration required", errors)
    profile = state.get("validation_contract")
    if profile is not None:
        require(isinstance(profile, dict), f"{state_path}: validation_contract must be an object", errors)
        if isinstance(profile, dict):
            require(isinstance(profile.get("schema_revision"), str) and bool(profile["schema_revision"]), f"{state_path}: validation_contract.schema_revision is required", errors)
            require(isinstance(profile.get("build"), str) and bool(profile["build"]), f"{state_path}: validation_contract.build is required", errors)
            for field in ("coverage_gap_exists", "search_work_pending"):
                require(type(state.get(field)) is bool, f"{state_path}: new profile requires boolean {field}", errors)
            counter_fields = ("provider_calls_used", "attempts_used", "completed_substantive_rounds")
            for field in counter_fields:
                require(type(state.get(field)) is int and state[field] >= 0, f"{state_path}: state {field} is required and must be a non-negative integer", errors)
            for rounds_field in ("rounds", "paper_rounds"):
                rounds_value = state.get(rounds_field)
                if isinstance(rounds_value, dict):
                    for round_id, round_state in rounds_value.items():
                        if not isinstance(round_state, dict):
                            continue
                        for field in counter_fields:
                            require(type(round_state.get(field)) is int and round_state[field] >= 0, f"{state_path}: {rounds_field}/{round_id} {field} is required and must be a non-negative integer", errors)
    tasks = state.get("tasks")
    require(isinstance(tasks, dict), f"{state_path}: tasks must be an object", errors)
    if isinstance(tasks, dict):
        validate_proactive_review_gate(task_dir, state, tasks, errors)
    task_attempt_ids: dict[str, set[str]] = {}
    search_validation_cache: dict[tuple[str, str, bool], object] = {}
    effective_coverage_gap = _derive_effective_coverage_gap(task_dir, state, errors)
    gap_completion_claimed = _m4_gap_completion_claimed(state)
    pointer_declared = state.get("current_patent_gap_round_id") is not None
    current_pointer = _m4_current_gap_pointer(task_dir, state, state_path, gap_completion_claimed, errors) if gap_completion_claimed or pointer_declared else None
    requires_binding = current_pointer is not None
    if isinstance(tasks, dict):
        for task_key, task in tasks.items():
            if not isinstance(task, dict):
                errors.append(f"{state_path}: tasks[{task_key!r}] must be an object")
                continue
            is_report = task_key == "report" and task.get("agent") == "report"
            is_reply = task.get("agent") == "reply"
            is_proactive_claims = proactive_state and _is_proactive_claims_task(task_key, task)
            is_proactive_review = proactive_state and _is_proactive_review_task(task_key, task)
            attempts = task.get("attempts")
            require(isinstance(attempts, list) and attempts, f"{state_path}: task {task_key!r} has no attempts", errors)
            by_id: dict[str, dict] = {}
            if isinstance(attempts, list):
                for attempt_index, attempt in enumerate(attempts):
                    if not isinstance(attempt, dict) or not isinstance(attempt.get("attempt_id"), str):
                        errors.append(f"{state_path}: task {task_key!r} has invalid attempt")
                        continue
                    attempt_id = attempt["attempt_id"]
                    if isinstance(profile, dict) and not _is_reply_task_key(task_key) and task.get("agent") in {"search", "screen", "paper", "pscreen"}:
                        for field in ("provider_calls_used", "attempts_used", "completed_substantive_rounds"):
                            require(type(attempt.get(field)) is int and attempt[field] >= 0, f"{state_path}: attempt {task_key!r}/{attempt_id} {field} is required and must be a non-negative integer", errors)
                        if attempt.get("status") in {"failed", "interrupted"} and type(attempt.get("completed_substantive_rounds")) is int:
                            require(attempt["completed_substantive_rounds"] == 0, f"{state_path}: failed schema attempt {task_key!r}/{attempt_id} cannot count a substantive round", errors)
                    require(attempt_id not in by_id, f"{state_path}: duplicate {task_key!r} {attempt_id!r}", errors)
                    by_id[attempt_id] = attempt
                    validate_user_authorized_override(
                        attempt.get("user_authorized_override"),
                        f"{state_path}: attempt {task_key!r}/{attempt_id}",
                        errors,
                    )
                    manual_accept_copy = False
                    if STATE_UPDATER.user_accepted_attempt_copy_requested(attempt):
                        try:
                            STATE_UPDATER.validate_user_accepted_attempt_copy(
                                task_dir, task_key, attempt, attempts[:attempt_index]
                            )
                        except ValueError as exc:
                            errors.append(f"{state_path}: attempt {task_key!r}/{attempt_id}: {exc}")
                        else:
                            manual_accept_copy = True
                            if task.get("selected_attempt") == attempt_id:
                                require(
                                    task.get("status") == "completed" and attempt.get("status") == "completed",
                                    f"{state_path}: selected manual attempt copy {task_key!r}/{attempt_id} must be completed",
                                    errors,
                                )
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
                        if isinstance(profile, dict):
                            require(
                                attempt_dir is not None and result_path is not None and is_under(result_path, attempt_dir),
                                f"{state_path}: published report draft must stay inside its attempt_dir",
                                errors,
                            )
                            delivery_path = resolve_under(
                                task_dir,
                                attempt.get("delivery_file", "report.md"),
                                f"{state_path}: report delivery_file",
                                errors,
                            )
                            require(
                                delivery_path == (task_dir / "report.md").resolve(),
                                f"{state_path}: report delivery_file must be report.md",
                                errors,
                            )
                        else:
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
                    # A selected amendment-review attempt owns one exact
                    # immutable claim anchor.  Failed historical attempts stay
                    # untouched and are not retroactively reshaped.
                    if (
                        task.get("agent") == "amendment-review"
                        and task.get("selected_attempt") == attempt_id
                        and not is_proactive_review
                    ):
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
                    # A real provider/transport/service failure is still a
                    # terminal WebSearch result and must carry the same
                    # immutable result/receipt provenance as a successful
                    # round.  Capability-unavailable checkpoints deliberately
                    # remain ``running`` with their marker, so they do not
                    # enter this branch and retain the existing recovery path.
                    terminal_web_failure = (
                        task.get("agent") == "search"
                        and WEB_FALLBACK.web_task_is_candidate_source(task)
                        and attempt.get("status") in {"failed", "blocked"}
                        and WEB_FALLBACK.web_terminal_attempt_is_round_closure(state, task_key, attempt)
                    )
                    if terminal_web_failure:
                        require(
                            isinstance(output_file, str),
                            f"{state_path}: terminal WebSearch attempt {task_key!r}/{attempt_id} lacks output_file",
                            errors,
                        )
                        if result_path is not None:
                            result = load_json(result_path, errors)
                            if result is not None and attempt_dir is not None:
                                require(result.get("task_key") == task_key, f"{result_path}: task_key mismatch", errors)
                                require(result.get("attempt_id") == attempt_id, f"{result_path}: attempt_id mismatch", errors)
                                WEB_FALLBACK.validate_web_search_result(
                                    task_dir,
                                    attempt_dir,
                                    result_path,
                                    task_key,
                                    attempt_id,
                                    task,
                                    attempt,
                                    state,
                                    result,
                                    errors,
                                )
                    prelaunch_superseded = (
                        attempt.get("status") == "superseded"
                        and "superseded_by_attempt" in attempt
                    )
                    if prelaunch_superseded:
                        validate_prelaunch_superseded_attempt(
                            task_dir,
                            state_path,
                            task_key,
                            attempt_id,
                            task,
                            attempt,
                            result_path,
                            by_id,
                            errors,
                        )
                    elif attempt.get("status") in {"completed", "late_completed", "superseded"}:
                        require(isinstance(output_file, str), f"{state_path}: completed attempt {task_key!r}/{attempt_id} lacks output_file", errors)
                        if result_path is not None:
                            if is_report or is_reply:
                                validate_report_markdown(
                                    result_path,
                                    errors,
                                    state=state,
                                    task_dir=task_dir,
                                    strict=is_report and isinstance(state.get("validation_contract"), dict),
                                )
                                if is_report and isinstance(profile, dict):
                                    draft_manifest = result_path.with_name("report.json")
                                    require(draft_manifest.is_file(), f"{state_path}: attempt-local report.json is missing", errors)
                                    if task.get("selected_attempt") == attempt_id:
                                        delivery_path = resolve_under(task_dir, attempt.get("delivery_file", "report.md"), f"{state_path}: report delivery_file", errors)
                                        require(delivery_path is not None and delivery_path.is_file(), f"{state_path}: atomically published report.md is missing", errors)
                                        if delivery_path is not None and delivery_path.is_file() and result_path.is_file():
                                            require(delivery_path.read_bytes() == result_path.read_bytes(), f"{state_path}: report delivery_file differs from validated attempt-local draft", errors)
                                        root_manifest = task_dir / "report.json"
                                        require(root_manifest.is_file(), f"{state_path}: atomically published root report.json is missing", errors)
                                        if draft_manifest.is_file() and root_manifest.is_file():
                                            require(root_manifest.read_bytes() == draft_manifest.read_bytes(), f"{state_path}: root report.json differs from validated attempt-local manifest", errors)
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
                                superseded_feature = (
                                    proactive_state
                                    and task.get("agent") == "feature"
                                    and attempt.get("status") == "superseded"
                                    and not task_key.startswith("reply-")
                                )
                                if superseded_feature:
                                    validate_superseded_feature_attempt(
                                        task_dir,
                                        state_path,
                                        task_key,
                                        attempt_id,
                                        attempt,
                                        result_path,
                                        errors,
                                    )
                                if manual_accept_copy:
                                    continue
                                if isinstance(profile, dict) and task.get("agent") in {"screen", "pscreen", "paper", "judge"}:
                                    _validate_stage_result(
                                        str(task.get("agent")),
                                        task_key,
                                        result,
                                        result_path,
                                        errors,
                                        coverage_gap=effective_coverage_gap,
                                        new_profile=True,
                                        task_dir=task_dir,
                                        expected_cutoff=state.get("prior_art_cutoff_date") if isinstance(state.get("prior_art_cutoff_date"), str) else None,
                                    )
                                if task.get("agent") == "paper" and attempt_dir is not None:
                                    _validate_paper_call_ledger(
                                        task_dir,
                                        attempt_dir,
                                        result_path,
                                        task_key,
                                        attempt_id,
                                        attempt,
                                        result,
                                        errors,
                                    )
                                if task.get("agent") == "fetch" and attempt_dir is not None:
                                    validate_fetch_attempt(
                                        task_dir,
                                        attempt_dir,
                                        result_path,
                                        task_key,
                                        attempt_id,
                                        attempt,
                                        result,
                                        errors,
                                        state,
                                    )
                                elif is_proactive_review:
                                    validate_proactive_review_attempt(
                                        task_dir,
                                        result_path,
                                        task_key,
                                        attempt_id,
                                        attempt,
                                        result,
                                        root_task_info,
                                        errors,
                                    )
                                elif task.get("agent") == "feature" and not task_key.startswith("reply-") and not superseded_feature:
                                    version = result.get("retrieval_contract_version")
                                    is_legacy = attempt_id == "attempt_legacy_001"
                                    require(
                                        is_legacy or version in {2, 3},
                                        f"{result_path}: Feature retrieval_contract_version 2 or 3 required",
                                        errors,
                                    )
                                    if not is_legacy and version in {2, 3}:
                                        task_info = load_json(task_dir / "task_info.json", errors) if version == 3 else None
                                        validate_feature_result(result_path, result, errors, task_info, task_dir / "task_info.json")
                                elif task.get("agent") == "search" and WEB_FALLBACK.web_task_is_candidate_source(task, result):
                                    WEB_FALLBACK.validate_web_search_result(
                                        task_dir,
                                        attempt_dir,
                                        result_path,
                                        task_key,
                                        attempt_id,
                                        task,
                                        attempt,
                                        state,
                                        result,
                                        errors,
                                    )
                                elif task.get("agent") in {"search", "screen"}:
                                    version = result.get("retrieval_contract_version")
                                    binding_required = _m4_round_task_registered(state, task_key, task["agent"])
                                    binding = _m4_authoritative_round(state, task_key, task["agent"], result_path, result, errors) if binding_required else None
                                    if binding_required and binding is None:
                                        continue
                                    authoritative_round_id, current_round = binding if binding is not None else (result.get("round_id"), {})
                                    round_is_current_gap = current_pointer is not None and authoritative_round_id == current_pointer[0]
                                    marker = current_round.get("retrieval_contract_version") if isinstance(current_round, dict) else None
                                    if binding_required and marker is None and not round_is_current_gap:
                                        marker = 2
                                    selected_attempt = task.get("selected_attempt") == attempt_id
                                    if binding_required:
                                        require(marker in {2, 3, 4}, f"{result_path}: authoritative round marker must be 2, 3, or 4", errors)
                                        if round_is_current_gap:
                                            require(marker in {3, 4}, f"{result_path}: current contract-5 patent gap round requires migration marker 3 or 4", errors)
                                        required_versions = {marker} if selected_attempt and marker in {2, 3, 4} else {2, 3, 4}
                                    else:
                                        required_versions = {2} if task.get("agent") == "screen" else {2, 3, 4}
                                    selected_gap = round_is_current_gap and selected_attempt and marker in {3, 4} and task.get("agent") == "search" and isinstance(current_round, dict)
                                    require(version in required_versions, f"{result_path}: selected Search/Screen retrieval_contract_version must match the authoritative round marker", errors)
                                    if task.get("agent") == "search" and version == 3 and attempt_dir is not None:
                                        cache_key = (task_key, attempt_id, selected_gap)
                                        if cache_key not in search_validation_cache:
                                            search_errors = len(errors)
                                            search_validation_cache[cache_key] = validate_search_v3_attempt(task_dir, attempt_dir, result_path, task_key, attempt_id, task, attempt, state, result, errors, require_enrichment=selected_gap)
                                            if len(errors) != search_errors:
                                                search_validation_cache[cache_key] = None
                                    elif task.get("agent") == "search" and version == 4 and attempt_dir is not None:
                                        cache_key = (task_key, attempt_id, selected_gap)
                                        if cache_key not in search_validation_cache:
                                            candidate_window_policy = result.get("epo_candidate_policy") in EPO_CANDIDATE_POLICIES
                                            search_error_count = len(_hard_validation_errors(errors)) if candidate_window_policy else len(errors)
                                            search_validation_cache[cache_key] = validate_search_v4_attempt(task_dir, attempt_dir, result_path, task_key, attempt_id, task, attempt, state, result, errors)
                                            current_error_count = len(_hard_validation_errors(errors)) if candidate_window_policy else len(errors)
                                            if current_error_count != search_error_count:
                                                search_validation_cache[cache_key] = None
                                    elif task.get("agent") == "screen" and version == 3 and attempt_dir is not None:
                                        validate_screen_v3_attempt(
                                            task_dir,
                                            attempt_dir,
                                            result_path,
                                            task_key,
                                            attempt_id,
                                            task,
                                            attempt,
                                            state,
                                            result,
                                            errors,
                                            search_validation_cache,
                                            new_profile=isinstance(profile, dict),
                                        )
                                    elif task.get("agent") == "screen" and version == 4 and attempt_dir is not None:
                                        validate_screen_v4_attempt(
                                            task_dir,
                                            attempt_dir,
                                            result_path,
                                            task_key,
                                            attempt_id,
                                            task,
                                            attempt,
                                            state,
                                            result,
                                            errors,
                                            search_validation_cache,
                                            new_profile=isinstance(profile, dict),
                                        )
                                    elif version == 2:
                                        if task["agent"] == "search" and result.get("search_goal") in {"novelty_search", "common_knowledge_evidence"}:
                                            require("patsnap" not in json.dumps(result, ensure_ascii=False).casefold(), f"{result_path}: novelty/common Search v2 is EPO-only", errors)
                                            if attempt_dir is not None:
                                                _m4_validate_v2_bounded_window(
                                                    task_dir, attempt_dir, attempt, current_round,
                                                    result_path, result, errors,
                                                    state.get("prior_art_cutoff_date") if isinstance(state.get("prior_art_cutoff_date"), str) else None,
                                                )
                                        elif task["agent"] == "screen" and attempt_dir is not None:
                                            _m4_validate_v2_screen_candidates(
                                                task_dir,
                                                result_path,
                                                state,
                                                attempt,
                                                result,
                                                errors,
                                                round_state=current_round,
                                            )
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
                    if task.get("agent") == "fetch":
                        selected_result_path = resolve_under(
                            task_dir,
                            by_id[selected].get("output_file"),
                            f"{state_path}: selected Fetch result",
                            errors,
                        )
                        selected_result = load_json(selected_result_path, errors) if selected_result_path is not None else None
                        if selected_result is not None:
                            require(
                                selected_result.get("status") == "success",
                                f"{state_path}: selected Fetch attempt {selected!r} must have result status=success",
                                errors,
                            )
            reply_v1_agents = {"amendment-review", "reply-review", "reply"}
            if task.get("agent") in reply_v1_agents and task.get("status") == "completed":
                require(
                    selected is not None,
                    f"{state_path}: task {task_key!r} status=completed must have selected_attempt",
                    errors,
                )

    cf_root_context = not isinstance(state.get("reply_rounds"), dict)
    selected_cf_root = cf_root_context and any(
        isinstance(task_key, str)
        and isinstance(task, dict)
        and task.get("agent") in {"compare", "judge"}
        and isinstance(task.get("selected_attempt"), str)
        and task.get("reply_round_id") is None
        and not task_key.startswith("reply-")
        for task_key, task in tasks.items()
    ) if isinstance(tasks, dict) else False
    if selected_cf_root and root_task_info is None:
        errors.append(f"{state_path}: selected root Compare/Judge requires task_info.json")
    if root_task_info is not None and (target_selected or selected_cf_root):
        validate_selected_judge_chain(task_dir, state, root_task_info, errors)

    validate_review_support_documents(task_dir, state, errors)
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
        task = tasks.get(key[0]) if isinstance(tasks, dict) else None
        attempts = task.get("attempts") if isinstance(task, dict) else None
        matches = [
            attempt for attempt in attempts or []
            if isinstance(attempt, dict) and attempt.get("attempt_id") == key[1]
        ] if isinstance(attempts, list) else []
        attempt = matches[0] if len(matches) == 1 else None
        require(
            isinstance(attempt, dict)
            and attempt.get("status") == "running"
            and running.get("agent") == task.get("agent")
            and all(
                running.get(field) == attempt.get(field)
                for field in ("attempt_dir", "output_file", "input_files")
            ),
            f"{state_path}: running task {key} must exactly match its running task attempt",
            errors,
        )
        running_seen.add(key)

    try:
        STATE_UPDATER.validate_runtime_binding_transition(state, state)
    except ValueError as exc:
        errors.append(f"{state_path}: {exc}")

    for f_result_path in sorted((task_dir / "external_fulltext_results").glob("*_f_result.json")):
        result = load_json(f_result_path, errors)
        if result is None:
            continue
        validate_paper_f_result(task_dir, f_result_path, result, errors)
    REPLY_VALIDATOR.validate_reply_rounds(task_dir, state, errors)
    validate_search_source_semantics(task_dir, state, errors)
    WEB_FALLBACK.validate_web_search_state(state_path, state, errors)
    return errors


def validation_receipt(task_dir: Path, *, hard_errors: list[str] | None = None) -> dict:
    """Build a stable machine-readable receipt while preserving raw diagnostics."""
    task_dir = Path(task_dir)
    errors = list(hard_errors) if hard_errors is not None else _validate_task_workspace_hard(task_dir)
    state: dict = {}
    try:
        loaded = load_json(task_dir / "workflow_state.json", [])
        if isinstance(loaded, dict):
            state = loaded
    except Exception:
        state = {}
    issues = [_validation_issue(_receipt_severity(message), message) for message in errors]
    for severity, field in (("warning", "validation_diagnostics"), ("note", "validation_notes")):
        values = state.get(field)
        if not isinstance(values, list):
            continue
        for value in values:
            if isinstance(value, str) and value.strip():
                issues.append(_validation_issue(severity, value.strip()))
            elif isinstance(value, dict) and isinstance(value.get("message"), str) and value["message"].strip():
                issues.append(_validation_issue(severity, value["message"].strip(), code=str(value.get("code", ""))))
    fingerprint = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return {
        "schema_version": VALIDATION_RECEIPT_SCHEMA,
        "schema_revision": "1",
        "validator": {"name": "validate_workflow_contract", "build": fingerprint},
        "task": str(task_dir),
        "valid": not any(issue["severity"] == "hard" for issue in issues),
        "hard": [issue for issue in issues if issue["severity"] == "hard"],
        "warnings": [issue for issue in issues if issue["severity"] == "warning"],
        "notes": [issue for issue in issues if issue["severity"] == "note"],
        "diagnostics": issues,
    }


def _cli_validation_receipt(messages: list[str], task_receipt: dict | None = None) -> dict:
    receipt = dict(task_receipt) if isinstance(task_receipt, dict) else {
        "schema_version": VALIDATION_RECEIPT_SCHEMA,
        "schema_revision": "1",
        "validator": {"name": "validate_workflow_contract", "build": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
        "valid": True, "hard": [], "warnings": [], "notes": [], "diagnostics": [],
    }
    issues = [item for item in receipt.get("diagnostics", []) if isinstance(item, dict)]
    issues.extend(_validation_issue(_receipt_severity(message), message) for message in messages)
    receipt["valid"] = not any(item.get("severity") == "hard" for item in issues)
    receipt["hard"] = [item for item in issues if item.get("severity") == "hard"]
    receipt["warnings"] = [item for item in issues if item.get("severity") == "warning"]
    receipt["notes"] = [item for item in issues if item.get("severity") == "note"]
    receipt["diagnostics"] = issues
    return receipt


def validate_task_workspace_diagnostics(task_dir: Path) -> dict:
    return validation_receipt(Path(task_dir))


def validate_task_workspace(task_dir: Path, *, diagnostics: bool = False) -> list[str] | dict:
    raw_errors = _validate_task_workspace_hard(Path(task_dir))
    if diagnostics:
        return validation_receipt(Path(task_dir), hard_errors=raw_errors)
    return [message for message in raw_errors if _receipt_severity(message) == "hard"]


def validate_patsnap_query_file(
    feature_path: Path,
    query_path: Path,
    route_id: str,
    route_targets: list[str],
    retrieval_targets: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    feature = load_json(feature_path, errors)
    query = load_json(query_path, errors)
    features = feature.get("atomic_features") if isinstance(feature, dict) else None
    feature_map = {
        item["id"]: item
        for item in (features if isinstance(features, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    }
    require(bool(feature_map), f"{feature_path}: Feature atomic_features are required", errors)
    require(is_unique_string_list(route_targets), f"{query_path}: route targets must be unique strings", errors)
    targets = retrieval_targets if retrieval_targets is not None else route_targets
    require(is_unique_string_list(targets) and bool(targets) and set(targets) <= set(route_targets), f"{query_path}: retrieval targets must be a non-empty route subset", errors)
    if isinstance(query, dict) and feature_map and is_unique_string_list(route_targets) and is_unique_string_list(targets):
        _v3_validate_query(query_path, query, feature_map, route_id, set(targets), errors)
    return errors


def compile_patsnap_query_suite(
    feature_path: Path,
    output_dir: Path,
    route_id: str,
    route_targets: list[str],
    expansion_target: str | None = None,
    retrieval_targets: list[str] | None = None,
    *,
    anchor_targets: list[str] | None = None,
    gap_targets: list[str] | None = None,
    carrier_targets: list[str] | None = None,
    variant_offset: int = 0,
) -> list[str]:
    errors: list[str] = []
    require(type(variant_offset) is int and variant_offset >= 0, f"{feature_path}: variant_offset must be a non-negative integer", errors)
    if _hard_validation_errors(errors):
        return errors
    feature = load_json(feature_path, errors)
    features = feature.get("atomic_features") if isinstance(feature, dict) else None
    feature_map = {
        item["id"]: item
        for item in (features if isinstance(features, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    }
    route_targets = sorted(route_targets)
    require(is_unique_string_list(route_targets) and set(route_targets) <= set(feature_map), f"{feature_path}: compile route targets are invalid", errors)
    explicit_anchors = set(anchor_targets or [])
    explicit_gaps = set(gap_targets or [])
    explicit_carriers = set(carrier_targets or [])
    structured_roles = bool(anchor_targets or gap_targets or carrier_targets)
    if structured_roles:
        require(is_unique_string_list(anchor_targets or [], nonempty=False) and is_unique_string_list(gap_targets or [], nonempty=False) and is_unique_string_list(carrier_targets or [], nonempty=False), f"{feature_path}: anchor/gap/carrier targets must be unique strings", errors)
        require(explicit_anchors | explicit_gaps | explicit_carriers <= set(route_targets), f"{feature_path}: anchor/gap/carrier targets must be route targets", errors)
        require(not explicit_anchors & explicit_gaps and not explicit_anchors & explicit_carriers and not explicit_gaps & explicit_carriers, f"{feature_path}: anchor/gap/carrier targets must be mutually exclusive", errors)
        require(len(explicit_anchors) <= 2, f"{feature_path}: at most two explicit anchor targets are supported", errors)
        semantic_targets = [target for target in route_targets if target not in explicit_carriers]
        require(bool(semantic_targets), f"{feature_path}: carrier targets cannot be the entire route; at least one retrieval anchor/gap target is required", errors)
        if retrieval_targets is not None:
            require(is_unique_string_list(retrieval_targets) and set(retrieval_targets) <= set(semantic_targets), f"{feature_path}: compile retrieval targets must be a non-empty semantic subset", errors)
            semantic_targets = sorted(retrieval_targets)
        targets = sorted(semantic_targets)
    else:
        targets = sorted(retrieval_targets if retrieval_targets is not None else route_targets)
        require(is_unique_string_list(targets) and bool(targets) and set(targets) <= set(route_targets), f"{feature_path}: compile retrieval targets must be a non-empty route subset", errors)
    if expansion_target is not None:
        require(len(targets) > 1 and expansion_target in targets, f"{feature_path}: expansion target must be one retrieval target in a multi-target subset", errors)
    if _hard_validation_errors(errors):
        return errors

    if structured_roles:
        anchors = sorted(item for item in explicit_anchors if item in targets)
        gaps = sorted(item for item in explicit_gaps if item in targets and item not in explicit_anchors)
        remainder = [target for target in targets if target not in anchors and target not in gaps]
        ordered_targets = anchors + gaps + remainder
        if anchors:
            gap_order = gaps + [item for item in remainder if item not in gaps]
            capacity = 3 - len(anchors)
            target_chunks = [sorted(set([*anchors, *gap_order[index:index + capacity]])) for index in range(0, len(gap_order), capacity)] or [sorted(anchors)]
        else:
            target_chunks = [ordered_targets[index:index + 3] for index in range(0, len(ordered_targets), 3)] or [targets]
        def spec_parts(prefix: str, language: str, fields: tuple[str, ...]) -> list[tuple[str, str, tuple[str, ...], list[str], str]]:
            return [
                (prefix if len(target_chunks) == 1 else f"{prefix}_part_{index + 1:03d}", language, fields, chunk, "gap_technical_relation" if len(chunk) > 1 else "gap_feature_proximity")
                for index, chunk in enumerate(target_chunks)
            ]
        specs = (
            spec_parts("patsnap_zh_feature_cn", "zh", ("key_terms_cn", "synonyms_cn", "feature_cn"))
            + spec_parts("patsnap_en_machine", "en", ("translation_variants_en",))
            + spec_parts("patsnap_en_native", "en", ("synonyms_en", "feature_native_en"))
        )
    else:
        relation_batches = _v3_relation_target_batches(targets)
        relation_purpose = "gap_technical_relation" if len(targets) > 1 else "gap_feature_proximity"
        specs = []
        for batch_index, batch in enumerate(relation_batches, start=1):
            suffix = f"_{batch_index:03d}" if len(relation_batches) > 1 else ""
            batch_targets = list(batch)
            specs.extend([
                (f"patsnap_zh_feature_cn{suffix}", "zh", ("key_terms_cn", "synonyms_cn", "feature_cn"), batch_targets, relation_purpose),
                (f"patsnap_en_machine{suffix}", "en", ("translation_variants_en",), batch_targets, relation_purpose),
                (f"patsnap_en_native{suffix}", "en", ("synonyms_en", "feature_native_en"), batch_targets, relation_purpose),
            ])
    if expansion_target is not None:
        expansion_targets = [expansion_target]
        expansion_prefix = f"patsnap_expansion_{_v3_safe_target_suffix(expansion_target)}"
        specs.extend([
            (f"{expansion_prefix}_zh_feature_cn", "zh", ("key_terms_cn", "synonyms_cn", "feature_cn"), expansion_targets, "gap_feature_proximity"),
            (f"{expansion_prefix}_en_machine", "en", ("translation_variants_en",), expansion_targets, "gap_feature_proximity"),
            (f"{expansion_prefix}_en_native", "en", ("synonyms_en", "feature_native_en"), expansion_targets, "gap_feature_proximity"),
        ])
    compiled: list[tuple[Path, dict]] = []
    for query_id, language, field_choices, query_targets, purpose in specs:
        groups, rendered_groups, used_fields = [], [], set()
        for target in query_targets:
            selected_field = None
            selected_term = None
            for field in field_choices:
                value = feature_map[target].get(field)
                values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
                usable_values = [item.strip() for item in values if isinstance(item, str) and item.strip()]
                if usable_values:
                    ordered_values = sorted(usable_values, key=lambda item: (len(item), item)) if field == "translation_variants_en" else usable_values
                    selected_term = ordered_values[variant_offset % len(ordered_values)]
                else:
                    selected_term = None
                if selected_term is not None:
                    selected_field = field
                    break
            if selected_field is None or selected_term is None:
                errors.append(f"{feature_path}: {query_id} has no usable Feature material for {target}")
                continue
            tokens = _v3_term_tokens(selected_term)
            if not tokens:
                errors.append(f"{feature_path}: {query_id} Feature material for {target} has no searchable token")
                continue
            rendered_groups.append(
                " $W2 ".join(tokens) if selected_field in V3_W2_TERM_FIELDS and len(tokens) > 1 else selected_term.strip()
            )
            groups.append({"target_feature_id": target, "terms": [selected_term], "source": f"{target}.{selected_field}"})
            used_fields.add(selected_field)
        if not rendered_groups:
            continue
        allowed = V3_TERM_FIELDS["zh"] if language == "zh" else V3_TERM_FIELDS["en_machine"] if field_choices == ("translation_variants_en",) else V3_TERM_FIELDS["en_native"]
        query = {
            "query_id": query_id,
            "scope": {
                "gap_route_id": route_id,
                "language": language,
                "purpose": purpose,
                "target_feature_ids": query_targets,
            },
            "query_text": f"TACD:({' $SEN '.join(f'({group})' for group in rendered_groups)})" if len(rendered_groups) > 1 else f"TACD:({rendered_groups[0]})",
            "expression_source": "+".join(field for field in allowed if field in used_fields),
            "term_groups": groups,
        }
        query_errors: list[str] = []
        _v3_validate_query(output_dir / f"{query_id}.json", query, feature_map, route_id, set(targets), query_errors)
        errors.extend(query_errors)
        compiled.append((output_dir / f"{query_id}.json", query))
    compiled_union = set().union(*(set(query.get("scope", {}).get("target_feature_ids", [])) for _, query in compiled)) if compiled else set()
    require(compiled_union == set(targets), f"{feature_path}: compiled query target union must equal semantic retrieval targets", errors)
    if _hard_validation_errors(errors):
        return errors
    output_dir.mkdir(parents=True, exist_ok=True)
    for path, query in compiled:
        payload = (json.dumps(query, ensure_ascii=False, indent=2) + "\n").encode()
        descriptor, temporary_name = tempfile.mkstemp(dir=output_dir, prefix=f".{path.name}.", suffix=".tmp")
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return errors


def _validate_search_attempt_draft_loaded(
    task_dir: Path,
    result_path: Path,
    state: dict,
    result: dict,
) -> list[str]:
    """Validate a Search draft against an already loaded state snapshot.

    The normal read-only entry point loads state itself.  The formal Search
    publisher invokes this helper while holding the workflow-state lock, so it
    must not reopen ``workflow_state.json`` and try to acquire a nested shared
    lock on the same directory.
    """
    errors: list[str] = []
    task_key, attempt_id = result.get("task_key"), result.get("attempt_id")
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) and isinstance(task_key, str) else None
    attempts = task.get("attempts") if isinstance(task, dict) and task.get("agent") == "search" else None
    attempt = next((item for item in attempts if isinstance(item, dict) and item.get("attempt_id") == attempt_id), None) if isinstance(attempts, list) else None
    require(isinstance(task, dict) and isinstance(attempt, dict), f"{result_path}: Search task/attempt is not registered", errors)
    attempt_dir = resolve_under(task_dir, attempt.get("attempt_dir") if isinstance(attempt, dict) else None, f"{result_path}: attempt_dir", errors)
    if not isinstance(task, dict) or not isinstance(attempt, dict) or attempt_dir is None:
        return errors
    require(is_under(result_path.resolve(), attempt_dir), f"{result_path}: draft must stay inside the registered attempt_dir", errors)
    if type(result.get("retrieval_contract_version")) is int and result.get("retrieval_contract_version") == 2:
        if result.get("search_goal") in {"novelty_search", "common_knowledge_evidence"}:
            require("patsnap" not in json.dumps(result, ensure_ascii=False).casefold(), f"{result_path}: novelty/common Search v2 is EPO-only", errors)
            marker_present = any(
                isinstance(owner, dict) and owner.get("epo_candidate_policy") is not None
                for owner in (attempt, result)
            )
            round_state: dict = {}
            if marker_present or _m4_round_task_registered(state, task_key, "search"):
                binding = _m4_authoritative_round(state, task_key, "search", result_path, result, errors)
                if binding is not None:
                    _round_id, round_state = binding
            _m4_validate_v2_bounded_window(
                task_dir, attempt_dir, attempt, round_state, result_path, result, errors,
                state.get("prior_art_cutoff_date") if isinstance(state.get("prior_art_cutoff_date"), str) else None,
            )
        validate_search_result(result_path, result, errors)
        return errors
    artifact_files = [
        str(path.relative_to(task_dir))
        for path in sorted(attempt_dir.rglob("*"))
        if path.is_file() and path.resolve() != result_path.resolve()
    ]
    checked_attempt = dict(attempt, status="completed", artifact_files=artifact_files)
    checked_task = dict(task, selected_attempt=attempt_id)
    if WEB_FALLBACK.web_task_is_candidate_source(checked_task, result):
        WEB_FALLBACK.validate_web_search_result(
            task_dir,
            attempt_dir,
            result_path,
            task_key,
            attempt_id,
            checked_task,
            checked_attempt,
            state,
            result,
            errors,
            preflight=True,
        )
        return errors
    validator = validate_search_v4_attempt if result.get("retrieval_contract_version") == 4 else validate_search_v3_attempt
    if validator is validate_search_v3_attempt:
        validator(
            task_dir,
            attempt_dir,
            result_path,
            task_key,
            attempt_id,
            checked_task,
            checked_attempt,
            state,
            result,
            errors,
            require_enrichment=True,
        )
    else:
        validator(
            task_dir,
            attempt_dir,
            result_path,
            task_key,
            attempt_id,
            checked_task,
            checked_attempt,
            state,
            result,
            errors,
        )
    return errors


def validate_search_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    errors: list[str] = []
    state = load_json(task_dir / "workflow_state.json", errors)
    result = load_json(result_path, errors)
    if not isinstance(state, dict) or not isinstance(result, dict):
        return errors
    return _validate_search_attempt_draft_loaded(task_dir, result_path, state, result)


def _regular_draft_input(
    task_dir: Path,
    relative: object,
    label: str,
    errors: list[str],
) -> Path | None:
    """Resolve one immutable task input without changing workflow state."""
    path = resolve_under(task_dir, relative, label, errors)
    if path is None:
        return None
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        errors.append(f"{label}: file does not exist")
        return None
    except OSError as exc:
        errors.append(f"{label}: file identity read failed: {exc}")
        return None
    require(not stat.S_ISLNK(mode) and stat.S_ISREG(mode), f"{label}: input must be a regular non-symlink file", errors)
    return path if not stat.S_ISLNK(mode) and stat.S_ISREG(mode) else None


def _absolute_lexical_path(task_dir: Path, path: Path) -> Path:
    """Make a path absolute without following its final symlink."""
    candidate = path if path.is_absolute() else task_dir / path
    return candidate.parent.resolve() / candidate.name


def _running_attempt_context(
    task_dir: Path,
    state: dict,
    result_path: Path,
    result: dict,
    expected_agent: str,
    errors: list[str],
    *,
    label: str,
    allow_legacy_missing_input_files: bool = False,
    official_result: bool = False,
) -> dict | None:
    """Bind a draft or published output to one registered running attempt.

    This helper deliberately reads only the supplied state and draft.  It does
    not repair missing metadata, register a result hash, select an attempt, or
    create the formal output file.
    """
    task_key, attempt_id = result.get("task_key"), result.get("attempt_id")
    require(
        isinstance(task_key, str) and bool(task_key)
        and isinstance(attempt_id, str) and bool(attempt_id),
        f"{result_path}: {label} draft task_key and attempt_id are required",
        errors,
    )
    tasks = state.get("tasks")
    task = tasks.get(task_key) if isinstance(tasks, dict) and isinstance(task_key, str) else None
    require(
        isinstance(task, dict)
        and task.get("agent") == expected_agent
        and task.get("reply_round_id") is None
        and not task_key.startswith("reply-"),
        f"{result_path}: {label} task is not a registered root task",
        errors,
    )
    attempts = task.get("attempts") if isinstance(task, dict) else None
    matches = [
        item for item in attempts
        if isinstance(item, dict) and item.get("attempt_id") == attempt_id
    ] if isinstance(attempts, list) else []
    require(
        len(matches) == 1,
        f"{result_path}: {label} task/attempt is not uniquely registered",
        errors,
    )
    if not isinstance(task, dict) or len(matches) != 1:
        return None
    attempt = matches[0]
    running_attempts = [item for item in attempts if isinstance(item, dict) and item.get("status") == "running"]
    require(
        len(running_attempts) == 1 and running_attempts[0] is attempt,
        f"{result_path}: {label} requires one exact running attempt",
        errors,
    )
    attempt_dir = resolve_under(task_dir, attempt.get("attempt_dir"), f"{result_path}: {label} attempt_dir", errors)
    output_path = resolve_under(task_dir, attempt.get("output_file"), f"{result_path}: {label} output_file", errors)
    if attempt_dir is None or output_path is None:
        return None
    require(
        not attempt_dir.is_symlink() and attempt_dir.is_dir(),
        f"{result_path}: {label} attempt_dir must be a trusted directory",
        errors,
    )
    expected_draft = attempt_dir / "result.preflight.json"
    require(
        output_path == attempt_dir / "result.json",
        f"{result_path}: {label} output_file must be the attempt-local result.json",
        errors,
    )
    if official_result:
        require(
            result_path == output_path and output_path.is_file() and not output_path.is_symlink(),
            f"{result_path}: {label} official result must be the registered attempt-local result.json",
            errors,
        )
    else:
        require(
            result_path == expected_draft
            and result_path != output_path
            and not result_path.is_symlink(),
            f"{result_path}: {label} draft must be the attempt-local result.preflight.json, not output_file",
            errors,
        )
        require(
            not output_path.exists(),
            f"{result_path}: {label} output_file already exists",
            errors,
        )
    require(
        task.get("status") == "running"
        and task.get("selected_attempt") is None
        and attempt.get("status") == "running",
        f"{result_path}: {label} draft requires one exact running task and attempt",
        errors,
    )

    running = state.get("running_tasks")
    marker_indexes = [
        index for index, item in enumerate(running if isinstance(running, list) else [])
        if isinstance(item, dict)
        and item.get("task_key") == task_key
        and item.get("attempt_id") == attempt_id
    ]
    require(
        len(marker_indexes) == 1,
        f"{result_path}: {label} running marker is missing or duplicated",
        errors,
    )
    marker = running[marker_indexes[0]] if isinstance(running, list) and len(marker_indexes) == 1 else None
    if isinstance(marker, dict):
        expected_marker = {
            "task_key": task_key,
            "agent": expected_agent,
            "attempt_id": attempt_id,
            "attempt_dir": attempt.get("attempt_dir"),
            "output_file": attempt.get("output_file"),
            "status": "running",
        }
        require(
            all(marker.get(field) == value for field, value in expected_marker.items()),
            f"{result_path}: {label} running marker does not match attempt",
            errors,
        )

    attempt_input_marker = "input_files" in attempt
    marker_input_marker = isinstance(marker, dict) and "input_files" in marker
    input_files_declared = attempt_input_marker or marker_input_marker
    input_files: list[str] = []
    if not input_files_declared and not allow_legacy_missing_input_files:
        errors.append(f"{result_path}: {label} attempt and running marker must register input_files")
    elif input_files_declared:
        attempt_inputs = attempt.get("input_files")
        marker_inputs = marker.get("input_files") if isinstance(marker, dict) else None
        require(
            isinstance(attempt_inputs, list) and isinstance(marker_inputs, list),
            f"{result_path}: {label} input_files must be arrays on attempt and marker",
            errors,
        )
        if isinstance(attempt_inputs, list):
            input_files = attempt_inputs
            require(
                is_unique_string_list(attempt_inputs, nonempty=True),
                f"{result_path}: {label} input_files must be unique non-empty strings",
                errors,
            )
            for index, relative in enumerate(attempt_inputs):
                _regular_draft_input(
                    task_dir,
                    relative,
                    f"{result_path}: {label} input_files[{index}]",
                    errors,
                )
        require(
            marker_inputs == attempt_inputs,
            f"{result_path}: {label} running marker input_files does not match attempt",
            errors,
        )

    return {
        "task_key": task_key,
        "attempt_id": attempt_id,
        "task": task,
        "attempt": attempt,
        "marker": marker,
        "attempt_dir": attempt_dir,
        "output_path": output_path,
        "input_files": input_files,
        "input_files_declared": input_files_declared,
    }


def _require_draft_input(
    task_dir: Path,
    context: dict,
    relative: object,
    expected_sha256: object,
    label: str,
    errors: list[str],
) -> Path | None:
    path = _regular_draft_input(task_dir, relative, label, errors)
    if path is None:
        return None
    if context.get("input_files_declared"):
        require(
            isinstance(relative, str) and relative in context.get("input_files", []),
            f"{label}: selected authoritative input is not registered in input_files",
            errors,
        )
    if expected_sha256 is not None:
        require(
            isinstance(expected_sha256, str) and SHA256_RE.fullmatch(expected_sha256) is not None,
            f"{label}: SHA-256 is invalid",
            errors,
        )
        if isinstance(expected_sha256, str) and SHA256_RE.fullmatch(expected_sha256) is not None:
            require(
                sha256_file(path) == expected_sha256,
                f"{label}: SHA-256 mismatch",
                errors,
            )
    return path


def _require_draft_input_registration(
    task_dir: Path,
    context: dict,
    inputs: list[tuple[object, object, str]],
    errors: list[str],
) -> None:
    for relative, expected_sha256, label in inputs:
        _require_draft_input(task_dir, context, relative, expected_sha256, label, errors)


def _validate_feature_attempt_draft(
    task_dir: Path,
    result_path: Path,
    state: dict,
    result: dict,
) -> list[str]:
    errors: list[str] = []
    context = _running_attempt_context(
        task_dir, state, result_path, result, "feature", errors,
        label="Feature",
    )
    if context is None:
        return errors
    version = result.get("retrieval_contract_version")
    task_info_path = task_dir / "task_info.json"
    task_info = load_json(task_info_path, errors) if version == 3 else None
    if version == 3:
        _require_draft_input_registration(
            task_dir,
            context,
            [("task_info.json", sha256_file(task_info_path) if task_info_path.is_file() else None, "Feature selected task_info")],
            errors,
        )
    validate_feature_result(
        result_path,
        result,
        errors,
        task_info if isinstance(task_info, dict) else None,
        task_info_path if version == 3 else None,
    )
    return errors


def validate_feature_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Read-only validation of one running root Feature preflight draft."""
    task_dir = Path(task_dir).resolve()
    result_path = _absolute_lexical_path(task_dir, Path(result_path))
    errors: list[str] = []
    require(is_under(result_path, task_dir), f"{result_path}: Feature draft must stay inside the task workspace", errors)
    if errors:
        return errors
    state = load_json(task_dir / "workflow_state.json", errors)
    result = load_json(result_path, errors)
    if not isinstance(state, dict) or not isinstance(result, dict):
        return errors
    try:
        return _validate_feature_attempt_draft(task_dir, result_path, state, result)
    except (OSError, ValueError) as exc:
        return [f"{result_path}: Feature draft validation failed: {exc}"]


def _validate_screen_attempt_draft(
    task_dir: Path,
    result_path: Path,
    state: dict,
    result: dict,
) -> list[str]:
    errors: list[str] = []
    context = _running_attempt_context(
        task_dir, state, result_path, result, "screen", errors,
        label="Screen",
    )
    if context is None:
        return errors
    version = result.get("retrieval_contract_version")
    if version == 3:
        pointer = result.get("input_search")
        if isinstance(pointer, dict):
            _require_draft_input_registration(
                task_dir,
                context,
                [(pointer.get("result_file"), pointer.get("sha256"), "Screen selected Search result")],
                errors,
            )
        validate_screen_v3_attempt(
            task_dir,
            context["attempt_dir"],
            result_path,
            context["task_key"],
            context["attempt_id"],
            context["task"],
            context["attempt"],
            state,
            result,
            errors,
            new_profile=isinstance(state.get("validation_contract"), dict),
            preflight=True,
        )
    elif version == 4:
        validate_screen_v4_attempt(
            task_dir,
            context["attempt_dir"],
            result_path,
            context["task_key"],
            context["attempt_id"],
            context["task"],
            context["attempt"],
            state,
            result,
            errors,
            new_profile=isinstance(state.get("validation_contract"), dict),
            preflight=True,
        )
    elif version == 2:
        _m4_validate_v2_screen_candidates(
            task_dir,
            result_path,
            state,
            context["attempt"],
            result,
            errors,
        )
        validate_screen_result(result_path, result, errors)
    else:
        validate_screen_result(result_path, result, errors)
    return errors


def validate_screen_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Read-only validation of one running root Screen preflight draft."""
    task_dir = Path(task_dir).resolve()
    result_path = _absolute_lexical_path(task_dir, Path(result_path))
    errors: list[str] = []
    require(is_under(result_path, task_dir), f"{result_path}: Screen draft must stay inside the task workspace", errors)
    if errors:
        return errors
    state = load_json(task_dir / "workflow_state.json", errors)
    result = load_json(result_path, errors)
    if not isinstance(state, dict) or not isinstance(result, dict):
        return errors
    try:
        return _validate_screen_attempt_draft(task_dir, result_path, state, result)
    except (OSError, ValueError) as exc:
        return [f"{result_path}: Screen draft validation failed: {exc}"]


def _validate_compare_attempt_draft(
    task_dir: Path,
    result_path: Path,
    state: dict,
    task_info: dict,
    result: dict,
    *,
    allow_legacy_missing_input_files: bool = False,
    official_result: bool = False,
) -> list[str]:
    errors: list[str] = []
    try:
        STATE_UPDATER.validate_runtime_binding_transition(state, state)
    except ValueError as exc:
        errors.append(f"{task_dir / 'workflow_state.json'}: {exc}")
    context = _running_attempt_context(
        task_dir,
        state,
        result_path,
        result,
        "compare",
        errors,
        label="Compare",
        allow_legacy_missing_input_files=allow_legacy_missing_input_files,
        official_result=official_result,
    )
    if context is None:
        return errors
    task_key = context["task_key"]
    attempt_id = context["attempt_id"]
    task = context["task"]
    attempt = context["attempt"]

    feature_results = _selected_attempt_result(task_dir, state, "feature", errors)
    if len(feature_results) != 1:
        return errors
    _feature_key, feature, feature_path = feature_results[0]
    require(
        feature.get("retrieval_contract_version") == 3 and feature.get("feature_scope") == "claim_only",
        f"{feature_path}: selected Feature for Compare must be v3 claim_only",
        errors,
    )
    fetch_binding = _selected_fetch_fulltext(
        task_dir, state, task.get("source_fetch_task_key"), errors
    )
    if fetch_binding is None:
        return errors
    fetched, fetch_path, fulltext_file, fulltext_sha256, doc_id, fulltext_path = fetch_binding
    expected_output = _validate_root_compare_namespace(
        task_key,
        attempt_id,
        attempt,
        fetched,
        errors,
        str(result_path),
    )
    source = _compare_source_expectations(task_dir, state, fetched, errors, attempt)
    task_info_path = task_dir / "task_info.json"
    feature_relative = str(feature_path.relative_to(task_dir))
    source_inputs: list[str] = []
    if isinstance(source, dict):
        source_inputs.extend(
            value for value in (source.get("d_result_file"), source.get("h_result_file"))
            if isinstance(value, str) and value
        )
    fetch_relative = str(fetch_path.relative_to(task_dir))
    authoritative_inputs = list(dict.fromkeys([
        "task_info.json",
        feature_relative,
        *source_inputs,
        fetch_relative,
        fulltext_file,
    ]))
    if context["input_files_declared"]:
        require(
            context["input_files"] == authoritative_inputs,
            f"{result_path}: Compare input_files must exactly cover selected authoritative inputs",
            errors,
        )
    registrations: list[tuple[object, object, str]] = [
        ("task_info.json", sha256_file(task_info_path), "Compare selected task_info"),
        (feature_relative, sha256_file(feature_path), "Compare selected Feature"),
    ]
    for relative in source_inputs:
        source_path = _regular_draft_input(
            task_dir,
            relative,
            f"{result_path}: Compare selected source {relative}",
            errors,
        )
        registrations.append(
            (relative, sha256_file(source_path) if source_path is not None else None, f"Compare selected source {relative}")
        )
    registrations.extend([
        (fetch_relative, sha256_file(fetch_path), "Compare selected Fetch result"),
        (fulltext_file, fulltext_sha256, "Compare selected Fetch fulltext"),
    ])
    _require_draft_input_registration(
        task_dir,
        context,
        registrations,
        errors,
    )
    validate_compare_result(
        result_path,
        result,
        errors,
        task_info,
        feature,
        expected_task_key=task_key,
        selected_task_info_sha256=sha256_file(task_dir / "task_info.json"),
        selected_feature_path=str(feature_path.relative_to(task_dir)),
        selected_feature_sha256=sha256_file(feature_path),
        selected_fulltext_file=fulltext_file,
        selected_fulltext_sha256=fulltext_sha256,
        selected_doc_id=doc_id,
        selected_fulltext_path=fulltext_path,
        expected_output_file=expected_output,
        expected_source_round_id=source.get("source_round_id") if isinstance(source, dict) else None,
        expected_search_goal=source.get("search_goal") if isinstance(source, dict) else None,
        expected_d_result_file=source.get("d_result_file") if isinstance(source, dict) else None,
        expected_h_result_file=source.get("h_result_file") if isinstance(source, dict) else None,
        expected_doc_type=source.get("doc_type") if isinstance(source, dict) else None,
        expected_external_doc_id=source.get("external_doc_id") if isinstance(source, dict) else None,
        expected_source=source.get("source") if isinstance(source, dict) else None,
        expected_purpose=source.get("purpose") if isinstance(source, dict) else None,
    )
    return errors


def validate_compare_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Validate one running root Compare draft against selected inputs."""
    task_dir = Path(task_dir).resolve()
    result_path = _absolute_lexical_path(task_dir, Path(result_path))
    errors: list[str] = []
    require(is_under(result_path, task_dir), f"{result_path}: Compare draft must stay inside the task workspace", errors)
    if errors:
        return errors
    state = load_json(task_dir / "workflow_state.json", errors)
    task_info = load_json(task_dir / "task_info.json", errors)
    result = load_json(result_path, errors)
    if not all(isinstance(value, dict) for value in (state, task_info, result)):
        return errors
    return _validate_compare_attempt_draft(task_dir, result_path, state, task_info, result)


def _validate_judge_attempt_draft(
    task_dir: Path,
    result_path: Path,
    state: dict,
    task_info: dict,
    result: dict,
    *,
    official_result: bool = False,
) -> list[str]:
    errors: list[str] = []
    context = _running_attempt_context(
        task_dir, state, result_path, result, "judge", errors,
        label="Judge", official_result=official_result,
    )
    if context is None:
        return errors
    chain = validate_selected_compare_chain(task_dir, state, task_info, errors)
    if chain is None:
        return errors
    feature, feature_path, feature_hash, compare_records = chain
    _require_draft_input_registration(
        task_dir,
        context,
        [
            ("task_info.json", sha256_file(task_dir / "task_info.json"), "Judge selected task_info"),
            (str(feature_path.relative_to(task_dir)), feature_hash, "Judge selected Feature"),
            *[
                (path, result_hash, f"Judge selected Compare {compare.get('doc_id')!r}")
                for compare, path, result_hash in compare_records
            ],
        ],
        errors,
    )
    effective_gap = _derive_effective_coverage_gap(task_dir, state, errors)
    _validate_stage_result(
        "judge", context["task_key"], result, result_path, errors,
        coverage_gap=effective_gap,
        new_profile=isinstance(state.get("validation_contract"), dict),
        task_dir=task_dir,
        expected_cutoff=task_info.get("prior_art_cutoff_date"),
    )
    validate_judge_result(
        result_path,
        result,
        errors,
        task_info,
        feature,
        compare_records,
        expected_task_key=context["task_key"],
        selected_task_info_sha256=sha256_file(task_dir / "task_info.json"),
        selected_feature_path=str(feature_path.relative_to(task_dir)),
        selected_feature_sha256=feature_hash,
        eligible_prior_art_doc_ids=_v7_eligible_prior_art_doc_ids(task_dir, state, task_info, compare_records, errors),
        expected_compare_document_groups=selected_compare_document_groups(task_dir, state, compare_records, errors),
    )
    return errors


def validate_judge_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Read-only validation of one running root Judge preflight draft."""
    task_dir = Path(task_dir).resolve()
    result_path = _absolute_lexical_path(task_dir, Path(result_path))
    errors: list[str] = []
    require(is_under(result_path, task_dir), f"{result_path}: Judge draft must stay inside the task workspace", errors)
    if errors:
        return errors
    state = load_json(task_dir / "workflow_state.json", errors)
    task_info = load_json(task_dir / "task_info.json", errors)
    result = load_json(result_path, errors)
    if not all(isinstance(value, dict) for value in (state, task_info, result)):
        return errors
    try:
        return _validate_judge_attempt_draft(task_dir, result_path, state, task_info, result)
    except (OSError, ValueError) as exc:
        return [f"{result_path}: Judge draft validation failed: {exc}"]


def publish_compare_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Validate and publish a root Compare draft without replacing any output."""
    task_dir, result_path = task_dir.resolve(), result_path.resolve()

    def publish(state_payload: bytes, _mode: int) -> list[str]:
        errors: list[str] = []
        try:
            state = _strict_json_loads(state_payload.decode("utf-8"))
            draft = SECURITY.read_path(result_path, "Compare draft")
            result = _strict_json_loads(draft.data.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, _DuplicateJSONKey, SECURITY.SecurityError) as exc:
            return [f"{result_path}: unreadable Compare publish input: {exc}"]
        task_info = load_json(task_dir / "task_info.json", errors)
        if not isinstance(state, dict) or not isinstance(result, dict) or not isinstance(task_info, dict):
            return errors or [f"{result_path}: Compare publish inputs must be JSON objects"]
        errors.extend(_validate_compare_attempt_draft(
            task_dir,
            result_path,
            state,
            task_info,
            result,
            allow_legacy_missing_input_files=True,
        ))
        if errors:
            return errors
        task = state["tasks"][result["task_key"]]
        attempt = next(item for item in task["attempts"] if item.get("attempt_id") == result["attempt_id"])
        output_path = task_dir / attempt["output_file"]
        try:
            SECURITY.install_bytes(output_path, draft.data, allow_existing_same=False, label="Compare result")
        except (OSError, SECURITY.SecurityError) as exc:
            return [f"{output_path}: Compare publish refused: {exc}"]
        return []

    try:
        return STATE_UPDATER.with_recovered_state(task_dir / "workflow_state.json", publish)
    except (OSError, ValueError) as exc:
        return [f"{task_dir / 'workflow_state.json'}: Compare publish failed: {exc}"]


def publish_search_attempt_draft(task_dir: Path, result_path: Path) -> list[str]:
    """Validate and publish one registered Search v4 draft without clobbering output."""
    task_dir, result_path = task_dir.resolve(), _absolute_lexical_path(task_dir.resolve(), result_path)

    def publish(state_payload: bytes, _mode: int) -> list[str]:
        errors: list[str] = []
        try:
            state = _strict_json_loads(state_payload.decode("utf-8"))
            draft = SECURITY.read_path(result_path, "Search draft")
            result = _strict_json_loads(draft.data.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, _DuplicateJSONKey, SECURITY.SecurityError) as exc:
            return [f"{result_path}: unreadable Search publish input: {exc}"]
        if not isinstance(state, dict) or not isinstance(result, dict):
            return [f"{result_path}: Search publish inputs must be JSON objects"]
        task_key, attempt_id = result.get("task_key"), result.get("attempt_id")
        tasks = state.get("tasks")
        task = tasks.get(task_key) if isinstance(tasks, dict) and isinstance(task_key, str) else None
        attempts = task.get("attempts") if isinstance(task, dict) else None
        matches = [
            item for item in attempts
            if isinstance(item, dict) and item.get("attempt_id") == attempt_id
        ] if isinstance(attempts, list) and isinstance(attempt_id, str) else []
        if not isinstance(task, dict) or task.get("agent") != "search" or len(matches) != 1:
            return [f"{result_path}: Search task/attempt is not uniquely registered"]
        attempt = matches[0]
        if task.get("status") != "running" or task.get("selected_attempt") is not None or attempt.get("status") != "running":
            return [f"{result_path}: Search publish requires one exact running unselected attempt"]
        running = state.get("running_tasks")
        markers = [
            item for item in running
            if isinstance(item, dict)
            and item.get("task_key") == task_key
            and item.get("attempt_id") == attempt_id
        ] if isinstance(running, list) else []
        expected_marker = {
            "task_key": task_key,
            "agent": "search",
            "attempt_id": attempt_id,
            "attempt_dir": attempt.get("attempt_dir"),
            "output_file": attempt.get("output_file"),
            "status": "running",
        }
        if len(markers) != 1 or any(markers[0].get(key) != value for key, value in expected_marker.items()):
            return [f"{result_path}: Search running marker does not match attempt"]
        attempt_dir = resolve_under(task_dir, attempt.get("attempt_dir"), f"{result_path}: Search attempt_dir", errors)
        output_path = resolve_under(task_dir, attempt.get("output_file"), f"{result_path}: Search output_file", errors)
        if attempt_dir is None or output_path is None:
            return errors
        expected_draft = attempt_dir / "result.preflight.json"
        if result_path != expected_draft:
            errors.append(f"{result_path}: Search draft must be the attempt-local result.preflight.json")
        if output_path != attempt_dir / "result.json":
            errors.append(f"{result_path}: Search output_file must be the attempt-local result.json")
        if not attempt_dir.is_dir() or output_path.exists():
            errors.append(f"{result_path}: Search output_file already exists or attempt_dir is missing")
        if errors:
            return errors
        errors.extend(_validate_search_attempt_draft_loaded(task_dir, result_path, state, result))
        candidate_window_policy = result.get("epo_candidate_policy") in EPO_CANDIDATE_POLICIES
        blocking_errors = _hard_validation_errors(errors) if candidate_window_policy else errors
        if blocking_errors:
            return errors
        try:
            SECURITY.install_bytes(output_path, draft.data, allow_existing_same=False, label="Search result")
        except (OSError, SECURITY.SecurityError) as exc:
            return [f"{output_path}: Search publish refused: {exc}"]
        return []

    try:
        return STATE_UPDATER.with_recovered_state(task_dir / "workflow_state.json", publish)
    except (OSError, ValueError) as exc:
        return [f"{task_dir / 'workflow_state.json'}: Search publish failed: {exc}"]


def inspect_workspace(workspace: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    for task_info_path in workspace.glob("*/task_info.json"):
        try:
            task_info = _strict_json_loads(task_info_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, _DuplicateJSONKey) as exc:
            errors.append(f"{task_info_path}: unreadable JSON: {exc}")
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
            state = _strict_json_loads(payload.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, _DuplicateJSONKey) as exc:
            errors.append(f"{state_path}: unreadable JSON: {exc}")
            continue
        novelty = state.get("search_loops", {}).get("novelty_search", {})
        reason = novelty.get("termination_reason")
        if novelty.get("status") == "completed" and reason not in CONTROLLED_NOVELTY_REASONS:
            warnings.append(f"{state_path}: legacy novelty termination_reason={reason!r}; semantic migration required")
        if state.get("contract_version", 0) < 4:
            warnings.append(f"{state_path}: contract_version migration required")
        if state.get("contract_version", 0) >= 4 and not isinstance(state.get("search_source_priority"), dict):
            warnings.append(f"{state_path}: search_source_priority missing")
    return errors, warnings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", action="store_true", help="also report legacy workspace records")
    parser.add_argument("--task", type=Path, help="strictly validate one task workspace")
    parser.add_argument("--receipt", type=Path, help="write a machine-readable validation receipt")
    parser.add_argument("--json", action="store_true", dest="json_receipt", help="print one machine-readable validation receipt")
    parser.add_argument("--patsnap-query", type=Path, help="preflight one Search v3 PatSnap query before P002")
    parser.add_argument("--feature", type=Path, help="selected Feature result for --patsnap-query")
    parser.add_argument("--route-id", help="gap route id for --patsnap-query")
    parser.add_argument("--route-target", action="append", default=[], help="authoritative target Feature id; repeat as needed")
    parser.add_argument("--retrieval-target", action="append", default=[], help="selected discriminative retrieval target Feature id; repeat as needed")
    parser.add_argument("--anchor-target", action="append", default=[], help="semantic anchor Feature id; repeat as needed")
    parser.add_argument("--gap-target", action="append", default=[], help="semantic gap Feature id; repeat as needed")
    parser.add_argument("--carrier-target", action="append", default=[], help="carrier/alias Feature id excluded from retrieval expressions")
    parser.add_argument("--variant-offset", type=int, default=0, help="non-negative stable Feature material offset")
    parser.add_argument("--search-attempt-draft", type=Path, help="preflight a Search draft before publishing result.json")
    parser.add_argument("--feature-attempt-draft", type=Path, help="preflight a root Feature draft before publishing result.json")
    parser.add_argument("--screen-attempt-draft", type=Path, help="preflight a root Screen draft before publishing result.json")
    parser.add_argument("--publish-search-attempt-draft", type=Path, help="validate and publish a Search draft without replacement")
    parser.add_argument("--compare-attempt-draft", type=Path, help="preflight a root Compare draft before publishing result.json")
    parser.add_argument("--judge-attempt-draft", type=Path, help="preflight a root Judge draft before publishing result.json")
    parser.add_argument("--publish-compare-attempt-draft", type=Path, help="validate and publish a root Compare draft without replacement")
    parser.add_argument("--compile-patsnap-suite", type=Path, help="write the canonical Chinese/machine/native PatSnap query suite")
    parser.add_argument("--expansion-target", help="append one same-attempt proximity track for a route target")
    args = parser.parse_args()
    cli_messages: list[str] = []
    task_receipt: dict | None = None
    action_failed = False

    def action_precondition(message: str) -> bool:
        nonlocal action_failed
        if args.json_receipt:
            cli_messages.append(f"CLI precondition: {message}")
            action_failed = True
            return False
        parser.error(message)
        return False

    def collect(messages: list[str]) -> None:
        nonlocal action_failed
        cli_messages.extend(messages)
        if _hard_validation_errors(messages):
            action_failed = True
        if not args.json_receipt:
            for message in messages:
                print(f"{_receipt_severity(message).upper()}: {message}")

    draft_actions = (
        args.search_attempt_draft,
        args.publish_search_attempt_draft,
        args.feature_attempt_draft,
        args.screen_attempt_draft,
        args.compare_attempt_draft,
        args.judge_attempt_draft,
        args.publish_compare_attempt_draft,
    )
    if sum(bool(value) for value in draft_actions) > 1:
        if args.json_receipt:
            cli_messages.append("CLI precondition: choose only one attempt draft preflight")
            action_failed = True
        else:
            parser.error("choose only one attempt draft preflight")

    # Attempt-draft modes are self-contained, read-only gates over one
    # registered workspace attempt.  Keep the historical whole-repository
    # contract check for the normal/task paths, but do not make a draft
    # preflight depend on unrelated agent-profile files.
    errors = [] if any(bool(value) for value in draft_actions) else validate_contract()
    if errors:
        if args.json_receipt:
            receipt = _cli_validation_receipt(errors)
            if args.receipt:
                args.receipt.parent.mkdir(parents=True, exist_ok=True)
                temporary = args.receipt.with_name(f".{args.receipt.name}.tmp")
                temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(temporary, args.receipt)
            print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        else:
            for error in errors:
                print(f"ERROR: {error}")
        return 1

    if args.compile_patsnap_suite:
        if args.feature is None or not args.route_id or not args.route_target:
            action_precondition("--compile-patsnap-suite requires --feature, --route-id, and at least one --route-target")
        else:
            collect(compile_patsnap_query_suite(
                args.feature.resolve(), args.compile_patsnap_suite.resolve(), args.route_id, args.route_target,
                args.expansion_target, args.retrieval_target or None,
                anchor_targets=args.anchor_target, gap_targets=args.gap_target,
                carrier_targets=args.carrier_target, variant_offset=args.variant_offset,
            ))

    if args.patsnap_query:
        if args.feature is None or not args.route_id or not args.route_target:
            action_precondition("--patsnap-query requires --feature, --route-id, and at least one --route-target")
        else:
            collect(validate_patsnap_query_file(
                args.feature.resolve(), args.patsnap_query.resolve(), args.route_id, args.route_target,
                args.retrieval_target or None,
            ))

    if args.search_attempt_draft:
        if args.task is None:
            action_precondition("--search-attempt-draft requires --task")
        else:
            collect(validate_search_attempt_draft(args.task.resolve(), args.search_attempt_draft.resolve()))

    if args.publish_search_attempt_draft:
        if args.task is None:
            action_precondition("--publish-search-attempt-draft requires --task")
        else:
            collect(publish_search_attempt_draft(args.task.resolve(), args.publish_search_attempt_draft.resolve()))

    if args.feature_attempt_draft:
        if args.task is None:
            action_precondition("--feature-attempt-draft requires --task")
        else:
            collect(validate_feature_attempt_draft(args.task.resolve(), args.feature_attempt_draft))

    if args.screen_attempt_draft:
        if args.task is None:
            action_precondition("--screen-attempt-draft requires --task")
        else:
            collect(validate_screen_attempt_draft(args.task.resolve(), args.screen_attempt_draft))

    if args.compare_attempt_draft:
        if args.task is None:
            action_precondition("--compare-attempt-draft requires --task")
        else:
            collect(validate_compare_attempt_draft(
                args.task.resolve(),
                Path(os.path.abspath(args.compare_attempt_draft)),
            ))

    if args.judge_attempt_draft:
        if args.task is None:
            action_precondition("--judge-attempt-draft requires --task")
        else:
            collect(validate_judge_attempt_draft(args.task.resolve(), args.judge_attempt_draft))

    if args.publish_compare_attempt_draft:
        if args.task is None:
            action_precondition("--publish-compare-attempt-draft requires --task")
        else:
            collect(publish_compare_attempt_draft(args.task.resolve(), args.publish_compare_attempt_draft.resolve()))

    if args.task and not any(bool(value) for value in draft_actions):
        raw_task_errors = _validate_task_workspace_hard(args.task.resolve())
        task_receipt = validation_receipt(args.task.resolve(), hard_errors=raw_task_errors)
        if not args.json_receipt:
            for issue in task_receipt["diagnostics"]:
                print(f"{issue['severity'].upper()}: {issue['message']}")
        if task_receipt["hard"]:
            action_failed = True

    if args.workspace:
        workspace_errors, workspace_warnings = inspect_workspace(ROOT / "workspace")
        collect(workspace_errors)
        cli_messages.extend(f"workspace warning: {warning}" for warning in workspace_warnings)
        if not args.json_receipt:
            for warning in workspace_warnings:
                print(f"WARNING: {warning}")
            print(f"workspace health: {'WARN' if workspace_warnings else 'OK'} ({len(workspace_warnings)} legacy warning(s))")

    if args.json_receipt:
        receipt = _cli_validation_receipt(cli_messages, task_receipt)
        if args.receipt:
            args.receipt.parent.mkdir(parents=True, exist_ok=True)
            temporary = args.receipt.with_name(f".{args.receipt.name}.tmp")
            temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, args.receipt)
        print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
        return 1 if action_failed or receipt["hard"] else 0
    if args.receipt:
        receipt = _cli_validation_receipt(cli_messages, task_receipt)
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.receipt.with_name(f".{args.receipt.name}.tmp")
        temporary.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, args.receipt)
    if action_failed or (task_receipt is not None and task_receipt["hard"]):
        return 1
    print("workflow contract: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
