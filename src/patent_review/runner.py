import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Mapping, Sequence, TypedDict, get_args
from urllib.parse import unquote, urlsplit

from langchain.agents.structured_output import StructuredOutputValidationError, ToolStrategy
from pydantic import ConfigDict, with_config

from .artifacts import ArtifactError, secure_path, sha256_file
from .config import RuntimeCandidate
from .db import (
    APPLICATION_NUMBER,
    PUBLICATION_NUMBER,
    BusinessRuleError,
    case_lock,
    case_status,
    clear_selection,
    create_case,
    create_running_attempt,
    create_task,
    current_selection,
    register_root_artifact,
    record_route_snapshot,
    register_artifact,
    resolve_case,
    select_and_complete_case,
    select_attempt,
    terminate_attempt,
    transaction,
    _advisory_lock,
    _workspace_root,
)
from .graph import TECHNICAL_FIELDS, TechnicalState, read_checkpoint_state, run_m2_graph
from .model_client import (
    ModelTechnicalError,
    build_model,
    invoke_model,
    technical_error_class,
)
from .public_doi import (
    PUBLIC_DOI_ERROR_CLASSES,
    PUBLIC_DOI_MAX_BYTES,
    PUBLIC_DOI_MIN_BYTES,
)


IDENTITY_SOURCES = ("google_patents", "epo_bibliographic", "opened_web_source")
TARGET_FETCH_SOURCES = (
    "google_patents_pdf",
    "google_patents_html",
    "public_official_pdf",
    "epo_fulltext",
)
FETCH_SOURCE_LIMIT = 8
M45_SCHEMA_VERSION = 2
M45_ANNA_RESPONSE_SCHEMA_VERSION = 1
M46_SCHEMA_VERSION = 3
M47_SCHEMA_VERSION = 1
M46_SOURCES = (
    "anna", "public_doi", "mcp_pdf", "paddleocr_vl", "deepseek_ocr_2",
    "manual_markdown",
)
M46_OCR_SOURCES = ("paddleocr_vl", "deepseek_ocr_2")
M47_MANUAL_REASON_CODES = {"manual_fulltext", "needs_normalization", "no_text"}
M47_ANNA_MANUAL_ERROR_CLASSES = {"anna_no_exact_match"}
M410_ANNA_PUBLIC_FALLBACK_ERROR_CLASSES = {
    "anna_no_exact_match", "anna_mcp_unavailable", "anna_tool_failed",
    "mcp_timeout", "mcp_protocol_error", "mcp_rpc_error", "source_unavailable",
    "unavailable", "timeout", "network_timeout", "network_failed",
    "anna_network_failed",
    "anna_invalid_content",
}
M410_ANNA_FATAL_ERROR_CLASSES = {
    "anna_identity_mismatch", "anna_fulltext_identity_mismatch",
    "anna_response_invalid", "anna_download_path_invalid",
    "anna_candidate_unreadable", "anna_normalization_unavailable",
}
M410_PUBLIC_RECOVERABLE_ERROR_CLASSES = {
    "public_doi_unavailable", "public_doi_timeout", "public_doi_http_error",
    "public_doi_http_429", "public_doi_http_5xx",
}
M410_PUBLIC_FATAL_ERROR_CLASSES = set(PUBLIC_DOI_ERROR_CLASSES) - (
    M410_PUBLIC_RECOVERABLE_ERROR_CLASSES
)
ApplicantType = Literal[
    "university", "research_institute", "enterprise", "individual", "unknown"
]
APPLICANT_TYPES = set(get_args(ApplicantType))
CLAIM_TYPES = {"independent", "dependent"}
EXECUTION_PROFILES = {"fixture", "formal"}
FIXTURE_CONFIG_HASH = hashlib.sha256(b"patent-review-m2-explicit-fixture-v1").hexdigest()
M3_MODELS = {
    "search": ("deepseek_pro", "high"),
    "screen": ("deepseek_pro", "max"),
    "fetch": ("deepseek_flash", "high"),
    "compare": ("deepseek_pro", "max"),
}
COORDINATOR_MODELS = {"coordinator": ("deepseek_pro", "high")}
JUDGE_MODELS = {"judge": ("deepseek_pro", "max")}
REPORT_MODELS = {"report": ("deepseek_flash", "max")}
REPORT_TASK_KEY = "report"
M51_TASK_KEY = "judge:m5-1"
M51_SCHEMA_VERSION = 1
M52_TASK_KEY = "judge:m5-2"
M52_SCHEMA_VERSION = 1
M53_TASK_KEY = REPORT_TASK_KEY
M53_SCHEMA_VERSION = 1
M54_TASK_KEY = "coordinator"
M52_MAX_ROUNDS = 2
M52_MAX_EVIDENCE_PER_REQUEST = 3
M54_WAITING_TYPES = {
    "user_pdf",
    "manual_paper_pdf",
    "common_knowledge_evidence",
    "task_info_model",
    "feature_model",
    "selected_completed_judge",
    "selected_m5_1_needs_common_knowledge",
    "m4_terminal",
    "manual_exhausted",
    "m5_2_model_error",
    "manual_scheduling_deferred_m4_12",
    "paper_round_003_deferred_m4_12",
}
M54_COORDINATOR_PROMPT = (
    "You are the workflow Coordinator. You only coordinate the technical workflow and ask "
    "the user for missing input in natural language. Do not do professional patent work, "
    "call tools, or invent task/document identities. The Runner owns durable state. Return "
    "exactly status, waiting_input_type, task_id, doc_id, node_position, and message. "
    "status is waiting or ready; doc_id is null when not applicable; node_position is waiting. "
    "The message is returned for this turn only and is never persisted. On an unsatisfied "
    "answer return waiting with the same technical fields. Never complete the case."
)
REPORT_REQUIRED_HEADINGS = (
    "## 一、结论速览",
    "## 二、审查依据和判断标准",
    "## 三、权利要求和技术方案基础",
    "## 四、检索和筛选过程",
    "## 五、主要对比文件",
    "## 六、新颖性分析",
    "## 七、创造性分析",
    "## 八、逐项权利要求结论",
    "## 九、不可引用或相关度不足文献说明",
    "## 十、风险评估和应对建议",
    "## 十一、检索穷尽性和局限",
    "## 十二、最终结论",
)
PAPER_MODELS = {
    "paper": ("deepseek_pro", "high"),
    "pscreen": ("deepseek_pro", "max"),
}
M3_PROMPTS = {
    "search": """This is the formal M3.2 single-round Search slice. Follow the appended
source patent contract for professional policy. The Runner owns persistence and the 24-call
limit; ignore legacy Write/Bash/output mechanics. Use read_file and map
mcp__epo__search_patents to epo_search. Select exactly one doc_id from a successful receipt.
Keep coverage_barrier open and do not enter later rounds.""",
    "screen": """This is the formal M3.2 single-candidate Screen slice. Follow the appended
source patent contract for professional policy. The Runner owns persistence and candidate
identity; ignore legacy Write/Bash/output mechanics. Use read_file, return exactly
{\"decision\":\"selected\"} or {\"decision\":\"rejected\"}, and do not fetch, compare,
or enter later rounds.""",
    "fetch": """You are the single-document M3 Fetch Agent. The Runner supplies the canonical
doc_id, jurisdiction, document category/format, allowed sources, default source priority,
existing receipt facts, and remaining source-call budget. Read the exact screen_path first.
Choose one allowed source at a time with fetch_source(source, doc_id); the Runner never
performs fallback for you. A result with acquired=true, complete=true, and
identity_status=confirmed may be committed only by calling submit_fetch(receipt_id).
unavailable, timeout, unsupported, text_missing, and incomplete are recoverable facts:
choose another allowed source when one exists. Identity, path, hash, evidence, or doc_id
conflicts are fatal: stop. If no usable source remains, call finish_fetch with
status=needs_input and a safe reason_code. After a terminal tool, call no more tools.
Natural-language final text and a bare doc_id are never evidence. Do not use family
substitutes or invent OCR capabilities.""",
    "compare": """This is the formal M3.2 single-document Compare slice. Follow the
appended source patent contract for professional policy. The Runner owns input packets and
persistence; ignore legacy Write/Bash/output mechanics. Use read_file, cover every Feature
in packet order, and do not make a final legal judgment or close the barrier.""",
}
M45_FETCH_PROMPT = """You are the formal single-document NPL Fetch Agent for M4.5. Read
both exact Runner paths in the supplied packet first: the selected PScreen result and the
canonical frozen input packet. The Runner owns identity, paths, hashes, and persistence.
Call fetch_source(\"anna\", doc_id) exactly once. It performs the canonical exact-DOI
search and download internally; never infer or broaden identity, invoke another source, or
repeat the tool. A PDF download is only a candidate until the Runner confirms normalized
readable fulltext and identity. Submit only a Runner-issued receipt; otherwise finish with a
bounded reason code. Do not invent a path, scan latest files, expose provider bodies, or call
tools after a terminal result."""
M46_FETCH_PROMPT = """You are the formal single-document NPL Fetch Agent for M4.6. Read
both exact Runner paths in the supplied packet first. The Runner owns DOI identity, paths,
hashes, persistence, phase order, and the eight-call source budget. Use only the exact
fetch_source(source, doc_id) tool. The normal phase order is Anna exact DOI PDF acquisition;
when Anna has an auditable no-exact/technical/unavailable result and public_doi is allowed,
you may choose public_doi exactly once; after a public PDF, call mcp_pdf. Only an auditable
no_text or technical MCP result permits you to choose exactly one configured OCR source.
The Runner never chooses fallback or OCR for you. Do not repeat a source, invent paths, scan
latest files, or expose source bodies. Submit only a Runner-issued receipt after normalized
UTF-8 fulltext is verified. Otherwise finish with a bounded reason code. Do not call tools
after a terminal result."""
M47_MANUAL_FETCH_PROMPT = M46_FETCH_PROMPT + """

This is manual-PDF recovery. The supplied PDF is already the only input artifact.
Anna and every network source are forbidden. Your first fetch_source call must be
fetch_source(\"mcp_pdf\", doc_id); after no_text, choose at most one configured OCR
source. Keep the same four Runner tools and terminate through submit_fetch or finish_fetch."""
M412B2_MANUAL_MARKDOWN_FETCH_PROMPT = M46_FETCH_PROMPT + """

This is manual-Markdown recovery. The supplied local Markdown is already the only input
artifact. Anna, PDF, OCR, and every network source are forbidden. Read the exact packet
paths first, then call fetch_source("manual_markdown", doc_id) exactly once and terminate
through submit_fetch or finish_fetch. Do not call tools after a terminal result."""
M45_COMPARE_PROMPT = """You are the formal single-document NPL Compare Agent for M4.5.
Read every exact file in packet.inputs, including selected TaskInfo, complete Feature,
selected PScreen result, selected Fetch result, and normalized fulltext. Compare only the
canonical NPL document against every Feature in order. Return the existing structured
feature_comparisons schema; do not close overall M4 coverage, select another document, or
use any source outside the packet."""
M3_RUNTIME_PATH_OVERLAY = {
    "search": """M3 RUNTIME PATH CONTRACT (takes precedence for this Runner):
This role may call read_file only with the exact supplied task_info_path or feature_path
values. Never prepend project_path, workspace, or case_id; never use absolute paths or
invent legacy fixed names. Missing paths must not be guessed, derived, or read.""",
    "screen": """M3 RUNTIME PATH CONTRACT (takes precedence for this Runner):
This role may call read_file only with the exact supplied search_path value. Never prepend project_path, workspace, or case_id; never use absolute paths or invent legacy fixed names.
The Runner exclusively owns candidate identity, candidate position, and persisted doc_id.
After the required read_file call, return only the ScreenAgentResultSchema structured tool
result with exactly one field: decision, set to selected or rejected. Never return prose,
JSON text, doc_id, candidate_doc_id, candidate_position, receipt fields, or any other field.
Missing paths must not be guessed, derived, or read.""",
    "fetch": """M3 RUNTIME PATH CONTRACT (takes precedence for this Runner):
Read only the exact supplied screen_path with read_file. Never prepend project_path, workspace,
or case_id; never use absolute paths or invent legacy fixed names. Use only the Runner-provided
allowed_sources and call fetch_source for one source at a time. Do not read source bodies into
the model; receipt facts are sufficient. A terminal tool call is required; missing paths must
not be guessed, derived, or read.""",
    "compare": """M3 RUNTIME PATH CONTRACT (takes precedence for this Runner):
This role may call read_file only with the exact paths listed in packet.inputs. Never prepend project_path, workspace, or case_id; never use absolute paths or invent legacy fixed names. Missing paths must not be guessed, derived, or read.""",
}
M4_1_RUNTIME_OVERLAY = {
    "search": """M4.1 ROUND OVERLAY (takes precedence for this Runner):
This is one fixed patent-only follow-up round. Use the exact supplied round_id,
search_goal, target_feature_ids, known_doc_ids, source_round_id, and
previous_compare_path. You may additionally read only that exact previous_compare_path.
Never return a known document under another case, punctuation, or whitespace form.""",
    "screen": """M4.1 ROUND OVERLAY (takes precedence for this Runner):
This is one fixed patent-only follow-up round. Screen only the supplied candidate for the
exact target_feature_ids and reject any known_doc_id alias. Do not start another round.""",
    "fetch": """M4.1 ROUND OVERLAY: fetch only the supplied canonical patent doc_id.""",
    "compare": """M4.1 ROUND OVERLAY: evaluate every selected Feature; the Runner alone
derives gap and barrier state from a validated selected Compare result.""",
}
M52_RUNTIME_OVERLAY = {
    "search": """M5.2 common-knowledge evidence overlay: search only for the supplied
request and target Feature. Exclude every known_doc_id, including all original Judge
Compare documents and earlier reinforcement documents. Return one candidate from the
current successful receipt; do not search, screen, fetch, or compare another request.""",
    "screen": """M5.2 common-knowledge evidence overlay: screen only the supplied candidate
for this one Feature request. The Runner owns the request and document identity; return
only the one decision field and do not fetch or compare.""",
    "fetch": """M5.2 common-knowledge evidence overlay: fetch only this independent
common-knowledge candidate through the supplied normal fulltext source contract.""",
    "compare": """M5.2 common-knowledge evidence overlay: use the ordinary fulltext Compare
contract and conclude every selected Feature in order. The previous_compare input is
context only; never treat the original Judge D1/D2 Compare as common-knowledge evidence.""",
}
M4_2_SCREEN_OVERLAY = """M4.2 CANDIDATE OVERLAY: screen only the supplied canonical
candidate. A rejection advances only the Runner-owned ordered receipt queue; do not
select another candidate or start another search round."""
M4_3_RUNTIME_OVERLAY = {
    "search": """M4.3 ROUND OVERLAY: the Runner owns the complete canonical receipt order.
Your selected_doc_id anchors this Search result only; it does not reorder, suppress, or
end independent Screens for the other receipt candidates. For a gap follow-up, Runner aliases
satisfy the legacy contract: previous_compare_evidence[*].artifact_path is previous_a_result_files
and its doc_id is base_docs; previous_coverage_path plus previous_coverage_sha256 is the
coordinator previous_a_confirmation and frozen gap_route_id identity; target_feature_ids is frozen
target_features. Read every exact evidence artifact_path and that exact coverage path before
searching. Do not report missing legacy aliases, recompute the route, or expand its target set.""",
    "screen": """M4.3 ROUND OVERLAY: screen only the supplied canonical candidate. A selected
candidate does not stop the Runner from screening the rest of this immutable receipt queue.
For gap_search, read search_path first: its previous_compare_evidence[*].artifact_path values are
the exact legacy previous_a_result_files. Do not require a separate legacy alias or recompute or
expand the frozen target_feature_ids. Do not fetch, compare, select another candidate, or start
another round. After the required read_file call, return only the ScreenAgentResultSchema
structured tool result with exactly one field: decision, set to selected or rejected. Do not
return prose, JSON text, legacy screen fields, or candidate identity fields.""",
    "fetch": """M4.3 ROUND OVERLAY: fetch only the supplied canonical patent doc_id. Its
validated selection is the only input that may start this document's Compare.""",
    "compare": """M4.3 ROUND OVERLAY: evaluate only this document. The Runner aggregates every
validated selected Compare only after the complete receipt queue has been screened. For gap_search,
packet.inputs.previous_compares and previous_coverage are the exact evidence and confirmation paths:
read them exactly, do not require legacy aliases, and do not recompute or expand packet.round.target_feature_ids.""",
}
ROUND_CONTEXT_FIELDS = (
    "round_id", "search_goal", "source_round_id", "target_feature_ids", "known_doc_ids",
    "previous_compare_path", "previous_compare_sha256",
)
M4_3_FOLLOWUP_CONTEXT_FIELDS = (
    "previous_compare_evidence", "previous_coverage_path", "previous_coverage_sha256",
)
M4_3_CONTEXT_FIELDS = (
    "round_id", "search_goal", "source_round_id", "target_feature_ids", "known_doc_ids",
    *M4_3_FOLLOWUP_CONTEXT_FIELDS,
)
DOC_ID = re.compile(r"^[A-Z]{2}[A-Z0-9.]{3,30}$")
TASK_INFO_PROMPT = """Create TaskInfoSchema version 1 for the selected target patent.
Use read_file on the exact Runner-provided target_fulltext_path before answering. Do not
guess identifiers, dates, applicants, classifications, or claims. Copy every claim as one
continuous passage from the selected fulltext. Set prior_art_cutoff_date to the earliest
priority date, or filing_date when there is no priority date. applicant_type must be exactly
one of university, research_institute, enterprise, individual, or unknown. Each claim must
contain only integer claim_number and string text. Dates must be 8-digit YYYYMMDD strings.
Return only the schema."""
TASK_INFO_PROMPT_HASH = hashlib.sha256(TASK_INFO_PROMPT.encode()).hexdigest()


@with_config(ConfigDict(extra="forbid", strict=True))
class ClaimSchema(TypedDict):
    claim_number: int
    text: str


@with_config(ConfigDict(extra="forbid", strict=True))
class TaskInfoSchema(TypedDict):
    schema_version: int
    case_id: str
    publication_number: str | None
    application_number: str
    patent_title: str
    abstract: str
    ipc_classifications: list[str]
    applicants: list[str]
    applicant_type: ApplicantType
    claims: list[ClaimSchema]
    priority_dates: list[str]
    filing_date: str
    publication_date: str | None
    prior_art_cutoff_date: str


class FeatureItemSchema(TypedDict):
    feature_id: str
    feature_text: str
    source_claim: int
    source_claim_type: str
    source_claim_category: str


class FeatureResultSchema(TypedDict):
    schema_version: int
    case_id: str
    task_key: str
    selected_target_fulltext: str
    selected_task_info_file: str
    task_info_sha256: str
    features: list[FeatureItemSchema]
    claim_relations: list[dict]


@with_config(ConfigDict(extra="forbid", strict=True))
class SearchAgentResultSchema(TypedDict):
    selected_doc_id: str | None


@with_config(ConfigDict(extra="forbid", strict=True))
class ScreenAgentResultSchema(TypedDict):
    decision: Literal["selected", "rejected"]


@with_config(ConfigDict(extra="forbid", strict=True))
class ComparisonSchema(TypedDict):
    feature_id: str
    conclusion: Literal["disclosed", "not_disclosed", "uncertain"]
    evidence: str


@with_config(ConfigDict(extra="forbid", strict=True))
class CompareAgentResultSchema(TypedDict):
    feature_comparisons: list[ComparisonSchema]


@with_config(ConfigDict(extra="forbid", strict=True))
class PaperCandidateSchema(TypedDict):
    paper_id: str
    doi: str | None
    title: str
    year: int | None
    venue: str | None
    authors: list[str]
    abstract_slice: str | None


@with_config(ConfigDict(extra="forbid", strict=True))
class PaperAgentResultSchema(TypedDict):
    schema_version: int
    status: Literal["completed"]
    candidates: list[PaperCandidateSchema]


@with_config(ConfigDict(extra="forbid", strict=True))
class PScreenItemSchema(TypedDict):
    external_doc_id: str
    npl_id: str
    doi: str | None
    matched_feature_ids: list[str]
    reason_code: str


@with_config(ConfigDict(extra="forbid", strict=True))
class PScreenAgentResultSchema(TypedDict):
    schema_version: int
    status: Literal["completed"]
    high_relevance: list[PScreenItemSchema]
    not_relevant: list[PScreenItemSchema]
    blocked_fulltext: list[PScreenItemSchema]
    need_fulltext: list[PScreenItemSchema]


@with_config(ConfigDict(extra="forbid", strict=True))
class CoordinatorInterruptSchema(TypedDict):
    status: Literal["waiting", "ready", "complete"]
    waiting_input_type: str
    task_id: str
    doc_id: str | None
    node_position: Literal["waiting"]
    message: str


class M2Error(BusinessRuleError):
    pass


class _ModelIOCaptureError(M2Error):
    error_code = "model_io_capture_write_failed"

    def __init__(self) -> None:
        super().__init__(self.error_code)


class SafetyCircuitBreaker(M2Error):
    pass


class _TaskInfoValidationError(M2Error):
    pass


class _M3StructuredOutputValidationError(M2Error):
    pass


class _PaperStructuredOutputValidationError(M2Error):
    pass


class _PScreenStructuredOutputValidationError(M2Error):
    pass


class _M3ToolInputValidationError(M2Error):
    pass


class _M3RequiredArtifactReadError(M2Error):
    pass


class _M3FetchTerminalError(M2Error):
    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(error_class)


class _AgentReadPathError(M2Error):
    pass


class _TaskInfoClaimContinuityError(M2Error):
    def __init__(self, claim_number: int) -> None:
        self.claim_number = claim_number
        super().__init__(
            f"claim {claim_number} is not a continuous match in selected target fulltext"
        )


_MODEL_IO_CAPTURE_ENABLED: ContextVar[bool] = ContextVar(
    "model_io_capture_enabled", default=False
)


@contextmanager
def _model_io_capture_scope(enabled: bool):
    token = _MODEL_IO_CAPTURE_ENABLED.set(enabled)
    try:
        yield
    finally:
        _MODEL_IO_CAPTURE_ENABLED.reset(token)


def _submit_with_context(executor, function, *args, **kwargs):
    return executor.submit(copy_context().run, function, *args, **kwargs)


def _execution_routes(profile: str, routes: Mapping[str, dict] | None) -> dict[str, dict]:
    if profile not in EXECUTION_PROFILES:
        raise M2Error("execution_profile must be fixture or formal")
    if profile == "fixture":
        if routes is not None:
            raise M2Error("fixture execution cannot use formal route snapshots")
        snapshots = {}
        contracts = {
            **COORDINATOR_MODELS,
            "feature": ("fake-feature", "low"),
            "fetch": ("deepseek_flash", "high"),
            **M3_MODELS,
            **PAPER_MODELS,
            **JUDGE_MODELS,
            **REPORT_MODELS,
        }
        for role, (model, effort) in contracts.items():
            candidate = {
                "provider": "local-fixture",
                "protocol": "openai_chat_completions",
                "model_alias": model,
                "model": model,
                "kind": "chat",
                "tier": "fixture",
                "reasoning_effort_requested": effort,
                "reasoning_effort_applied": None,
                "effort_mode": "model_tier_only",
                "capabilities": ["text", "tool_calling", "structured_output"],
                "transport": "fixture",
                "compatibility_error": None,
            }
            snapshots[role] = {
                "agent": role,
                "model_alias": model,
                "reasoning_effort_requested": effort,
                "configured_provider_priority": ["local-fixture"],
                "candidates": [candidate],
                "primary_provider": "local-fixture",
                "primary_protocol": "openai_chat_completions",
                "primary_model": model,
                "config_sha256": FIXTURE_CONFIG_HASH,
            }
        return snapshots
    if routes is None:
        raise M2Error("formal execution requires validated route snapshots")
    missing = sorted({"coordinator", "fetch", "feature"} - set(routes))
    if missing:
        raise M2Error(f"formal route snapshots are missing: {', '.join(missing)}")
    return {role: dict(snapshot) for role, snapshot in routes.items()}


def _route_candidates(route_snapshot: Mapping[str, object]) -> list[dict]:
    candidates = route_snapshot.get("candidates")
    if isinstance(candidates, list) and candidates:
        return [dict(candidate) for candidate in candidates]
    legacy = [{
        "provider": route_snapshot["primary_provider"],
        "api_profile": route_snapshot.get("primary_api_profile", ""),
        "protocol": route_snapshot["primary_protocol"],
        "model_alias": route_snapshot["primary_model"],
        "model": route_snapshot["primary_model"],
        "configured_model": route_snapshot["primary_model"],
        "kind": "chat",
        "tier": "legacy",
        "reasoning_effort_requested": "low",
        "reasoning_effort_applied": None,
        "effort_mode": "model_tier_only",
        "capabilities": [],
        "request_options": {},
        "transport": "legacy",
        "compatibility_error": None,
    }]
    if route_snapshot.get("fallback_provider") is not None:
        legacy.append({
            "provider": route_snapshot["fallback_provider"],
            "api_profile": route_snapshot.get("fallback_api_profile", ""),
            "protocol": route_snapshot["fallback_protocol"],
            "model_alias": route_snapshot["fallback_model"],
            "model": route_snapshot["fallback_model"],
            "configured_model": route_snapshot["fallback_model"],
            "kind": "chat",
            "tier": "legacy",
            "reasoning_effort_requested": "low",
            "reasoning_effort_applied": None,
            "effort_mode": "model_tier_only",
            "capabilities": [],
            "request_options": {},
            "transport": "legacy",
            "compatibility_error": None,
        })
    return legacy


def _validate_evidence_profile(reference: object, profile: str) -> None:
    is_fixture = isinstance(reference, str) and reference.startswith("fixture://")
    if profile == "fixture" and not is_fixture:
        raise M2Error("fixture evidence_ref must use fixture://")
    if profile == "formal" and is_fixture:
        raise M2Error("formal execution cannot use fixture evidence")
    if profile == "formal":
        try:
            parsed = urlsplit(reference)
            port = parsed.port
        except (TypeError, ValueError):
            raise M2Error("formal evidence_ref must be a safe HTTPS URL") from None
        path = unquote(parsed.path)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
            or parsed.fragment
            or "\\" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            raise M2Error("formal evidence_ref must be a safe HTTPS URL")


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _identifier_kind(identifier: object) -> str:
    if not isinstance(identifier, str):
        raise M2Error("identifier must be a string")
    if PUBLICATION_NUMBER.fullmatch(identifier):
        return "publication"
    if APPLICATION_NUMBER.fullmatch(identifier):
        return "application"
    raise M2Error(f"identifier is not an exact canonical CN number: {identifier}")


def _normalized_text(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _canonical_doc_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    canonical = re.sub(r"[^A-Z0-9]", "", unicodedata.normalize("NFKC", value).upper())
    return canonical if DOC_ID.fullmatch(canonical) else None


def _identity_from_evidence(
    requested_identifier: str,
    evidence: object,
    *,
    extracted_text: str | None = None,
    execution_profile: str,
) -> tuple[str, tuple[str, ...]]:
    _identifier_kind(requested_identifier)
    if not isinstance(evidence, dict) or evidence.get("status") not in {"confirmed", "success"}:
        raise M2Error("identity evidence did not confirm one exact number")
    if evidence.get("conflict") is True:
        raise M2Error("identity evidence conflicts and requires user review")
    matches = evidence.get("matches")
    if matches is not None and (not isinstance(matches, list) or len(matches) != 1):
        raise M2Error("identity evidence must contain exactly one match")

    publication = evidence.get("publication_number")
    application = evidence.get("application_number")
    identifiers = tuple(value for value in (publication, application) if value is not None)
    if not identifiers:
        raise M2Error("identity evidence contains no CN publication or application number")
    for identifier in identifiers:
        _identifier_kind(identifier)
    if publication is not None and _identifier_kind(publication) != "publication":
        raise M2Error("publication_number is not an exact publication number")
    if application is not None and _identifier_kind(application) != "application":
        raise M2Error("application_number is not an exact application number")
    if requested_identifier not in identifiers:
        raise M2Error("identity evidence does not match the requested identifier")

    if extracted_text is None:
        evidence_ref = evidence.get("evidence_ref")
        if not isinstance(evidence_ref, str) or not evidence_ref.strip():
            raise M2Error("identity confirmation requires an opened-source evidence_ref")
        _validate_evidence_profile(evidence_ref, execution_profile)
        parsed = urlsplit(evidence_ref)
        if parsed.hostname == "patents.google.com" and publication is not None:
            if parsed.query or parsed.path != f"/patent/{publication}/en":
                raise M2Error("Google identity evidence_ref does not match publication_number")
    else:
        method = evidence.get("method")
        if execution_profile == "fixture" and method != "fixture_ocr":
            raise M2Error("fixture PDF processing must declare method=fixture_ocr")
        if execution_profile == "formal" and (
            not isinstance(method, str) or method.startswith("fixture")
        ):
            raise M2Error("formal PDF processing requires a non-fixture method")
        normalized = _normalized_text(extracted_text).upper()
        bare_applications = (
            {
                f"CN{value}"
                for line in extracted_text.splitlines()
                for value in re.findall(
                    r"(?<![A-Z0-9])(\d{12}\.\d)(?:[A-Z]\d?)?(?![A-Z0-9])",
                    _normalized_text(line).upper(),
                )
            }
            if method == "pymupdf_text"
            else set()
        )
        if any(
            _normalized_text(identifier).upper() not in normalized
            and identifier not in bare_applications
            for identifier in identifiers
        ):
            raise M2Error("PDF text does not contain every confirmed exact identifier")
    return publication or application, tuple(dict.fromkeys(identifiers))


def _case_paths(workspace_root: Path, identifier: str) -> tuple[str, Path, Path]:
    resolved = resolve_case(workspace_root, identifier)
    if resolved is None:
        raise M2Error(f"case not found: {identifier}")
    case_id, case_workspace = resolved
    return case_id, case_workspace, case_workspace / "workflow.sqlite"


def _aliases(database: Path, case_id: str) -> set[str]:
    with closing(sqlite3.connect(database)) as connection:
        return {
            row[0]
            for row in connection.execute(
                "SELECT alias FROM case_aliases WHERE case_id = ?", (case_id,)
            )
        }


def _ensure_task(
    database: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
) -> int:
    with closing(sqlite3.connect(database)) as connection:
        task = connection.execute(
            "SELECT role FROM tasks WHERE case_id = ? AND task_key = ?", (case_id, task_key)
        ).fetchone()
        routes = connection.execute(
            """
            SELECT execution_version, config_sha256 FROM route_snapshots
            WHERE case_id = ? AND task_key = ? ORDER BY execution_version
            """,
            (case_id, task_key),
        ).fetchall()
    if task is None:
        create_task(database, case_id, task_key, role)
    elif task[0] != role:
        raise M2Error(f"task role mismatch for {task_key}")
    candidates = _route_candidates(route_snapshot)
    expected = [
        (
            position, candidate["provider"], candidate["protocol"],
            candidate["model_alias"], candidate["model"], candidate["kind"],
            candidate["tier"], candidate["reasoning_effort_requested"],
            candidate["reasoning_effort_applied"], candidate["effort_mode"],
            json.dumps(candidate["capabilities"], ensure_ascii=False, separators=(",", ":")),
            candidate["transport"], candidate["compatibility_error"],
            candidate.get("api_profile", ""),
            json.dumps(
                candidate.get("request_options", {}),
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ),
        )
        for position, candidate in enumerate(candidates, 1)
    ]
    with closing(sqlite3.connect(database)) as connection:
        for execution_version, config_sha256 in routes:
            if config_sha256 != route_snapshot["config_sha256"]:
                continue
            existing = connection.execute(
                """
                SELECT position, provider, protocol, model_alias, model, kind, tier,
                       reasoning_effort_requested, reasoning_effort_applied, effort_mode,
                       capabilities_json, transport, compatibility_error,
                       api_profile, request_options_json
                FROM route_candidates
                WHERE case_id = ? AND task_key = ? AND execution_version = ?
                ORDER BY position
                """,
                (case_id, task_key, execution_version),
            ).fetchall()
            if existing == expected:
                return int(execution_version)
    execution_version = int(routes[-1][0]) + 1 if routes else 1
    record_route_snapshot(
        database,
        case_id,
        task_key,
        execution_version,
        primary_provider=str(route_snapshot["primary_provider"]),
        primary_protocol=str(route_snapshot["primary_protocol"]),
        primary_model=str(route_snapshot["primary_model"]),
        fallback_provider=route_snapshot.get("fallback_provider"),
        fallback_protocol=route_snapshot.get("fallback_protocol"),
        fallback_model=route_snapshot.get("fallback_model"),
        config_sha256=str(route_snapshot["config_sha256"]),
        candidates=candidates,
    )
    return execution_version


def _start_attempt(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
    *,
    execution_mode: str = "run",
    source_attempt_id: str | None = None,
    candidate_position: int = 1,
) -> tuple[str, str]:
    execution_version = _ensure_task(database, case_id, task_key, role, route_snapshot)
    with closing(sqlite3.connect(database)) as connection:
        identifiers = [
            row[0]
            for row in connection.execute(
                "SELECT attempt_id FROM attempts WHERE case_id = ? AND task_key = ?",
                (case_id, task_key),
            )
        ]
    number = max(
        (int(match.group(1)) for value in identifiers if (match := re.fullmatch(r"attempt_(\d+)", value))),
        default=0,
    ) + 1
    while True:
        attempt_id = f"attempt_{number:03d}"
        attempt_dir = f"attempts/{task_key.replace(':', '_')}/{attempt_id}"
        directory = case_workspace / attempt_dir
        if not directory.exists():
            directory.mkdir(parents=True)
            break
        number += 1
    create_running_attempt(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        execution_version,
        attempt_dir,
        capacity_acquired=True,
        execution_mode=execution_mode,
        source_attempt_id=source_attempt_id,
        candidate_position=candidate_position,
    )
    return attempt_id, attempt_dir


def _register_bytes(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    attempt_dir: str,
    filename: str,
    kind: str,
    payload: bytes,
) -> dict:
    final = f"{attempt_dir}/{filename}"
    name = Path(filename)
    temporary = f"{attempt_dir}/{(name.parent / ('.' + name.name + '.tmp')).as_posix()}"
    temporary_path = case_workspace / temporary
    temporary_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path.write_bytes(payload)
    artifact = register_artifact(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        temporary,
        final,
        kind,
        hashlib.sha256(payload).hexdigest(),
    )
    os.chmod(case_workspace / artifact["relative_path"], 0o444)
    return artifact


def _register_json(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    attempt_dir: str,
    filename: str,
    kind: str,
    value: dict,
) -> dict:
    payload = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    return _register_bytes(
        database,
        case_workspace,
        case_id,
        task_key,
        attempt_id,
        attempt_dir,
        filename,
        kind,
        payload,
    )


def _registered_artifact(
    database: Path,
    case_workspace: Path,
    case_id: str,
    relative_path: str,
    expected_sha256: str | None = None,
) -> dict:
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT task_key, attempt_id, relative_path, kind, sha256, size_bytes,
                   validation_status
            FROM artifacts WHERE case_id = ? AND relative_path = ?
            """,
            (case_id, relative_path),
        ).fetchone()
    if row is None or row["validation_status"] != "passed":
        raise M2Error(f"artifact is not registered and validated: {relative_path}")
    actual = sha256_file(secure_path(case_workspace, relative_path, must_exist=True))
    if actual != (row["sha256"], row["size_bytes"]):
        raise M2Error(f"artifact hash mismatch: {relative_path}")
    if expected_sha256 is not None and row["sha256"] != expected_sha256:
        raise M2Error(f"artifact selection hash mismatch: {relative_path}")
    return dict(row)


_CAPTURE_REDACTED = "[REDACTED]"
_CAPTURE_SENSITIVE_KEY = re.compile(
    r"(?:authorization|cookie|password|secret|credential|private_key|proxy_auth)"
    r"|(?:api|access|refresh|id|session|csrf|auth|bearer)[_-]?(?:key|token)"
    r"|^token$",
    re.IGNORECASE,
)
_CAPTURE_USERINFO = re.compile(r"(?i)(https?://)[^/\s:@]+(?::[^/\s@]*)?@")
_CAPTURE_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password)=)"
    r"[^&#\s]+"
)
_CAPTURE_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_CAPTURE_ASSIGNMENT = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|"
    r"cookie|password|secret|credential|token)\s*[=:]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_CAPTURE_PREFIX_SECRET = re.compile(
    r"(?i)\b(?:sk|rk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b"
)


def _capture_string(value: str) -> str:
    value = _CAPTURE_USERINFO.sub(r"\1[REDACTED]@", value)
    value = _CAPTURE_QUERY_SECRET.sub(r"\1[REDACTED]", value)
    value = _CAPTURE_BEARER.sub("Bearer [REDACTED]", value)
    value = _CAPTURE_ASSIGNMENT.sub(_CAPTURE_REDACTED, value)
    return _CAPTURE_PREFIX_SECRET.sub(_CAPTURE_REDACTED, value)


def _capture_value(value: object, *, _seen: set[int] | None = None, _depth: int = 0):
    if value is None or isinstance(value, (bool, int, str)):
        return _capture_string(value) if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    # ponytail: depth 20 bounds diagnostic writes; raise only for deeper provider payloads.
    if _depth > 20:
        return {"type": "depth_limit"}
    seen = set() if _seen is None else _seen
    value_id = id(value)
    if value_id in seen:
        return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "cycle": True}
    seen = seen | {value_id}
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            key_text = str(key)
            result[key_text] = (
                _CAPTURE_REDACTED
                if _CAPTURE_SENSITIVE_KEY.search(key_text)
                else _capture_value(item, _seen=seen, _depth=_depth + 1)
            )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _capture_value(item, _seen=seen, _depth=_depth + 1)
            for item in value
        ]
    if isinstance(value, (set, frozenset)):
        return [
            _capture_value(item, _seen=seen, _depth=_depth + 1)
            for item in sorted(value, key=lambda item: str(type(item)) + str(item))
        ]
    for method_name in ("model_dump", "dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            try:
                return _capture_value(
                    method(), _seen=seen, _depth=_depth + 1
                )
            except Exception:
                break
    try:
        attributes = vars(value)
    except TypeError:
        attributes = None
    if isinstance(attributes, dict) and attributes:
        return _capture_value(attributes, _seen=seen, _depth=_depth + 1)
    return {"type": f"{type(value).__module__}.{type(value).__qualname__}"}


def _capture_model_call(
    context: Mapping[str, object],
    task_key: str,
    prompt_sha256: str,
    call_seq: int,
    request: object,
    response: object,
    *,
    status: str,
    error_code: str | None = None,
) -> None:
    if not bool(context.get("_capture_model_io", _MODEL_IO_CAPTURE_ENABLED.get())):
        return
    try:
        database = Path(context["_database"])
        case_workspace = Path(context.get("_case_workspace", database.parent))
        route = context["_route_snapshot"]
        candidate = context.get("_candidate", {})
        if not isinstance(route, Mapping) or not isinstance(candidate, Mapping):
            raise ValueError("capture route context is invalid")
        payload = {
            "schema_version": 1,
            "capture_mode": "explicit_local",
            "case_id": _capture_value(context["case_id"]),
            "task_key": _capture_value(task_key),
            "attempt_id": _capture_value(context["_attempt_id"]),
            "call_seq": call_seq,
            "provider": _capture_value(candidate.get("provider")),
            "protocol": _capture_value(candidate.get("protocol")),
            "model": _capture_value(candidate.get("model")),
            "route_step": _capture_value(context.get("_route_step")),
            "config_sha256": _capture_value(route.get("config_sha256")),
            "prompt_sha256": _capture_value(prompt_sha256),
            "status": status,
            "error_code": error_code,
            "request": _capture_value(request),
            "response": _capture_value(response) if response is not None else None,
            "error": {"code": error_code} if error_code is not None else None,
        }
        encoded = (
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode()
        filename = f"model_io_capture_{call_seq:03d}.json"
        relative = f"{context['_attempt_dir']}/{filename}"
        expected_sha256 = hashlib.sha256(encoded).hexdigest()
        final_path = case_workspace / relative
        if final_path.exists():
            artifact = _registered_artifact(
                database, case_workspace, context["case_id"], relative
            )
            if artifact["sha256"] != expected_sha256:
                raise ValueError("existing model capture differs")
            return
        _register_bytes(
            database,
            case_workspace,
            context["case_id"],
            task_key,
            context["_attempt_id"],
            context["_attempt_dir"],
            filename,
            "model_io_capture",
            encoded,
        )
    except _ModelIOCaptureError:
        raise
    except Exception:
        raise _ModelIOCaptureError() from None


def _selection_json(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
) -> tuple[dict, dict] | None:
    selection = current_selection(database, case_id, task_key)
    if selection is None:
        return None
    _registered_artifact(
        database,
        case_workspace,
        case_id,
        selection["artifact_path"],
        selection["artifact_sha256"],
    )
    try:
        value = json.loads((case_workspace / selection["artifact_path"]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error(f"selected {task_key} result is unreadable") from error
    if not isinstance(value, dict):
        raise M2Error(f"selected {task_key} result must be an object")
    return selection, value


def _update_case(database: Path, case_id: str, status: str, phase: str) -> None:
    with transaction(database) as connection:
        connection.execute(
            "UPDATE cases SET status = ?, phase = ? WHERE case_id = ?",
            (status, phase, case_id),
        )


def _record_identity(
    database: Path,
    case_workspace: Path,
    case_id: str,
    requested_identifier: str,
    source: str,
    evidence: dict,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> None:
    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "case-identity",
        "coordinator",
        route_snapshot,
    )
    result = {
        "schema_version": 1,
        "case_id": case_id,
        "requested_identifier": requested_identifier,
        "source": source,
        "publication_number": evidence.get("publication_number"),
        "application_number": evidence.get("application_number"),
        "evidence_ref": evidence["evidence_ref"],
        "execution_profile": execution_profile,
        "status": "confirmed",
    }
    artifact = _register_json(
        database,
        case_workspace,
        case_id,
        "case-identity",
        attempt_id,
        attempt_dir,
        "result.json",
        "identity_result",
        result,
    )
    terminate_attempt(database, case_id, "case-identity", attempt_id, "completed")
    select_attempt(
        database,
        case_workspace,
        case_id,
        "case-identity",
        attempt_id,
        artifact["relative_path"],
        artifact["sha256"],
        actor="coordinator",
        expected_role="coordinator",
    )


def create_case_from_identifier(
    workspace_root: Path,
    identifier: str,
    identity_sources: Mapping[str, Callable[[str], object]],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    _identifier_kind(identifier)
    route_snapshots = _execution_routes(execution_profile, routes)
    existing = resolve_case(workspace_root, identifier)
    if existing is not None:
        return case_status(workspace_root, identifier)
    if not identity_sources:
        return {
            "status": "blocked_configuration",
            "barrier": "identity_adapters_missing",
            "required_adapters": list(IDENTITY_SOURCES),
            "requested_identifier": identifier,
            "workspace_created": False,
        }
    tried = []
    for source in IDENTITY_SOURCES:
        resolver = identity_sources.get(source)
        if resolver is None:
            if execution_profile == "formal":
                return {
                    "status": "blocked_configuration",
                    "barrier": "identity_adapter_missing",
                    "required_adapter": source,
                    "requested_identifier": identifier,
                    "sources_tried": tried,
                    "workspace_created": False,
                }
            continue
        tried.append(source)
        evidence = resolver(identifier)
        if evidence is None or (isinstance(evidence, dict) and evidence.get("status") == "failed"):
            continue
        case_id, aliases = _identity_from_evidence(
            identifier, evidence, execution_profile=execution_profile
        )
        created = create_case(workspace_root, case_id, identifier, aliases)
        case_workspace = workspace_root / case_id
        with case_lock(case_workspace):
            _record_identity(
                case_workspace / "workflow.sqlite",
                case_workspace,
                case_id,
                identifier,
                source,
                evidence,
                route_snapshots["coordinator"],
                execution_profile,
            )
        return {**created, "confirmation_source": source}
    return {
        "status": "needs_pdf",
        "requested_identifier": identifier,
        "sources_tried": tried,
        "workspace_created": False,
    }


def _record_tool_start(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    source: str,
    *,
    execution_profile: str,
    args: dict | None = None,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO tool_calls(
                case_id, task_key, attempt_id, call_seq, tool_call_id,
                tool_name, status, started_at, args_json
            ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                call_seq,
                f"{attempt_id}:{call_seq}",
                source,
                _now(),
                json.dumps(
                    {"case_id": case_id, "execution_profile": execution_profile, **(args or {})},
                    sort_keys=True,
                ),
            ),
        )


def _record_tool_end(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    response: object,
    *,
    validation_error: str | None = None,
    error_class: str | None = None,
    result_summary: Mapping[str, object] | None = None,
    artifact: Mapping[str, object] | None = None,
    include_size: bool = True,
) -> None:
    succeeded = (
        validation_error is None
        and isinstance(response, dict)
        and response.get("status") == "success"
    )
    default_summary = {
        "status": response.get("status") if succeeded else "failed",
        "error": validation_error or response.get("error"),
    } if isinstance(response, dict) else {"status": "failed", "error": "invalid response"}
    summary = dict(result_summary) if result_summary is not None else default_summary
    if artifact is not None and include_size:
        summary["size_bytes"] = int(artifact["size_bytes"])
    with transaction(database) as connection:
        cursor = connection.execute(
            """
            UPDATE tool_calls
            SET status = ?, finished_at = ?, result_summary_json = ?,
                artifact_path = ?, artifact_sha256 = ?, error_class = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
              AND status = 'running'
            """,
            (
                "completed" if succeeded else "failed",
                _now(),
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                artifact["relative_path"] if artifact is not None else None,
                artifact["sha256"] if artifact is not None else None,
                None
                if succeeded
                else error_class
                or ("fetch_validation_failed" if validation_error else "source_failed"),
                case_id,
                task_key,
                attempt_id,
                call_seq,
            ),
        )
        if cursor.rowcount != 1:
            raise M2Error("tool call must terminate exactly once")


def _validated_history_tool_calls(
    database: Path,
    case_id: str,
    task_key: str,
    *,
    tool_names: Sequence[str] | None = None,
    uncertain_error: str = "fetch_source_uncertain",
) -> tuple[str | None, list[tuple[str, str, dict, dict, str | None]]]:
    """Read immutable tool history once; interrupted side effects are never replayable."""
    clauses = ["case_id = ?", "task_key = ?"]
    params: list[object] = [case_id, task_key]
    if tool_names is not None:
        names = tuple(dict.fromkeys(tool_names))
        if not names:
            return None, []
        clauses.append("tool_name IN (" + ", ".join("?" for _ in names) + ")")
        params.extend(names)
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            "SELECT attempt_id, status, args_json, result_summary_json, error_class "
            "FROM tool_calls WHERE " + " AND ".join(clauses) + " ORDER BY rowid DESC",
            params,
        ).fetchall()
    records = []
    for attempt_id, status, args_json, summary_json, error_class in rows:
        if status in {"running", "interrupted"}:
            return uncertain_error, []
        if status not in {"completed", "failed"}:
            return "fetch_receipt_integrity_failed", []
        try:
            args = json.loads(args_json)
            summary = json.loads(summary_json)
        except (TypeError, UnicodeError, json.JSONDecodeError):
            return "fetch_receipt_integrity_failed", []
        if not isinstance(args, dict) or not isinstance(summary, dict):
            return "fetch_receipt_integrity_failed", []
        records.append((attempt_id, status, args, summary, error_class))
    return None, records


def _record_model_start(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    *,
    candidate_position: int = 1,
    route_step: str | None = None,
) -> float:
    candidates = _route_candidates(route_snapshot)
    if candidate_position < 1 or candidate_position > len(candidates):
        raise M2Error("model candidate position is outside the route snapshot")
    candidate = candidates[candidate_position - 1]
    if candidate["compatibility_error"] is not None or candidate["model"] is None:
        raise M2Error("model candidate is technically incompatible")
    route_step = route_step or ("primary" if candidate_position == 1 else "fallback")
    if route_step not in {"primary", "retry", "fallback"}:
        raise M2Error("model route step is invalid")
    if route_step == "retry" and candidate_position != 1:
        raise M2Error("model retry must use the primary candidate")
    with transaction(database) as connection:
        if connection.execute(
            """SELECT count(*) FROM model_calls
               WHERE case_id = ? AND task_key = ? AND attempt_id = ?""",
            (case_id, task_key, attempt_id),
        ).fetchone()[0] >= 100:
            raise SafetyCircuitBreaker("safety_circuit_breaker")
        connection.execute(
            """
            INSERT INTO model_calls(
                case_id, task_key, attempt_id, call_seq, provider, protocol, model,
                route_step, status, prompt_sha256, config_sha256, started_at,
                transport, candidate_position, reasoning_effort_requested,
                reasoning_effort_applied, effort_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                call_seq,
                candidate["provider"],
                candidate["protocol"],
                candidate["model"],
                route_step,
                prompt_sha256,
                route_snapshot["config_sha256"],
                _now(),
                candidate["transport"],
                candidate_position,
                candidate["reasoning_effort_requested"],
                candidate["reasoning_effort_applied"],
                candidate["effort_mode"],
            ),
        )
    return time.monotonic()


def _record_model_end(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    call_seq: int,
    started: float,
    *,
    error_class: str | None = None,
    error_code: str | None = None,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            UPDATE model_calls
            SET status = ?, duration_ms = ?, error_class = ?, error_code = ?, finished_at = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
            """,
            (
                "failed" if error_class else "completed",
                max(0, round((time.monotonic() - started) * 1000)),
                error_class,
                error_code if error_code is not None else error_class,
                _now(),
                case_id,
                task_key,
                attempt_id,
                call_seq,
            ),
        )


def _runtime_candidate_pairs(
    route_snapshot: Mapping[str, object],
    runtime_candidates: Sequence[RuntimeCandidate],
) -> list[tuple[int, dict, RuntimeCandidate]]:
    public = _route_candidates(route_snapshot)
    if len(public) != len(runtime_candidates):
        raise M2Error("private model candidates do not match the frozen route")
    pairs = []
    for position, (snapshot, runtime) in enumerate(
        zip(public, runtime_candidates, strict=True), 1
    ):
        snapshot_options = snapshot.get("request_options", {})
        runtime_options = dict(runtime.request_options or {})
        if runtime.config_sha256 != route_snapshot["config_sha256"] or (
            snapshot["provider"], snapshot["protocol"], snapshot["model_alias"],
            snapshot["model"], snapshot["reasoning_effort_requested"],
            snapshot["reasoning_effort_applied"], snapshot["effort_mode"],
            snapshot["transport"], snapshot["compatibility_error"],
        ) != (
            runtime.provider, runtime.protocol, runtime.model_alias, runtime.model,
            runtime.reasoning_effort_requested, runtime.reasoning_effort_applied,
            runtime.effort_mode, runtime.transport, runtime.compatibility_error,
        ) or (
            runtime.api_profile and runtime.api_profile != snapshot.get("api_profile", "")
        ) or (
            runtime_options and runtime_options != snapshot_options
        ) or (
            runtime.configured_model
            and runtime.configured_model != snapshot.get("configured_model", snapshot["model"])
        ):
            raise M2Error("private model candidates do not match the frozen route")
        pairs.append((position, snapshot, runtime))
    return pairs


def _record_model_configuration_failure(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    candidate_position: int,
    route_step: str | None = None,
    error_class: str = "model_configuration_failed",
) -> None:
    candidate = _route_candidates(route_snapshot)[candidate_position - 1]
    route_step = route_step or ("primary" if candidate_position == 1 else "fallback")
    timestamp = _now()
    with transaction(database) as connection:
        connection.execute(
            """
            INSERT INTO model_calls(
                case_id, task_key, attempt_id, call_seq, provider, protocol, model,
                route_step, status, prompt_sha256, config_sha256, started_at,
                duration_ms, error_class, error_code, finished_at, transport, candidate_position,
                reasoning_effort_requested, reasoning_effort_applied, effort_mode
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, 'failed', ?, ?, ?, 0,
                      ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                task_key,
                attempt_id,
                candidate["provider"],
                candidate["protocol"],
                candidate["model"] or candidate["model_alias"],
                route_step,
                prompt_sha256,
                route_snapshot["config_sha256"],
                timestamp,
                error_class,
                error_class,
                timestamp,
                candidate["transport"],
                candidate_position,
                candidate["reasoning_effort_requested"],
                candidate["reasoning_effort_applied"],
                candidate["effort_mode"],
            ),
        )


def _record_model_attempt_failure(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    candidate_position: int,
    error_class: str,
    route_step: str | None = None,
) -> None:
    with transaction(database) as connection:
        connection.execute(
            """
            UPDATE model_calls
            SET status = 'failed', duration_ms = COALESCE(duration_ms, 0),
                error_class = ?, error_code = ?, finished_at = ?
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
            """,
            (error_class, error_class, _now(), case_id, task_key, attempt_id),
        )
        count = connection.execute(
            """
            SELECT count(*) FROM model_calls
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()[0]
    if count == 0:
        if error_class in MODEL_CONFIGURATION_ERRORS:
            _record_model_configuration_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                candidate_position,
                route_step=route_step,
                error_class=error_class,
            )
            return
        started = _record_model_start(
            database,
            case_id,
            task_key,
            attempt_id,
            1,
            route_snapshot,
            prompt_sha256,
            candidate_position=candidate_position,
            route_step=route_step,
        )
        _record_model_end(
            database,
            case_id,
            task_key,
            attempt_id,
            1,
            started,
            error_class=error_class,
            error_code=error_class,
        )


MODEL_TRANSIENT_ERRORS = {
    "model_connection_failed",
    "model_protocol_failed",
    "model_rate_limited",
    "model_server_failed",
    "model_timeout",
}
MODEL_CONFIGURATION_ERRORS = {
    "model_adapter_unavailable",
    "model_auth_failed",
    "model_configuration_failed",
    "model_construction_failed",
    "model_provider_rejected_request",
}
MODEL_RETRY_AFTER_DEFAULT = 2.0
MODEL_RETRY_AFTER_MAX = 30.0


def _validate_model_route(candidates: Sequence[Mapping[str, object]]) -> None:
    if not candidates:
        raise M2Error("model route has no candidates")
    for candidate in candidates:
        if not all(
            isinstance(candidate.get(field), str) and candidate.get(field)
            for field in ("provider", "protocol", "model_alias", "reasoning_effort_requested")
        ):
            raise M2Error("model route snapshot is incomplete")


def _model_retry_delay(error: ModelTechnicalError) -> float | None:
    if error.error_class in MODEL_CONFIGURATION_ERRORS:
        return None
    if error.error_class not in MODEL_TRANSIENT_ERRORS:
        return None
    retry_after = getattr(error, "retry_after", None)
    if isinstance(retry_after, (int, float)):
        return (
            float(retry_after)
            if 0 <= retry_after <= MODEL_RETRY_AFTER_MAX
            else None
        )
    return MODEL_RETRY_AFTER_DEFAULT


def _invoke_candidate_model(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_key: str,
    role: str,
    route_snapshot: Mapping[str, object],
    prompt_sha256: str,
    context: dict,
    *,
    fixed_invoke: Callable[[dict], object] | None,
    runtime_candidates: Sequence[RuntimeCandidate] | None,
    factory: Callable[[object, Path], Callable[[dict], object]],
    sleeper: Callable[[float], object] | None = None,
) -> tuple[object, str, str]:
    sleeper = time.sleep if sleeper is None else sleeper
    public = _route_candidates(route_snapshot)
    _validate_model_route(public)
    if fixed_invoke is not None:
        if public[0]["compatibility_error"] is not None:
            raise M2Error("model execution adapter is not configured")
        candidates = [(1, public[0], None, "primary"), (1, public[0], None, "retry")]
    elif runtime_candidates is not None:
        pairs = _runtime_candidate_pairs(route_snapshot, runtime_candidates)
        if not pairs:
            raise M2Error("model route has no candidates")
        first = pairs[0]
        candidates = [
            (*first, "primary"),
            (*first, "retry"),
            *((position, candidate, runtime, "fallback") for position, candidate, runtime in pairs[1:]),
        ]
    else:
        raise M2Error("model execution adapter is not configured")

    retry_delay = None
    for position, candidate, runtime, route_step in candidates:
        if route_step == "retry":
            if retry_delay is None:
                continue
            sleeper(retry_delay)
            retry_delay = None
        execution_mode = (
            context.get("_execution_mode", "run")
            if isinstance(context.get("_execution_mode", "run"), str)
            else "run"
        )
        source_attempt_id = (
            context.get("_source_attempt_id")
            if isinstance(context.get("_source_attempt_id"), str)
            else None
        )
        if role == "fetch":
            fetch_state = context.get("_fetch_state")
            if context.get("_m46") is True:
                execution_mode = "run"
                source_attempt_id = None
                resume_source = (
                    fetch_state.get("m46_resume_source")
                    if isinstance(fetch_state, dict) else None
                )
                if isinstance(resume_source, Mapping):
                    context["_m46_resume_source"] = resume_source
                    prior_receipts = context.get("_m46_prior_receipts", ())
                    prior_receipts = list(prior_receipts) if isinstance(
                        prior_receipts, (list, tuple)
                    ) else []
                    receipt = resume_source.get("receipt")
                    if isinstance(receipt, Mapping) and not any(
                        item.get("receipt_id") == receipt.get("receipt_id")
                        for item in prior_receipts if isinstance(item, Mapping)
                    ):
                        context["_m46_prior_receipts"] = [*prior_receipts, dict(receipt)]
            reuse_source = (
                fetch_state.get("reuse_source")
                if isinstance(fetch_state, dict)
                else None
            )
            if isinstance(reuse_source, dict) and isinstance(
                reuse_source.get("attempt_id"), str
            ):
                execution_mode = "reuse"
                source_attempt_id = reuse_source["attempt_id"]
        attempt_id, attempt_dir = _start_attempt(
            database,
            case_workspace,
            case_id,
            task_key,
            role,
            route_snapshot,
            execution_mode=execution_mode,
            source_attempt_id=source_attempt_id,
            candidate_position=position,
        )
        attempt_context = {
            **context,
            "_candidate": candidate,
            "_candidate_position": position,
            "_database": database,
            "_case_workspace": case_workspace,
            "_attempt_id": attempt_id,
            "_attempt_dir": attempt_dir,
            "_route_snapshot": route_snapshot,
            "_route_step": route_step,
            "_capture_model_io": _MODEL_IO_CAPTURE_ENABLED.get(),
        }
        started = None
        try:
            invoke = fixed_invoke
            if invoke is None:
                try:
                    invoke = factory(build_model(runtime), case_workspace)
                except ModelTechnicalError:
                    raise
                except Exception:
                    raise ModelTechnicalError("model_construction_failed") from None
            if not getattr(invoke, "_records_model_calls", False):
                started = _record_model_start(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                    route_snapshot,
                    prompt_sha256,
                    candidate_position=position,
                    route_step=route_step,
                )
            value = invoke_model(lambda: invoke(attempt_context))
        except ModelTechnicalError as error:
            if started is not None:
                _record_model_end(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                    started,
                    error_class=error.error_class,
                    error_code=error.error_class,
                )
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error.error_class,
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=error.error_class,
            )
            if role == "fetch":
                fetch_state = context.get("_fetch_state")
                fatal_error = (
                    fetch_state.get("fatal_error")
                    if isinstance(fetch_state, dict)
                    else None
                )
                if isinstance(fatal_error, str):
                    raise M2Error(fatal_error) from None
            if route_step == "primary":
                retry_delay = _model_retry_delay(error)
            continue
        except _ModelIOCaptureError as error:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error.error_code,
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=error.error_code,
            )
            raise
        except _M3FetchTerminalError as error:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error.error_class,
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=error.error_class,
            )
            raise M2Error(error.error_class) from None
        except _TaskInfoValidationError as error:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                "task_info_validation_failed",
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class="task_info_validation_failed",
            )
            raise M2Error(str(error)) from None
        except _M3ToolInputValidationError:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                "m3_tool_input_failed",
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class="m3_tool_input_failed",
            )
            raise M2Error("M3 agent tool input validation failed") from None
        except _M3RequiredArtifactReadError:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                "m3_required_artifact_read_failed",
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class="m3_required_artifact_read_failed",
            )
            raise M2Error(f"{task_key} required artifact reads were incomplete") from None
        except _M3StructuredOutputValidationError:
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                "m3_schema_validation_failed",
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class="m3_schema_validation_failed",
            )
            raise M2Error(f"{task_key} structured output validation failed") from None
        except (_PaperStructuredOutputValidationError, _PScreenStructuredOutputValidationError) as error:
            error_class = (
                "paper_schema_validation_failed"
                if isinstance(error, _PaperStructuredOutputValidationError)
                else "pscreen_schema_validation_failed"
            )
            _record_model_attempt_failure(
                database, case_id, task_key, attempt_id, route_snapshot,
                prompt_sha256, position, error_class, route_step=route_step,
            )
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class=error_class,
            )
            raise M2Error(f"{task_key} structured output validation failed") from None
        except SafetyCircuitBreaker:
            _record_model_attempt_failure(
                database, case_id, task_key, attempt_id, route_snapshot,
                prompt_sha256, position, "safety_circuit_breaker", route_step=route_step,
            )
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="safety_circuit_breaker",
            )
            raise
        except Exception as error:
            fixed_agent_error = (
                role in {"judge", "report"}
                and fixed_invoke is not None
                and not isinstance(error, M2Error)
            )
            error_class = (
                "judge_agent_failed" if fixed_agent_error and role == "judge"
                else "report_agent_failed" if fixed_agent_error and role == "report"
                else "model_invocation_failed" if fixed_invoke is not None
                else "model_output_failed"
            )
            if started is not None:
                _record_model_end(
                    database,
                    case_id,
                    task_key,
                    attempt_id,
                    1,
                started,
                error_class=error_class,
                error_code=error_class,
            )
            _record_model_attempt_failure(
                database,
                case_id,
                task_key,
                attempt_id,
                route_snapshot,
                prompt_sha256,
                position,
                error_class,
                route_step=route_step,
            )
            terminate_attempt(
                database,
                case_id,
                task_key,
                attempt_id,
                "failed",
                error_class=(
                    {
                        "feature": "feature_agent_failed",
                        "task-info": "task_info_builder_failed",
                        REPORT_TASK_KEY: "report_agent_failed",
                    }
                    .get(task_key, error_class)
                    if fixed_invoke is not None else error_class
                ),
            )
            if fixed_agent_error:
                if role == "judge":
                    raise M2Error("judge_agent_failed") from None
                raise M2Error("report_agent_failed") from None
            if fixed_invoke is not None:
                if role == "coordinator":
                    if isinstance(error, M2Error):
                        raise
                    raise M2Error("coordinator_model_invocation_failed") from None
                raise
            raise M2Error(f"{task_key} model returned no valid structured output") from None
        except (KeyboardInterrupt, SystemExit):
            _interrupt_running(database, case_id, task_key)
            raise
        if started is not None:
            _record_model_end(
                database, case_id, task_key, attempt_id, 1, started
            )
        return value, attempt_id, attempt_dir
    raise M2Error(f"all {task_key} model candidates failed technically")


def _validate_fetch_response(
    case_id: str,
    aliases: set[str],
    source: str,
    response: object,
    execution_profile: str,
) -> dict:
    if not isinstance(response, dict) or response.get("status") != "success":
        raise M2Error("fetch source did not return success")
    publication = response.get("publication_number")
    application = response.get("application_number")
    observed = {value for value in (publication, application) if value is not None}
    if not observed or not observed <= aliases or case_id not in aliases:
        raise M2Error("target Fetch identity does not exactly match a registered case alias")
    for identifier in observed:
        _identifier_kind(identifier)
    if response.get("complete") is not True:
        raise M2Error("target Fetch fulltext is incomplete")
    fulltext = response.get("fulltext")
    if not isinstance(fulltext, str) or not fulltext.strip():
        raise M2Error("target Fetch returned no fulltext")
    if any(_normalized_text(identifier).upper() not in _normalized_text(fulltext).upper() for identifier in observed):
        raise M2Error("target Fetch fulltext does not contain its exact identifier")
    if not isinstance(response.get("evidence_ref"), str) or not response["evidence_ref"].strip():
        raise M2Error("target Fetch requires an evidence_ref")
    _validate_evidence_profile(response["evidence_ref"], execution_profile)

    source_format = response.get("source_format")
    if source == "google_patents_html":
        sections = response.get("sections")
        if source_format != "html" or not isinstance(sections, dict):
            raise M2Error("Google HTML Fetch requires complete structured sections")
        for name in ("abstract", "description", "claims"):
            section = sections.get(name)
            if not isinstance(section, str) or not section.strip():
                raise M2Error(f"Google HTML Fetch is missing {name}")
            if _normalized_text(section) not in _normalized_text(fulltext):
                raise M2Error(f"Google HTML fulltext does not continuously contain {name}")
        if execution_profile == "formal":
            parsed = urlsplit(response["evidence_ref"])
            if (
                parsed.hostname != "patents.google.com"
                or parsed.query
                or publication is None
                or parsed.path != f"/patent/{publication}/en"
            ):
                raise M2Error("Google HTML evidence_ref does not match publication_number")
    elif source_format != "pdf":
        raise M2Error("PDF Fetch sources must declare source_format=pdf")
    elif (
        not isinstance(response.get("raw_pdf"), bytes)
        or not response["raw_pdf"].startswith(b"%PDF-")
        or not isinstance(response.get("extracted_text"), str)
        or not response["extracted_text"].strip()
    ):
        raise M2Error("PDF Fetch requires immutable PDF bytes and extracted/OCR text")
    elif source == "google_patents_pdf" and execution_profile == "formal":
        parsed = urlsplit(response["evidence_ref"])
        if (
            parsed.hostname not in {"patents.google.com", "patentimages.storage.googleapis.com"}
            or parsed.query
            or publication is None
            or not parsed.path.endswith(f"/{publication}.pdf")
        ):
            raise M2Error("Google PDF evidence_ref does not match publication_number")
    return response


def _select_fetch_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    attempt_id: str,
    artifact: dict,
) -> None:
    result = json.loads((case_workspace / artifact["relative_path"]).read_text(encoding="utf-8"))
    current = _selection_json(database, case_workspace, case_id, "target-fetch")
    changed = current is not None and (
        current[1].get("fulltext_path"), current[1].get("fulltext_sha256")
    ) != (result.get("fulltext_path"), result.get("fulltext_sha256"))
    if changed and current_selection(database, case_id, "feature") is not None:
        clear_selection(database, case_id, "feature", actor="coordinator")
    terminate_attempt(database, case_id, "target-fetch", attempt_id, "completed")
    select_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        artifact["relative_path"],
        artifact["sha256"],
        actor="coordinator",
        expected_role="fetch",
    )
    _update_case(database, case_id, "active", "target_fetched")


def _selected_target(
    database: Path,
    case_workspace: Path,
    case_id: str,
) -> tuple[dict, str] | None:
    selected = _selection_json(database, case_workspace, case_id, "target-fetch")
    if selected is None:
        return None
    selection, result = selected
    if (
        result.get("case_id") != case_id
        or result.get("attempt_id") != selection["attempt_id"]
        or result.get("status") != "success"
    ):
        raise M2Error("selected target Fetch result is invalid")
    fulltext_path = result.get("fulltext_path")
    fulltext_sha256 = result.get("fulltext_sha256")
    if not isinstance(fulltext_path, str) or not isinstance(fulltext_sha256, str):
        raise M2Error("selected target fulltext pointer is missing")
    _registered_artifact(database, case_workspace, case_id, fulltext_path, fulltext_sha256)
    try:
        fulltext = (case_workspace / fulltext_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise M2Error("selected target fulltext is unreadable") from error
    if not fulltext.strip():
        raise M2Error("selected target fulltext is empty")
    observed = {
        value
        for value in (result.get("publication_number"), result.get("application_number"))
        if value is not None
    }
    if not observed or not observed <= _aliases(database, case_id):
        raise M2Error("selected target fulltext identity is not a registered alias")
    return result, fulltext


def _reuse_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    source_attempt_id: str,
    source_result: dict,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> dict:
    _selected_target_from_result(database, case_workspace, case_id, source_result)
    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
        execution_mode="reuse",
        source_attempt_id=source_attempt_id,
    )
    result = {
        **source_result,
        "attempt_id": attempt_id,
        "execution_mode": "reuse",
        "source_attempt_id": source_attempt_id,
        "source": "same_case_verified_artifact",
        "execution_profile": execution_profile,
    }
    artifact = _register_json(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        attempt_dir,
        "result.json",
        "fetch_result",
        result,
    )
    _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
    return {"status": "target_fetch_selected", "attempt_id": attempt_id, "execution_mode": "reuse"}


def _selected_target_from_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    result: dict,
) -> None:
    if result.get("case_id") != case_id or result.get("status") != "success":
        raise M2Error("reused target Fetch result is invalid")
    path = result.get("fulltext_path")
    sha256 = result.get("fulltext_sha256")
    if not isinstance(path, str) or not isinstance(sha256, str):
        raise M2Error("reused target fulltext pointer is missing")
    _registered_artifact(database, case_workspace, case_id, path, sha256)


def _latest_valid_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    execution_profile: str,
) -> tuple[str, dict] | None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.attempt_id, f.relative_path
            FROM attempts AS a
            JOIN artifacts AS f USING(case_id, task_key, attempt_id)
            WHERE a.case_id = ? AND a.task_key = 'target-fetch'
              AND a.status = 'completed' AND f.kind = 'fetch_result'
            ORDER BY a.started_at DESC
            """,
            (case_id,),
        ).fetchall()
    for attempt_id, path in rows:
        try:
            result = json.loads((case_workspace / path).read_text(encoding="utf-8"))
            if result.get("execution_profile") != execution_profile:
                continue
            _selected_target_from_result(database, case_workspace, case_id, result)
            return attempt_id, result
        except (M2Error, OSError, UnicodeError, json.JSONDecodeError):
            continue
    return None


def _online_fetch_history(
    database: Path,
    case_id: str,
) -> tuple[set[str], dict[str, dict], bool]:
    with closing(sqlite3.connect(database)) as connection:
        exhausted = connection.execute(
            """
            SELECT 1 FROM attempts
            WHERE case_id = ? AND task_key = 'target-fetch'
              AND status = 'failed' AND error_class = 'sources_exhausted'
            LIMIT 1
            """,
            (case_id,),
        ).fetchone() is not None
        rows = connection.execute(
            """
            SELECT tool_name, status, result_summary_json, error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = 'target-fetch'
            ORDER BY started_at, attempt_id, call_seq
            """,
            (case_id,),
        ).fetchall()
    called = set()
    receipts = {}
    for source, status, summary_json, error_class in rows:
        if source not in TARGET_FETCH_SOURCES:
            continue
        called.add(source)
        if source in receipts:
            continue
        try:
            summary = json.loads(summary_json) if summary_json else {}
        except json.JSONDecodeError:
            summary = {}
        receipt = {
            "source": source,
            "status": summary.get("status") or status,
        }
        error = summary.get("error") or error_class
        if error:
            receipt["error"] = error
        receipts[source] = receipt
    return called, receipts, exhausted


def _run_online_fetch(
    database: Path,
    case_workspace: Path,
    case_id: str,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    route_snapshot: Mapping[str, object],
    execution_profile: str,
) -> dict:
    reusable = _latest_valid_fetch(
        database, case_workspace, case_id, execution_profile
    )
    if reusable is not None:
        return _reuse_fetch(
            database,
            case_workspace,
            case_id,
            *reusable,
            route_snapshot,
            execution_profile,
        )
    called_sources, receipts, exhausted = _online_fetch_history(database, case_id)
    if exhausted:
        _update_case(database, case_id, "waiting_user", "awaiting_target_pdf")
        return {"status": "waiting_user_pdf", "reason": "online_fetch_not_repeated"}

    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
    )
    aliases = _aliases(database, case_id)
    call_seq = 0
    for source in TARGET_FETCH_SOURCES:
        if source in called_sources:
            continue
        if source == "epo_fulltext" and case_id.startswith("CN"):
            receipts[source] = {
                "source": source,
                "status": "skipped",
                "reason": "cn_not_supported",
            }
            continue
        fetch = fetch_sources.get(source)
        if fetch is None:
            if execution_profile == "formal":
                _register_json(
                    database,
                    case_workspace,
                    case_id,
                    "target-fetch",
                    attempt_id,
                    attempt_dir,
                    "result.json",
                    "fetch_result",
                    {
                        "schema_version": 1,
                        "case_id": case_id,
                        "task_key": "target-fetch",
                        "attempt_id": attempt_id,
                        "status": "blocked_configuration",
                        "execution_mode": "run",
                        "execution_profile": execution_profile,
                        "required_adapter": source,
                        "receipts": [
                            receipts[name]
                            for name in TARGET_FETCH_SOURCES
                            if name in receipts
                        ],
                    },
                )
                terminate_attempt(
                    database,
                    case_id,
                    "target-fetch",
                    attempt_id,
                    "failed",
                    error_class="adapter_unavailable",
                )
                _update_case(database, case_id, "active", "blocked_adapter")
                return {
                    "status": "blocked_configuration",
                    "barrier": "fetch_adapter_missing",
                    "required_adapter": source,
                }
            receipts[source] = {
                "source": source,
                "status": "failed",
                "error": "adapter_unavailable",
            }
            continue
        call_seq += 1
        _record_tool_start(
            database,
            case_id,
            "target-fetch",
            attempt_id,
            call_seq,
            source,
            execution_profile=execution_profile,
            args={"aliases": sorted(aliases)},
        )
        try:
            response = fetch({"case_id": case_id, "aliases": sorted(aliases), "source": source})
        except Exception as error:
            response = {"status": "failed", "error": f"{type(error).__name__}: {error}"}
        receipt = {
            "source": source,
            "status": response.get("status") if isinstance(response, dict) else "failed",
            "error": response.get("error") if isinstance(response, dict) else "invalid response",
        }
        receipts[source] = receipt
        if not isinstance(response, dict) or response.get("status") != "success":
            _record_tool_end(
                database, case_id, "target-fetch", attempt_id, call_seq, response
            )
            continue
        try:
            response = _validate_fetch_response(
                case_id, aliases, source, response, execution_profile
            )
        except M2Error as error:
            receipt.update(status="failed", error=str(error))
            _record_tool_end(
                database,
                case_id,
                "target-fetch",
                attempt_id,
                call_seq,
                response,
                validation_error=str(error),
            )
            continue
        original = None
        raw_pdf = response.get("raw_pdf")
        if raw_pdf is not None:
            if not isinstance(raw_pdf, bytes) or not raw_pdf.startswith(b"%PDF-"):
                receipt.update(status="failed", error="invalid PDF payload")
                _record_tool_end(
                    database, case_id, "target-fetch", attempt_id, call_seq, response,
                    validation_error="invalid PDF payload",
                )
                continue
            original = _register_bytes(
                database, case_workspace, case_id, "target-fetch", attempt_id,
                attempt_dir, "inputs/original.pdf", "original_pdf", raw_pdf,
            )
        extracted = None
        if isinstance(response.get("extracted_text"), str):
            extracted = _register_bytes(
                database, case_workspace, case_id, "target-fetch", attempt_id,
                attempt_dir, "extracted_text.md", "extracted_text", response["extracted_text"].encode(),
            )
        fulltext = _register_bytes(
            database, case_workspace, case_id, "target-fetch", attempt_id,
            attempt_dir, "fulltext.md", "target_fulltext", response["fulltext"].encode(),
        )
        _record_tool_end(
            database, case_id, "target-fetch", attempt_id, call_seq, response,
            artifact=fulltext,
        )
        result = {
            "schema_version": 1,
            "case_id": case_id,
            "task_key": "target-fetch",
            "attempt_id": attempt_id,
            "status": "success",
            "execution_mode": "run",
            "execution_profile": execution_profile,
            "source": source,
            "source_format": response["source_format"],
            "evidence_ref": response["evidence_ref"],
            "publication_number": response.get("publication_number"),
            "application_number": response.get("application_number"),
            "original_pdf_path": original["relative_path"] if original else None,
            "original_pdf_sha256": original["sha256"] if original else None,
            "extracted_text_path": extracted["relative_path"] if extracted else None,
            "extracted_text_sha256": extracted["sha256"] if extracted else None,
            "fulltext_path": fulltext["relative_path"],
            "fulltext_sha256": fulltext["sha256"],
            "receipts": [
                receipts[name] for name in TARGET_FETCH_SOURCES if name in receipts
            ],
        }
        artifact = _register_json(
            database, case_workspace, case_id, "target-fetch", attempt_id,
            attempt_dir, "result.json", "fetch_result", result,
        )
        _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
        return {"status": "target_fetch_selected", "attempt_id": attempt_id}

    result = {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "target-fetch",
        "attempt_id": attempt_id,
        "status": "needs_pdf",
        "execution_mode": "run",
        "execution_profile": execution_profile,
        "receipts": [receipts[name] for name in TARGET_FETCH_SOURCES if name in receipts],
    }
    _register_json(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "result.json", "fetch_result", result,
    )
    terminate_attempt(
        database, case_id, "target-fetch", attempt_id, "failed", error_class="sources_exhausted"
    )
    _update_case(database, case_id, "waiting_user", "awaiting_target_pdf")
    return {"status": "waiting_user_pdf", "attempt_id": attempt_id}


def _validate_pdf(path: Path) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise M2Error("PDF input must be a regular non-symlink file")
    sha256, size = sha256_file(path)
    if size < 8 or not path.read_bytes()[:5] == b"%PDF-":
        raise M2Error("input file is not a PDF")
    return sha256, size


def _pdf_path(pdf_path: Path) -> Path:
    path = Path(pdf_path)
    if not path.parts or ".." in path.parts:
        raise M2Error("PDF input path is invalid")
    try:
        path = Path(os.path.abspath(os.fspath(path)))
        if path.anchor == os.sep and len(path.parts) > 2:
            alias = Path(path.anchor, path.parts[1])
            private = Path(path.anchor, "private", path.parts[1])
            if (
                alias.is_symlink()
                and private.exists()
                and os.path.realpath(alias) == os.fspath(private)
            ):
                path = private.joinpath(*path.parts[2:])
        return path
    except (OSError, TypeError, ValueError) as error:
        raise M2Error("PDF input path is invalid") from error


def _pdf_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _pdf_dir_identity(info: os.stat_result) -> tuple[int, int, int]:
    if not stat.S_ISDIR(info.st_mode):
        raise M2Error("PDF input parent is not a directory")
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _pdf_parent_identities(
    parent_chain: Sequence[tuple[int, tuple[int, int, int]]],
) -> tuple[tuple[int, int, int], ...]:
    return tuple(identity for _fd, identity in parent_chain)


def _pdf_close_descriptors(
    file_fd: int,
    parent_chain: Sequence[tuple[int, tuple[int, int, int]]],
) -> None:
    if file_fd >= 0:
        try:
            os.close(file_fd)
        except OSError:
            pass
    for descriptor, _identity in reversed(parent_chain):
        try:
            os.close(descriptor)
        except OSError:
            pass


def _pdf_validate_held_parents(
    parent_chain: Sequence[tuple[int, tuple[int, int, int]]],
) -> None:
    for descriptor, expected in parent_chain:
        try:
            actual = _pdf_dir_identity(os.fstat(descriptor))
        except (M2Error, OSError) as error:
            raise M2Error("PDF input parent chain changed during stable read") from error
        if actual != expected:
            raise M2Error("PDF input parent chain changed during stable read")


def _pdf_open_fd(
    path: Path,
) -> tuple[int, int, tuple[tuple[int, tuple[int, int, int]], ...]]:
    root = Path(path.anchor)
    root_fd = -1
    file_fd = -1
    parent_fds: list[int] = []
    try:
        root_fd = os.open(str(root), _m46_fd_flags(directory=True))
        root_identity = _pdf_dir_identity(os.fstat(root_fd))
        parts = path.relative_to(root).parts
        if not parts:
            raise M2Error("side_effect_path_invalid")
        parent_identities: list[tuple[int, int, int]] = [root_identity]
        parent_fd = _m46_open_dirs(
            root_fd, parts[:-1], identity_sink=parent_identities,
            descriptor_sink=parent_fds,
        )
        try:
            file_fd = os.open(
                parts[-1], _m46_fd_flags(directory=False), dir_fd=parent_fd
            )
        finally:
            if not parent_fds:
                os.close(parent_fd)
        if len(parent_identities) != len(parent_fds) + 1:
            raise M2Error("PDF input parent chain is invalid")
        parent_chain = tuple(
            [(root_fd, root_identity)]
            + list(zip(parent_fds, parent_identities[1:]))
        )
        return root_fd, file_fd, parent_chain
    except (M2Error, OSError, ValueError) as error:
        _pdf_close_descriptors(file_fd, [(fd, (0, 0, 0)) for fd in parent_fds])
        if root_fd >= 0:
            try:
                os.close(root_fd)
            except OSError:
                pass
        raise M2Error("PDF input must be a regular non-symlink file") from error


def _pdf_visible_identity(
    path: Path,
    expected_parents: tuple[tuple[int, int, int], ...] | None = None,
) -> tuple[int, int, int, int, int]:
    _root_fd, file_fd, parent_chain = _pdf_open_fd(path)
    try:
        parent_identities = _pdf_parent_identities(parent_chain)
        if expected_parents is not None and parent_identities != expected_parents:
            raise M2Error("PDF input parent chain changed during stable read")
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise M2Error("PDF input must be a regular non-symlink file")
        return _pdf_identity(info)
    except M2Error:
        raise
    except OSError as error:
        raise M2Error("PDF input must be a regular non-symlink file") from error
    finally:
        _pdf_close_descriptors(file_fd, parent_chain)


def _pdf_fd_snapshot(
    descriptor: int,
    *,
    max_bytes: int,
    error_message: str = "PDF input changed during stable read",
) -> tuple[os.stat_result, bytes, str]:
    try:
        before, data, digest = _m46_fd_snapshot(
            descriptor, max_bytes=max_bytes,
        )
        verify, verify_data, verify_digest = _m46_fd_snapshot(
            descriptor, expected_size=before.st_size, max_bytes=max_bytes,
        )
    except M2Error as error:
        if str(error) == "side_effect_file_invalid":
            raise M2Error(error_message) from error
        raise
    if (
        _pdf_identity(verify) != _pdf_identity(before)
        or verify_data != data
        or verify_digest != digest
    ):
        raise M2Error("PDF input changed during stable read")
    return before, data, digest


@contextmanager
def _pdf_snapshot(pdf_path: Path, *, max_bytes: int = PUBLIC_DOI_MAX_BYTES):
    path = _pdf_path(pdf_path)
    _root_fd, descriptor, parent_chain = _pdf_open_fd(path)
    parent_identities = _pdf_parent_identities(parent_chain)
    try:
        before, data, digest = _pdf_fd_snapshot(
            descriptor, max_bytes=max_bytes,
        )
        _pdf_validate_held_parents(parent_chain)
        after = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or _pdf_identity(before) != _pdf_identity(after)
            or len(data) < 8
            or not data.startswith(b"%PDF-")
        ):
            raise M2Error("PDF input changed during stable read")
        visible = _pdf_visible_identity(path, parent_identities)
        _pdf_validate_held_parents(parent_chain)
        if visible != _pdf_identity(before):
            raise M2Error("PDF input changed during stable read")
        with tempfile.TemporaryDirectory(prefix="patent-pdf-input-") as directory:
            snapshot = Path(directory) / "original.pdf"
            snapshot.write_bytes(data)
            os.chmod(snapshot, 0o444)
            if sha256_file(snapshot) != (digest, len(data)):
                raise M2Error("PDF snapshot hash verification failed")
            yield snapshot
    except M2Error:
        raise
    except OSError as error:
        raise M2Error("PDF input changed during stable read") from error
    finally:
        _pdf_close_descriptors(descriptor, parent_chain)


@contextmanager
def _manual_markdown_snapshot(markdown_path: Path):
    path = _pdf_path(markdown_path)
    _root_fd, descriptor, parent_chain = _pdf_open_fd(path)
    parent_identities = _pdf_parent_identities(parent_chain)
    try:
        before, data, digest = _pdf_fd_snapshot(
            descriptor, max_bytes=M412B2_MANUAL_MARKDOWN_MAX_BYTES,
            error_message="manual Markdown input changed during stable read",
        )
        _pdf_validate_held_parents(parent_chain)
        after = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or _pdf_identity(before) != _pdf_identity(after)
            or len(data) == 0
        ):
            raise M2Error("manual Markdown input changed during stable read")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise M2Error("manual Markdown input encoding is invalid") from error
        if b"\x00" in data or data.startswith(b"%PDF-"):
            raise M2Error("manual Markdown input contains invalid control bytes")
        _visible_root_fd, visible_descriptor, visible_chain = _pdf_open_fd(path)
        try:
            visible_info, visible_data, visible_digest = _pdf_fd_snapshot(
                visible_descriptor, max_bytes=M412B2_MANUAL_MARKDOWN_MAX_BYTES,
                error_message="manual Markdown input changed during stable read",
            )
            if _pdf_parent_identities(visible_chain) != parent_identities:
                raise M2Error("manual Markdown parent chain changed during stable read")
        finally:
            _pdf_close_descriptors(visible_descriptor, visible_chain)
        _pdf_validate_held_parents(parent_chain)
        if (
            _pdf_identity(visible_info) != _pdf_identity(before)
            or visible_digest != digest
            or visible_data != data
        ):
            raise M2Error("manual Markdown input changed during stable read")
        with tempfile.TemporaryDirectory(prefix="patent-markdown-input-") as directory:
            snapshot = Path(directory) / "original.md"
            snapshot.write_bytes(data)
            os.chmod(snapshot, 0o444)
            if sha256_file(snapshot) != (digest, len(data)):
                raise M2Error("manual Markdown snapshot hash verification failed")
            yield snapshot
    except M2Error:
        raise
    except OSError as error:
        raise M2Error("manual Markdown input changed during stable read") from error
    finally:
        _pdf_close_descriptors(descriptor, parent_chain)


def _existing_pdf_result(
    database: Path,
    case_workspace: Path,
    case_id: str,
    pdf_sha256: str,
    execution_profile: str,
) -> tuple[str, dict] | None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.attempt_id, r.relative_path
            FROM attempts AS a
            JOIN artifacts AS p USING(case_id, task_key, attempt_id)
            JOIN artifacts AS r USING(case_id, task_key, attempt_id)
            WHERE a.case_id = ? AND a.task_key = 'target-fetch'
              AND a.status = 'completed' AND p.kind = 'original_pdf' AND p.sha256 = ?
              AND r.kind = 'fetch_result'
            ORDER BY a.started_at DESC
            """,
            (case_id, pdf_sha256),
        ).fetchall()
    for attempt_id, path in rows:
        try:
            result = json.loads((case_workspace / path).read_text(encoding="utf-8"))
            if result.get("execution_profile") != execution_profile:
                continue
            _selected_target_from_result(database, case_workspace, case_id, result)
            return attempt_id, result
        except (M2Error, OSError, UnicodeError, json.JSONDecodeError):
            continue
    return None


def _ingest_pdf(
    database: Path,
    case_workspace: Path,
    case_id: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    *,
    processed: object | None = None,
) -> dict:
    pdf_sha256, _ = _validate_pdf(pdf_path)
    reusable = _existing_pdf_result(
        database, case_workspace, case_id, pdf_sha256, execution_profile
    )
    if reusable is not None:
        return _reuse_fetch(
            database,
            case_workspace,
            case_id,
            *reusable,
            route_snapshot,
            execution_profile,
        )

    attempt_id, attempt_dir = _start_attempt(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        "fetch",
        route_snapshot,
    )
    original = _register_bytes(
        database,
        case_workspace,
        case_id,
        "target-fetch",
        attempt_id,
        attempt_dir,
        "inputs/original.pdf",
        "original_pdf",
        pdf_path.read_bytes(),
    )
    _record_tool_start(
        database,
        case_id,
        "target-fetch",
        attempt_id,
        1,
        "pdf_processor",
        execution_profile=execution_profile,
        args={"input_sha256": pdf_sha256},
    )
    try:
        result_value = pdf_processor(pdf_path) if processed is None else processed
        if not isinstance(result_value, dict):
            raise M2Error("PDF processor must return one structured result")
        extracted_text = result_value.get("extracted_text")
        fulltext = result_value.get("fulltext")
        if not isinstance(extracted_text, str) or not extracted_text.strip():
            raise M2Error("PDF processor returned no text extraction/OCR artifact")
        if not isinstance(fulltext, str) or not fulltext.strip():
            raise M2Error("PDF processor returned no normalized fulltext")
        canonical, identifiers = _identity_from_evidence(
            case_id if case_id in {
                result_value.get("publication_number"), result_value.get("application_number")
            } else next(iter(_aliases(database, case_id))),
            result_value,
            extracted_text=extracted_text,
            execution_profile=execution_profile,
        )
        del canonical
        if not set(identifiers) <= _aliases(database, case_id):
            raise M2Error("PDF identity does not exactly match registered case aliases")
    except Exception as error:
        _record_tool_end(
            database,
            case_id,
            "target-fetch",
            attempt_id,
            1,
            {"status": "failed", "error": type(error).__name__},
        )
        _register_json(
            database,
            case_workspace,
            case_id,
            "target-fetch",
            attempt_id,
            attempt_dir,
            "result.json",
            "fetch_result",
            {
                "schema_version": 1,
                "case_id": case_id,
                "task_key": "target-fetch",
                "attempt_id": attempt_id,
                "status": "failed",
                "execution_mode": "run",
                "execution_profile": execution_profile,
                "source": "user_pdf",
                "original_pdf_path": original["relative_path"],
                "original_pdf_sha256": original["sha256"],
                "error": f"{type(error).__name__}: {error}",
            },
        )
        terminate_attempt(
            database, case_id, "target-fetch", attempt_id, "failed", error_class="invalid_pdf_result"
        )
        raise

    extracted = _register_bytes(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "extracted_text.md", "extracted_text", extracted_text.encode(),
    )
    normalized = _register_bytes(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "fulltext.md", "target_fulltext", fulltext.encode(),
    )
    _record_tool_end(
        database,
        case_id,
        "target-fetch",
        attempt_id,
        1,
        {"status": "success"},
        artifact=normalized,
    )
    result = {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "target-fetch",
        "attempt_id": attempt_id,
        "status": "success",
        "execution_mode": "run",
        "execution_profile": execution_profile,
        "source": "user_pdf",
        "source_format": "pdf",
        "method": result_value.get("method", "local_pdf_text_or_ocr"),
        "publication_number": result_value.get("publication_number"),
        "application_number": result_value.get("application_number"),
        "original_pdf_path": original["relative_path"],
        "original_pdf_sha256": original["sha256"],
        "extracted_text_path": extracted["relative_path"],
        "extracted_text_sha256": extracted["sha256"],
        "fulltext_path": normalized["relative_path"],
        "fulltext_sha256": normalized["sha256"],
        "receipts": [{"source": "local_pdf", "status": "success"}],
    }
    artifact = _register_json(
        database, case_workspace, case_id, "target-fetch", attempt_id,
        attempt_dir, "result.json", "fetch_result", result,
    )
    _select_fetch_result(database, case_workspace, case_id, attempt_id, artifact)
    return {"status": "target_fetch_selected", "attempt_id": attempt_id, "execution_mode": "run"}


def create_case_from_pdf(
    workspace_root: Path,
    identifier: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    _identifier_kind(identifier)
    route_snapshots = _execution_routes(execution_profile, routes)
    with _pdf_snapshot(pdf_path) as temporary_pdf:
        existing = resolve_case(workspace_root, identifier)
        if existing is not None:
            case_id, case_workspace = existing
            with case_lock(case_workspace):
                fetch = _ingest_pdf(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    case_id,
                    temporary_pdf,
                    pdf_processor,
                    route_snapshots["fetch"],
                    execution_profile,
                )
            return {
                **case_status(workspace_root, identifier),
                "target_fetch_status": fetch["status"],
            }
        root = _workspace_root(workspace_root)
        with tempfile.TemporaryDirectory(
            prefix=".bootstrap-", dir=root
        ) as staging_directory:
            processed = pdf_processor(temporary_pdf)
            if not isinstance(processed, dict):
                raise M2Error("PDF bootstrap processor must return one structured result")
            extracted = processed.get("extracted_text")
            if not isinstance(extracted, str) or not extracted.strip():
                raise M2Error("PDF bootstrap produced no text extraction/OCR artifact")
            if not isinstance(processed.get("fulltext"), str) or not processed["fulltext"].strip():
                raise M2Error("PDF bootstrap produced no normalized fulltext")
            case_id, aliases = _identity_from_evidence(
                identifier,
                processed,
                extracted_text=extracted,
                execution_profile=execution_profile,
            )
            staging_root = Path(staging_directory)
            create_case(staging_root, case_id, identifier, aliases)
            case_workspace = staging_root / case_id
            with case_lock(case_workspace):
                fetch = _ingest_pdf(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    case_id,
                    temporary_pdf,
                    pdf_processor,
                    route_snapshots["fetch"],
                    execution_profile,
                    processed=processed,
                )
            with _advisory_lock(root / ".case-registration.lock", nonblocking=False):
                if any(resolve_case(root, value) is not None for value in aliases):
                    raise M2Error("PDF identifiers were registered by another case during bootstrap")
                formal_workspace = root / case_id
                if formal_workspace.exists():
                    raise M2Error(f"case workspace already exists: {case_id}")
                os.replace(case_workspace, formal_workspace)
    return {**case_status(root, case_id), "target_fetch_status": fetch["status"]}


def provide_pdf(
    workspace_root: Path,
    identifier: str,
    pdf_path: Path,
    pdf_processor: Callable[[Path], object],
    *,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    with _pdf_snapshot(pdf_path) as snapshot:
        case_id, case_workspace, database = _case_paths(workspace_root, identifier)
        with case_lock(case_workspace):
            return _ingest_pdf(
                database,
                case_workspace,
                case_id,
                snapshot,
                pdf_processor,
                route_snapshots["fetch"],
                execution_profile,
            )


def provide_paper_pdf(
    workspace_root: Path,
    identifier: str,
    pdf_path: Path,
    *,
    paper_round_id: str,
    doc_id: str | None = None,
    m46_fetch_agent: Callable[[dict], object] | None = None,
    m46_compare_agent: Callable[[dict], object] | None = None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None = None,
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None = None,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    with _pdf_snapshot(pdf_path) as snapshot:
        with case_lock(case_workspace):
            m48_round = _selection_json(
                database, case_workspace, case_id,
                f"paper-round:m4-10:{paper_round_id}",
            )
            aggregate_public_doi_tools = {} if m48_round is not None else None
            if m48_round is None:
                m48_round = _selection_json(
                    database, case_workspace, case_id,
                    f"paper-round:m4-8:{paper_round_id}",
                )
            if m48_round is not None:
                round_value = m48_round[1]
                waiting_orders = round_value.get("waiting_orders")
                need = round_value.get("documents")
                if not isinstance(waiting_orders, list) or not isinstance(need, list):
                    raise M2Error("M4.8 round aggregate is invalid")
                if doc_id is None:
                    if len(waiting_orders) != 1:
                        raise M2Error("M4.8 provide-paper-pdf requires doc_id")
                    order = waiting_orders[0]
                    if not isinstance(order, int) or order < 0:
                        raise M2Error("M4.8 waiting document order is invalid")
                    try:
                        selected_external_doc_id = (
                            _selection_json(
                                database, case_workspace, case_id,
                                f"pscreen:{paper_round_id}",
                            )[1]["need_fulltext"][order]["external_doc_id"]
                        )
                    except (KeyError, TypeError, IndexError):
                        raise M2Error("M4.8 waiting document is invalid") from None
                else:
                    selected_external_doc_id = doc_id
                normalized_external_doc_id = _m48_external_doc_id(selected_external_doc_id)
                pscreen_value = _selection_json(
                    database, case_workspace, case_id,
                    f"pscreen:{paper_round_id}",
                )
                if pscreen_value is None:
                    raise M2Error("M4.8 selected PScreen result is missing")
                order = next(
                    (
                        index for index, item in enumerate(pscreen_value[1]["need_fulltext"])
                        if item.get("external_doc_id") == normalized_external_doc_id
                    ),
                    None,
                )
                if order is None:
                    raise M2Error("M4.8 selected PScreen doc_id is not in this round")
                chain = _m45_selected_chain(
                    database, case_workspace, case_id, paper_round_id,
                    external_doc_id=selected_external_doc_id,
                    fanout_order=order,
                )
                if chain["fanout_order"] not in waiting_orders:
                    raise M2Error("M4.8 selected document is not waiting for manual PDF")
                input_snapshot = _m48_input_snapshot(chain, case_id)
                input_selected = _selection_json(
                    database, case_workspace, case_id, input_snapshot["task_key"]
                )
                if input_selected is None:
                    raise M2Error("manual paper PDF input snapshot is missing")
                input_selection = {**input_selected[0], "task_key": input_snapshot["task_key"]}
                manual_selected = _selection_json(
                    database, case_workspace, case_id,
                    _m47_manual_barrier_task_key(chain),
                )
                if manual_selected is None:
                    raise M2Error("manual paper PDF barrier is missing")
                manual_barrier_closed = manual_selected[1].get("status") == "closed"
                barrier_selection, barrier_value = _m47_manual_barrier(
                    database, case_workspace, case_id, chain, input_snapshot,
                    input_selection,
                    allow_closed=manual_barrier_closed,
                )
                manual_pdf_sha256, _size = _validate_pdf(snapshot)
                if manual_barrier_closed:
                    selected_manual_sha256 = (
                        barrier_value["selected"]["manual_pdf"]["candidate"]["artifact_sha256"]
                    )
                    if manual_pdf_sha256 != selected_manual_sha256:
                        raise M2Error("manual paper PDF closed input SHA binding is invalid")
                history = _m46_fetch_history(
                    database, case_workspace, case_id, chain, input_selection,
                )
                reused = next(
                    (
                        item for item in history["receipts"]
                        if item.get("receipt", {}).get("source") == "manual_pdf"
                        and item.get("receipt", {}).get("operation") == "manual_input"
                        and item.get("pdf", {}).get("sha256") == manual_pdf_sha256
                    ),
                    None,
                )
                if manual_barrier_closed:
                    if reused is None:
                        raise M2Error("manual paper PDF barrier is already closed")
                else:
                    _interrupt_running(database, case_id, _m45_fetch_task_key(chain))
                    if reused is not None:
                        _m47_close_selected_manual(
                            database, case_workspace, case_id, route_snapshots,
                            chain, input_selection, manual_pdf_sha256,
                            update_case_status=False,
                        )
                    else:
                        _run_m4_6(
                            database, case_workspace, case_id, execution_profile,
                            route_snapshots, _m3_capacities(), m46_fetch_agent,
                            m46_compare_agent, None, pdf_tools, runtime_candidates,
                            paper_round_id=paper_round_id, manual_pdf_path=snapshot,
                            chain=chain, input_snapshot=input_snapshot,
                            input_selection=input_selection, update_case_status=False,
                            public_doi_tools=aggregate_public_doi_tools,
                        )
                return _run_m4_8(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, _m3_capacities(), m46_fetch_agent,
                    m46_compare_agent, None, pdf_tools, runtime_candidates,
                    paper_round_id=paper_round_id,
                    public_doi_tools=aggregate_public_doi_tools,
                )
            chain = _m45_selected_chain(database, case_workspace, case_id, paper_round_id)
            input_snapshot = _m45_input_snapshot(chain, case_id)
            input_selected = _selection_json(
                database, case_workspace, case_id, input_snapshot["task_key"]
            )
            if input_selected is None:
                raise M2Error("manual paper PDF input snapshot is missing")
            input_selection = {**input_selected[0], "task_key": input_snapshot["task_key"]}
            barrier_selection, barrier_value = _m47_manual_barrier(
                database, case_workspace, case_id, chain, input_snapshot,
                input_selection,
            )
            fetch_task_key = _m45_fetch_task_key(chain)
            _interrupt_running(database, case_id, fetch_task_key)
            manual_pdf_sha256, _size = _validate_pdf(snapshot)
            history = _m46_fetch_history(
                database, case_workspace, case_id, chain, input_selection,
            )
            reused = next(
                (
                    item for item in history["receipts"]
                    if item.get("receipt", {}).get("source") == "manual_pdf"
                    and item.get("receipt", {}).get("operation") == "manual_input"
                    and item.get("pdf", {}).get("sha256") == manual_pdf_sha256
                ),
                None,
            )
            if reused is not None:
                selected = _m47_close_selected_manual(
                    database, case_workspace, case_id, route_snapshots,
                    chain, input_selection, manual_pdf_sha256,
                )
                if selected is not None:
                    return selected
                return _m47_manual_reuse_result(
                    case_id, paper_round_id, chain, barrier_selection,
                    barrier_value, reused, history,
                )
            return _run_m4_6(
                database, case_workspace, case_id, execution_profile,
                route_snapshots, _m3_capacities(), m46_fetch_agent,
                m46_compare_agent, None, pdf_tools, runtime_candidates,
                paper_round_id=paper_round_id, manual_pdf_path=snapshot,
            )


def _date(value: object, field: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}", value):
        raise M2Error(f"{field} must be YYYYMMDD")
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError as error:
        raise M2Error(f"{field} is not a real date") from error
    return value


def _string_list(value: object, field: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise M2Error(f"{field} must be a {'non-empty ' if not allow_empty else ''}list")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise M2Error(f"{field} must contain non-empty strings")
    if len(value) != len(set(value)):
        raise M2Error(f"{field} must not contain duplicates")
    return value


def validate_task_info(
    case_id: str,
    aliases: set[str],
    value: object,
    selected_fulltext: str,
) -> TaskInfoSchema:
    required = {
        "schema_version", "case_id", "publication_number", "application_number",
        "patent_title", "abstract", "ipc_classifications", "applicants", "applicant_type",
        "claims", "priority_dates", "filing_date", "publication_date",
        "prior_art_cutoff_date",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise M2Error("TaskInfoSchema fields do not exactly match schema_version 1")
    if value["schema_version"] != 1 or value["case_id"] != case_id:
        raise M2Error("TaskInfoSchema identity mismatch")
    publication = value["publication_number"]
    application = value["application_number"]
    if publication is not None and (
        not isinstance(publication, str)
        or _identifier_kind(publication) != "publication"
        or publication not in aliases
    ):
        raise M2Error("TaskInfoSchema publication_number is not a registered alias")
    if (
        not isinstance(application, str)
        or _identifier_kind(application) != "application"
        or application not in aliases
    ):
        raise M2Error("TaskInfoSchema application_number is not a registered alias")
    for field in ("patent_title", "abstract"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise M2Error(f"TaskInfoSchema {field} must be non-empty")
    _string_list(value["ipc_classifications"], "ipc_classifications")
    _string_list(value["applicants"], "applicants", allow_empty=False)
    if value["applicant_type"] not in APPLICANT_TYPES:
        raise M2Error("TaskInfoSchema applicant_type is invalid")

    claims = value["claims"]
    if not isinstance(claims, list) or not claims:
        raise M2Error("TaskInfoSchema claims must be non-empty")
    previous = 0
    normalized_fulltext = _normalized_text(selected_fulltext)
    for claim in claims:
        if not isinstance(claim, dict) or set(claim) != {"claim_number", "text"}:
            raise M2Error("each claim must contain only claim_number and text")
        number = claim["claim_number"]
        text = claim["text"]
        if not isinstance(number, int) or isinstance(number, bool) or number <= previous:
            raise M2Error("claim numbers must be unique and strictly increasing")
        if not isinstance(text, str) or not text.strip():
            raise M2Error("claim text must be non-empty")
        if _normalized_text(text) not in normalized_fulltext:
            raise _TaskInfoClaimContinuityError(number)
        previous = number

    priority_dates = _string_list(value["priority_dates"], "priority_dates")
    for priority in priority_dates:
        _date(priority, "priority_dates")
    filing_date = _date(value["filing_date"], "filing_date")
    _date(value["publication_date"], "publication_date", nullable=True)
    cutoff = min(priority_dates) if priority_dates else filing_date
    if value["prior_art_cutoff_date"] != cutoff:
        raise M2Error("prior_art_cutoff_date must equal earliest priority_date, otherwise filing_date")
    return json.loads(json.dumps(value, ensure_ascii=False))


def _task_info_repair_feedback(error: M2Error) -> dict[str, object] | None:
    if not isinstance(error, _TaskInfoClaimContinuityError):
        return None
    return {
        "error_code": "claim_text_not_continuous",
        "field": "claims[].text",
        "claim_number": error.claim_number,
        "instruction": (
            "Re-read the registered selected target_fulltext_path. Replace only claim "
            f"{error.claim_number} with one continuous passage copied from that normalized fulltext. Do not use PDF "
            "headers, footers, or parser noise. Return one corrected object only."
        ),
    }


def _read_agent_file(
    case_workspace: Path,
    context: Mapping[str, object],
    task_key: str,
    call_seq: int,
    relative_path: str,
) -> str:
    telemetry = context.get("_database") is not None
    if telemetry:
        _record_tool_start(
            context["_database"],
            context["case_id"],
            task_key,
            context["_attempt_id"],
            call_seq,
            "read_file",
            execution_profile=context["execution_profile"],
            args={"relative_path": relative_path},
        )
    try:
        path = secure_path(case_workspace, relative_path, must_exist=True)
        if not path.is_file():
            raise _AgentReadPathError(f"{task_key} read_file requires a regular file")
        text = path.read_text(encoding="utf-8")
    except Exception:
        if telemetry:
            _record_tool_end(
                context["_database"],
                context["case_id"],
                task_key,
                context["_attempt_id"],
                call_seq,
                {"status": "failed", "error": "read_failed"},
                error_class="artifact_read_failed",
            )
        raise
    if telemetry:
        sha256, size = sha256_file(path)
        _record_tool_end(
            context["_database"],
            context["case_id"],
            task_key,
            context["_attempt_id"],
            call_seq,
            {"status": "success"},
            artifact={"relative_path": relative_path, "sha256": sha256, "size_bytes": size},
        )
    return text


def _model_callbacks(context: Mapping[str, object], task_key: str, prompt_sha256: str) -> list:
    if context.get("_database") is None:
        return []
    bound_task_key = context.get("task_key")
    if isinstance(bound_task_key, str) and bound_task_key:
        task_key = bound_task_key
    from langchain_core.callbacks import BaseCallbackHandler
    capture_enabled = bool(
        context.get("_capture_model_io", _MODEL_IO_CAPTURE_ENABLED.get())
    )

    class Telemetry(BaseCallbackHandler):
        raise_error = True

        def __init__(self) -> None:
            self.call_seq = 0
            self.started = {}

        def on_chat_model_start(self, _serialized, _messages, *, run_id, **_kwargs):
            self.call_seq += 1
            self.started[run_id] = (
                self.call_seq,
                _record_model_start(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    self.call_seq,
                    context["_route_snapshot"],
                    prompt_sha256,
                    candidate_position=context["_candidate_position"],
                    route_step=context.get("_route_step"),
                ),
                {
                    "serialized": _serialized,
                    "messages": _messages,
                    "kwargs": _kwargs,
                },
            )

        def on_llm_end(self, _response, *, run_id, **_kwargs):
            call = self.started.pop(run_id, None)
            if call is not None:
                call_seq, started, request = call
                if capture_enabled:
                    _capture_model_call(
                        context,
                        task_key,
                        prompt_sha256,
                        call_seq,
                        request,
                        _response,
                        status="completed",
                    )
                _record_model_end(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    call_seq,
                    started,
                )

        def on_llm_error(self, error, *, run_id, **_kwargs):
            call = self.started.pop(run_id, None)
            if call is not None:
                call_seq, started, request = call
                error_class = technical_error_class(error) or "model_invocation_failed"
                if capture_enabled:
                    _capture_model_call(
                        context,
                        task_key,
                        prompt_sha256,
                        call_seq,
                        request,
                        None,
                        status="failed",
                        error_code=error_class,
                    )
                _record_model_end(
                    context["_database"],
                    context["case_id"],
                    task_key,
                    context["_attempt_id"],
                    call_seq,
                    started,
                    error_class=error_class,
                )

    return [Telemetry()]


def create_langchain_coordinator_agent(
    model: object, case_workspace: Path, prompt: str | None = None,
) -> Callable[[dict], object]:
    del case_workspace
    from langchain.agents import create_agent
    import langsmith as ls

    system_prompt = M54_COORDINATOR_PROMPT if prompt is None else prompt
    graph = create_agent(
        model=model,
        tools=[],
        system_prompt=system_prompt,
        response_format=ToolStrategy(CoordinatorInterruptSchema, handle_errors=False),
        checkpointer=False,
        store=None,
        name="coordinator",
    )

    def invoke(context: dict) -> object:
        technical_state = {
            field: context[field]
            for field in TECHNICAL_FIELDS
            if field in context
        }
        payload = {
            "case_id": context["case_id"],
            "technical_state": technical_state,
            "user_input": context.get("user_input"),
        }
        callbacks = _model_callbacks(
            context, M54_TASK_KEY, hashlib.sha256(system_prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            result = invoke_model(
                lambda: graph.invoke(
                    {"messages": [{"role": "user", "content": json.dumps(payload)}]},
                    {"callbacks": callbacks},
                )
            )
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("coordinator_output_invalid")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def create_langchain_task_info_builder(
    model: object, case_workspace: Path
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_call_seq = 0
    validation_seq = 0

    def read_file(relative_path: str) -> str:
        """Read one UTF-8 text artifact from this case workspace."""
        nonlocal tool_call_seq
        tool_call_seq += 1
        return _read_agent_file(
            case_workspace,
            active_context,
            "task-info",
            tool_call_seq,
            relative_path,
        )

    graph = create_agent(
        model=model,
        tools=[read_file],
        system_prompt=TASK_INFO_PROMPT,
        response_format=ToolStrategy(TaskInfoSchema, handle_errors=False),
        checkpointer=False,
        store=None,
        name="task-info",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context, tool_call_seq, validation_seq
        active_context = context
        tool_call_seq = 0
        validation_seq = 0
        message = {
            key: context[key]
            for key in (
                "case_id", "aliases", "target_fetch_result",
                "target_fulltext_path", "target_fulltext_sha256",
            )
        }
        callbacks = _model_callbacks(context, "task-info", TASK_INFO_PROMPT_HASH)
        with ls.tracing_context(enabled=False):
            for repair in range(2):
                payload = {
                    "messages": [{"role": "user", "content": json.dumps(message)}]
                }
                try:
                    result = invoke_model(
                        lambda: graph.invoke(payload, {"callbacks": callbacks})
                        if callbacks else graph.invoke(payload)
                    )
                except StructuredOutputValidationError as error:
                    source = error.source
                    while source is not None and not hasattr(source, "errors"):
                        source = source.__cause__
                    fields = sorted({
                        ".".join(map(str, item["loc"]))
                        for item in (
                            source.errors(
                                include_url=False,
                                include_context=False,
                                include_input=False,
                            )
                            if source is not None else []
                        )
                    }) or ["unknown"]
                    feedback = (
                        f"TaskInfoSchema validation failed for field(s): {', '.join(fields)}. "
                        "applicant_type must be one lowercase string exactly equal to one of: "
                        "university, research_institute, enterprise, individual, unknown. "
                        "Dates must be 8-digit YYYYMMDD strings; each claim must contain only "
                        "integer claim_number and string text. Return one corrected object only."
                    )
                    validation_seq += 1
                    raw = json.dumps(
                        error.ai_message.tool_calls,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode()
                    _register_json(
                        context["_database"],
                        case_workspace,
                        context["case_id"],
                        "task-info",
                        context["_attempt_id"],
                        context["_attempt_dir"],
                        f"validation_feedback_{validation_seq:03d}.json",
                        "validation_summary",
                        {
                            "schema_version": 1,
                            "status": "rejected",
                            "error_class": "task_info_schema_validation_failed",
                            "fields": fields,
                            "feedback": feedback,
                            "output_sha256": hashlib.sha256(raw).hexdigest(),
                        },
                    )
                    if repair:
                        raise _TaskInfoValidationError(
                            "TaskInfoSchema repair remained invalid"
                        ) from None
                    message["validation_feedback"] = feedback
                    continue
                if not isinstance(result, dict) or "structured_response" not in result:
                    raise M2Error("TaskInfo Agent returned no structured_response")
                feedback = (
                    context["_task_info_repair_feedback"](result["structured_response"])
                    if callable(context.get("_task_info_repair_feedback"))
                    else None
                )
                if feedback is None:
                    break
                validation_seq += 1
                raw = json.dumps(
                    result["structured_response"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode()
                _register_json(
                    context["_database"],
                    case_workspace,
                    context["case_id"],
                    "task-info",
                    context["_attempt_id"],
                    context["_attempt_dir"],
                    f"validation_feedback_{validation_seq:03d}.json",
                    "validation_summary",
                    {
                        "schema_version": 1,
                        "status": "rejected",
                        "error_class": "task_info_business_validation_failed",
                        "error_code": feedback["error_code"],
                        "field": feedback["field"],
                        "claim_number": feedback["claim_number"],
                        "feedback": feedback["instruction"],
                        "output_sha256": hashlib.sha256(raw).hexdigest(),
                    },
                )
                if repair:
                    raise _TaskInfoValidationError(
                        "TaskInfo business repair remained invalid"
                    ) from None
                message["validation_feedback"] = feedback
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("TaskInfo Agent returned no structured_response")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def _materialize_task_info(
    database: Path,
    case_workspace: Path,
    case_id: str,
    task_info_builder: Callable[[dict], object] | None,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    runtime_candidates: Sequence[RuntimeCandidate] | None = None,
) -> dict | None:
    target = _selected_target(database, case_workspace, case_id)
    if target is None:
        raise M2Error("selected target fulltext is required before TaskInfo")
    fetch_result, fulltext = target
    aliases = _aliases(database, case_id)
    existing = _selection_json(database, case_workspace, case_id, "task-info")
    if existing is not None:
        selection, value = existing
        validated = validate_task_info(case_id, aliases, value, fulltext)
        root = case_workspace / "task_info.json"
        if not root.is_file() or sha256_file(root)[0] != selection["artifact_sha256"]:
            raise M2Error("materialized task_info.json does not match selected TaskInfo")
        return validated
    if task_info_builder is None and runtime_candidates is None:
        return None
    context = {
        "case_id": case_id,
        "workspace": str(case_workspace),
        "aliases": sorted(aliases),
        "target_fetch_result": fetch_result,
        "target_fulltext_path": fetch_result["fulltext_path"],
        "target_fulltext_sha256": fetch_result["fulltext_sha256"],
        "execution_profile": execution_profile,
    }
    if task_info_builder is None:
        def repair_feedback(value: object) -> dict[str, object] | None:
            try:
                validate_task_info(case_id, aliases, value, fulltext)
            except M2Error as error:
                return _task_info_repair_feedback(error)
            return None

        context["_task_info_repair_feedback"] = repair_feedback
    value, attempt_id, attempt_dir = _invoke_candidate_model(
        database,
        case_workspace,
        case_id,
        "task-info",
        "coordinator",
        route_snapshot,
        TASK_INFO_PROMPT_HASH,
        context,
        fixed_invoke=task_info_builder,
        runtime_candidates=runtime_candidates,
        factory=create_langchain_task_info_builder,
    )
    try:
        validated = validate_task_info(case_id, aliases, value, fulltext)
        payload = (
            json.dumps(validated, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode()
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        root = case_workspace / "task_info.json"
        if root.exists() and sha256_file(root)[0] != expected_sha256:
            raise M2Error("immutable task_info.json already exists with different content")
        artifact = _register_json(
            database, case_workspace, case_id, "task-info", attempt_id,
            attempt_dir, "result.json", "task_info", validated,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "task-info", attempt_id, "failed",
            error_class="task_info_validation_failed",
        )
        raise
    terminate_attempt(database, case_id, "task-info", attempt_id, "completed")
    if not root.exists():
        temporary = case_workspace / ".task_info.json.tmp"
        shutil.copyfile(case_workspace / artifact["relative_path"], temporary)
        os.replace(temporary, root)
        os.chmod(root, 0o444)
    if sha256_file(root)[0] != artifact["sha256"]:
        raise M2Error("materialized task_info.json hash mismatch")
    select_attempt(
        database, case_workspace, case_id, "task-info", attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="coordinator", required_task_keys=["target-fetch"],
    )
    _update_case(database, case_id, "active", "task_info_ready")
    return validated


def _feature_prompt() -> str:
    installed = Path(__file__).with_name("prompts") / "feature.md"
    path = installed if installed.is_file() else Path(__file__).parents[2] / "agents" / "prompts" / "feature.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise M2Error(f"cannot load Feature prompt: {path}") from error


def _agent_prompt(filename: str, label: str) -> str:
    installed = Path(__file__).with_name("prompts") / filename
    path = installed if installed.is_file() else Path(__file__).parents[2] / "agents" / "prompts" / filename
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise M2Error(f"cannot load {label} prompt: {path}") from error


def _paper_prompt() -> str:
    return _agent_prompt("paper.md", "Paper")


def _pscreen_prompt() -> str:
    return _agent_prompt("pscreen.md", "PScreen")


def _judge_prompt() -> str:
    return _agent_prompt("judge.md", "Judge")


def _report_prompt() -> str:
    return _agent_prompt("report.md", "Report")


def create_langchain_feature_agent(model: object, case_workspace: Path) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_call_seq = 0

    def read_file(relative_path: str) -> str:
        """Read one UTF-8 text artifact from this case workspace."""
        nonlocal tool_call_seq
        tool_call_seq += 1
        return _read_agent_file(
            case_workspace, active_context, "feature", tool_call_seq, relative_path
        )

    graph = create_agent(
        model=model,
        tools=[read_file],
        system_prompt=_feature_prompt(),
        response_format=FeatureResultSchema,
        checkpointer=False,
        store=None,
        name="feature",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context, tool_call_seq
        active_context = context
        tool_call_seq = 0
        message = {
            key: context[key]
            for key in (
                "case_id", "task_info_path", "task_info_sha256",
                "target_fulltext_path", "target_fulltext_sha256",
            )
        }
        callbacks = _model_callbacks(
            context,
            "feature",
            hashlib.sha256(_feature_prompt().encode()).hexdigest(),
        )
        with ls.tracing_context(enabled=False):
            payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
            result = invoke_model(
                lambda: graph.invoke(payload, {"callbacks": callbacks})
                if callbacks else graph.invoke(payload)
            )
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("Feature Agent returned no structured_response")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def create_langchain_paper_agent(
    model: object, case_workspace: Path, prompt: str | None = None
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_lock = threading.Lock()

    def read_file(relative_path: str) -> str:
        """Read one exact selected artifact from the current paper context."""
        with tool_lock:
            return active_context["read_file"](relative_path)

    def search_papers(
        query: str | None = None,
        topic_high: list[str] | None = None,
        topic_middle: list[str] | None = None,
        topic_low: list[str] | None = None,
        title: list[str] | None = None,
        year: list[int] | None = None,
        sci_flag: bool | None = None,
        size: int = 20,
        offset: int = 0,
        author_terms: list[str] | None = None,
        org_terms: list[str] | None = None,
        force_citation_sort: bool = False,
        force_year_sort: bool = False,
    ) -> dict:
        """Run the free AMiner paper QA search tool."""
        with tool_lock:
            return active_context["paper_tool_functions"]["search_papers"](
                query, topic_high, topic_middle, topic_low, title, year, sci_flag,
                size, offset, author_terms, org_terms,
                force_citation_sort, force_year_sort,
            )

    def search_papers_pro(
        title: str | None = None,
        keyword: str | None = None,
        abstract: str | None = None,
        author: str | None = None,
        org: str | None = None,
        venue: str | None = None,
        order: str | None = None,
        page: int = 0,
        size: int = 10,
    ) -> dict:
        """Run the AMiner Pro metadata search tool."""
        with tool_lock:
            return active_context["paper_tool_functions"]["search_papers_pro"](
                title, keyword, abstract, author, org, venue, order, page, size
            )

    def search_papers_by_title(title: str, page: int = 1, size: int = 10) -> dict:
        """Run the AMiner title lookup tool for DOI supplementation."""
        with tool_lock:
            return active_context["paper_tool_functions"]["search_papers_by_title"](
                title, page, size
            )

    def get_paper_info(ids: list[str]) -> dict:
        """Run the AMiner lightweight paper-info tool."""
        with tool_lock:
            return active_context["paper_tool_functions"]["get_paper_info"](ids)

    system_prompt = _paper_prompt() if prompt is None else prompt
    graph = create_agent(
        model=model,
        tools=[
            read_file, search_papers, search_papers_pro,
            search_papers_by_title, get_paper_info,
        ],
        system_prompt=system_prompt,
        response_format=ToolStrategy(PaperAgentResultSchema, handle_errors=False),
        checkpointer=False,
        store=None,
        name="paper",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context
        active_context = context
        loop_context = context.get("paper_loop")
        message_fields = (
            "case_id", "paper_round_id", "paper_search_goal", "task_info_path",
            "task_info_sha256", "feature_path", "feature_sha256",
            "input_contract", "input_contract_sha256",
        )
        if isinstance(loop_context, Mapping):
            contract = dict(context["input_contract"])
            message = {
                key: context[key]
                for key in message_fields
                if key != "input_contract"
            }
            message["input_contract"] = contract
            message.update({
                "known_paper_ids_count": len(context["known_paper_ids"]),
                "known_paper_ids_sha256": _m411_ids_hash(context["known_paper_ids"]),
                "known_dois_count": len(context["known_dois"]),
                "known_dois_sha256": _m411_ids_hash(context["known_dois"], doi=True),
            })
            if "known_title_keys" in context:
                message.update({
                    "known_titles_count": len(context["known_title_keys"]),
                    "known_titles_sha256": _m412a_titles_hash(context["known_title_keys"]),
                })
        else:
            message = {key: context[key] for key in (
                *message_fields[:3], "task_info_path", "task_info_sha256",
                "feature_path", "feature_sha256", "known_paper_ids", "known_dois",
                "input_contract", "input_contract_sha256",
            )}
        message.update({
            key: context[key]
            for key in (
                "target_feature_ids", "base_selected_evidence_pointers",
                "previous_compare_pointers", "paper_loop",
            )
            if key in context
        })
        callbacks = _model_callbacks(
            context, "paper", hashlib.sha256(system_prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
            try:
                result = invoke_model(
                    lambda: graph.invoke(payload, {"callbacks": callbacks})
                    if callbacks else graph.invoke(payload)
                )
            except StructuredOutputValidationError as error:
                raise _PaperStructuredOutputValidationError(
                    "Paper structured output validation failed"
                ) from error
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error("Paper Agent returned no structured_response")
        if set(context.get("_paper_reads", ())) != set(context["_paper_required_paths"]):
            raise _M3RequiredArtifactReadError("Paper required artifact reads were incomplete")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def create_langchain_pscreen_agent(
    model: object, case_workspace: Path, prompt: str | None = None
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}

    def read_file(relative_path: str) -> str:
        """Read one exact selected artifact from the current PScreen context."""
        return active_context["read_file"](relative_path)

    system_prompt = _pscreen_prompt() if prompt is None else prompt
    graph = create_agent(
        model=model,
        tools=[read_file],
        system_prompt=system_prompt,
        response_format=ToolStrategy(PScreenAgentResultSchema, handle_errors=False),
        checkpointer=False,
        store=None,
        name="pscreen",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context
        active_context = context
        message_fields = (
            "case_id", "paper_round_id", "task_info_path", "task_info_sha256",
            "feature_path", "feature_sha256", "paper_result_path",
            "paper_result_sha256", "enriched_candidates_path",
            "enriched_candidates_sha256", "input_contract",
            "input_contract_sha256",
        )
        message = {key: context[key] for key in message_fields}
        callbacks = _model_callbacks(
            context, "pscreen", hashlib.sha256(system_prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            for repair in range(2):
                payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
                try:
                    result = invoke_model(
                        lambda: graph.invoke(payload, {"callbacks": callbacks})
                        if callbacks else graph.invoke(payload)
                    )
                except StructuredOutputValidationError:
                    value = None
                else:
                    value = (
                        result.get("structured_response")
                        if isinstance(result, Mapping) else None
                    )
                try:
                    if value is None:
                        raise M2Error("PScreen structured response is missing")
                    candidates = context.get("_pscreen_candidates")
                    feature_ids = context.get("_pscreen_feature_ids")
                    if isinstance(candidates, Sequence) and isinstance(feature_ids, Sequence):
                        value = {
                            "schema_version": 1,
                            "status": "completed",
                            **_pscreen_validate_agent_result(value, candidates, feature_ids),
                        }
                except M2Error:
                    if repair:
                        raise _PScreenStructuredOutputValidationError(
                            "PScreen structured output repair remained invalid"
                        ) from None
                    message["validation_feedback"] = {
                        "error_code": "pscreen_validation_failed",
                        "instruction": (
                            "Return one corrected PScreenAgentResultSchema. Cover every candidate "
                            "exactly once; reason_code must match [a-z][a-z0-9_]{0,63}; "
                            "need_fulltext must contain exactly every high_relevance item, with "
                            "the same DOI and matched features."
                        ),
                    }
                    continue
                break
        if set(context.get("_paper_reads", ())) != set(context["_paper_required_paths"]):
            raise _M3RequiredArtifactReadError("PScreen required artifact reads were incomplete")
        return value

    invoke._records_model_calls = True
    return invoke


def _m3_required_artifact_reads(
    role: str, context: Mapping[str, object],
) -> list[tuple[str, str, str]]:
    def pair(field_path: str, path: object, sha256: object) -> tuple[str, str, str]:
        if not isinstance(path, str) or not isinstance(sha256, str):
            raise M2Error(f"{role} required artifact input is invalid: {field_path}")
        return field_path, path, sha256

    if role == "search":
        reads = [
            pair("task_info_path", context["task_info_path"], context["task_info_sha256"]),
            pair("feature_path", context["feature_path"], context["feature_sha256"]),
        ]
        if "previous_compare_evidence" not in context and "previous_coverage_path" not in context:
            return reads
        evidence = context.get("previous_compare_evidence")
        if not isinstance(evidence, list):
            raise M2Error("search previous_compare_evidence is invalid")
        for index, item in enumerate(evidence):
            if not isinstance(item, Mapping):
                raise M2Error("search previous_compare_evidence is invalid")
            reads.append(pair(
                f"previous_compare_evidence[{index}].artifact_path",
                item.get("artifact_path"),
                item.get("artifact_sha256"),
            ))
        reads.append(pair(
            "previous_coverage_path",
            context.get("previous_coverage_path"),
            context.get("previous_coverage_sha256"),
        ))
        return reads
    if role == "screen":
        return [pair("search_path", context["search_path"], context["search_sha256"])]
    if role == "npl_fetch":
        return [
            pair("pscreen_path", context["pscreen_path"], context["pscreen_sha256"]),
            pair(
                "input_packet_path",
                context["input_packet_path"],
                context["input_packet_sha256"],
            ),
        ]
    if role == "fetch":
        return [pair("screen_path", context["screen_path"], context["screen_sha256"])]
    packet = context.get("packet")
    inputs = packet.get("inputs") if isinstance(packet, Mapping) else None
    if not isinstance(inputs, Mapping):
        raise M2Error("compare packet inputs are invalid")
    reads = []
    for key, value in inputs.items():
        if key == "previous_compares":
            if not isinstance(value, list):
                raise M2Error("compare previous_compares are invalid")
            for index, item in enumerate(value):
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise M2Error("compare previous_compares are invalid")
                reads.append(pair(f"packet.inputs.previous_compares[{index}][0]", *item))
            continue
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise M2Error(f"compare packet input is invalid: {key}")
        reads.append(pair(f"packet.inputs.{key}[0]", *value))
    return reads


def create_langchain_judge_agent(
    model: object, case_workspace: Path, prompt: str | None = None
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_lock = threading.Lock()
    system_prompt = _judge_prompt() if prompt is None else prompt

    def read_file(relative_path: str) -> str:
        """Read one Runner-approved Judge artifact."""
        with tool_lock:
            return active_context["read_file"](relative_path)

    def submit_judge(value: dict) -> dict:
        """Submit one structured Judge conclusion to the Runner."""
        with tool_lock:
            result = active_context["submit_judge"](value)
            if isinstance(result, dict) and result.get("status") == "submitted":
                active_context["_judge_submitted"] = True
            return result

    graph = create_agent(
        model=model,
        tools=[read_file, submit_judge],
        system_prompt=system_prompt,
        checkpointer=False,
        store=None,
        name="judge",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context
        active_context = context
        message = {
            "case_id": context["case_id"],
            "packet_path": context["packet_path"],
            "packet_sha256": context["packet_sha256"],
            "packet": context["packet"],
        }
        callbacks = _model_callbacks(
            context, "judge", hashlib.sha256(system_prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            result = invoke_model(
                lambda: graph.invoke(
                    {"messages": [{"role": "user", "content": json.dumps(message)}]},
                    {"callbacks": callbacks},
                )
            )
        if context.get("_judge_submitted") is not True:
            raise M2Error("Judge Agent returned without submit_judge")
        return True

    invoke._records_model_calls = True
    return invoke


def create_langchain_report_agent(
    model: object, case_workspace: Path, prompt: str | None = None
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    active_context: dict = {}
    tool_lock = threading.Lock()
    system_prompt = _report_prompt() if prompt is None else prompt

    def read_file(relative_path: str) -> str:
        """Read one Runner-approved Report artifact."""
        with tool_lock:
            return active_context["read_file"](relative_path)

    def submit_report(markdown: str) -> dict:
        """Submit the complete Markdown report exactly once."""
        with tool_lock:
            result = active_context["submit_report"](markdown)
            if isinstance(result, dict) and result.get("status") == "submitted":
                active_context["_report_submitted"] = True
            return result

    graph = create_agent(
        model=model,
        tools=[read_file, submit_report],
        system_prompt=system_prompt,
        checkpointer=False,
        store=None,
        name="report",
    )

    def invoke(context: dict) -> object:
        nonlocal active_context
        active_context = context
        message = {
            "case_id": context["case_id"],
            "packet_path": context["packet_path"],
            "packet_sha256": context["packet_sha256"],
            "packet": context["packet"],
        }
        callbacks = _model_callbacks(
            context, REPORT_TASK_KEY, hashlib.sha256(system_prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            result = invoke_model(
                lambda: graph.invoke(
                    {"messages": [{"role": "user", "content": json.dumps(message)}]},
                    {"callbacks": callbacks},
                )
            )
        if context.get("_report_submitted") is not True:
            messages = result.get("messages") if isinstance(result, Mapping) else None
            content = getattr(messages[-1], "content", None) if messages else None
            if isinstance(content, list):
                content = "\n".join(
                    item["text"] for item in content
                    if isinstance(item, Mapping)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                )
            if isinstance(content, str) and content.strip():
                submit_report(content)
        if context.get("_report_submitted") is not True:
            raise M2Error("report_agent_failed")
        return True

    invoke._records_model_calls = True
    return invoke


def create_langchain_m3_agent(
    role: str, model: object, case_workspace: Path, prompt: str
) -> Callable[[dict], object]:
    from langchain.agents import create_agent
    import langsmith as ls

    schemas = {
        "search": SearchAgentResultSchema,
        "screen": ScreenAgentResultSchema,
        "compare": CompareAgentResultSchema,
    }
    active_context: dict = {}
    tool_lock = threading.Lock()
    validation_seq = 0
    repairable_tool_error = False
    required_reads: dict[str, str] = {}
    registered_read_paths: dict[str, str] = {}
    successful_reads: dict[str, str] = {}

    def read_file(relative_path: str) -> str:
        """Read one Runner-approved UTF-8 artifact from the current case."""
        nonlocal repairable_tool_error
        with tool_lock:
            try:
                value = active_context["read_file"](relative_path)
            except (ArtifactError, _AgentReadPathError):
                repairable_tool_error = True
                raise
            if active_context.get("_database") is not None:
                expected_sha256 = required_reads.get(relative_path)
                registered_path = registered_read_paths.get(relative_path, relative_path)
                repairable_tool_error = False
                artifact = _registered_artifact(
                    active_context["_database"],
                    case_workspace,
                    active_context["case_id"],
                    registered_path,
                    expected_sha256,
                )
                if registered_path != relative_path:
                    sha256, _size_bytes = sha256_file(
                        secure_path(case_workspace, relative_path, must_exist=True)
                    )
                    if sha256 != expected_sha256:
                        raise M2Error(f"artifact selection hash mismatch: {relative_path}")
                    successful_reads[relative_path] = sha256
                else:
                    successful_reads[relative_path] = artifact["sha256"]
            return value

    def epo_search(query: str) -> dict:
        """Run one EPO CQL patent search; failures are returned as structured results."""
        with tool_lock:
            return active_context["epo_search"](query)

    def fetch_source(source: str, doc_id: str) -> dict:
        """Acquire one exact publication from one Runner-approved source."""
        with tool_lock:
            return active_context["fetch_source"](source, doc_id)

    def submit_fetch(receipt_id: str) -> dict:
        """Commit one Runner-validated acquisition receipt."""
        with tool_lock:
            result = active_context["submit_fetch"](receipt_id)
            if isinstance(result, dict) and result.get("status") == "submitted":
                active_context["_fetch_terminal"] = result
            return result

    def finish_fetch(status: str, reason_code: str) -> dict:
        """End Fetch without a usable receipt, preserving a safe reason code."""
        with tool_lock:
            result = active_context["finish_fetch"](status, reason_code)
            if isinstance(result, dict) and result.get("status") == "needs_input":
                active_context["_fetch_terminal"] = result
            return result

    tools = {
        "search": [read_file, epo_search],
        "screen": [read_file],
        "fetch": [read_file, fetch_source, submit_fetch, finish_fetch],
        "npl_fetch": [read_file, fetch_source, submit_fetch, finish_fetch],
        "compare": [read_file],
    }
    agent_options = {
        "model": model,
        "tools": tools[role],
        "system_prompt": prompt,
        "checkpointer": False,
        "store": None,
        "name": role,
    }
    agent_options["response_format"] = (
        None if role in {"fetch", "npl_fetch"}
        else ToolStrategy(schemas[role], handle_errors=False)
    )
    graph = create_agent(**agent_options)

    def invoke(context: dict) -> object:
        nonlocal active_context, validation_seq, repairable_tool_error, required_reads, registered_read_paths, successful_reads
        active_context = context
        validation_seq = 0
        required_entries = (
            _m3_required_artifact_reads(role, context)
            if context.get("_database") is not None else []
        )
        required_reads = {}
        for _field_path, relative_path, sha256 in required_entries:
            previous = required_reads.setdefault(relative_path, sha256)
            if previous != sha256:
                raise M2Error(f"{role} required artifact paths disagree on hash")
        registry_paths = context.get("_m3_read_artifact_paths", {})
        if not isinstance(registry_paths, Mapping):
            raise M2Error(f"{role} read artifact registry paths are invalid")
        registered_read_paths = {}
        for relative_path in required_reads:
            registered_path = registry_paths.get(relative_path, relative_path)
            if not isinstance(registered_path, str):
                raise M2Error(f"{role} read artifact registry path is invalid")
            registered_read_paths[relative_path] = registered_path
        successful_reads = {}

        def output_sha256(value: object) -> str:
            try:
                payload = json.dumps(
                    value,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            except Exception:
                payload = (
                    f"type:{type(value).__module__}.{type(value).__qualname__}"
                ).encode()
            return hashlib.sha256(payload).hexdigest()

        def reject_output(error_code: str, field_paths: list[str], value: object) -> dict:
            nonlocal validation_seq
            tool_error = error_code == "artifact_read_failed"
            feedback = {
                "role": role,
                "error_code": error_code,
                "field_paths": field_paths,
                "instruction": (
                    "Use only the exact relative paths supplied in the Runner input. "
                    "For Compare, copy them from packet.inputs."
                    if tool_error
                    else f"Return exactly one valid structured object for the {role} role, "
                    "with no prose or extra fields."
                ),
            }
            validation_seq += 1
            if context.get("_database") is not None:
                _register_json(
                    context["_database"],
                    case_workspace,
                    context["case_id"],
                    context["task_key"],
                    context["_attempt_id"],
                    context["_attempt_dir"],
                    f"validation_feedback_{validation_seq:03d}.json",
                    "validation_summary",
                    {
                        "schema_version": 1,
                        "status": "rejected",
                        "error_class": (
                            "m3_tool_input_failed"
                            if tool_error else "m3_schema_validation_failed"
                        ),
                        **feedback,
                        "output_sha256": (
                            hashlib.sha256(
                                b"tool:read_file:artifact_read_failed"
                            ).hexdigest()
                            if tool_error else output_sha256(value)
                        ),
                    },
                )
            return feedback

        def reject_required_reads(value: object) -> dict:
            nonlocal validation_seq
            missing = [
                (field_path, relative_path)
                for field_path, relative_path, _sha256 in required_entries
                if relative_path not in successful_reads
            ]
            field_paths = list(dict.fromkeys(field_path for field_path, _path in missing))
            missing_paths = list(dict.fromkeys(path for _field_path, path in missing))
            completed = {
                path: successful_reads[path]
                for path in required_reads if path in successful_reads
            }

            def set_sha256(paths: Mapping[str, str]) -> str:
                return hashlib.sha256(json.dumps(
                    sorted(paths.items()), separators=(",", ":")
                ).encode()).hexdigest()

            feedback = {
                "role": role,
                "error_code": "required_artifact_read_missing",
                "field_paths": field_paths,
                "missing_paths": missing_paths,
                "instruction": (
                    "First call read_file once for each missing exact relative path, then "
                    "return the original structured schema."
                ),
            }
            validation_seq += 1
            if context.get("_database") is not None:
                _register_json(
                    context["_database"],
                    case_workspace,
                    context["case_id"],
                    context["task_key"],
                    context["_attempt_id"],
                    context["_attempt_dir"],
                    f"validation_feedback_{validation_seq:03d}.json",
                    "validation_summary",
                    {
                        "schema_version": 1,
                        "status": "rejected",
                        "error_class": "m3_required_artifact_read_failed",
                        "role": role,
                        "error_code": feedback["error_code"],
                        "field_paths": field_paths,
                        "missing_count": len(missing_paths),
                        "required_read_count": len(required_reads),
                        "required_read_set_sha256": set_sha256(required_reads),
                        "completed_read_count": len(completed),
                        "completed_read_set_sha256": set_sha256(completed),
                        "output_sha256": output_sha256(value),
                    },
                )
            return feedback

        message_fields = {
            "search": (
                "case_id", "task_info_path", "task_info_sha256", "feature_path",
                "feature_sha256", "prior_art_cutoff_date",
            ),
            "screen": ("case_id", "search_path", "search_sha256", "candidate"),
            "fetch": (
                "case_id", "doc_id", "screen_path", "screen_sha256",
                "jurisdiction", "document_category", "document_format",
                "allowed_sources", "source_priority", "existing_receipts",
                "remaining_budget",
            ),
            "npl_fetch": (
                "case_id", "task_key", "doc_type", "doc_id", "external_doc_id",
                "source_round_id", "pscreen_path", "pscreen_sha256",
                "input_packet_path", "input_packet_sha256", "remaining_budget",
            ),
            "compare": ("case_id", "packet"),
        }[role]
        optional_fields = {
            "search": (
                "round_id", "search_goal", "source_round_id", "target_feature_ids",
                "known_doc_ids", "previous_compare_path", "previous_compare_sha256",
                *M4_3_FOLLOWUP_CONTEXT_FIELDS,
            ),
            "screen": ("round_id", "search_goal", "target_feature_ids", "known_doc_ids"),
            "npl_fetch": (
                "phase", "allowed_sources", "source_priority", "existing_receipts",
            ),
        }.get(role, ())
        message = {key: context[key] for key in message_fields}
        message.update({key: context[key] for key in optional_fields if key in context})
        callbacks = _model_callbacks(
            context, context["task_key"], hashlib.sha256(prompt.encode()).hexdigest()
        )
        with ls.tracing_context(enabled=False):
            if role in {"fetch", "npl_fetch"}:
                payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
                result = invoke_model(
                    lambda: graph.invoke(payload, {"callbacks": callbacks})
                    if callbacks else graph.invoke(payload)
                )
                fetch_state = context.get("_fetch_state")
                fatal_error = (
                    fetch_state.get("fatal_error")
                    if isinstance(fetch_state, dict)
                    else None
                )
                if isinstance(fatal_error, str):
                    raise _M3FetchTerminalError(fatal_error)
                if not isinstance(fetch_state, dict):
                    raise _M3FetchTerminalError("fetch_input_read_required")
                if role == "fetch" and not fetch_state.get("screen_read"):
                    raise _M3FetchTerminalError("screen_read_required")
                if role == "npl_fetch" and not {
                    "pscreen_read", "packet_read",
                } <= set(fetch_state.get("required_reads", ())):
                    raise _M3FetchTerminalError("npl_fetch_input_read_required")
                terminal = context.get("_fetch_terminal")
                if terminal is None:
                    raise _M3FetchTerminalError("fetch_terminal_missing")
                return terminal
            for repair in range(2):
                repairable_tool_error = False
                payload = {"messages": [{"role": "user", "content": json.dumps(message)}]}
                try:
                    result = invoke_model(
                        lambda: graph.invoke(payload, {"callbacks": callbacks})
                        if callbacks else graph.invoke(payload)
                    )
                except StructuredOutputValidationError as error:
                    source = error.source
                    while source is not None and not hasattr(source, "errors"):
                        source = source.__cause__
                    try:
                        details = source.errors(
                            include_url=False,
                            include_context=False,
                            include_input=False,
                        ) if source is not None else []
                    except Exception:
                        details = []
                    if not isinstance(details, list):
                        details = []
                    fields = sorted({
                        ".".join(parts)
                        for item in details
                        if isinstance(item, dict)
                        and isinstance(item.get("loc"), (list, tuple))
                        if (parts := [str(part) for part in item["loc"]])
                        and all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*|\d+", part) for part in parts)
                    }) or ["unknown"]
                    feedback = reject_output(
                        "structured_output_validation_failed",
                        fields,
                        error.ai_message.tool_calls,
                    )
                except ModelTechnicalError:
                    raise
                except Exception:
                    if not repairable_tool_error:
                        raise
                    feedback = reject_output(
                        "artifact_read_failed",
                        ["read_file.relative_path"],
                        None,
                    )
                else:
                    if isinstance(result, dict) and "structured_response" in result:
                        if not any(
                            relative_path not in successful_reads
                            for _field_path, relative_path, _sha256 in required_entries
                        ):
                            break
                        feedback = reject_required_reads(result["structured_response"])
                    else:
                        feedback = reject_output(
                            "structured_response_missing",
                            ["structured_response"],
                            result,
                        )
                if repair:
                    if feedback["error_code"] == "artifact_read_failed":
                        raise _M3ToolInputValidationError(
                            "M3 tool input repair remained invalid"
                        ) from None
                    if feedback["error_code"] == "required_artifact_read_missing":
                        raise _M3RequiredArtifactReadError(
                            "M3 required artifact read repair remained incomplete"
                        ) from None
                    raise _M3StructuredOutputValidationError(
                        "M3 structured output repair remained invalid"
                    ) from None
                message["validation_feedback"] = feedback
        if not isinstance(result, dict) or "structured_response" not in result:
            raise M2Error(f"{role} Agent returned no structured_response")
        return result["structured_response"]

    invoke._records_model_calls = True
    return invoke


def _validate_feature_result(
    case_id: str,
    value: object,
    task_info: TaskInfoSchema,
    target_fulltext_path: str,
    task_info_sha256: str,
) -> dict:
    required = {
        "schema_version", "case_id", "task_key", "selected_target_fulltext",
        "selected_task_info_file", "task_info_sha256", "features", "claim_relations",
    }
    if not isinstance(value, dict) or set(value) != required:
        raise M2Error("Feature result fields do not exactly match schema_version 1")
    if (
        value["schema_version"] != 1
        or value["case_id"] != case_id
        or value["task_key"] != "feature"
        or value["selected_target_fulltext"] != target_fulltext_path
        or value["selected_task_info_file"] != "task_info.json"
        or value["task_info_sha256"] != task_info_sha256
    ):
        raise M2Error("Feature result selected inputs do not match Runner inputs")
    features = value["features"]
    if not isinstance(features, list) or not features:
        raise M2Error("Feature result requires at least one feature")
    claim_numbers = {claim["claim_number"] for claim in task_info["claims"]}
    feature_ids = set()
    fields = {
        "feature_id", "feature_text", "source_claim", "source_claim_type",
        "source_claim_category",
    }
    for feature in features:
        if not isinstance(feature, dict) or set(feature) != fields:
            raise M2Error("Feature entries do not match the structured result contract")
        feature_id = feature["feature_id"]
        if not isinstance(feature_id, str) or not re.fullmatch(r"F[1-9]\d*", feature_id):
            raise M2Error("feature_id must use F<number>")
        if feature_id in feature_ids:
            raise M2Error("feature_id must be unique")
        feature_ids.add(feature_id)
        if not isinstance(feature["feature_text"], str) or not feature["feature_text"].strip():
            raise M2Error("feature_text must be non-empty")
        if feature["source_claim"] not in claim_numbers:
            raise M2Error("Feature source_claim is not present in TaskInfo")
        if feature["source_claim_type"] not in CLAIM_TYPES:
            raise M2Error("Feature source_claim_type is invalid")
        if (
            not isinstance(feature["source_claim_category"], str)
            or not feature["source_claim_category"].strip()
        ):
            raise M2Error("Feature source_claim_category must be non-empty")
    if not isinstance(value["claim_relations"], list):
        raise M2Error("Feature claim_relations must be an array")
    return json.loads(json.dumps(value, ensure_ascii=False))


def _run_feature(
    database: Path,
    case_workspace: Path,
    case_id: str,
    feature_agent: Callable[[dict], object] | None,
    route_snapshot: Mapping[str, object],
    execution_profile: str,
    runtime_candidates: Sequence[RuntimeCandidate] | None = None,
) -> dict | None:
    target = _selected_target(database, case_workspace, case_id)
    task_selection = _selection_json(database, case_workspace, case_id, "task-info")
    root = case_workspace / "task_info.json"
    if target is None or task_selection is None or not root.is_file():
        raise M2Error("selected target fulltext and valid task_info.json are required before Feature")
    fetch_result, fulltext = target
    task_selected, task_value = task_selection
    task_info = validate_task_info(case_id, _aliases(database, case_id), task_value, fulltext)
    root_sha256, _ = sha256_file(root)
    if root_sha256 != task_selected["artifact_sha256"]:
        raise M2Error("task_info.json hash does not match selected TaskInfo")
    existing = _selection_json(database, case_workspace, case_id, "feature")
    if existing is not None:
        _, result = existing
        _validate_feature_result(
            case_id, result, task_info, fetch_result["fulltext_path"], root_sha256
        )
        return result
    if feature_agent is None and runtime_candidates is None:
        return None
    prompt_sha256 = hashlib.sha256(_feature_prompt().encode()).hexdigest()
    feature_value, attempt_id, attempt_dir = _invoke_candidate_model(
        database,
        case_workspace,
        case_id,
        "feature",
        "feature",
        route_snapshot,
        prompt_sha256,
        {
            "case_id": case_id,
            "workspace": str(case_workspace),
            "prompt": _feature_prompt(),
            "task_info_path": "task_info.json",
            "task_info_sha256": root_sha256,
            "target_fulltext_path": fetch_result["fulltext_path"],
            "target_fulltext_sha256": fetch_result["fulltext_sha256"],
            "execution_profile": execution_profile,
        },
        fixed_invoke=feature_agent,
        runtime_candidates=runtime_candidates,
        factory=create_langchain_feature_agent,
    )
    try:
        validated = _validate_feature_result(
            case_id, feature_value, task_info,
            fetch_result["fulltext_path"], root_sha256,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "feature", attempt_id, "failed",
            error_class="feature_validation_failed",
        )
        raise
    try:
        artifact = _register_json(
            database, case_workspace, case_id, "feature", attempt_id,
            attempt_dir, "result.json", "feature_result", validated,
        )
    except Exception:
        terminate_attempt(
            database, case_id, "feature", attempt_id, "failed",
            error_class="feature_artifact_failed",
        )
        raise
    terminate_attempt(database, case_id, "feature", attempt_id, "completed")
    select_attempt(
        database, case_workspace, case_id, "feature", attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="feature", required_task_keys=["target-fetch", "task-info"],
    )
    _update_case(database, case_id, "active", "feature_selected")
    return validated


def _safe_error(value: object, default: str = "source_failed") -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", value) else default


def _compare_fetch_validation(
    doc_id: str,
    source: str,
    response: object,
    execution_profile: str,
) -> dict:
    if not isinstance(response, dict) or response.get("status") != "success":
        raise M2Error("compare_fetch_schema_invalid")
    if response.get("doc_id") != doc_id:
        raise M2Error("compare_fetch_identity_mismatch")
    if response.get("complete") is not True:
        raise M2Error("compare_fetch_incomplete")
    raw_fulltext = response.get("raw_fulltext")
    fulltext = response.get("fulltext")
    if (
        not isinstance(raw_fulltext, str) or not raw_fulltext.strip()
        or not isinstance(fulltext, str) or not fulltext.strip()
    ):
        raise M2Error("compare_fetch_fulltext_missing")
    if _normalized_text(doc_id).upper() not in _normalized_text(fulltext).upper():
        raise M2Error("compare_fetch_identity_mismatch")
    evidence_ref = response.get("evidence_ref")
    if not isinstance(evidence_ref, str) or not evidence_ref.strip():
        raise M2Error("compare_fetch_evidence_missing")
    _validate_evidence_profile(evidence_ref, execution_profile)

    sections = response.get("sections")
    if source in {"google_patents_html", "epo_fulltext"}:
        expected_format = "html" if source == "google_patents_html" else "epo"
        if response.get("source_format") != expected_format or not isinstance(sections, dict):
            raise M2Error("compare_fetch_schema_invalid")
        required_sections = (
            ("abstract", "description", "claims")
            if source == "google_patents_html" else ("description", "claims")
        )
        for name in required_sections:
            section = sections.get(name)
            if not isinstance(section, str) or not section.strip():
                raise M2Error("compare_fetch_incomplete")
            if _normalized_text(section) not in _normalized_text(fulltext):
                raise M2Error("compare_fetch_incomplete")
    elif response.get("source_format") != "pdf":
        raise M2Error("compare_fetch_schema_invalid")
    elif not isinstance(response.get("extracted_text"), str) or not response["extracted_text"].strip():
        raise M2Error("compare_fetch_incomplete")

    if source != "epo_fulltext":
        normalized = _normalized_text(fulltext).casefold()
        marker_groups = (
            ("abstract", "摘要"),
            ("description", "说明书"),
            ("claims", "权利要求"),
        )
        if any(
            not any(marker in normalized for marker in group)
            for group in marker_groups
        ):
            raise M2Error("compare_fetch_incomplete")
    return response


def _m3_inputs(database: Path, workspace: Path, case_id: str) -> dict:
    target = _selected_target(database, workspace, case_id)
    task = _selection_json(database, workspace, case_id, "task-info")
    feature = _selection_json(database, workspace, case_id, "feature")
    root = workspace / "task_info.json"
    if target is None or task is None or feature is None or not root.is_file():
        raise M2Error("selected TaskInfo and Feature are required before M3")
    fetch_result, fulltext = target
    task_selection, task_value = task
    feature_selection, feature_value = feature
    task_info = validate_task_info(case_id, _aliases(database, case_id), task_value, fulltext)
    task_sha, _ = sha256_file(root)
    if task_sha != task_selection["artifact_sha256"]:
        raise M2Error("task_info.json hash does not match selected TaskInfo")
    feature_value = _validate_feature_result(
        case_id, feature_value, task_info, fetch_result["fulltext_path"], task_sha
    )
    return {
        "task_info_path": "task_info.json", "task_info_sha256": task_sha,
        "_m3_read_artifact_paths": {"task_info.json": task_selection["artifact_path"]},
        "task_info": task_info,
        "feature_path": feature_selection["artifact_path"],
        "feature_sha256": feature_selection["artifact_sha256"],
        "feature": feature_value,
    }


def _compare_input_hashes(inputs: Mapping[str, object]) -> dict:
    return {
        key: [item[1] for item in value] if key == "previous_compares" else value[1]
        for key, value in inputs.items()
    }


def _m3_route(routes: Mapping[str, dict], role: str) -> dict:
    route = routes.get(role)
    _model, effort = M3_MODELS[role]
    if route is None or any(
        candidate["reasoning_effort_requested"] != effort
        for candidate in _route_candidates(route)
    ):
        raise M2Error(f"M3 route contract mismatch: {role}")
    return route


def _paper_route(routes: Mapping[str, dict], role: str) -> dict:
    route = routes.get(role)
    _model, effort = PAPER_MODELS[role]
    if route is None or any(
        candidate["reasoning_effort_requested"] != effort
        for candidate in _route_candidates(route)
    ):
        raise M2Error(f"M4.4 route contract mismatch: {role}")
    return route


def _judge_route(routes: Mapping[str, dict]) -> dict:
    route = routes.get("judge")
    _model, effort = JUDGE_MODELS["judge"]
    if route is None or any(
        candidate["reasoning_effort_requested"] != effort
        for candidate in _route_candidates(route)
    ):
        raise M2Error("M5.1 route contract mismatch: judge")
    return route


def _coordinator_route(routes: Mapping[str, dict]) -> dict:
    route = routes.get("coordinator")
    _model, effort = COORDINATOR_MODELS["coordinator"]
    if route is None or any(
        candidate["reasoning_effort_requested"] != effort
        for candidate in _route_candidates(route)
    ):
        raise M2Error("M5.4 route contract mismatch: coordinator")
    return route


def _report_route(routes: Mapping[str, dict]) -> dict:
    route = routes.get("report")
    _model, effort = REPORT_MODELS["report"]
    if route is None or any(
        candidate["reasoning_effort_requested"] != effort
        for candidate in _route_candidates(route)
    ):
        raise M2Error("M5.3 route contract mismatch: report")
    return route


def _m3_capacities() -> dict[str, threading.BoundedSemaphore]:
    # ponytail: per-run only; cross-case scheduling belongs to a later milestone.
    search = threading.BoundedSemaphore(3)
    screen = threading.BoundedSemaphore(3)
    return {
        "search": search,
        "paper": search,
        "screen": screen,
        "pscreen": screen,
        "fetch": threading.BoundedSemaphore(10),
        "compare": threading.BoundedSemaphore(10),
        "judge": threading.BoundedSemaphore(1),
        "report": threading.BoundedSemaphore(1),
    }


def _m3_prompt(role: str, source_contract: str) -> str:
    if role == "fetch":
        return M3_PROMPTS[role] + "\n\n" + M3_RUNTIME_PATH_OVERLAY[role]
    return (
        M3_PROMPTS[role]
        + "\n\nSOURCE PATENT CONTRACT:\n"
        + source_contract
        + "\n\n"
        + M3_RUNTIME_PATH_OVERLAY[role]
    )


def _m3_model(
    database: Path, workspace: Path, case_id: str, task_key: str, role: str,
    route: Mapping[str, object], profile: str, semaphore: threading.BoundedSemaphore,
    invoke: Callable[[dict, Callable[[dict], object]], object],
    fixed_agent: Callable[[dict], object] | None,
    runtime_candidates: Sequence[RuntimeCandidate] | None,
    prompt: str,
    attempt_context: Mapping[str, object] | None = None,
    *,
    sleeper: Callable[[float], object] | None = None,
) -> tuple[object, str, str]:
    fixed_invoke = (
        None if fixed_agent is None else lambda context: invoke(context, fixed_agent)
    )

    def factory(model: object, case_workspace: Path) -> Callable[[dict], object]:
        agent = create_langchain_m3_agent(role, model, case_workspace, prompt)

        def formal(context: dict) -> object:
            return invoke(context, agent)

        formal._records_model_calls = True
        return formal

    with semaphore:
        return _invoke_candidate_model(
            database, workspace, case_id, task_key, role, route,
            hashlib.sha256(prompt.encode()).hexdigest(),
            {
                "case_id": case_id,
                "task_key": task_key,
                "execution_profile": profile,
                **(dict(attempt_context) if attempt_context is not None else {}),
            },
            fixed_invoke=fixed_invoke, runtime_candidates=runtime_candidates,
            factory=factory, sleeper=sleeper,
        )


def _m4_4_model(
    database: Path, workspace: Path, case_id: str, task_key: str,
    route: Mapping[str, object], profile: str, semaphore: threading.BoundedSemaphore,
    invoke: Callable[[dict, Callable[[dict], object]], object],
    fixed_agent: Callable[[dict], object] | None,
    runtime_candidates: Sequence[RuntimeCandidate] | None,
    prompt: str,
    attempt_context: Mapping[str, object],
    role: str,
    agent_factory: Callable[[object, Path, str], Callable[[dict], object]],
    *,
    sleeper: Callable[[float], object] | None = None,
) -> tuple[object, str, str]:
    fixed_invoke = (
        None if fixed_agent is None else lambda context: invoke(context, fixed_agent)
    )

    def factory(model: object, case_workspace: Path) -> Callable[[dict], object]:
        agent = agent_factory(model, case_workspace, prompt)

        def formal(context: dict) -> object:
            return invoke(context, agent)

        formal._records_model_calls = True
        return formal

    with semaphore:
        return _invoke_candidate_model(
            database, workspace, case_id, task_key, role, route,
            hashlib.sha256(prompt.encode()).hexdigest(),
            {
                "case_id": case_id,
                "task_key": task_key,
                "execution_profile": profile,
                **dict(attempt_context),
            },
            fixed_invoke=fixed_invoke,
            runtime_candidates=runtime_candidates,
            factory=factory,
            sleeper=sleeper,
        )


def _paper_safe_id(value: object) -> str:
    if not isinstance(value, str):
        raise M2Error("paper external_doc_id must be a string")
    value = unicodedata.normalize("NFKC", value).strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
        raise M2Error("paper external_doc_id is not path-safe")
    if _looks_like_patent_id(value):
        raise M2Error("paper candidate is a patent and cannot enter the NPL boundary")
    return value


def _looks_like_patent_id(value: str) -> bool:
    return re.fullmatch(
        r"(?:CN|US|EP|WO|JP|KR|DE|FR|GB|CA|AU|IN|RU|TW|HK)\d{6,}(?:[A-Z]\d?)?",
        re.sub(r"[ ./_-]", "", value.upper()),
    ) is not None


def _paper_doi(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise M2Error("paper DOI must be a string or null")
    doi = value.strip().lower()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    doi = re.sub(r"^doi:", "", doi).strip()
    if not doi:
        return None
    if not re.fullmatch(r"10\.\d{4,9}/[^\s\"<>]+", doi):
        raise M2Error("paper DOI is invalid")
    return doi


def _paper_title_key(value: str) -> str:
    return re.sub(r"[^\w]+", "", unicodedata.normalize("NFKC", value).casefold())


def _paper_candidate_from_value(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise M2Error("Paper candidate must be an object")
    aliases = {
        "external_doc_id": "paper_id", "id": "paper_id", "_id": "paper_id",
        "title_zh": "title", "abstract": "abstract_slice",
    }
    normalized = dict(value)
    for source, target in aliases.items():
        if target not in normalized and source in normalized:
            normalized[target] = normalized[source]
        normalized.pop(source, None)
    allowed = {
        "paper_id", "doi", "title", "year", "venue", "authors", "abstract_slice",
    }
    if set(normalized) - allowed:
        raise M2Error("Paper candidate contains unsupported fields")
    paper_id = _paper_safe_id(normalized.get("paper_id"))
    title = normalized.get("title")
    if not isinstance(title, str) or not title.strip():
        raise M2Error("paper title must be non-empty")
    year = normalized.get("year")
    if isinstance(year, str) and year.isdigit():
        year = int(year)
    if year is not None and (not isinstance(year, int) or isinstance(year, bool) or not 1800 <= year <= 2200):
        raise M2Error("paper year is invalid")
    venue = normalized.get("venue")
    if venue is not None and (not isinstance(venue, str) or not venue.strip()):
        raise M2Error("paper venue must be a non-empty string or null")
    authors = normalized.get("authors", [])
    if not isinstance(authors, list) or any(not isinstance(item, str) or not item.strip() for item in authors):
        raise M2Error("paper authors must be a string array")
    abstract_slice = normalized.get("abstract_slice")
    if abstract_slice is not None and not isinstance(abstract_slice, str):
        raise M2Error("paper abstract_slice must be a string or null")
    if isinstance(abstract_slice, str):
        abstract_slice = abstract_slice.strip()[:2000]
    return {
        "paper_id": paper_id,
        "external_doc_id": paper_id,
        "npl_id": f"NPL:{paper_id}",
        "doi": _paper_doi(normalized.get("doi")),
        "title": unicodedata.normalize("NFKC", title).strip(),
        "year": year,
        "venue": None if venue is None else unicodedata.normalize("NFKC", venue).strip(),
        "authors": list(dict.fromkeys(authors)),
        "abstract_slice": abstract_slice or None,
    }


def _paper_candidate_records(value: object, *, depth: int = 0) -> list[dict]:
    if depth > 4:
        return []
    if isinstance(value, list):
        records = []
        for item in value:
            records.extend(_paper_candidate_records(item, depth=depth + 1))
        return records
    if not isinstance(value, Mapping):
        return []
    has_identity = any(key in value for key in ("paper_id", "external_doc_id", "id", "_id"))
    has_title = any(key in value for key in ("title", "title_zh"))
    if has_identity and has_title:
        return [dict(value)]
    records = []
    for key in ("results", "papers", "data", "items", "records", "list"):
        if key in value:
            records.extend(_paper_candidate_records(value[key], depth=depth + 1))
    return records


def _paper_source_identity(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise M2Error("AMiner candidate record is invalid")
    paper_id = next(
        (value.get(field) for field in ("paper_id", "external_doc_id", "id", "_id")
         if value.get(field) is not None),
        None,
    )
    title = next(
        (value.get(field) for field in ("title", "title_zh")
         if value.get(field) is not None),
        None,
    )
    if not isinstance(title, str) or not title.strip():
        raise M2Error("AMiner candidate record title is missing")
    normalized_title = unicodedata.normalize("NFKC", title).strip()
    return {
        "paper_id": _paper_safe_id(paper_id),
        "doi": _paper_doi(value.get("doi", value.get("DOI"))),
        "title_key": _paper_title_key(normalized_title),
    }


def _paper_bind_candidates(
    candidates: Sequence[dict], raw_records: Sequence[object],
) -> None:
    source_records = [_paper_source_identity(item) for item in raw_records]
    for candidate in candidates:
        if not any(
            source["paper_id"] == candidate["paper_id"]
            and source["doi"] == candidate["doi"]
            and source["title_key"] == _paper_title_key(candidate["title"])
            for source in source_records
        ):
            raise M2Error(
                "Paper candidate DOI/title is not bound to the same AMiner record"
            )


def _paper_tool_summary(raw: object, candidates: Sequence[object]) -> tuple[bool, str | None]:
    if not isinstance(raw, Mapping):
        return False, "paper_tool_failed"
    if raw.get("error") or raw.get("error_class") or raw.get("isError") is True:
        return False, _safe_error(raw.get("error_class"), "paper_tool_failed")
    if raw.get("status") == "failed":
        return False, "paper_tool_failed"
    return True, None


def _paper_tools(
    database: Path,
    case_id: str,
    task_key: str,
    profile: str,
    context: Mapping[str, object],
) -> tuple[dict[str, Callable], dict]:
    adapters = context.get("paper_tools")
    adapters = adapters if isinstance(adapters, Mapping) else {}
    calls = {"count": 0, "successful": 0, "candidate_records": [], "tool_counts": {}}
    tool_groups = {
        "discovery": ({"search_papers", "search_papers_pro"}, 6),
        "metadata": ({"search_papers_by_title", "get_paper_info"}, 2),
    }

    def call(name: str, params: dict) -> dict:
        calls["count"] += 1
        calls["tool_counts"][name] = calls["tool_counts"].get(name, 0) + 1
        call_seq = context["_paper_tool_seq"]()
        safe_args = {}
        for field in ("query", "title"):
            if isinstance(params.get(field), str):
                safe_args[f"{field}_sha256"] = hashlib.sha256(params[field].encode()).hexdigest()
        if isinstance(params.get("ids"), list):
            ids = [item for item in params["ids"] if isinstance(item, str)]
            safe_args.update(
                paper_id_count=len(ids),
                paper_ids_sha256=hashlib.sha256(
                    json.dumps(ids, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            )
        _record_tool_start(
            database, case_id, task_key, context["_attempt_id"], call_seq,
            name, execution_profile=profile, args=safe_args,
        )
        exhausted = next((
            group for group, (names, limit) in tool_groups.items()
            if name in names
            and sum(calls["tool_counts"].get(tool, 0) for tool in names) > limit
        ), None)
        adapter = adapters.get(name)
        if exhausted is not None:
            raw = {
                "status": "failed",
                "error_class": "paper_tool_budget_exhausted",
                "instruction": (
                    "Call no more tools; return PaperAgentResultSchema now using candidates "
                    "already observed, or an empty list."
                ),
            }
            error_class = "paper_tool_budget_exhausted"
        elif not callable(adapter):
            raw = {"error_class": "paper_mcp_unavailable"}
            error_class = "paper_mcp_unavailable"
        else:
            try:
                raw = adapter(params)
            except Exception:
                raw = {"error_class": "paper_mcp_unavailable"}
            extracted = _paper_candidate_records(raw)
            ok, error_class = _paper_tool_summary(raw, extracted)
            if ok:
                calls["successful"] += 1
                calls["candidate_records"].extend(extracted)
        extracted = _paper_candidate_records(raw)
        _record_tool_end(
            database, case_id, task_key, context["_attempt_id"], call_seq,
            {"status": "success" if error_class is None else "failed"},
            error_class=error_class,
            result_summary={
                "status": "success" if error_class is None else "failed",
                "candidate_count": len(extracted),
                **({"error_class": error_class} if error_class else {}),
            },
        )
        return dict(raw) if isinstance(raw, Mapping) else {"error_class": "paper_tool_failed"}

    def search_papers(
        query: str | None = None,
        topic_high: list[str] | None = None,
        topic_middle: list[str] | None = None,
        topic_low: list[str] | None = None,
        title: list[str] | None = None,
        year: list[int] | None = None,
        sci_flag: bool | None = None,
        size: int = 20,
        offset: int = 0,
        author_terms: list[str] | None = None,
        org_terms: list[str] | None = None,
        force_citation_sort: bool = False,
        force_year_sort: bool = False,
    ) -> dict:
        return call("search_papers", {
            key: value for key, value in {
                "query": query, "topic_high": topic_high, "topic_middle": topic_middle,
                "topic_low": topic_low, "title": title, "year": year,
                "sci_flag": sci_flag, "size": size, "offset": offset,
                "author_terms": author_terms, "org_terms": org_terms,
                "force_citation_sort": force_citation_sort,
                "force_year_sort": force_year_sort,
            }.items() if value is not None
        })

    def search_papers_pro(
        title: str | None = None,
        keyword: str | None = None,
        abstract: str | None = None,
        author: str | None = None,
        org: str | None = None,
        venue: str | None = None,
        order: str | None = None,
        page: int = 0,
        size: int = 10,
    ) -> dict:
        return call("search_papers_pro", {
            key: value for key, value in {
                "title": title, "keyword": keyword, "abstract": abstract,
                "author": author, "org": org, "venue": venue, "order": order,
                "page": page, "size": size,
            }.items() if value is not None
        })

    def search_papers_by_title(title: str, page: int = 1, size: int = 10) -> dict:
        return call("search_papers_by_title", {
            "title": title, "page": page, "size": size,
        })

    def get_paper_info(ids: list[str]) -> dict:
        return call("get_paper_info", {"ids": ids})

    return {
        "search_papers": search_papers,
        "search_papers_pro": search_papers_pro,
        "search_papers_by_title": search_papers_by_title,
        "get_paper_info": get_paper_info,
    }, calls


def _paper_pointer(value: object, field: str) -> dict:
    if not isinstance(value, Mapping) or set(value) != {"artifact_path", "artifact_sha256"}:
        raise M2Error(f"{field} must contain artifact_path and artifact_sha256")
    path = value["artifact_path"]
    sha256 = value["artifact_sha256"]
    if not isinstance(path, str) or not isinstance(sha256, str):
        raise M2Error(f"{field} pointer is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise M2Error(f"{field} pointer hash is invalid")
    return {"artifact_path": path, "artifact_sha256": sha256}


def _m411_pointer(
    database: Path,
    workspace: Path,
    case_id: str,
    value: object,
    field: str,
) -> dict:
    required = {"task_key", "attempt_id", "artifact_path", "artifact_sha256"}
    if not isinstance(value, Mapping) or set(value) != required:
        raise M2Error(f"{field} pointer is invalid")
    task_key = value["task_key"]
    attempt_id = value["attempt_id"]
    if (
        not isinstance(task_key, str) or not task_key
        or not isinstance(attempt_id, str) or not attempt_id
    ):
        raise M2Error(f"{field} pointer identity is invalid")
    pointer = _paper_pointer(
        {"artifact_path": value["artifact_path"], "artifact_sha256": value["artifact_sha256"]},
        field,
    )
    artifact = _registered_artifact(
        database, workspace, case_id,
        pointer["artifact_path"], pointer["artifact_sha256"],
    )
    if artifact["task_key"] != task_key or artifact["attempt_id"] != attempt_id:
        raise M2Error(f"{field} pointer is bound to another task attempt")
    return {"task_key": task_key, "attempt_id": attempt_id, **pointer}


def _m411_loop_contract(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    feature_ids: Sequence[str],
    value: object,
    aggregate_namespace: str = "m4-10",
) -> dict:
    if paper_round_id != "paper_round_002" or not isinstance(value, Mapping):
        raise M2Error("M4.11 requires a paper_round_002 loop contract")
    required = {
        "source_round_id", "selected_paper", "selected_pscreen",
        "selected_round_aggregate", "previous_a_result_files",
        "covered_feature_ids", "gap_feature_ids",
    }
    if set(value) != required or value["source_round_id"] != "paper_round_001":
        raise M2Error("M4.11 loop source contract is invalid")
    covered = value["covered_feature_ids"]
    gaps = value["gap_feature_ids"]
    if (
        not isinstance(covered, list) or not isinstance(gaps, list)
        or len(covered) != len(set(covered))
        or len(gaps) != len(set(gaps))
        or any(item not in feature_ids for item in [*covered, *gaps])
        or set(covered) & set(gaps)
        or set(covered) | set(gaps) != set(feature_ids)
        or not gaps
    ):
        raise M2Error("M4.11 loop feature coverage is invalid")
    selected = {
        name: _m411_pointer(database, workspace, case_id, value[name], name)
        for name in ("selected_paper", "selected_pscreen", "selected_round_aggregate")
    }
    expected_tasks = {
        "selected_paper": "paper:paper_round_001",
        "selected_pscreen": "pscreen:paper_round_001",
        "selected_round_aggregate": f"paper-round:{aggregate_namespace}:paper_round_001",
    }
    invalid_aggregate = selected["selected_round_aggregate"]["task_key"] != expected_tasks[
        "selected_round_aggregate"
    ]
    if aggregate_namespace == M412B1_NAMESPACE and invalid_aggregate:
        invalid_aggregate = selected["selected_round_aggregate"]["task_key"] not in {
            "paper-round:m4-10:paper_round_001",
            f"paper-round:{M412B1_NAMESPACE}:paper_round_001",
        }
    if (
        any(
            selected[name]["task_key"] != task
            for name, task in expected_tasks.items()
            if name != "selected_round_aggregate"
        )
        or invalid_aggregate
    ):
        raise M2Error("M4.11 loop round pointers are invalid")
    previous = value["previous_a_result_files"]
    if not isinstance(previous, list) or not previous:
        raise M2Error("M4.11 loop Compare pointers are missing")
    previous = [
        _m411_pointer(database, workspace, case_id, item, "previous_a_result_files")
        for item in previous
    ]
    if any(
        not item["task_key"].startswith("compare_NPL:paper_round_001:")
        for item in previous
    ):
        raise M2Error("M4.11 loop Compare pointer source round is invalid")
    return {
        "source_round_id": "paper_round_001",
        **selected,
        "previous_a_result_files": previous,
        "covered_feature_ids": list(covered),
        "gap_feature_ids": list(gaps),
    }


def _m412a_titles_hash(values: Sequence[str]) -> str:
    normalized = sorted({
        _paper_title_key(value)
        for value in values
        if isinstance(value, str) and _paper_title_key(value)
    })
    return hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _m412a_loop_contract(
    database: Path,
    workspace: Path,
    case_id: str,
    feature_ids: Sequence[str],
    value: object,
    aggregate_namespace: str = "m4-10",
) -> dict:
    if not isinstance(value, Mapping):
        raise M2Error("M4.12a round3 loop contract is missing")
    required = {
        "source_round_id", "selected_rounds", "previous_a_result_files",
        "covered_feature_ids", "gap_feature_ids", "known_titles",
    }
    if set(value) != required or value["source_round_id"] != "paper_round_002":
        raise M2Error("M4.12a round3 loop source contract is invalid")
    selected_rounds = value["selected_rounds"]
    if not isinstance(selected_rounds, list) or len(selected_rounds) != 2:
        raise M2Error("M4.12a historical round pointers are invalid")
    normalized_rounds = []
    previous = []
    for expected_round, item in zip(("paper_round_001", "paper_round_002"), selected_rounds):
        fields = {
            "round_id", "selected_paper", "selected_pscreen",
            "selected_round_aggregate", "selected_compare_evidence",
            "covered_feature_ids", "gap_feature_ids", "round_barrier",
        }
        if not isinstance(item, Mapping) or set(item) != fields or item["round_id"] != expected_round:
            raise M2Error("M4.12a historical round contract is invalid")
        if item["round_barrier"] != "closed":
            raise M2Error("M4.12a historical round is not closed")
        pointers = {
            name: _m411_pointer(database, workspace, case_id, item[name], name)
            for name in ("selected_paper", "selected_pscreen", "selected_round_aggregate")
        }
        expected_tasks = {
            "selected_paper": f"paper:{expected_round}",
            "selected_pscreen": f"pscreen:{expected_round}",
            "selected_round_aggregate": f"paper-round:{aggregate_namespace}:{expected_round}",
        }
        invalid_aggregate = pointers["selected_round_aggregate"]["task_key"] != expected_tasks[
            "selected_round_aggregate"
        ]
        if aggregate_namespace == M412B1_NAMESPACE and invalid_aggregate:
            invalid_aggregate = pointers["selected_round_aggregate"]["task_key"] not in {
                f"paper-round:m4-10:{expected_round}",
                f"paper-round:{M412B1_NAMESPACE}:{expected_round}",
            }
        if (
            any(
                pointers[name]["task_key"] != task
                for name, task in expected_tasks.items()
                if name != "selected_round_aggregate"
            )
            or invalid_aggregate
        ):
            raise M2Error("M4.12a historical round pointer task is invalid")
        covered = item["covered_feature_ids"]
        gaps = item["gap_feature_ids"]
        if (
            not isinstance(covered, list) or not isinstance(gaps, list)
            or len(covered) != len(set(covered)) or len(gaps) != len(set(gaps))
            or any(feature not in feature_ids for feature in [*covered, *gaps])
            or set(covered) & set(gaps)
            or set(covered) | set(gaps) != set(feature_ids)
        ):
            raise M2Error("M4.12a historical round coverage is invalid")
        evidence = item["selected_compare_evidence"]
        if not isinstance(evidence, list) or not evidence:
            raise M2Error("M4.12a historical Compare pointers are missing")
        normalized_evidence = [
            _m411_pointer(database, workspace, case_id, pointer, "selected_compare_evidence")
            for pointer in evidence
        ]
        if any(
            not pointer["task_key"].startswith(f"compare_NPL:{expected_round}:")
            for pointer in normalized_evidence
        ):
            raise M2Error("M4.12a historical Compare pointer source is invalid")
        normalized = {
            "round_id": expected_round,
            **pointers,
            "selected_compare_evidence": normalized_evidence,
            "covered_feature_ids": list(covered),
            "gap_feature_ids": list(gaps),
            "round_barrier": "closed",
        }
        normalized_rounds.append(normalized)
        previous.extend(normalized_evidence)
    if value["previous_a_result_files"] != previous:
        raise M2Error("M4.12a previous Compare pointers are invalid")
    covered = value["covered_feature_ids"]
    gaps = value["gap_feature_ids"]
    if (
        not isinstance(covered, list) or not isinstance(gaps, list)
        or len(covered) != len(set(covered)) or len(gaps) != len(set(gaps))
        or any(feature not in feature_ids for feature in [*covered, *gaps])
        or set(covered) & set(gaps)
        or set(covered) | set(gaps) != set(feature_ids)
        or not gaps
    ):
        raise M2Error("M4.12a round3 loop coverage is invalid")
    titles = value["known_titles"]
    if (
        not isinstance(titles, Mapping) or set(titles) != {"count", "sha256"}
        or not isinstance(titles["count"], int) or isinstance(titles["count"], bool)
        or titles["count"] < 0 or not isinstance(titles["sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", titles["sha256"]) is None
    ):
        raise M2Error("M4.12a known title summary is invalid")
    return {
        "source_round_id": "paper_round_002",
        "selected_rounds": normalized_rounds,
        "previous_a_result_files": previous,
        "covered_feature_ids": list(covered),
        "gap_feature_ids": list(gaps),
        "known_titles": {"count": titles["count"], "sha256": titles["sha256"]},
    }


def _paper_contract_sha256(value: Mapping[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _m411_ids_hash(values: Sequence[str], *, doi: bool = False) -> str:
    """Hash only the normalized identity set used by the case loop barrier."""
    normalized = []
    for value in values:
        item = _paper_doi(value) if doi else _paper_safe_id(value).casefold()
        if item is not None:
            normalized.append(item)
    return hashlib.sha256(
        json.dumps(sorted(set(normalized)), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _paper_input_contract(context: Mapping[str, object]) -> dict:
    selected_paths = context["_paper_read_artifact_paths"]
    gap = None
    if context["paper_search_goal"] == "gap_search":
        gap = {
            "target_feature_ids": sorted(context["target_feature_ids"]),
            "base_selected_evidence_pointers": context[
                "base_selected_evidence_pointers"
            ],
            "previous_compare_pointers": context["previous_compare_pointers"],
        }
    known_paper_ids = sorted(context["known_paper_ids"], key=str.casefold)
    known_dois = sorted(context["known_dois"])
    if isinstance(context.get("paper_loop"), Mapping):
        known_paper_ids = {
            "count": len(context["known_paper_ids"]),
            "sha256": _m411_ids_hash(context["known_paper_ids"]),
        }
        known_dois = {
            "count": len(context["known_dois"]),
            "sha256": _m411_ids_hash(context["known_dois"], doi=True),
        }
    contract = {
        "schema_version": 1,
        "case_id": context["case_id"],
        "selected_task_info": {
            "artifact_path": selected_paths[context["task_info_path"]],
            "artifact_sha256": context["task_info_sha256"],
        },
        "selected_feature": {
            "artifact_path": selected_paths[context["feature_path"]],
            "artifact_sha256": context["feature_sha256"],
        },
        "paper_round_id": context["paper_round_id"],
        "paper_search_goal": context["paper_search_goal"],
        "known_paper_ids": known_paper_ids,
        "known_dois": known_dois,
        "gap": gap,
    }
    if "paper_loop" in context:
        contract["paper_loop"] = context["paper_loop"]
    if isinstance(context.get("paper_loop"), Mapping) and "known_title_keys" in context:
        title_keys = context["known_title_keys"]
        contract["known_titles"] = {
            "count": len(set(title_keys)),
            "sha256": _m412a_titles_hash(title_keys),
        }
    return contract


def _paper_assert_contract(
    value: Mapping[str, object], expected: Mapping[str, object], field: str,
) -> None:
    if (
        value.get("input_contract") != expected.get("input_contract")
        or value.get("input_contract_sha256") != expected.get("input_contract_sha256")
        or not isinstance(value.get("input_contract"), Mapping)
        or _paper_contract_sha256(value["input_contract"]) != value.get("input_contract_sha256")
    ):
        raise M2Error(f"{field} input contract does not match current Runner inputs")


def _pscreen_input_contract(
    paper_inputs: Mapping[str, object],
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
) -> dict:
    contract = json.loads(json.dumps(paper_inputs["input_contract"]))
    contract.update({
        "paper_selection": {
            "task_key": paper_result["task_key"],
            "attempt_id": paper_selection["attempt_id"],
            "artifact_path": paper_selection["artifact_path"],
            "artifact_sha256": paper_selection["artifact_sha256"],
        },
        "paper_result": {
            "artifact_path": paper_selection["artifact_path"],
            "artifact_sha256": paper_selection["artifact_sha256"],
        },
        "enriched_candidates": {
            "artifact_path": paper_result["enriched_candidates_path"],
            "artifact_sha256": paper_result["enriched_candidates_sha256"],
        },
    })
    return contract


def _paper_inputs(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str] | Mapping[str, object],
    known_dois: Sequence[str] | Mapping[str, object],
    gap_context: Mapping[str, object] | None,
    paper_loop_context: Mapping[str, object] | None = None,
    known_title_keys: Sequence[str] | None = None,
) -> dict:
    if not re.fullmatch(r"paper_round_[0-9]{3}", paper_round_id):
        raise M2Error("paper_round_id must use paper_round_NNN")
    if paper_search_goal not in {"novelty_search", "gap_search"}:
        raise M2Error("paper_search_goal is invalid")
    base = _m3_inputs(database, workspace, case_id)
    if paper_round_id == "paper_round_003" and known_title_keys is None:
        known_title_keys = [
            _paper_title_key(item["title"])
            for item in _paper_prior_candidates(
                database, workspace, case_id, "paper:paper_round_003"
            )
        ]
    def identity_summary(value: object, field: str) -> dict | None:
        if not isinstance(value, Mapping):
            return None
        if (
            set(value) != {"count", "sha256"}
            or not isinstance(value["count"], int)
            or isinstance(value["count"], bool)
            or value["count"] < 0
            or not isinstance(value["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None
        ):
            raise M2Error(f"{field} identity summary is invalid")
        return {"count": value["count"], "sha256": value["sha256"]}

    paper_summary = identity_summary(known_paper_ids, "known_paper_ids")
    doi_summary = identity_summary(known_dois, "known_dois")
    if (paper_summary is not None or doi_summary is not None) and not isinstance(
        paper_loop_context, Mapping
    ):
        raise M2Error("identity summaries require a paper loop contract")
    if (paper_summary is None) != (doi_summary is None):
        raise M2Error("known identity summaries must be paired")
    paper_ids = [] if paper_summary is not None else [
        _paper_safe_id(value) for value in known_paper_ids
    ]
    if len(paper_ids) != len(set(paper_ids)):
        raise M2Error("known_paper_ids must not contain duplicates")
    dois = []
    if doi_summary is None:
        for value in known_dois:
            normalized = _paper_doi(value)
            if normalized is None:
                raise M2Error("known_dois must contain non-empty DOIs")
            dois.append(normalized)
    if len(dois) != len(set(dois)):
        raise M2Error("known_dois must not contain duplicates")
    feature_ids = [item["feature_id"] for item in base["feature"]["features"]]
    context = {
        "case_id": case_id,
        "paper_round_id": paper_round_id,
        "paper_search_goal": paper_search_goal,
        "task_info_path": base["task_info_path"],
        "task_info_sha256": base["task_info_sha256"],
        "feature_path": base["feature_path"],
        "feature_sha256": base["feature_sha256"],
        "feature": base["feature"],
        "known_paper_ids": paper_ids,
        "known_dois": dois,
        "feature_ids": feature_ids,
        "_paper_read_artifact_paths": {
            **base["_m3_read_artifact_paths"],
            base["feature_path"]: base["feature_path"],
        },
        "_paper_read_hashes": {
            base["task_info_path"]: base["task_info_sha256"],
            base["feature_path"]: base["feature_sha256"],
        },
    }
    if known_title_keys is not None:
        context["known_title_keys"] = sorted(set(known_title_keys))
    if paper_search_goal == "gap_search":
        if not isinstance(gap_context, Mapping):
            raise M2Error("gap_search requires frozen gap context")
        target_ids = gap_context.get("target_feature_ids")
        if (
            not isinstance(target_ids, list)
            or not target_ids
            or any(item not in feature_ids for item in target_ids)
            or len(target_ids) != len(set(target_ids))
        ):
            raise M2Error("gap_search target_feature_ids are invalid")
        base_pointers = gap_context.get("base_selected_evidence_pointers")
        compare_pointers = gap_context.get("previous_compare_pointers")
        if not isinstance(base_pointers, list) or not base_pointers:
            raise M2Error("gap_search requires base selected evidence pointers")
        if not isinstance(compare_pointers, list) or not compare_pointers:
            raise M2Error("gap_search requires previous compare pointers")
        normalized_base = [_paper_pointer(item, "base_selected_evidence_pointers") for item in base_pointers]
        normalized_compare = [_paper_pointer(item, "previous_compare_pointers") for item in compare_pointers]
        for pointer in [*normalized_base, *normalized_compare]:
            _registered_artifact(
                database, workspace, case_id,
                pointer["artifact_path"], pointer["artifact_sha256"],
            )
        context.update(
            target_feature_ids=list(target_ids),
            base_selected_evidence_pointers=sorted(
                normalized_base, key=lambda item: (item["artifact_path"], item["artifact_sha256"])
            ),
            previous_compare_pointers=sorted(
                normalized_compare, key=lambda item: (item["artifact_path"], item["artifact_sha256"])
            ),
        )
        for pointer in [*normalized_base, *normalized_compare]:
            path = pointer["artifact_path"]
            context["_paper_read_artifact_paths"][path] = path
            context["_paper_read_hashes"][path] = pointer["artifact_sha256"]
    elif gap_context is not None:
        raise M2Error("novelty_search cannot carry gap context")
    if paper_loop_context is not None:
        aggregate_namespace = paper_loop_context.get("aggregate_namespace", "m4-10")
        if aggregate_namespace not in {"m4-10", M412B1_NAMESPACE}:
            raise M2Error("paper loop aggregate namespace is invalid")
        loop_context_value = {
            key: value for key, value in paper_loop_context.items()
            if key != "aggregate_namespace"
        }
        if paper_round_id == "paper_round_002":
            loop = _m411_loop_contract(
                database, workspace, case_id, paper_round_id, feature_ids,
                loop_context_value, aggregate_namespace=aggregate_namespace,
            )
        elif paper_round_id == "paper_round_003":
            loop = _m412a_loop_contract(
                database, workspace, case_id, feature_ids, loop_context_value,
                aggregate_namespace=aggregate_namespace,
            )
        else:
            raise M2Error("paper loop round is invalid")
        context["paper_loop"] = loop
        pointers = (
            [
                loop["selected_paper"], loop["selected_pscreen"],
                loop["selected_round_aggregate"], *loop["previous_a_result_files"],
            ]
            if paper_round_id == "paper_round_002"
            else [
                pointer
                for item in loop["selected_rounds"]
                for pointer in (
                    item["selected_paper"], item["selected_pscreen"],
                    item["selected_round_aggregate"],
                    *item["selected_compare_evidence"],
                )
            ]
        )
        for pointer in pointers:
            context["_paper_read_artifact_paths"][pointer["artifact_path"]] = pointer["artifact_path"]
            context["_paper_read_hashes"][pointer["artifact_path"]] = pointer["artifact_sha256"]
        if paper_round_id == "paper_round_003":
            expected_titles = {
                "count": len(set(context.get("known_title_keys", ()))),
                "sha256": _m412a_titles_hash(context.get("known_title_keys", ())),
            }
            if loop["known_titles"] != expected_titles:
                raise M2Error("M4.12a known title summary changed")
    context["input_contract"] = _paper_input_contract(context)
    if paper_summary is not None:
        context["input_contract"]["known_paper_ids"] = paper_summary
    if doi_summary is not None:
        context["input_contract"]["known_dois"] = doi_summary
    context["input_contract_sha256"] = _paper_contract_sha256(context["input_contract"])
    context["_paper_required_paths"] = list(context["_paper_read_hashes"])
    return context


def _paper_read_file(
    workspace: Path,
    context: dict,
    relative_path: str,
    call_seq: int,
) -> str:
    required = context.get("_paper_required_paths", ())
    if relative_path not in required:
        raise _AgentReadPathError("Paper/PScreen read_file path is not Runner-approved")
    value = _read_agent_file(
        workspace, context, context["task_key"], call_seq, relative_path
    )
    registered_path = context["_paper_read_artifact_paths"].get(relative_path, relative_path)
    expected_sha256 = context["_paper_read_hashes"][relative_path]
    artifact = _registered_artifact(
        context["_database"], workspace, context["case_id"],
        registered_path, expected_sha256,
    )
    if registered_path != relative_path:
        actual_sha256, _size_bytes = sha256_file(
            secure_path(workspace, relative_path, must_exist=True)
        )
        if actual_sha256 != expected_sha256:
            raise M2Error(f"selected artifact hash mismatch: {relative_path}")
    if artifact["sha256"] != expected_sha256:
        raise M2Error(f"selected artifact hash mismatch: {relative_path}")
    context.setdefault("_paper_reads", set()).add(relative_path)
    return value


def _paper_validate_agent_result(value: object) -> list[dict]:
    if not isinstance(value, Mapping) or set(value) != {"schema_version", "status", "candidates"}:
        raise M2Error("Paper Agent result schema is invalid")
    if value["schema_version"] != 1 or value["status"] != "completed":
        raise M2Error("Paper Agent result status is invalid")
    candidates = value["candidates"]
    if not isinstance(candidates, list):
        raise M2Error("Paper Agent candidates must be an array")
    return [_paper_candidate_from_value(item) for item in candidates]


def _paper_prior_candidates(
    database: Path,
    workspace: Path,
    case_id: str,
    current_task_key: str,
) -> list[dict]:
    with closing(sqlite3.connect(database)) as connection:
        task_keys = [
            row[0] for row in connection.execute(
                "SELECT task_key FROM tasks WHERE case_id = ? AND role = 'paper' ORDER BY task_key",
                (case_id,),
            )
        ]
    candidates = []
    for task_key in task_keys:
        if task_key == current_task_key:
            continue
        selected = current_selection(database, case_id, task_key)
        if selected is None:
            continue
        _registered_artifact(
            database, workspace, case_id,
            selected["artifact_path"], selected["artifact_sha256"],
        )
        try:
            result = json.loads(
                (workspace / selected["artifact_path"]).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("selected previous Paper result is unreadable") from error
        log_path = result.get("enriched_candidates_path") if isinstance(result, Mapping) else None
        log_sha = result.get("enriched_candidates_sha256") if isinstance(result, Mapping) else None
        if not isinstance(log_path, str) or not isinstance(log_sha, str):
            raise M2Error("selected previous Paper log pointer is invalid")
        log = _registered_artifact(database, workspace, case_id, log_path, log_sha)
        if log["task_key"] != task_key or log["attempt_id"] != selected["attempt_id"]:
            raise M2Error("selected previous Paper log belongs to another attempt")
        try:
            log_value = json.loads((workspace / log_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("selected previous Paper log is unreadable") from error
        candidates.extend(
            _validate_paper_log(
                log_value, case_id, task_key, result.get("paper_round_id", "")
            )
        )
    return candidates


def _paper_deduplicate(
    candidates: Sequence[dict],
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
    known_title_keys: Sequence[str] = (),
) -> tuple[list[dict], int]:
    known_ids = {value.casefold() for value in known_paper_ids}
    known_doi_set = set(known_dois)
    by_id: dict[str, dict] = {}
    by_doi: dict[str, dict] = {}
    by_title: dict[str, dict] = {key: {} for key in known_title_keys}
    selected = []
    excluded = 0
    for candidate in candidates:
        paper_id = candidate["paper_id"]
        doi = candidate["doi"]
        title_key = _paper_title_key(candidate["title"])
        if paper_id.casefold() in known_ids or (doi is not None and doi in known_doi_set):
            excluded += 1
            continue
        previous = by_id.get(paper_id.casefold())
        if previous is not None and previous["doi"] not in {None, doi}:
            raise M2Error("paper candidate identity conflicts by paper_id")
        previous = by_doi.get(doi) if doi is not None else None
        if previous is not None and previous["paper_id"] != paper_id:
            raise M2Error("paper candidate identity conflicts by DOI")
        if paper_id.casefold() in by_id or (doi is not None and doi in by_doi) or title_key in by_title:
            excluded += 1
            continue
        by_id[paper_id.casefold()] = candidate
        if doi is not None:
            by_doi[doi] = candidate
        by_title[title_key] = candidate
        selected.append(candidate)
    selected.sort(key=lambda item: (item["paper_id"].casefold(), item["doi"] or "", _paper_title_key(item["title"])))
    return selected, excluded


def _paper_log_value(
    case_id: str,
    task_key: str,
    paper_round_id: str,
    candidates: Sequence[dict],
    *,
    excluded_duplicate_count: int,
    tool_calls: Mapping[str, object],
    input_contract: Mapping[str, object],
    input_contract_sha256: str,
) -> dict:
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": task_key,
        "paper_round_id": paper_round_id,
        "input_contract": dict(input_contract),
        "input_contract_sha256": input_contract_sha256,
        "deduplication": "paper_id_then_doi_then_normalized_title",
        "candidates": [dict(item) for item in candidates],
        "candidate_count": len(candidates),
        "excluded_duplicate_count": excluded_duplicate_count,
        "tool_call_count": int(tool_calls["count"]),
        "successful_tool_call_count": int(tool_calls["successful"]),
        "tool_counts": dict(sorted(tool_calls["tool_counts"].items())),
    }


def _validate_paper_log(
    value: object,
    case_id: str,
    task_key: str,
    paper_round_id: str,
    expected_inputs: Mapping[str, object] | None = None,
) -> list[dict]:
    required = {
        "schema_version", "case_id", "task_key", "paper_round_id", "deduplication",
        "input_contract", "input_contract_sha256",
        "candidates", "candidate_count", "excluded_duplicate_count", "tool_call_count",
        "successful_tool_call_count", "tool_counts",
    }
    if not isinstance(value, Mapping) or set(value) != required:
        raise M2Error("enriched Paper candidate log schema is invalid")
    if expected_inputs is not None:
        _paper_assert_contract(value, expected_inputs, "Paper log")
    if (
        value["schema_version"] != 1 or value["case_id"] != case_id
        or value["task_key"] != task_key or value["paper_round_id"] != paper_round_id
        or value["deduplication"] != "paper_id_then_doi_then_normalized_title"
        or not isinstance(value["input_contract"], Mapping)
        or not isinstance(value["input_contract_sha256"], str)
        or _paper_contract_sha256(value["input_contract"]) != value["input_contract_sha256"]
        or not isinstance(value["candidates"], list)
        or value["candidate_count"] != len(value["candidates"])
        or not isinstance(value["excluded_duplicate_count"], int)
        or not isinstance(value["tool_call_count"], int)
        or not isinstance(value["successful_tool_call_count"], int)
        or not isinstance(value["tool_counts"], Mapping)
    ):
        raise M2Error("enriched Paper candidate log is invalid")
    candidates = []
    for item in value["candidates"]:
        if not isinstance(item, Mapping) or set(item) != {
            "paper_id", "external_doc_id", "npl_id", "doi", "title", "year", "venue",
            "authors", "abstract_slice",
        }:
            raise M2Error("enriched Paper candidate fields are invalid")
        normalized = _paper_candidate_from_value({
            key: item[key]
            for key in ("paper_id", "doi", "title", "year", "venue", "authors", "abstract_slice")
        })
        if item["external_doc_id"] != normalized["external_doc_id"] or item["npl_id"] != normalized["npl_id"]:
            raise M2Error("enriched Paper candidate logical ID is invalid")
        if dict(item) != normalized:
            raise M2Error("enriched Paper candidate is not canonical")
        candidates.append(normalized)
    if candidates != sorted(candidates, key=lambda item: (item["paper_id"].casefold(), item["doi"] or "", _paper_title_key(item["title"]))):
        raise M2Error("enriched Paper candidates are not deterministic")
    return candidates


def _m3_state(
    database: Path,
    workspace: Path,
    case_id: str,
    round_id: str = "round_001",
    round_context: Mapping[str, object] | None = None,
    candidate_position: int = 1,
    full_receipt_screening: bool = False,
) -> dict:
    inputs = _m3_inputs(database, workspace, case_id)
    search_key = f"search:{round_id}"
    screen_key = (
        f"screen:{round_id}"
        if candidate_position == 1
        else f"screen:{round_id}:candidate_{candidate_position:03d}"
    )
    state = {
        "inputs": inputs, "round_id": round_id, "round_context": round_context,
        "candidate_position": candidate_position, "candidate_queue": [], "candidate": None,
        "search": None, "screen": None, "fetch": None, "compare": None,
    }
    search = _selection_json(database, workspace, case_id, search_key)
    if search is None:
        return state
    search_selection, search_result = search
    search_fields = {
        "schema_version", "case_id", "task_key", "status", "query", "candidate",
        "receipt_path", "receipt_sha256", "feature_path", "feature_sha256",
        "coverage_barrier",
    }
    if round_context is not None:
        search_fields |= set(
            M4_3_CONTEXT_FIELDS if full_receipt_screening else ROUND_CONTEXT_FIELDS
        )
    if full_receipt_screening:
        search_fields.add("candidate_mode")
    if (
        not isinstance(search_result, dict)
        or set(search_result) != search_fields
        or search_result["schema_version"] != (
            4 if full_receipt_screening and round_context is not None
            else 3 if full_receipt_screening else 2 if round_context is not None else 1
        )
        or search_result["case_id"] != case_id
        or search_result["task_key"] != search_key
        or search_result["status"] not in {"completed", "partial"}
        or search_result["coverage_barrier"] != "open"
        or (full_receipt_screening and search_result["candidate_mode"] != "full_receipt_screening")
        or (search_result["feature_path"], search_result["feature_sha256"])
        != (inputs["feature_path"], inputs["feature_sha256"])
        or (
            round_context is not None
            and any(
                search_result[key] != round_context[key]
                for key in (
                    M4_3_CONTEXT_FIELDS if full_receipt_screening else ROUND_CONTEXT_FIELDS
                )
            )
        )
    ):
        raise M2Error("selected Search result is invalid")
    selected_candidate = search_result["candidate"]
    if not isinstance(selected_candidate, dict) or set(selected_candidate) != {
        "doc_id", "title", "abstract", "publication_date"
    } or selected_candidate.get("doc_id") != _canonical_doc_id(selected_candidate.get("doc_id")):
        raise M2Error("selected Search candidate is invalid")
    receipt = _registered_artifact(
        database, workspace, case_id, search_result["receipt_path"], search_result["receipt_sha256"]
    )
    if receipt["task_key"] != search_key or receipt["attempt_id"] != search_selection["attempt_id"]:
        raise M2Error("selected Search receipt belongs to another attempt")
    receipt_value = json.loads((workspace / receipt["relative_path"]).read_text(encoding="utf-8"))
    receipt_candidates = receipt_value.get("candidates")
    if (
        receipt_value.get("status") != "success"
        or receipt_value.get("query") != search_result["query"]
        or not isinstance(receipt_candidates, list)
        or selected_candidate not in receipt_candidates
    ):
        raise M2Error("selected Search candidate is not bound to its source receipt")
    if any(
        not isinstance(item, dict)
        or set(item) != {"doc_id", "title", "abstract", "publication_date"}
        or item.get("doc_id") != _canonical_doc_id(item.get("doc_id"))
        for item in receipt_candidates
    ):
        raise M2Error("selected Search receipt candidate queue is invalid")
    candidate_queue = (
        receipt_candidates
        if full_receipt_screening
        else [selected_candidate] + [
            item for item in receipt_candidates if item["doc_id"] != selected_candidate["doc_id"]
        ]
    )
    if len({item["doc_id"] for item in candidate_queue}) != len(candidate_queue):
        raise M2Error("selected Search receipt candidate queue contains duplicates")
    if not 1 <= candidate_position <= len(candidate_queue):
        raise M2Error("candidate_position is outside the selected Search receipt queue")
    candidate = candidate_queue[candidate_position - 1]
    state.update(candidate_queue=candidate_queue, candidate=candidate)
    state["search"] = (search_selection, search_result)

    screen = _selection_json(database, workspace, case_id, screen_key)
    if screen is None:
        return state
    screen_selection, screen_result = screen
    screen_fields = {
        "schema_version", "case_id", "task_key", "decision", "doc_id",
        "search_path", "search_sha256", "coverage_barrier",
    }
    if round_context is not None:
        screen_fields |= {"round_id", "search_goal", "target_feature_ids", "known_doc_ids"}
    screen_has_candidate_identity = candidate_position > 1 or full_receipt_screening
    if screen_has_candidate_identity:
        screen_fields |= {"candidate_position", "candidate_doc_id"}
    if full_receipt_screening:
        screen_fields.add("candidate_mode")
    if (
        not isinstance(screen_result, dict)
        or set(screen_result) != screen_fields
        or screen_result["schema_version"] != (
            5 if full_receipt_screening
            else 3 if candidate_position > 1 else 2 if round_context is not None else 1
        )
        or screen_result["case_id"] != case_id
        or screen_result["task_key"] != screen_key
        or screen_result["decision"] not in {"selected", "rejected"}
        or screen_result["doc_id"] != (candidate["doc_id"] if screen_result["decision"] == "selected" else None)
        or (screen_result["search_path"], screen_result["search_sha256"])
        != (search_selection["artifact_path"], search_selection["artifact_sha256"])
        or screen_result["coverage_barrier"] != "open"
        or (full_receipt_screening and screen_result["candidate_mode"] != "full_receipt_screening")
        or (
            screen_has_candidate_identity
            and (screen_result["candidate_position"], screen_result["candidate_doc_id"])
            != (candidate_position, candidate["doc_id"])
        )
        or (
            round_context is not None
            and any(screen_result[key] != round_context[key] for key in (
                "round_id", "search_goal", "target_feature_ids", "known_doc_ids",
            ))
        )
    ):
        raise M2Error("selected Screen result is invalid")
    state["screen"] = (screen_selection, screen_result)
    if screen_result["decision"] == "rejected":
        return state

    doc_id = candidate["doc_id"]
    fetch_key = f"fetch:{doc_id}"
    fetched = _selection_json(database, workspace, case_id, fetch_key)
    if fetched is None:
        return state
    fetch_selection, fetch_result = fetched
    expected_fetch = {
        "schema_version", "case_id", "task_key", "status", "doc_id", "screen_path",
        "screen_sha256", "receipt_path", "receipt_sha256", "source_path", "source_sha256",
        "fulltext_path", "fulltext_sha256",
    }
    if (
        not isinstance(fetch_result, dict) or set(fetch_result) != expected_fetch
        or fetch_result["schema_version"] != 1 or fetch_result["case_id"] != case_id
        or fetch_result["task_key"] != fetch_key or fetch_result["status"] != "completed"
        or fetch_result["doc_id"] != doc_id
        or (fetch_result["screen_path"], fetch_result["screen_sha256"])
        != (screen_selection["artifact_path"], screen_selection["artifact_sha256"])
    ):
        raise M2Error("selected Compare Fetch result is invalid")
    for path_key, sha_key in (
        ("receipt_path", "receipt_sha256"), ("source_path", "source_sha256"),
        ("fulltext_path", "fulltext_sha256"),
    ):
        artifact = _registered_artifact(
            database, workspace, case_id, fetch_result[path_key], fetch_result[sha_key]
        )
        if artifact["task_key"] != fetch_key or artifact["attempt_id"] != fetch_selection["attempt_id"]:
            raise M2Error("selected Compare Fetch artifact belongs to another attempt")
    fetch_receipt = json.loads((workspace / fetch_result["receipt_path"]).read_text(encoding="utf-8"))
    if (
        fetch_receipt.get("doc_id") != doc_id
        or fetch_receipt.get("status") != "success"
        or (fetch_receipt.get("source_path"), fetch_receipt.get("source_sha256"))
        != (fetch_result["source_path"], fetch_result["source_sha256"])
        or (fetch_receipt.get("fulltext_path"), fetch_receipt.get("fulltext_sha256"))
        != (fetch_result["fulltext_path"], fetch_result["fulltext_sha256"])
    ):
        raise M2Error("selected Compare Fetch receipt identity mismatch")
    state["fetch"] = (fetch_selection, fetch_result)

    compare_key = f"compare:{doc_id}"
    compared = _selection_json(database, workspace, case_id, compare_key)
    if compared is None:
        return state
    compare_selection, compare_result = compared
    packet = {
        "task_info": [inputs["task_info_path"], inputs["task_info_sha256"]],
        "feature": [inputs["feature_path"], inputs["feature_sha256"]],
        "screen": [screen_selection["artifact_path"], screen_selection["artifact_sha256"]],
        "fetch": [fetch_selection["artifact_path"], fetch_selection["artifact_sha256"]],
        "fulltext": [fetch_result["fulltext_path"], fetch_result["fulltext_sha256"]],
    }
    if round_context is not None:
        if full_receipt_screening:
            packet["previous_compares"] = [
                [item["artifact_path"], item["artifact_sha256"]]
                for item in round_context["previous_compare_evidence"]
            ]
            packet["previous_coverage"] = [
                round_context["previous_coverage_path"],
                round_context["previous_coverage_sha256"],
            ]
        else:
            packet["previous_compare"] = [
                round_context["previous_compare_path"],
                round_context["previous_compare_sha256"],
            ]
    if (
        not isinstance(compare_result, dict)
        or set(compare_result) != {
            "schema_version", "case_id", "task_key", "status", "source_doc_id",
            "packet_path", "packet_sha256", "input_hashes", "feature_comparisons",
        }
        or compare_result["schema_version"] != 1 or compare_result["case_id"] != case_id
        or compare_result["task_key"] != compare_key or compare_result["status"] != "completed"
        or compare_result["source_doc_id"] != doc_id
        or compare_result["input_hashes"] != _compare_input_hashes(packet)
    ):
        raise M2Error("selected Compare result is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, compare_result["packet_path"], compare_result["packet_sha256"]
    )
    if packet_artifact["task_key"] != compare_key or packet_artifact["attempt_id"] != compare_selection["attempt_id"]:
        raise M2Error("selected Compare packet belongs to another attempt")
    packet_value = json.loads((workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8"))
    expected_packet = {"schema_version": 1, "case_id": case_id, "doc_id": doc_id, "inputs": packet}
    if round_context is not None:
        expected_packet["round"] = {
            key: round_context[key]
            for key in ("round_id", "search_goal", "source_round_id", "target_feature_ids")
        }
    if packet_value != expected_packet:
        raise M2Error("selected Compare packet bindings mismatch")
    feature_ids = [item["feature_id"] for item in inputs["feature"]["features"]]
    comparisons = compare_result["feature_comparisons"]
    if not isinstance(comparisons, list) or [
        item.get("feature_id") if isinstance(item, dict) else None for item in comparisons
    ] != feature_ids or any(
        set(item) != {"feature_id", "conclusion", "evidence"}
        or item["conclusion"] not in {"disclosed", "not_disclosed", "uncertain"}
        or not isinstance(item["evidence"], str) or not item["evidence"].strip()
        for item in comparisons
    ):
        raise M2Error("Compare must cover every selected Feature exactly once")
    state["compare"] = (compare_selection, compare_result)
    return state


def _run_m3(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    agents: Mapping[str, Callable[[dict], object]],
    epo_search: Callable[[dict], object],
    fetch_source: Callable[[dict], object] | Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    prompts: Mapping[str, str],
    *,
    round_id: str = "round_001",
    round_context: Mapping[str, object] | None = None,
    candidate_position: int = 1,
    full_receipt_screening: bool = False,
    stop_after_screen: bool = False,
) -> dict:
    search_key = f"search:{round_id}"
    screen_key = (
        f"screen:{round_id}"
        if candidate_position == 1
        else f"screen:{round_id}:candidate_{candidate_position:03d}"
    )
    state = _m3_state(
        database, workspace, case_id, round_id, round_context, candidate_position,
        full_receipt_screening,
    )
    inputs = state["inputs"]
    if candidate_position > 1 and state["search"] is None:
        raise M2Error("candidate continuation requires a selected Search receipt")
    if state["search"] is None:
        calls = {"tool_seq": 0, "epo": 0, "receipts": []}

        def invoke(context, agent):
            def next_seq():
                calls["tool_seq"] += 1
                return calls["tool_seq"]

            def read_file(path):
                return _read_agent_file(workspace, context, search_key, next_seq(), path)

            def search(query):
                if not isinstance(query, str) or not query.strip() or len(query) > 4000:
                    return {"status": "failed", "error_class": "invalid_tool_args"}
                if calls["epo"] >= 24:
                    return {"status": "failed", "error_class": "search_limit_reached"}
                calls["epo"] += 1
                seq = next_seq()
                _record_tool_start(
                    database, case_id, search_key, context["_attempt_id"], seq,
                    "epo_search", execution_profile=profile,
                    args={"query_sha256": hashlib.sha256(query.encode()).hexdigest()},
                )
                try:
                    raw = epo_search({
                        "keywords": query,
                        "max_results": 100,
                        "pub_date_before": inputs["task_info"]["prior_art_cutoff_date"],
                    })
                except Exception:
                    raw = {"status": "failed", "error_class": "source_exception"}
                receipt = {"schema_version": 1, "source": "epo", "query": query}
                results = raw.get("results") if isinstance(raw, dict) else None
                if isinstance(raw, dict) and raw.get("status") == "success" and isinstance(results, list):
                    known = set(round_context["known_doc_ids"]) if round_context else set()
                    safe, canonicalization, seen = [], [], set()
                    for item in results:
                        canonical = _canonical_doc_id(item.get("doc_id") if isinstance(item, dict) else None)
                        if (
                            not isinstance(item, dict)
                            or set(item) != {"doc_id", "title", "abstract", "publication_date"}
                            or canonical is None
                            or not all(isinstance(item[field], str) and item[field].strip()
                                       for field in ("title", "abstract"))
                            or not (item["publication_date"] is None or (
                                isinstance(item["publication_date"], str)
                                and re.fullmatch(r"\d{8}", item["publication_date"])
                            ))
                        ):
                            continue
                        canonicalization.append({
                            "source_doc_id": item["doc_id"], "canonical_doc_id": canonical,
                            "excluded_duplicate": canonical in known or canonical in seen,
                        })
                        if canonical in known or canonical in seen:
                            continue
                        seen.add(canonical)
                        safe.append({**item, "doc_id": canonical})
                    receipt.update(
                        status="success", candidates=safe,
                        canonicalization=canonicalization,
                    )
                else:
                    receipt.update(
                        status="failed",
                        error_class=_safe_error(
                            raw.get("error_class") or raw.get("error") if isinstance(raw, dict) else None
                        ),
                    )
                artifact = _register_json(
                    database, workspace, case_id, search_key, context["_attempt_id"],
                    context["_attempt_dir"], f"receipts/epo_{calls['epo']:03d}.json",
                    "search_receipt", receipt,
                )
                summary = {
                    "status": receipt["status"],
                    "candidate_count": len(receipt.get("candidates", [])),
                    "receipt_path": artifact["relative_path"],
                    "receipt_sha256": artifact["sha256"],
                }
                if receipt.get("error_class"):
                    summary["error_class"] = receipt["error_class"]
                _record_tool_end(
                    database, case_id, search_key, context["_attempt_id"], seq,
                    receipt, error_class=receipt.get("error_class"), result_summary=summary,
                    artifact=artifact if receipt["status"] == "success" else None,
                    include_size=False,
                )
                result = {
                    "status": receipt["status"], "query": query,
                    "receipt_path": artifact["relative_path"], "receipt_sha256": artifact["sha256"],
                    "candidates": receipt.get("candidates", []),
                }
                calls["receipts"].append(result)
                return result

            agent_context = {
                **context,
                **inputs,
                "epo_search": search,
                "read_file": read_file,
                "prior_art_cutoff_date": inputs["task_info"]["prior_art_cutoff_date"],
                "round_id": round_id,
            }
            if round_context is not None:
                agent_context.update(round_context)
            return agent(agent_context)

        value, attempt_id, attempt_dir = _m3_model(
            database, workspace, case_id, search_key, "search",
            _m3_route(routes, "search"), profile, capacities["search"], invoke,
            agents.get("search"),
            None if runtime_candidates is None else runtime_candidates.get("search"),
            prompts["search"]
            + (
                "\n\n" + M4_1_RUNTIME_OVERLAY["search"]
                if round_context and not full_receipt_screening else ""
            )
            + ("\n\n" + M4_3_RUNTIME_OVERLAY["search"] if full_receipt_screening else ""),
        )
        try:
            if not isinstance(value, dict) or set(value) != {"selected_doc_id"}:
                raise M2Error("Search Agent result is invalid")
            selected = next(
                ((receipt, candidate) for receipt in calls["receipts"]
                 for candidate in receipt["candidates"]
                 if candidate["doc_id"] == value["selected_doc_id"]), None
            )
            if selected is None:
                raise M2Error("Search Agent selected no candidate from a valid receipt")
            receipt, candidate = selected
            result = {
                "schema_version": (
                    4 if full_receipt_screening and round_context is not None
                    else 3 if full_receipt_screening else 2 if round_context else 1
                ),
                "case_id": case_id, "task_key": search_key,
                "status": "partial" if calls["epo"] == 24 else "completed",
                "query": receipt["query"], "candidate": candidate,
                "receipt_path": receipt["receipt_path"], "receipt_sha256": receipt["receipt_sha256"],
                "feature_path": inputs["feature_path"], "feature_sha256": inputs["feature_sha256"],
                "coverage_barrier": "open",
            }
            if full_receipt_screening:
                result["candidate_mode"] = "full_receipt_screening"
            if round_context is not None:
                result.update({
                    key: round_context[key]
                    for key in (
                        M4_3_CONTEXT_FIELDS if full_receipt_screening else ROUND_CONTEXT_FIELDS
                    )
                })
            artifact = _register_json(
                database, workspace, case_id, search_key, attempt_id, attempt_dir,
                "result.json", "search_result", result,
            )
        except Exception:
            terminate_attempt(
                database, case_id, search_key, attempt_id, "failed",
                error_class="search_validation_failed",
            )
            raise
        terminate_attempt(database, case_id, search_key, attempt_id, result["status"])
        select_attempt(
            database, workspace, case_id, search_key, attempt_id,
            artifact["relative_path"], artifact["sha256"], actor="coordinator",
            expected_role="search", required_task_keys=["task-info", "feature"],
        )
        state = _m3_state(
            database, workspace, case_id, round_id, round_context, candidate_position,
            full_receipt_screening,
        )

    if state["screen"] is None:
        search_selection, search_result = state["search"]
        candidate = state["candidate"]

        def invoke(context, agent):
            tool_seq = 0

            def read_file(path):
                nonlocal tool_seq
                tool_seq += 1
                return _read_agent_file(workspace, context, screen_key, tool_seq, path)

            agent_context = {
                **context, "search_result": search_result,
                "search_path": search_selection["artifact_path"],
                "search_sha256": search_selection["artifact_sha256"],
                "candidate": candidate, "candidate_position": candidate_position,
                "read_file": read_file, "round_id": round_id,
            }
            if round_context is not None:
                agent_context.update(round_context)
            return agent(agent_context)

        value, attempt_id, attempt_dir = _m3_model(
            database, workspace, case_id, screen_key, "screen",
            _m3_route(routes, "screen"), profile, capacities["screen"], invoke,
            agents.get("screen"),
            None if runtime_candidates is None else runtime_candidates.get("screen"),
            prompts["screen"]
            + (
                "\n\n" + M4_1_RUNTIME_OVERLAY["screen"]
                if round_context and not full_receipt_screening else ""
            )
            + (
                "\n\n" + M4_3_RUNTIME_OVERLAY["screen"]
                if full_receipt_screening
                else "\n\n" + M4_2_SCREEN_OVERLAY if candidate_position > 1 else ""
            ),
        )
        try:
            if (
                not isinstance(value, dict)
                or set(value) != {"decision"}
                or value["decision"] not in {"selected", "rejected"}
            ):
                raise M2Error("Screen Agent result is invalid")
            result = {
                "schema_version": (
                    5 if full_receipt_screening
                    else 3 if candidate_position > 1 else 2 if round_context else 1
                ),
                "case_id": case_id, "task_key": screen_key,
                "decision": value["decision"],
                "doc_id": candidate["doc_id"] if value["decision"] == "selected" else None,
                "search_path": search_selection["artifact_path"],
                "search_sha256": search_selection["artifact_sha256"], "coverage_barrier": "open",
            }
            if full_receipt_screening:
                result["candidate_mode"] = "full_receipt_screening"
            if round_context is not None:
                result.update({key: round_context[key] for key in (
                    "round_id", "search_goal", "target_feature_ids", "known_doc_ids",
                )})
            if candidate_position > 1 or full_receipt_screening:
                result.update(
                    candidate_position=candidate_position,
                    candidate_doc_id=candidate["doc_id"],
                )
            artifact = _register_json(
                database, workspace, case_id, screen_key, attempt_id, attempt_dir,
                "result.json", "screen_result", result,
            )
        except Exception:
            decision = value.get("decision") if isinstance(value, dict) else None
            _register_json(
                database, workspace, case_id, screen_key, attempt_id, attempt_dir,
                "validation_failure.json", "screen_validation_failure",
                {
                    "schema_version": 1,
                    "status": "failed",
                    "error_class": "screen_validation_failed",
                    "decision": (
                        decision
                        if isinstance(decision, str) and decision in {"selected", "rejected"}
                        else "invalid"
                    ),
                    "has_extra_fields": (
                        isinstance(value, dict) and bool(set(value) - {"decision"})
                    ),
                },
            )
            terminate_attempt(
                database, case_id, screen_key, attempt_id, "failed",
                error_class="screen_validation_failed",
            )
            raise
        terminate_attempt(database, case_id, screen_key, attempt_id, "completed")
        select_attempt(
            database, workspace, case_id, screen_key, attempt_id,
            artifact["relative_path"], artifact["sha256"], actor="coordinator",
            expected_role="screen", required_task_keys=[search_key],
        )
        state = _m3_state(
            database, workspace, case_id, round_id, round_context, candidate_position,
            full_receipt_screening,
        )
    if stop_after_screen:
        return {
            "case_id": case_id,
            "status": f"screen_{state['screen'][1]['decision']}",
        }
    if state["screen"][1]["decision"] == "rejected":
        return {"case_id": case_id, "status": "screen_rejected"}

    doc_id = state["screen"][1]["doc_id"]
    fetch_key = f"fetch:{doc_id}"
    if state["fetch"] is None:
        source_map = (
            dict(fetch_source) if isinstance(fetch_source, Mapping)
            else {"epo_fulltext": fetch_source} if callable(fetch_source) else {}
        )
        allowed_sources = tuple(
            source for source in TARGET_FETCH_SOURCES
            if callable(source_map.get(source))
            and not (source == "epo_fulltext" and doc_id.startswith("CN"))
        )
        calls = {
            "tool_seq": 0,
            "source_calls": 0,
            "receipts": {},
            "fatal_error": None,
            "fetch_state": {
                "fatal_error": None,
                "preflight_error": None,
                "reuse_source": None,
                "screen_read": False,
            },
            "terminal": None,
            "submitted": None,
        }
        recoverable_source_errors = {
            "adapter_unavailable", "epo_process_failed", "epo_tool_failed",
            "fetch_limit_reached", "html_sections_incomplete", "incomplete",
            "invalid_content_length",
            "invalid_content_type", "invalid_pdf_magic", "invalid_patent_html",
            "mcp_timeout", "mcp_unavailable", "network_failed", "network_timeout",
            "patent_source_mcp_unavailable", "patent_source_unavailable",
            "pdf_text_incomplete", "pdf_too_large", "pdf_unreadable",
            "redirect_limit_exceeded", "response_too_large",
            "screen_read_required", "source_failed", "source_unavailable", "text_missing",
            "timeout", "unavailable", "unsupported",
        }

        def recoverable_source_error(reason: str) -> bool:
            return reason in recoverable_source_errors or re.fullmatch(
                r"http_status_[1-5][0-9]{2}", reason
            ) is not None

        fatal_source_errors = {
            "compare_fetch_evidence_missing", "compare_fetch_identity_mismatch",
            "compare_fetch_schema_invalid", "evidence_mismatch", "fetch_identity_mismatch",
            "hash_mismatch", "identity_conflict", "identity_mismatch",
            "identity_not_unique", "invalid_application_number", "invalid_comparison_application",
            "invalid_comparison_publication", "invalid_fetch_context",
            "invalid_publication_number", "invalid_requested_identifier", "invalid_search_response",
            "invalid_tool_args", "invalid_url", "mcp_protocol_error", "mcp_rpc_error",
            "mcp_tool_contract_mismatch", "patent_evidence_url_mismatch",
            "patent_source_contract_mismatch", "path_mismatch", "pdf_identity_mismatch",
            "pdf_identity_not_unique", "publication_alias_unavailable",
            "publication_identity_mismatch", "redirect_target_rejected",
            "search_result_url_mismatch", "source_exception", "source_not_allowed",
            "source_protocol_invalid", "url_boundary_rejected",
        }
        persisted_fatal_errors = fatal_source_errors | {
            "fetch_artifact_failed", "fetch_source_protocol_error", "fetch_validation_failed",
        }

        def classify_source_error(value: object) -> tuple[str, bool]:
            if not isinstance(value, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", value) is None:
                return "fetch_source_protocol_error", False
            if recoverable_source_error(value):
                return value, True
            if value in fatal_source_errors:
                return value, False
            return "fetch_source_protocol_error", False

        def remaining_budget() -> int:
            return max(0, FETCH_SOURCE_LIMIT - calls["source_calls"])

        def next_seq():
            calls["tool_seq"] += 1
            return calls["tool_seq"]

        def set_fatal(reason: str) -> None:
            calls["fatal_error"] = reason
            calls["fetch_state"]["fatal_error"] = reason

        def begin_tool(tool_name: str, args: dict) -> int:
            seq = next_seq()
            _record_tool_start(
                database, case_id, fetch_key, calls["attempt_id"], seq,
                tool_name, execution_profile=profile, args=args,
            )
            return seq

        def finish_tool(
            seq: int,
            args: dict,
            result: dict,
            receipt_artifact: Mapping[str, object] | None = None,
        ) -> dict:
            summary = {
                key: result[key] for key in (
                    "status", "receipt_id", "source", "doc_id", "format",
                    "acquired", "complete", "identity_status", "reason_code",
                    "error_class", "remaining_budget",
                ) if key in result
            }
            if (
                "doc_id" not in summary
                and isinstance(args.get("doc_id"), str)
            ):
                summary["doc_id"] = args["doc_id"]
            if receipt_artifact is not None:
                summary.update({
                    "receipt_path": receipt_artifact["relative_path"],
                    "receipt_sha256": receipt_artifact["sha256"],
                })
            completed = result.get("status") in {"success", "submitted", "needs_input"}
            _record_tool_end(
                database, case_id, fetch_key, calls["attempt_id"], seq,
                {"status": "success" if completed else "failed"},
                error_class=(
                    None if completed else _safe_error(
                        result.get("error_class") or result.get("reason_code"),
                        "fetch_tool_failed",
                    )
                ),
                result_summary=summary,
                artifact=receipt_artifact if completed else None,
                include_size=False,
            )
            return result

        def record_tool(
            tool_name: str,
            args: dict,
            result: dict,
            receipt_artifact: Mapping[str, object] | None = None,
        ) -> dict:
            return finish_tool(
                begin_tool(tool_name, args), args, result, receipt_artifact
            )

        def receipt_result(record: Mapping[str, object]) -> dict:
            receipt = record["receipt"]
            status = receipt["status"]
            result = {
                "status": "success" if status == "success" else status,
                "receipt_id": receipt["receipt_id"],
                "source": receipt["source"],
                "doc_id": receipt["doc_id"],
                "format": receipt.get("source_format"),
                "acquired": status == "success",
                "complete": receipt.get("complete") is True,
                "identity_status": receipt.get("identity_status", "unknown"),
                "remaining_budget": remaining_budget(),
            }
            if status != "success":
                result["reason_code"] = receipt.get("reason_code", "source_failed")
                result["error_class"] = receipt.get("error_class", result["reason_code"])
            return result

        def source_tool_result(source: object, status: str, reason: str) -> dict:
            return {
                "status": status,
                "receipt_id": None,
                "source": source,
                "doc_id": doc_id,
                "format": None,
                "acquired": False,
                "complete": False,
                "identity_status": "conflict" if "identity" in reason else "unknown",
                "reason_code": reason,
                "error_class": reason,
                "remaining_budget": remaining_budget(),
            }

        def persist_receipt(receipt: dict, name: str) -> dict:
            return _register_json(
                database, workspace, case_id, fetch_key, calls["attempt_id"],
                calls["attempt_dir"], f"receipts/{name}.json",
                "fetch_receipt", receipt,
            )

        def cache_record(
            source: str, receipt: dict, receipt_artifact: Mapping[str, object]
        ) -> dict:
            record = {
                "receipt": receipt,
                "receipt_artifact": dict(receipt_artifact),
            }
            calls["receipts"][source] = record
            if receipt.get("status") == "success":
                calls["fetch_state"]["reuse_source"] = {
                    "source": source,
                    "attempt_id": calls["attempt_id"],
                }
            return record

        def current_receipt_id(source: str) -> str:
            return f"{calls['attempt_id']}:{source}:{doc_id}"

        def _materialize_previous(source: str, receipt: dict, old_attempt: str) -> dict:
            if receipt.get("source") != source or receipt.get("doc_id") != doc_id:
                raise M2Error("fetch_receipt_identity_mismatch")
            status = receipt.get("status")
            if status != "success":
                raise M2Error("fetch_receipt_schema_invalid")
            receipt = {
                key: receipt[key] for key in (
                    "schema_version", "receipt_id", "source", "doc_id", "status",
                    "source_format", "complete", "acquired", "identity_status",
                    "evidence_ref", "reason_code", "error_class", "source_path",
                    "source_sha256", "fulltext_path", "fulltext_sha256",
                ) if key in receipt
            }
            receipt["receipt_id"] = current_receipt_id(source)
            receipt["source_attempt_id"] = old_attempt
            paths = []
            for path_key, sha_key in (
                ("source_path", "source_sha256"),
                ("fulltext_path", "fulltext_sha256"),
            ):
                path = receipt.get(path_key)
                sha256 = receipt.get(sha_key)
                if not isinstance(path, str) or not isinstance(sha256, str):
                    raise M2Error("fetch_receipt_artifact_missing")
                artifact = _registered_artifact(database, workspace, case_id, path, sha256)
                if artifact["attempt_id"] != old_attempt:
                    raise M2Error("fetch_receipt_attempt_mismatch")
                paths.append((path_key, sha_key, artifact))
            for path_key, sha_key, artifact in paths:
                payload = secure_path(
                    workspace, artifact["relative_path"], must_exist=True
                ).read_bytes()
                filename = (
                    f"reused/{source}_{'source' if path_key == 'source_path' else 'fulltext'}"
                    f"_{len(calls['receipts']) + 1:03d}"
                    f"{'.txt' if path_key == 'source_path' else '.md'}"
                )
                copied = _register_bytes(
                    database, workspace, case_id, fetch_key,
                    calls["attempt_id"], calls["attempt_dir"],
                    filename,
                    "source_fulltext" if path_key == "source_path" else "compare_fulltext",
                    payload,
                )
                receipt[path_key] = copied["relative_path"]
                receipt[sha_key] = copied["sha256"]
            receipt_artifact = persist_receipt(receipt, f"{source}_reuse_{len(calls['receipts']) + 1:03d}")
            record = cache_record(source, receipt, receipt_artifact)
            if receipt.get("status") == "success":
                validate_submission(record)
            return record

        def receipt_summaries() -> list[tuple[str, str, dict, dict, str | None]]:
            error, records = _validated_history_tool_calls(
                database, case_id, fetch_key, tool_names=("fetch_source",),
            )
            if error is not None:
                raise M2Error(error)
            return records

        def validated_persisted_receipt(
            old_attempt: str,
            status: str,
            args: dict,
            summary: dict,
            row_error: str | None = None,
        ) -> tuple[str, dict]:
            if not {"source", "doc_id"}.issubset(args):
                raise M2Error("fetch_receipt_schema_invalid")
            args_source = args.get("source")
            summary_source = summary.get("source")
            if (
                not isinstance(args_source, str)
                or args_source != summary_source
                or args_source not in TARGET_FETCH_SOURCES
            ):
                raise M2Error("fetch_receipt_source_binding_mismatch")
            source = args_source
            args_doc_id = args.get("doc_id")
            summary_doc_id = summary.get("doc_id")
            if (
                args_doc_id != doc_id
                or summary_doc_id != doc_id
            ):
                raise M2Error("fetch_receipt_identity_mismatch")
            receipt_path = summary.get("receipt_path")
            receipt_sha256 = summary.get("receipt_sha256")
            if (
                not isinstance(receipt_path, str)
                or not isinstance(receipt_sha256, str)
            ):
                raise M2Error("fetch_receipt_artifact_missing")
            receipt_artifact = _registered_artifact(
                database, workspace, case_id, receipt_path, receipt_sha256,
            )
            if (
                receipt_artifact["task_key"] != fetch_key
                or receipt_artifact["attempt_id"] != old_attempt
                or receipt_artifact["kind"] != "fetch_receipt"
            ):
                raise M2Error("fetch_receipt_attempt_mismatch")
            receipt = json.loads(
                secure_path(workspace, receipt_path, must_exist=True)
                .read_text(encoding="utf-8")
            )
            if not isinstance(receipt, dict):
                raise M2Error("fetch_receipt_schema_invalid")
            if receipt.get("schema_version") != 1:
                raise M2Error("fetch_receipt_schema_invalid")
            if (
                receipt.get("receipt_id") != f"{old_attempt}:{source}:{doc_id}"
                or receipt.get("source") != source
                or receipt.get("doc_id") != doc_id
            ):
                raise M2Error("fetch_receipt_identity_mismatch")
            if (
                summary.get("status") != receipt.get("status")
                or summary.get("receipt_id") != receipt.get("receipt_id")
                or summary.get("source") != receipt.get("source")
                or summary.get("doc_id") != receipt.get("doc_id")
                or summary.get("complete") != receipt.get("complete")
                or summary.get("acquired") != receipt.get("acquired")
                or summary.get("identity_status") != receipt.get("identity_status")
            ):
                raise M2Error("fetch_receipt_summary_binding_mismatch")
            source_attempt_id = receipt.get("source_attempt_id")
            if (
                source_attempt_id is not None
                and (
                    not isinstance(source_attempt_id, str)
                    or re.fullmatch(r"attempt_[0-9]+", source_attempt_id) is None
                )
            ):
                raise M2Error("fetch_receipt_schema_invalid")

            receipt_status = receipt.get("status")
            if receipt_status == "success":
                if (
                    status != "completed"
                    or row_error is not None
                    or summary.get("format") != receipt.get("source_format")
                    or "reason_code" in summary
                    or "error_class" in summary
                    or "reason_code" in receipt
                    or "error_class" in receipt
                    or not isinstance(receipt.get("source_format"), str)
                    or receipt.get("source_format")
                    != {
                        "google_patents_html": "html",
                        "google_patents_pdf": "pdf",
                        "public_official_pdf": "pdf",
                        "epo_fulltext": "epo",
                    }[source]
                    or receipt.get("complete") is not True
                    or receipt.get("acquired") is not True
                    or receipt.get("identity_status") != "confirmed"
                ):
                    raise M2Error("fetch_receipt_schema_invalid")
                for path_key, sha_key, kind in (
                    ("source_path", "source_sha256", "source_fulltext"),
                    ("fulltext_path", "fulltext_sha256", "compare_fulltext"),
                ):
                    path = receipt.get(path_key)
                    sha256 = receipt.get(sha_key)
                    if not isinstance(path, str) or not isinstance(sha256, str):
                        raise M2Error("fetch_receipt_artifact_missing")
                    artifact = _registered_artifact(
                        database, workspace, case_id, path, sha256,
                    )
                    if (
                        artifact["task_key"] != fetch_key
                        or artifact["attempt_id"] != old_attempt
                        or artifact["kind"] != kind
                    ):
                        raise M2Error("fetch_receipt_attempt_mismatch")
                fulltext = secure_path(
                    workspace, receipt["fulltext_path"], must_exist=True
                ).read_text(encoding="utf-8")
                if _normalized_text(doc_id).upper() not in _normalized_text(fulltext).upper():
                    raise M2Error("fetch_receipt_identity_mismatch")
                _validate_evidence_profile(receipt.get("evidence_ref"), profile)
            elif receipt_status in {"recoverable", "fatal"}:
                reason = receipt.get("reason_code")
                error_class = receipt.get("error_class")
                if receipt_status == "fatal" and (
                    not isinstance(reason, str)
                    or reason not in persisted_fatal_errors
                    or error_class != reason
                    or row_error != reason
                    or summary.get("reason_code") != reason
                    or summary.get("error_class") != reason
                ):
                    raise M2Error("fetch_receipt_error_class_invalid")
                if (
                    status != "failed"
                    or row_error != error_class
                    or "format" not in summary
                    or summary.get("format") is not None
                    or summary.get("reason_code") != reason
                    or summary.get("error_class") != error_class
                    or not isinstance(reason, str)
                    or error_class != reason
                    or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason) is None
                    or receipt.get("complete") is not False
                    or receipt.get("acquired") is not False
                    or receipt.get("identity_status")
                    != ("unknown" if receipt_status == "recoverable" else
                        "conflict" if "identity" in reason else "unknown")
                    or any(
                        key in receipt for key in (
                            "source_format", "evidence_ref", "source_path",
                            "source_sha256", "fulltext_path", "fulltext_sha256",
                        )
                    )
                ):
                    raise M2Error("fetch_receipt_schema_invalid")
                if (
                    receipt_status == "recoverable"
                    and not recoverable_source_error(reason)
                ) or (
                    receipt_status == "fatal"
                    and recoverable_source_error(reason)
                ):
                    raise M2Error("fetch_receipt_error_class_invalid")
            else:
                raise M2Error("fetch_receipt_schema_invalid")
            return source, receipt

        def validated_history() -> tuple[str | None, list[dict]]:
            records = []
            try:
                summaries = receipt_summaries()
            except M2Error as error:
                return _safe_error(str(error), "fetch_receipt_integrity_failed"), []
            for old_attempt, status, args, summary, row_error in summaries:
                try:
                    source, receipt = validated_persisted_receipt(
                        old_attempt, status, args, summary, row_error,
                    )
                except (
                    ArtifactError, KeyError, M2Error, OSError,
                    UnicodeError, json.JSONDecodeError,
                ) as error:
                    return _safe_error(str(error), "fetch_receipt_integrity_failed"), []
                records.append({
                    "attempt_id": old_attempt,
                    "source": source,
                    "receipt": receipt,
                })
                if receipt.get("status") == "fatal":
                    return receipt["error_class"], []
            return None, records

        def prior_receipt(source: str) -> dict | None:
            records = calls["fetch_state"].get("history_records")
            if not isinstance(records, list):
                return None
            for item in records:
                if (
                    not isinstance(item, dict)
                    or item.get("source") != source
                    or not isinstance(item.get("attempt_id"), str)
                    or not isinstance(item.get("receipt"), dict)
                    or item["receipt"].get("status") != "success"
                ):
                    continue
                old_attempt = item["attempt_id"]
                receipt = item["receipt"]
                try:
                    record = _materialize_previous(source, receipt, old_attempt)
                except (
                    ArtifactError, KeyError, M2Error, OSError,
                    UnicodeError, json.JSONDecodeError,
                ):
                    set_fatal("fetch_receipt_integrity_failed")
                    return None
                return record
            return None

        def verified_resume_source(records: list[dict]) -> dict | None:
            for source in allowed_sources:
                for item in records:
                    if (
                        not isinstance(item, dict)
                        or item.get("source") != source
                        or not isinstance(item.get("attempt_id"), str)
                        or not isinstance(item.get("receipt"), dict)
                        or item["receipt"].get("status") != "success"
                    ):
                        continue
                    return {"source": source, "attempt_id": item["attempt_id"]}
            return None

        def existing_receipt_facts(records: list[dict]) -> list[dict]:
            facts = []
            seen = set()
            for item in records:
                source = item.get("source") if isinstance(item, dict) else None
                if source in allowed_sources and source not in seen:
                    receipt = item["receipt"]
                    seen.add(source)
                    facts.append({
                        key: receipt[key] for key in (
                            "receipt_id", "source", "status", "complete",
                            "identity_status", "reason_code",
                        ) if key in receipt
                    })
            return facts

        def source_failure(source: str, reason: str, *, fatal: bool) -> dict:
            status = "fatal" if fatal else "recoverable"
            receipt = {
                "schema_version": 1,
                "receipt_id": current_receipt_id(source),
                "source": source,
                "status": status,
                "doc_id": doc_id,
                "complete": False,
                "acquired": False,
                "identity_status": "conflict" if "identity" in reason else "unknown",
                "reason_code": reason,
                "error_class": reason,
            }
            artifact = persist_receipt(
                receipt, f"{source}_{len(calls['receipts']) + 1:03d}"
            )
            record = cache_record(source, receipt, artifact)
            if fatal:
                set_fatal(reason)
            return record

        def fetch_source_for_agent(source: str, requested: str) -> dict:
            args = {"source": source, "doc_id": requested}
            seq = begin_tool("fetch_source", args)
            calls["source_calls"] += 1
            ended = False

            def finish(result: dict, receipt_artifact=None) -> dict:
                nonlocal ended
                if ended:
                    return result
                ended = True
                return finish_tool(
                    seq, args, result, receipt_artifact
                )

            if requested != doc_id:
                set_fatal("fetch_identity_mismatch")
                return finish(
                    source_tool_result(source, "fatal", "fetch_identity_mismatch")
                )
            if calls["source_calls"] > FETCH_SOURCE_LIMIT:
                return finish(
                    source_tool_result(source, "recoverable", "fetch_limit_reached")
                )
            if calls["terminal"] is not None or calls["submitted"] is not None:
                return finish(
                    source_tool_result(
                        source, "attempt_already_submitted", "attempt_already_submitted"
                    )
                )
            if calls["fatal_error"]:
                return finish(
                    source_tool_result(source, "fatal", calls["fatal_error"])
                )
            if not calls["fetch_state"].get("screen_read"):
                return finish(
                    source_tool_result(source, "recoverable", "screen_read_required")
                )
            if source not in allowed_sources:
                return finish(source_tool_result(source, "failed", "source_not_allowed"))
            record = calls["receipts"].get(source) or prior_receipt(source)
            if calls["fatal_error"]:
                return finish(
                    source_tool_result(source, "fatal", calls["fatal_error"])
                )
            if record is not None:
                result = receipt_result(record)
                return finish(result, record["receipt_artifact"])
            callback = source_map[source]
            try:
                raw = callback({"doc_id": doc_id})
            except M2Error as error:
                error_class, _recoverable = classify_source_error(str(error))
                raw = {
                    "status": "failed",
                    "error_class": error_class,
                }
            except Exception:
                raw = {"status": "failed", "error_class": "source_exception"}
            if not isinstance(raw, dict) or raw.get("status") not in {"success", "failed"}:
                record = source_failure(source, "source_protocol_invalid", fatal=True)
            elif raw.get("status") == "failed":
                reason, recoverable = classify_source_error(
                    raw.get("error_class") or raw.get("error")
                )
                record = source_failure(
                    source, reason, fatal=not recoverable
                )
            else:
                try:
                    validated = _compare_fetch_validation(doc_id, source, raw, profile)
                    source_format = validated.get("source_format")
                    if not isinstance(source_format, str):
                        raise M2Error("compare_fetch_schema_invalid")
                    source_text = validated["raw_fulltext"].encode()
                    fulltext_text = validated["fulltext"].encode()
                    source_artifact = _register_bytes(
                        database, workspace, case_id, fetch_key,
                        calls["attempt_id"], calls["attempt_dir"],
                        f"source_{len(calls['receipts']) + 1:03d}.txt",
                        "source_fulltext", source_text,
                    )
                    fulltext_artifact = _register_bytes(
                        database, workspace, case_id, fetch_key,
                        calls["attempt_id"], calls["attempt_dir"],
                        f"fulltext_{len(calls['receipts']) + 1:03d}.md",
                        "compare_fulltext", fulltext_text,
                    )
                    receipt = {
                        "schema_version": 1,
                        "receipt_id": current_receipt_id(source),
                        "source": source,
                        "status": "success",
                        "doc_id": doc_id,
                        "source_format": source_format,
                        "complete": True,
                        "acquired": True,
                        "identity_status": "confirmed",
                        "evidence_ref": validated["evidence_ref"],
                        "source_path": source_artifact["relative_path"],
                        "source_sha256": source_artifact["sha256"],
                        "fulltext_path": fulltext_artifact["relative_path"],
                        "fulltext_sha256": fulltext_artifact["sha256"],
                    }
                    artifact = persist_receipt(
                        receipt, f"{source}_{len(calls['receipts']) + 1:03d}"
                    )
                    record = cache_record(source, receipt, artifact)
                except M2Error as error:
                    reason = _safe_error(str(error), "fetch_validation_failed")
                    record = source_failure(
                        source,
                        reason,
                        fatal=reason not in {
                            "compare_fetch_fulltext_missing", "compare_fetch_incomplete",
                        },
                    )
                except (ArtifactError, KeyError, OSError, TypeError, UnicodeError):
                    record = source_failure(source, "fetch_artifact_failed", fatal=True)
            result = receipt_result(record)
            return finish(result, record["receipt_artifact"])

        def validate_submission(record: Mapping[str, object]) -> None:
            receipt = record["receipt"]
            if (
                receipt.get("status") != "success"
                or receipt.get("doc_id") != doc_id
                or receipt.get("identity_status") != "confirmed"
                or receipt.get("complete") is not True
            ):
                raise M2Error("fetch_receipt_not_complete")
            for path_key, sha_key in (
                ("source_path", "source_sha256"),
                ("fulltext_path", "fulltext_sha256"),
            ):
                _registered_artifact(
                    database, workspace, case_id,
                    receipt[path_key], receipt[sha_key],
                )
            fulltext = secure_path(
                workspace, receipt["fulltext_path"], must_exist=True
            ).read_text(encoding="utf-8")
            if _normalized_text(doc_id).upper() not in _normalized_text(fulltext).upper():
                raise M2Error("fetch_receipt_identity_mismatch")
            _validate_evidence_profile(receipt.get("evidence_ref"), profile)

        def submit_fetch_for_agent(receipt_id: str) -> dict:
            if calls["submitted"] is not None:
                if receipt_id == calls["submitted"]:
                    result = {
                        "status": "submitted", "receipt_id": receipt_id,
                        "remaining_budget": remaining_budget(),
                    }
                else:
                    result = {
                        "status": "attempt_already_submitted",
                        "error_class": "attempt_already_submitted",
                        "remaining_budget": remaining_budget(),
                    }
                return record_tool("submit_fetch", {"receipt_id": receipt_id}, result)
            if calls["terminal"] is not None or calls["fatal_error"]:
                return record_tool(
                    "submit_fetch", {"receipt_id": receipt_id},
                    {"status": "fatal", "error_class": calls["fatal_error"] or "attempt_already_submitted", "remaining_budget": remaining_budget()},
                )
            if not calls["fetch_state"].get("screen_read"):
                return record_tool(
                    "submit_fetch", {"receipt_id": receipt_id},
                    {
                        "status": "recoverable",
                        "error_class": "screen_read_required",
                        "remaining_budget": remaining_budget(),
                    },
                )
            record = next(
                (
                    value for value in calls["receipts"].values()
                    if value["receipt"].get("receipt_id") == receipt_id
                ),
                None,
            )
            if record is None:
                return record_tool(
                    "submit_fetch", {"receipt_id": receipt_id},
                    {"status": "failed", "error_class": "invalid_receipt_id", "remaining_budget": remaining_budget()},
                )
            try:
                validate_submission(record)
            except M2Error as error:
                reason = _safe_error(str(error), "fetch_receipt_validation_failed")
                set_fatal(reason)
                return record_tool(
                    "submit_fetch", {"receipt_id": receipt_id},
                    {"status": "fatal", "error_class": reason, "remaining_budget": remaining_budget()},
                )
            calls["submitted"] = receipt_id
            result = {
                "status": "submitted", "receipt_id": receipt_id,
                "source": record["receipt"]["source"],
                "remaining_budget": remaining_budget(),
            }
            calls["terminal"] = result
            return record_tool("submit_fetch", {"receipt_id": receipt_id}, result)

        def finish_fetch_for_agent(status: str, reason_code: str) -> dict:
            if calls["terminal"] is not None or calls["submitted"] is not None:
                return record_tool(
                    "finish_fetch", {"status": status, "reason_code": reason_code},
                    {"status": "attempt_already_submitted", "error_class": "attempt_already_submitted", "remaining_budget": remaining_budget()},
                )
            if calls["fatal_error"]:
                return record_tool(
                    "finish_fetch", {"status": status, "reason_code": reason_code},
                    {"status": "fatal", "error_class": calls["fatal_error"], "remaining_budget": remaining_budget()},
                )
            if status != "needs_input" or not isinstance(reason_code, str) or not re.fullmatch(
                r"[a-z][a-z0-9_]{0,63}", reason_code
            ):
                return record_tool(
                    "finish_fetch", {"status": status, "reason_code": reason_code},
                    {"status": "failed", "error_class": "invalid_tool_args", "remaining_budget": remaining_budget()},
                )
            result = {
                "status": "needs_input", "reason_code": reason_code,
                "remaining_budget": remaining_budget(),
            }
            calls["terminal"] = result
            return record_tool(
                "finish_fetch", {"status": status, "reason_code": reason_code}, result
            )

        def invoke(context, agent):
            fetch_state = calls["fetch_state"]
            calls.update({
                "tool_seq": 0,
                "source_calls": 0,
                "receipts": {},
                "fatal_error": None,
                "terminal": None,
                "submitted": None,
            })
            fetch_state["fatal_error"] = fetch_state.get("preflight_error")
            fetch_state["screen_read"] = False
            calls["attempt_id"] = context["_attempt_id"]
            calls["attempt_dir"] = context["_attempt_dir"]
            if not calls["fatal_error"]:
                history_error, history_records = validated_history()
                if history_error is not None:
                    raise _M3FetchTerminalError(history_error)
                fetch_state["history_records"] = history_records
            reuse_source = fetch_state.get("reuse_source")
            if isinstance(reuse_source, dict) and not calls["fatal_error"]:
                if prior_receipt(reuse_source.get("source")) is None and not calls["fatal_error"]:
                    set_fatal("fetch_receipt_integrity_failed")

            def read_file(path):
                value = _read_agent_file(workspace, context, fetch_key, next_seq(), path)
                if path == state["screen"][0]["artifact_path"]:
                    fetch_state["screen_read"] = True
                return value
            result = agent({
                **context,
                "_fetch_state": fetch_state,
                "doc_id": doc_id,
                "fetch_source": fetch_source_for_agent,
                "submit_fetch": submit_fetch_for_agent,
                "finish_fetch": finish_fetch_for_agent,
                "allowed_sources": list(allowed_sources),
                "source_priority": list(allowed_sources),
                "existing_receipts": context.get("existing_receipts", []),
                "remaining_budget": remaining_budget(),
                "jurisdiction": doc_id[:2],
                "document_category": "patent_publication",
                "document_format": "pdf_or_html",
                "read_file": read_file,
                "screen_path": state["screen"][0]["artifact_path"],
                "screen_sha256": state["screen"][0]["artifact_sha256"],
            })
            if (
                calls["terminal"] is None
                and isinstance(result, dict)
                and result.get("status") in {"submitted", "needs_input"}
            ):
                calls["terminal"] = result
            return result

        history_error, history_records = validated_history()
        if history_error is not None:
            raise M2Error(history_error)
        calls["fetch_state"]["history_records"] = history_records
        receipt_facts = existing_receipt_facts(history_records)
        calls["fetch_state"]["reuse_source"] = verified_resume_source(history_records)
        attempt_context = {
            "jurisdiction": doc_id[:2],
            "document_category": "patent_publication",
            "document_format": "pdf_or_html",
            "allowed_sources": list(allowed_sources),
            "source_priority": list(allowed_sources),
            "existing_receipts": receipt_facts,
            "remaining_budget": FETCH_SOURCE_LIMIT,
            "_fetch_state": calls["fetch_state"],
        }

        _value, attempt_id, attempt_dir = _m3_model(
            database, workspace, case_id, fetch_key, "fetch", _m3_route(routes, "fetch"),
            profile, capacities["fetch"], invoke,
            agents.get("fetch"),
            None if runtime_candidates is None else runtime_candidates.get("fetch"),
            prompts["fetch"]
            + ("\n\n" + M4_1_RUNTIME_OVERLAY["fetch"] if round_context else "")
            + ("\n\n" + M4_3_RUNTIME_OVERLAY["fetch"] if full_receipt_screening else ""),
            attempt_context=attempt_context,
        )
        try:
            terminal = calls["terminal"]
            if calls["fatal_error"]:
                raise M2Error(calls["fatal_error"])
            if not calls["fetch_state"].get("screen_read"):
                raise M2Error("screen_read_required")
            if not isinstance(terminal, dict):
                raise M2Error("fetch_terminal_missing")
            if terminal.get("status") == "needs_input":
                raise M2Error(
                    f"fetch_needs_input:{_safe_error(terminal.get('reason_code'), 'source_unavailable')}"
                )
            if terminal.get("status") != "submitted":
                raise M2Error("fetch_terminal_missing")
            selected = next(
                (
                    record for record in calls["receipts"].values()
                    if record["receipt"].get("receipt_id") == terminal.get("receipt_id")
                ),
                None,
            )
            if selected is None:
                raise M2Error("fetch_receipt_not_found")
            selected_receipt = selected["receipt"]
            result = {
                "schema_version": 1, "case_id": case_id, "task_key": fetch_key,
                "status": "completed", "doc_id": doc_id,
                "screen_path": state["screen"][0]["artifact_path"],
                "screen_sha256": state["screen"][0]["artifact_sha256"],
                "receipt_path": selected["receipt_artifact"]["relative_path"],
                "receipt_sha256": selected["receipt_artifact"]["sha256"],
                **{key: selected_receipt[key] for key in (
                    "source_path", "source_sha256", "fulltext_path", "fulltext_sha256",
                )},
            }
            artifact = _register_json(
                database, workspace, case_id, fetch_key, attempt_id, attempt_dir,
                "result.json", "fetch_result", result,
            )
        except Exception:
            terminate_attempt(
                database, case_id, fetch_key, attempt_id, "failed",
                error_class=(
                    calls["fatal_error"] or
                    (
                        _safe_error(terminal.get("reason_code"), "fetch_terminal_missing")
                        if isinstance(terminal, dict) and terminal.get("status") == "needs_input"
                        else "fetch_terminal_missing"
                    )
                ),
            )
            raise
        terminate_attempt(database, case_id, fetch_key, attempt_id, "completed")
        select_attempt(
            database, workspace, case_id, fetch_key, attempt_id,
            artifact["relative_path"], artifact["sha256"], actor="coordinator",
            expected_role="fetch", required_task_keys=[screen_key],
        )
        state = _m3_state(
            database, workspace, case_id, round_id, round_context, candidate_position,
            full_receipt_screening,
        )

    if state["compare"] is None:
        compare_key = f"compare:{doc_id}"
        packet = {
            "schema_version": 1, "case_id": case_id, "doc_id": doc_id,
            "inputs": {
                "task_info": [inputs["task_info_path"], inputs["task_info_sha256"]],
                "feature": [inputs["feature_path"], inputs["feature_sha256"]],
                "screen": [state["screen"][0]["artifact_path"], state["screen"][0]["artifact_sha256"]],
                "fetch": [state["fetch"][0]["artifact_path"], state["fetch"][0]["artifact_sha256"]],
                "fulltext": [state["fetch"][1]["fulltext_path"], state["fetch"][1]["fulltext_sha256"]],
            },
        }
        if round_context is not None:
            if full_receipt_screening:
                packet["inputs"]["previous_compares"] = [
                    [item["artifact_path"], item["artifact_sha256"]]
                    for item in round_context["previous_compare_evidence"]
                ]
                packet["inputs"]["previous_coverage"] = [
                    round_context["previous_coverage_path"],
                    round_context["previous_coverage_sha256"],
                ]
            else:
                packet["inputs"]["previous_compare"] = [
                    round_context["previous_compare_path"],
                    round_context["previous_compare_sha256"],
                ]
            packet["round"] = {
                key: round_context[key]
                for key in ("round_id", "search_goal", "source_round_id", "target_feature_ids")
            }
        packet_artifact = {}

        def invoke(context, agent):
            packet_artifact.update(_register_json(
                database, workspace, case_id, compare_key, context["_attempt_id"],
                context["_attempt_dir"], "input_packet.json", "compare_input_packet", packet,
            ))
            tool_seq = 0

            def read_file(path):
                nonlocal tool_seq
                tool_seq += 1
                return _read_agent_file(workspace, context, compare_key, tool_seq, path)

            return agent({
                **context,
                "packet": packet,
                "read_file": read_file,
                "_m3_read_artifact_paths": inputs["_m3_read_artifact_paths"],
            })

        value, attempt_id, attempt_dir = _m3_model(
            database, workspace, case_id, compare_key, "compare", _m3_route(routes, "compare"),
            profile, capacities["compare"], invoke,
            agents.get("compare"),
            None if runtime_candidates is None else runtime_candidates.get("compare"),
            prompts["compare"]
            + (
                "\n\n" + M4_1_RUNTIME_OVERLAY["compare"]
                if round_context and not full_receipt_screening else ""
            )
            + ("\n\n" + M4_3_RUNTIME_OVERLAY["compare"] if full_receipt_screening else ""),
        )
        try:
            if not isinstance(value, dict) or set(value) != {"feature_comparisons"}:
                raise M2Error("Compare Agent result is invalid")
            comparisons = value["feature_comparisons"]
            feature_ids = [item["feature_id"] for item in inputs["feature"]["features"]]
            if not isinstance(comparisons, list) or [
                item.get("feature_id") if isinstance(item, dict) else None for item in comparisons
            ] != feature_ids or any(
                set(item) != {"feature_id", "conclusion", "evidence"}
                or item["conclusion"] not in {"disclosed", "not_disclosed", "uncertain"}
                or not isinstance(item["evidence"], str) or not item["evidence"].strip()
                for item in comparisons
            ):
                raise M2Error("Compare must cover every selected Feature exactly once")
            result = {
                "schema_version": 1, "case_id": case_id, "task_key": compare_key,
                "status": "completed", "source_doc_id": doc_id,
                "packet_path": packet_artifact["relative_path"],
                "packet_sha256": packet_artifact["sha256"],
                "input_hashes": _compare_input_hashes(packet["inputs"]),
                "feature_comparisons": comparisons,
            }
            artifact = _register_json(
                database, workspace, case_id, compare_key, attempt_id, attempt_dir,
                "result.json", "compare_result", result,
            )
        except Exception:
            terminate_attempt(
                database, case_id, compare_key, attempt_id, "failed",
                error_class="compare_validation_failed",
            )
            raise
        terminate_attempt(database, case_id, compare_key, attempt_id, "completed")
        select_attempt(
            database, workspace, case_id, compare_key, attempt_id,
            artifact["relative_path"], artifact["sha256"], actor="coordinator",
            expected_role="compare", required_task_keys=[
                "task-info", "feature", screen_key, fetch_key,
            ],
        )
        state = _m3_state(
            database, workspace, case_id, round_id, round_context, candidate_position,
            full_receipt_screening,
        )
    return {"case_id": case_id, "status": "compare_selected", "task_key": state["compare"][1]["task_key"]}


def _round_pointer(value: tuple[dict, dict] | None) -> dict | None:
    if value is None:
        return None
    selection, result = value
    return {
        "task_key": result["task_key"],
        "attempt_id": selection["attempt_id"],
        "artifact_path": selection["artifact_path"],
        "artifact_sha256": selection["artifact_sha256"],
    }


def _m4_1_round_snapshot(case_id: str, state: Mapping[str, object]) -> dict:
    compare = state["compare"]
    comparisons = [] if compare is None else compare[1]["feature_comparisons"]
    covered = [item["feature_id"] for item in comparisons if item["conclusion"] == "disclosed"]
    gaps = [item["feature_id"] for item in comparisons if item["conclusion"] != "disclosed"]
    context = state["round_context"]
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": f"round-state:{state['round_id']}",
        "round_id": state["round_id"],
        "search_goal": "novelty_search" if context is None else context["search_goal"],
        "source_round_id": None if context is None else context["source_round_id"],
        "target_feature_ids": (
            [item["feature_id"] for item in state["inputs"]["feature"]["features"]]
            if context is None else context["target_feature_ids"]
        ),
        "known_doc_ids": [] if context is None else context["known_doc_ids"],
        "selected": {
            role: _round_pointer(state[role])
            for role in ("search", "screen", "fetch", "compare")
        },
        "covered_feature_ids": covered,
        "gap_feature_ids": gaps if compare is not None else None,
        "round_barrier": "closed" if compare is not None else "open",
        "advancement_evidence": "selected_compare" if compare is not None else None,
    }


def _m4_1_coverage_snapshot(case_id: str, states: Sequence[Mapping[str, object]]) -> dict:
    feature_ids = [
        item["feature_id"] for item in states[0]["inputs"]["feature"]["features"]
    ]
    covered, evidence, round_barriers = set(), [], {}
    for state in states:
        compare = state["compare"]
        round_barriers[state["round_id"]] = "closed" if compare is not None else "open"
        if compare is None:
            continue
        selection, result = compare
        covered.update(
            item["feature_id"]
            for item in result["feature_comparisons"]
            if item["conclusion"] == "disclosed"
        )
        evidence.append({
            "round_id": state["round_id"],
            "task_key": result["task_key"],
            "attempt_id": selection["attempt_id"],
            "artifact_path": selection["artifact_path"],
            "artifact_sha256": selection["artifact_sha256"],
        })
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    closed = bool(evidence) and not gap_ids
    next_state = (
        None if closed
        else "await_selected_compare" if states[-1]["compare"] is None
        else "round_002" if len(states) == 1
        else "m4_2"
    )
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "barrier:patent-coverage",
        "status": "closed" if closed else "open",
        "covered_feature_ids": covered_ids,
        "gap_feature_ids": gap_ids,
        "round_barriers": round_barriers,
        "selected_compare_evidence": evidence,
        "advancement_authority": "validated_selected_compare_only",
        "fixed_patent_round_limit": 2,
        "next_state": next_state,
        "deferred": {
            "paper_pscreen": "not_started_m4_2",
            "parallel_fetch_compare": "not_started_m4_2",
            "judge_report": "not_started_m5",
        },
    }


def _m4_2_candidate_snapshot(case_id: str, states: Sequence[Mapping[str, object]]) -> dict:
    first = states[0]
    search_selection, search_result = first["search"]
    attempted = []
    selected_state = None
    for state in states:
        if state["screen"] is None:
            break
        screen_selection, screen_result = state["screen"]
        attempted.append({
            "candidate_position": state["candidate_position"],
            "doc_id": state["candidate"]["doc_id"],
            "decision": screen_result["decision"],
            "screen": {
                "task_key": screen_result["task_key"],
                "attempt_id": screen_selection["attempt_id"],
                "artifact_path": screen_selection["artifact_path"],
                "artifact_sha256": screen_selection["artifact_sha256"],
            },
        })
        if screen_result["decision"] == "selected":
            selected_state = state
            break
    exhausted = selected_state is None and len(attempted) == len(first["candidate_queue"])
    compare_selected = selected_state is not None and selected_state["compare"] is not None
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": f"candidate-state:{first['round_id']}",
        "round_id": first["round_id"],
        "search": {
            "task_key": search_result["task_key"],
            "attempt_id": search_selection["attempt_id"],
            "artifact_path": search_selection["artifact_path"],
            "artifact_sha256": search_selection["artifact_sha256"],
        },
        "receipt_path": search_result["receipt_path"],
        "receipt_sha256": search_result["receipt_sha256"],
        "ordered_candidates": [
            {"candidate_position": position, "doc_id": candidate["doc_id"]}
            for position, candidate in enumerate(first["candidate_queue"], 1)
        ],
        "attempted": attempted,
        "selected_candidate_position": (
            None if selected_state is None else selected_state["candidate_position"]
        ),
        "next_candidate_position": (
            None if selected_state is not None or exhausted else len(attempted) + 1
        ),
        "status": "selected" if selected_state is not None else "exhausted" if exhausted else "open",
        "next_state": (
            "selected_compare" if compare_selected
            else "await_selected_compare" if selected_state is not None
            else "candidate_queue_exhausted" if exhausted
            else "screen_candidate"
        ),
        "round_barrier": "closed" if compare_selected else "open",
        "advancement_authority": "validated_selected_compare_only",
    }


def _m4_2_coverage_snapshot(
    case_id: str,
    states: Sequence[Mapping[str, object]],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
) -> dict:
    snapshot = _m4_1_coverage_snapshot(case_id, states)
    snapshot.update(
        schema_version=2,
        candidate_queue={
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
    )
    if snapshot["status"] == "open":
        snapshot["next_state"] = (
            "m4_3"
            if candidate_snapshot["next_state"] == "selected_compare"
            else candidate_snapshot["next_state"]
        )
    snapshot["deferred"] = {
        "paper_pscreen": "not_started",
        "parallel_fetch_compare": "not_started_m4_3",
        "judge_report": "not_started_m5",
    }
    return snapshot


def _persist_m4_1_snapshot(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    snapshot: dict,
    required_task_keys: Sequence[str],
) -> dict:
    task_key = snapshot["task_key"]
    current = _selection_json(database, workspace, case_id, task_key)
    if current is not None and current[1] == snapshot:
        return current[0]
    attempt_id, attempt_dir = _start_attempt(
        database, workspace, case_id, task_key, "coordinator", route
    )
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json",
        (
            "round_snapshot"
            if task_key.startswith(("round-state:", "paper-round:"))
            else "candidate_queue_snapshot"
            if task_key.startswith(("candidate-state:", "paper-candidates:"))
            else "common_knowledge_packet"
            if task_key == M52_TASK_KEY
            else "barrier_snapshot"
        ),
        snapshot,
    )
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="coordinator", required_task_keys=required_task_keys,
    )
    return current_selection(database, case_id, task_key)


def _run_m4_2_round(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    agents: Mapping[str, Callable[[dict], object]],
    epo_search: Callable[[dict], object],
    fetch_source: Callable[[dict], object] | Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    prompts: Mapping[str, str],
    *,
    round_id: str,
    round_context: Mapping[str, object] | None,
) -> tuple[dict, dict, dict]:
    states = []
    position = 1
    while True:
        _run_m3(
            database, workspace, case_id, profile, routes, capacities, agents,
            epo_search, fetch_source, runtime_candidates, prompts,
            round_id=round_id, round_context=round_context,
            candidate_position=position,
        )
        state = _m3_state(
            database, workspace, case_id, round_id, round_context, position
        )
        states.append(state)
        snapshot = _m4_2_candidate_snapshot(case_id, states)
        required = [f"search:{round_id}"] + [
            item["screen"]["task_key"] for item in snapshot["attempted"]
        ]
        if state["compare"] is not None:
            required.append(state["compare"][1]["task_key"])
        selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], snapshot, required
        )
        if state["screen"][1]["decision"] == "selected" or snapshot["status"] == "exhausted":
            return state, selection, snapshot
        position += 1


def _m4_2_round_snapshot(
    case_id: str,
    state: Mapping[str, object],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
) -> dict:
    snapshot = _m4_1_round_snapshot(case_id, state)
    snapshot.update(
        schema_version=2,
        candidate_queue={
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
    )
    return snapshot


def _m4_3_states(
    database: Path,
    workspace: Path,
    case_id: str,
    round_id: str = "round_001",
    round_context: Mapping[str, object] | None = None,
) -> list[dict]:
    first = _m3_state(
        database, workspace, case_id, round_id, round_context,
        full_receipt_screening=True,
    )
    if first["search"] is None:
        return [first]
    return [
        _m3_state(
            database, workspace, case_id, round_id, round_context,
            candidate_position=position,
            full_receipt_screening=True,
        )
        for position in range(1, len(first["candidate_queue"]) + 1)
    ]


def _m4_3_latest_attempt(database: Path, case_id: str, task_key: str) -> tuple[str, str] | None:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            """
            SELECT attempt_id, status FROM attempts
            WHERE case_id = ? AND task_key = ?
            ORDER BY started_at DESC, attempt_id DESC LIMIT 1
            """,
            (case_id, task_key),
        ).fetchone()


def _m4_3_new_failed_attempt(
    previous: tuple[str, str] | None, latest: tuple[str, str] | None,
) -> bool:
    return latest is not None and latest[1] == "failed" and (
        previous is None or latest[0] != previous[0]
    )


def _m4_3_candidate_snapshot(case_id: str, states: Sequence[Mapping[str, object]]) -> dict:
    first = states[0]
    if first["search"] is None:
        raise M2Error("M4.3 requires a selected Search receipt")
    _, search_result = first["search"]
    attempted, selected, pending = [], [], []
    screening_open = False
    for state in states:
        screen = state["screen"]
        if screen is None:
            screening_open = True
            pending.append({
                "candidate_position": state["candidate_position"],
                "doc_id": state["candidate"]["doc_id"],
                "next_state": "screen",
            })
            continue
        if screening_open:
            raise M2Error("M4.3 Screen selections must follow the receipt order")
        _, screen_result = screen
        item = {
            "candidate_position": state["candidate_position"],
            "doc_id": state["candidate"]["doc_id"],
            "decision": screen_result["decision"],
            "screen": _round_pointer(screen),
        }
        attempted.append(item)
        if screen_result["decision"] != "selected":
            continue
        item.update(fetch=_round_pointer(state["fetch"]), compare=_round_pointer(state["compare"]))
        selected.append(item)
        if state["fetch"] is None:
            pending.append({
                "candidate_position": state["candidate_position"],
                "doc_id": state["candidate"]["doc_id"],
                "next_state": "fetch",
            })
        elif state["compare"] is None:
            pending.append({
                "candidate_position": state["candidate_position"],
                "doc_id": state["candidate"]["doc_id"],
                "next_state": "compare",
            })
    screening_complete = len(attempted) == len(states)
    if not screening_complete:
        status, next_state, barrier = "screening", "screen_candidate", "open"
    elif not selected:
        status, next_state, barrier = "exhausted", "candidate_queue_exhausted", "open"
    elif pending:
        status, next_state, barrier = "await_selected_compare", "fetch_compare", "open"
    else:
        status, next_state, barrier = "complete", None, "closed"
    return {
        "schema_version": 3,
        "case_id": case_id,
        "task_key": f"candidate-state:m4-3:{first['round_id']}",
        "candidate_mode": "full_receipt_screening",
        "round_id": first["round_id"],
        "search": _round_pointer(first["search"]),
        "receipt_path": search_result["receipt_path"],
        "receipt_sha256": search_result["receipt_sha256"],
        "ordered_candidates": [
            {"candidate_position": position, "doc_id": candidate["doc_id"]}
            for position, candidate in enumerate(first["candidate_queue"], 1)
        ],
        "attempted": attempted,
        "selected": selected,
        "pending": pending,
        "status": status,
        "next_state": next_state,
        "round_barrier": barrier,
        "advancement_authority": "validated_selected_compare_only",
    }


def _m4_3_round_snapshot(
    case_id: str,
    states: Sequence[Mapping[str, object]],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
) -> dict:
    first = states[0]
    feature_ids = [item["feature_id"] for item in first["inputs"]["feature"]["features"]]
    covered = {
        item["feature_id"]
        for state in states
        if state["screen"] is not None
        and state["screen"][1]["decision"] == "selected"
        and state["compare"] is not None
        for item in state["compare"][1]["feature_comparisons"]
        if item["conclusion"] == "disclosed"
    }
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    return {
        "schema_version": 3,
        "case_id": case_id,
        "task_key": f"round-state:m4-3:{first['round_id']}",
        "candidate_mode": "full_receipt_screening",
        "round_id": first["round_id"],
        "search": _round_pointer(first["search"]),
        "candidate_queue": {
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
        "selected": candidate_snapshot["selected"],
        "covered_feature_ids": [feature_id for feature_id in feature_ids if feature_id in covered],
        "gap_feature_ids": gap_ids if candidate_snapshot["round_barrier"] == "closed" else None,
        "round_barrier": candidate_snapshot["round_barrier"],
        "advancement_evidence": (
            "validated_selected_compares" if candidate_snapshot["round_barrier"] == "closed" else None
        ),
    }


def _m4_3_coverage_snapshot(
    case_id: str,
    states: Sequence[Mapping[str, object]],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
    round_selection: Mapping[str, object],
    round_snapshot: Mapping[str, object],
    prior_coverage: Mapping[str, object] | None = None,
) -> dict:
    first = states[0]
    feature_ids = [item["feature_id"] for item in first["inputs"]["feature"]["features"]]
    covered = set() if prior_coverage is None else set(prior_coverage["covered_feature_ids"])
    evidence = [] if prior_coverage is None else list(prior_coverage["selected_compare_evidence"])
    for state in states:
        if (
            state["screen"] is None
            or state["screen"][1]["decision"] != "selected"
            or state["compare"] is None
        ):
            continue
        compare_selection, compare_result = state["compare"]
        covered.update(
            item["feature_id"]
            for item in compare_result["feature_comparisons"]
            if item["conclusion"] == "disclosed"
        )
        evidence.append({
            "candidate_position": state["candidate_position"],
            "doc_id": state["candidate"]["doc_id"],
            "task_key": compare_result["task_key"],
            "attempt_id": compare_selection["attempt_id"],
            "artifact_path": compare_selection["artifact_path"],
            "artifact_sha256": compare_selection["artifact_sha256"],
        })
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    round_closed = candidate_snapshot["round_barrier"] == "closed"
    closed = round_closed and bool(evidence) and not gap_ids
    round_barriers = {} if prior_coverage is None else dict(prior_coverage["round_barriers"])
    round_barriers[first["round_id"]] = candidate_snapshot["round_barrier"]
    return {
        "schema_version": 3,
        "case_id": case_id,
        "task_key": "barrier:patent-coverage:m4-3",
        "candidate_mode": "full_receipt_screening",
        "status": "closed" if closed else "open",
        "covered_feature_ids": covered_ids,
        "gap_feature_ids": gap_ids,
        "round_barriers": round_barriers,
        "selected_compare_evidence": evidence,
        "candidate_queue": {
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
        "round_state": {
            "task_key": round_snapshot["task_key"],
            "attempt_id": round_selection["attempt_id"],
            "artifact_path": round_selection["artifact_path"],
            "artifact_sha256": round_selection["artifact_sha256"],
        },
        "advancement_authority": "validated_selected_compare_only",
        "next_state": None if closed or (
            round_closed and first["round_id"] == "round_002"
        ) else "round_002" if round_closed else candidate_snapshot["next_state"],
        "deferred": {
            "additional_patent_rounds": "not_started_m4_3",
            "paper_pscreen": "not_started_m4_3",
            "judge_report": "not_started_m5",
        },
    }


def _persist_m4_3_snapshots(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    states: Sequence[Mapping[str, object]],
    prior_coverage: Mapping[str, object] | None = None,
) -> tuple[dict, dict, dict, dict, dict, dict]:
    candidate_snapshot = _m4_3_candidate_snapshot(case_id, states)
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, route, candidate_snapshot,
        [candidate_snapshot["search"]["task_key"]]
        + [item["screen"]["task_key"] for item in candidate_snapshot["attempted"]],
    )
    round_snapshot = _m4_3_round_snapshot(
        case_id, states, candidate_selection, candidate_snapshot
    )
    round_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, route, round_snapshot,
        [candidate_snapshot["task_key"]]
        + [item["compare"]["task_key"] for item in candidate_snapshot["selected"]
           if item["compare"] is not None],
    )
    coverage = _m4_3_coverage_snapshot(
        case_id, states, candidate_selection, candidate_snapshot,
        round_selection, round_snapshot, prior_coverage,
    )
    coverage_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, route, coverage, [round_snapshot["task_key"]]
    )
    return (
        candidate_selection, candidate_snapshot, round_selection, round_snapshot,
        coverage_selection, coverage,
    )


def _m4_3_expected_coverage(
    database: Path,
    workspace: Path,
    case_id: str,
    round_id: str,
    round_context: Mapping[str, object] | None = None,
    prior_coverage: Mapping[str, object] | None = None,
) -> tuple[dict, dict]:
    states = _m4_3_states(database, workspace, case_id, round_id, round_context)
    candidate_snapshot = _m4_3_candidate_snapshot(case_id, states)
    candidate = _selection_json(database, workspace, case_id, candidate_snapshot["task_key"])
    if candidate is None or candidate[1] != candidate_snapshot:
        raise M2Error("M4.3 candidate queue does not match coverage")
    round_snapshot = _m4_3_round_snapshot(case_id, states, candidate[0], candidate_snapshot)
    round_state = _selection_json(database, workspace, case_id, round_snapshot["task_key"])
    if round_state is None or round_state[1] != round_snapshot:
        raise M2Error("M4.3 round state does not match coverage")
    return candidate_snapshot, _m4_3_coverage_snapshot(
        case_id, states, candidate[0], candidate_snapshot, round_state[0], round_snapshot,
        prior_coverage,
    )


def _m4_3_resume_context(database: Path, workspace: Path, case_id: str) -> dict | None:
    selected = _selection_json(database, workspace, case_id, "barrier:patent-coverage:m4-3")
    if selected is None:
        return None
    coverage_selection, coverage = selected
    if set(coverage.get("round_barriers", ())) == {"round_001", "round_002"}:
        if coverage.get("next_state") in {"screen_candidate", "fetch_compare"}:
            search = _selection_json(database, workspace, case_id, "search:round_002")
            if search is None:
                raise M2Error("M4.3 round_002 Search is missing")
            context = {key: search[1].get(key) for key in M4_3_CONTEXT_FIELDS}
            path, sha256 = context["previous_coverage_path"], context["previous_coverage_sha256"]
            if not isinstance(path, str) or not isinstance(sha256, str):
                raise M2Error("M4.3 previous coverage pointer is invalid")
            artifact = _registered_artifact(database, workspace, case_id, path, sha256)
            if artifact["task_key"] != "barrier:patent-coverage:m4-3":
                raise M2Error("M4.3 previous coverage pointer is invalid")
            try:
                previous_coverage = json.loads(
                    (workspace / artifact["relative_path"]).read_text(encoding="utf-8")
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise M2Error("M4.3 previous coverage is unreadable") from error
            if not isinstance(previous_coverage, dict):
                raise M2Error("M4.3 previous coverage is invalid")
            previous_queue, expected_previous = _m4_3_expected_coverage(
                database, workspace, case_id, "round_001"
            )
            # previous_a_confirmation/gap_route_id/base_docs/target_features map to this coverage/evidence/gap set.
            expected_context = {
                "round_id": "round_002", "search_goal": "gap_search",
                "source_round_id": "round_001", "target_feature_ids": previous_coverage.get("gap_feature_ids"),
                "known_doc_ids": [item["doc_id"] for item in previous_queue["ordered_candidates"]],
                "previous_compare_evidence": previous_coverage.get("selected_compare_evidence"),
                "previous_coverage_path": path, "previous_coverage_sha256": sha256,
            }
            if (
                previous_coverage != expected_previous
                or context != expected_context
                or coverage != _m4_3_expected_coverage(
                    database, workspace, case_id, "round_002", context, previous_coverage
                )[1]
            ):
                raise M2Error("M4.3 round_002 coverage does not match selected evidence")
            return {"round_id": "round_002", "round_context": context, "prior_coverage": previous_coverage}
        if coverage.get("next_state") not in {None, "candidate_queue_exhausted"}:
            raise M2Error("M4.3 coverage next state is invalid")
        return {"result": {
            "case_id": case_id,
            "status": "m4_3_coverage_closed" if coverage.get("status") == "closed"
            else "m4_3_candidate_queue_exhausted",
            "next_state": coverage["next_state"],
            "barrier_path": coverage_selection["artifact_path"],
            "barrier_sha256": coverage_selection["artifact_sha256"],
            "failed_doc_ids": [],
        }}
    candidate_snapshot, expected_coverage = _m4_3_expected_coverage(
        database, workspace, case_id, "round_001"
    )
    if coverage != expected_coverage:
        raise M2Error("M4.3 coverage barrier does not match selected evidence")
    next_state = coverage["next_state"]
    if next_state == "round_002":
        # previous_a_confirmation/gap_route_id/base_docs/target_features map to coverage/evidence/gaps.
        return {
            "round_id": "round_002",
            "round_context": {
                "round_id": "round_002", "search_goal": "gap_search",
                "source_round_id": "round_001", "target_feature_ids": coverage["gap_feature_ids"],
                "known_doc_ids": [item["doc_id"] for item in candidate_snapshot["ordered_candidates"]],
                "previous_compare_evidence": coverage["selected_compare_evidence"],
                "previous_coverage_path": coverage_selection["artifact_path"],
                "previous_coverage_sha256": coverage_selection["artifact_sha256"],
            },
            "prior_coverage": coverage,
        }
    if next_state in {"screen_candidate", "fetch_compare"}:
        return {"round_id": "round_001", "round_context": None, "prior_coverage": None}
    if next_state in {None, "candidate_queue_exhausted"}:
        return {"result": {
            "case_id": case_id,
            "status": "m4_3_coverage_closed" if coverage["status"] == "closed"
            else "m4_3_candidate_queue_exhausted",
            "next_state": next_state,
            "barrier_path": coverage_selection["artifact_path"],
            "barrier_sha256": coverage_selection["artifact_sha256"],
            "failed_doc_ids": [],
        }}
    raise M2Error("M4.3 coverage next state is invalid")


def _run_m4_3(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    agents: Mapping[str, Callable[[dict], object]],
    epo_search: Callable[[dict], object],
    fetch_source: Callable[[dict], object] | Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    prompts: Mapping[str, str],
    *,
    round_id: str = "round_001",
    round_context: Mapping[str, object] | None = None,
    prior_coverage: Mapping[str, object] | None = None,
) -> dict:
    states = _m4_3_states(database, workspace, case_id, round_id, round_context)
    if states[0]["search"] is None:
        screen_key = f"screen:{round_id}"
        previous = _m4_3_latest_attempt(database, case_id, screen_key)
        try:
            _run_m3(
                database, workspace, case_id, profile, routes, capacities, agents,
                epo_search, fetch_source, runtime_candidates, prompts,
                round_id=round_id, round_context=round_context,
                full_receipt_screening=True, stop_after_screen=True,
            )
        except sqlite3.Error:
            raise
        except Exception:
            states = _m4_3_states(database, workspace, case_id, round_id, round_context)
            if (
                states[0]["search"] is None
                or not _m4_3_new_failed_attempt(
                    previous, _m4_3_latest_attempt(database, case_id, screen_key)
                )
            ):
                raise
            _, snapshot, _, _, coverage_selection, coverage = _persist_m4_3_snapshots(
                database, workspace, case_id, routes["coordinator"], states, prior_coverage
            )
            return {
                "case_id": case_id,
                "status": "m4_3_round_barrier_open",
                "next_state": coverage["next_state"],
                "barrier_path": coverage_selection["artifact_path"],
                "barrier_sha256": coverage_selection["artifact_sha256"],
                "candidate_status": snapshot["status"],
            }
        states = _m4_3_states(database, workspace, case_id, round_id, round_context)

    for state in states:
        if state["screen"] is not None:
            continue
        screen_key = (
            f"screen:{round_id}"
            if state["candidate_position"] == 1
            else f"screen:{round_id}:candidate_{state['candidate_position']:03d}"
        )
        previous = _m4_3_latest_attempt(database, case_id, screen_key)
        try:
            _run_m3(
                database, workspace, case_id, profile, routes, capacities, agents,
                epo_search, fetch_source, runtime_candidates, prompts,
                round_id=round_id, round_context=round_context,
                candidate_position=state["candidate_position"],
                full_receipt_screening=True, stop_after_screen=True,
            )
        except sqlite3.Error:
            raise
        except Exception:
            latest = _m4_3_latest_attempt(database, case_id, screen_key)
            if not _m4_3_new_failed_attempt(previous, latest):
                raise
            states = _m4_3_states(database, workspace, case_id, round_id, round_context)
            _, snapshot, _, _, coverage_selection, coverage = _persist_m4_3_snapshots(
                database, workspace, case_id, routes["coordinator"], states, prior_coverage
            )
            return {
                "case_id": case_id,
                "status": "m4_3_round_barrier_open",
                "next_state": coverage["next_state"],
                "barrier_path": coverage_selection["artifact_path"],
                "barrier_sha256": coverage_selection["artifact_sha256"],
                "candidate_status": snapshot["status"],
            }
        states = _m4_3_states(database, workspace, case_id, round_id, round_context)

    _, snapshot, _, _, coverage_selection, coverage = _persist_m4_3_snapshots(
        database, workspace, case_id, routes["coordinator"], states, prior_coverage
    )
    if snapshot["status"] == "exhausted":
        return {
            "case_id": case_id,
            "status": "m4_3_candidate_queue_exhausted",
            "next_state": coverage["next_state"],
            "barrier_path": coverage_selection["artifact_path"],
            "barrier_sha256": coverage_selection["artifact_sha256"],
        }

    selected_states = [
        state for state in states
        if state["screen"] is not None and state["screen"][1]["decision"] == "selected"
        and state["compare"] is None
    ]
    failures = []
    if selected_states:
        # ponytail: ten stdlib workers match the existing Fetch and Compare capacity ceiling.
        with ThreadPoolExecutor(max_workers=min(10, len(selected_states))) as executor:
            futures = []
            for state in selected_states:
                doc_id = state["candidate"]["doc_id"]
                task_keys = (
                    f"fetch:{doc_id}",
                    f"compare:{doc_id}",
                )
                previous = {
                    task_key: _m4_3_latest_attempt(database, case_id, task_key)
                    for task_key in task_keys
                }
                future = _submit_with_context(
                    executor,
                    _run_m3,
                    database, workspace, case_id, profile, routes, capacities, agents,
                    epo_search, fetch_source, runtime_candidates, prompts,
                    round_id=round_id, round_context=round_context,
                    candidate_position=state["candidate_position"],
                    full_receipt_screening=True,
                )
                futures.append((state, task_keys, previous, future))
            for state, task_keys, previous, future in futures:
                try:
                    future.result()
                except sqlite3.Error:
                    raise
                except Exception:
                    if not any(
                        _m4_3_new_failed_attempt(
                            previous[task_key],
                            _m4_3_latest_attempt(database, case_id, task_key),
                        )
                        for task_key in task_keys
                    ):
                        raise
                    failures.append(state["candidate"]["doc_id"])

    states = _m4_3_states(database, workspace, case_id, round_id, round_context)
    _, snapshot, _, _, coverage_selection, coverage = _persist_m4_3_snapshots(
        database, workspace, case_id, routes["coordinator"], states, prior_coverage
    )
    if coverage["status"] == "closed":
        status = "m4_3_coverage_closed"
    elif snapshot["round_barrier"] == "closed":
        status = "m4_3_round_complete"
    else:
        status = "m4_3_round_barrier_open"
    return {
        "case_id": case_id,
        "status": status,
        "next_state": coverage["next_state"],
        "barrier_path": coverage_selection["artifact_path"],
        "barrier_sha256": coverage_selection["artifact_sha256"],
        "failed_doc_ids": failures,
    }


def _attempt_execution_snapshot(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    route: Mapping[str, object],
    role: str,
) -> dict:
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute(
            "SELECT execution_version, candidate_position, "
            "(SELECT route_step FROM model_calls AS m "
            " WHERE m.case_id = attempts.case_id AND m.task_key = attempts.task_key "
            "   AND m.attempt_id = attempts.attempt_id "
            " ORDER BY m.call_seq DESC LIMIT 1) "
            "FROM attempts "
            "WHERE case_id = ? AND task_key = ? AND attempt_id = ?",
            (case_id, task_key, attempt_id),
        ).fetchone()
    if row is None:
        raise M2Error("attempt execution snapshot is missing")
    execution_version, candidate_position, route_step = row
    candidates = _route_candidates(route)
    if not 1 <= candidate_position <= len(candidates):
        raise M2Error("attempt route candidate is invalid")
    candidate = candidates[candidate_position - 1]
    return {
        "agent": role,
        "model_alias": candidate["model_alias"],
        "model": candidate["model"] or candidate["model_alias"],
        "effort_requested": candidate["reasoning_effort_requested"],
        "effort_applied": candidate["reasoning_effort_applied"],
        "actual_provider": candidate["provider"],
        "protocol": candidate["protocol"],
        "config_sha256": route["config_sha256"],
        "execution_version": execution_version,
        "candidate_position": candidate_position,
        "route_step": route_step or ("primary" if candidate_position == 1 else "fallback"),
    }


def _paper_selected(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    inputs: Mapping[str, object],
) -> tuple[dict, dict, list[dict]] | None:
    task_key = f"paper:{paper_round_id}"
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        return None
    selection, result = selected
    required = {
        "schema_version", "case_id", "task_key", "role", "status", "paper_round_id",
        "paper_search_goal", "enriched_candidates_path", "enriched_candidates_sha256",
        "input_contract", "input_contract_sha256",
        "candidate_count", "excluded_duplicate_count", "tool_call_count",
        "successful_tool_call_count", "tool_counts", "execution",
    }
    if (
        set(result) != required or result["schema_version"] != 1
        or result["case_id"] != case_id or result["task_key"] != task_key
        or result["role"] != "paper" or result["status"] != "completed"
        or result["paper_round_id"] != paper_round_id
        or result["paper_search_goal"] != inputs["paper_search_goal"]
    ):
        raise M2Error("selected Paper result is invalid")
    _paper_assert_contract(result, inputs, "selected Paper result")
    log = _registered_artifact(
        database, workspace, case_id,
        result["enriched_candidates_path"], result["enriched_candidates_sha256"],
    )
    if log["task_key"] != task_key or log["attempt_id"] != selection["attempt_id"]:
        raise M2Error("selected Paper enriched log belongs to another attempt")
    try:
        log_value = json.loads(
            (workspace / log["relative_path"]).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("selected Paper enriched log is unreadable") from error
    candidates = _validate_paper_log(
        log_value, case_id, task_key, paper_round_id, inputs
    )
    if result["candidate_count"] != len(candidates):
        raise M2Error("selected Paper candidate count does not match its log")
    return selection, result, candidates


def _paper_reuse_source(
    database: Path,
    workspace: Path,
    case_id: str,
    task_key: str,
    paper_round_id: str,
    inputs: Mapping[str, object],
) -> tuple[str, dict, list[dict]] | None:
    with closing(sqlite3.connect(database)) as connection:
        attempts = connection.execute(
            "SELECT attempt_id FROM attempts WHERE case_id = ? AND task_key = ? "
            "AND status = 'failed' ORDER BY started_at DESC, attempt_id DESC",
            (case_id, task_key),
        ).fetchall()
    for (attempt_id,) in attempts:
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute(
                "SELECT relative_path, sha256 FROM artifacts "
                "WHERE case_id = ? AND task_key = ? AND attempt_id = ? "
                "AND kind = 'enriched_candidate_log' ORDER BY relative_path LIMIT 1",
                (case_id, task_key, attempt_id),
            ).fetchone()
        if row is None:
            continue
        artifact = _registered_artifact(database, workspace, case_id, row[0], row[1])
        try:
            value = json.loads((workspace / artifact["relative_path"]).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        try:
            candidates = _validate_paper_log(value, case_id, task_key, paper_round_id)
            _paper_assert_contract(value, inputs, "reused Paper log")
        except M2Error:
            continue
        return attempt_id, value, candidates
    return None


def _paper_stage(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    paper_agent: Callable[[dict], object] | None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
    gap_context: Mapping[str, object] | None,
    paper_loop_context: Mapping[str, object] | None = None,
    known_title_keys: Sequence[str] | None = None,
) -> tuple[dict, dict, list[dict]]:
    inputs = _paper_inputs(
        database, workspace, case_id, paper_round_id, paper_search_goal,
        known_paper_ids, known_dois, gap_context,
        paper_loop_context,
        known_title_keys=known_title_keys,
    )
    existing = _paper_selected(database, workspace, case_id, paper_round_id, inputs)
    if existing is not None:
        return existing
    task_key = f"paper:{paper_round_id}"
    reuse = _paper_reuse_source(
        database, workspace, case_id, task_key, paper_round_id, inputs
    )
    if reuse is not None:
        source_attempt_id, log_value, candidates = reuse
        with capacities["paper"]:
            attempt_id, attempt_dir = _start_attempt(
                database, workspace, case_id, task_key, "paper",
                _paper_route(routes, "paper"), execution_mode="reuse",
                source_attempt_id=source_attempt_id,
            )
            try:
                log_artifact = _register_json(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "enriched_candidates.json", "enriched_candidate_log", log_value,
                )
                result = {
                    "schema_version": 1,
                    "case_id": case_id,
                    "task_key": task_key,
                    "role": "paper",
                    "status": "completed",
                    "paper_round_id": paper_round_id,
                    "paper_search_goal": paper_search_goal,
                    "input_contract": inputs["input_contract"],
                    "input_contract_sha256": inputs["input_contract_sha256"],
                    "enriched_candidates_path": log_artifact["relative_path"],
                    "enriched_candidates_sha256": log_artifact["sha256"],
                    "candidate_count": len(candidates),
                    "excluded_duplicate_count": log_value["excluded_duplicate_count"],
                    "tool_call_count": log_value["tool_call_count"],
                    "successful_tool_call_count": log_value["successful_tool_call_count"],
                    "tool_counts": log_value["tool_counts"],
                    "execution": {
                        **_attempt_execution_snapshot(
                            database, case_id, task_key, attempt_id,
                            _paper_route(routes, "paper"), "paper",
                        ),
                        "execution_mode": "reuse",
                        "source_attempt_id": source_attempt_id,
                    },
                }
                result_artifact = _register_json(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "result.json", "paper_result", result,
                )
            except Exception:
                terminate_attempt(
                    database, case_id, task_key, attempt_id, "failed",
                    error_class="paper_reuse_failed",
                )
                raise
            terminate_attempt(database, case_id, task_key, attempt_id, "completed")
            select_attempt(
                database, workspace, case_id, task_key, attempt_id,
                result_artifact["relative_path"], result_artifact["sha256"],
                actor="coordinator", expected_role="paper",
                required_task_keys=["task-info", "feature"],
            )
        return current_selection(database, case_id, task_key), result, candidates
    call_state = {"calls": None}

    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        context["_paper_tool_seq"] = next_seq
        context["_paper_reads"] = set()
        context["_paper_required_paths"] = list(inputs["_paper_required_paths"])
        context["_paper_read_artifact_paths"] = dict(inputs["_paper_read_artifact_paths"])
        context["_paper_read_hashes"] = dict(inputs["_paper_read_hashes"])
        context["read_file"] = lambda path: _paper_read_file(
            workspace, context, path, next_seq()
        )
        tool_functions, calls = _paper_tools(
            database, case_id, task_key, profile, context,
        )
        call_state["calls"] = calls
        context["paper_tool_functions"] = tool_functions
        context.update(tool_functions)
        return agent(context)

    context = {
        **inputs,
        "paper_tools": paper_tools,
        "execution_profile": profile,
        "workspace": str(workspace),
    }
    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, task_key,
        _paper_route(routes, "paper"), profile, capacities["paper"], invoke,
        paper_agent,
        None if runtime_candidates is None else runtime_candidates.get("paper"),
        _paper_prompt(), context, "paper", create_langchain_paper_agent,
    )
    try:
        candidates = _paper_validate_agent_result(value)
        calls = call_state["calls"]
        if not isinstance(calls, Mapping) or int(calls["successful"]) < 1:
            raise M2Error("paper_mcp_unavailable")
        _paper_bind_candidates(candidates, calls["candidate_records"])
        prior = _paper_prior_candidates(database, workspace, case_id, task_key)
        candidates, excluded = _paper_deduplicate(
            candidates,
            [*inputs["known_paper_ids"], *(item["paper_id"] for item in prior)],
            [*inputs["known_dois"], *(item["doi"] for item in prior if item["doi"] is not None)],
            [
                *inputs.get("known_title_keys", ()),
                *[_paper_title_key(item["title"]) for item in prior],
            ],
        )
        log_value = _paper_log_value(
            case_id, task_key, paper_round_id, candidates,
            excluded_duplicate_count=excluded, tool_calls=calls,
            input_contract=inputs["input_contract"],
            input_contract_sha256=inputs["input_contract_sha256"],
        )
        log_artifact = _register_json(
            database, workspace, case_id, task_key, attempt_id, attempt_dir,
            "enriched_candidates.json", "enriched_candidate_log", log_value,
        )
        result = {
            "schema_version": 1,
            "case_id": case_id,
            "task_key": task_key,
            "role": "paper",
            "status": "completed",
            "paper_round_id": paper_round_id,
            "paper_search_goal": paper_search_goal,
            "input_contract": inputs["input_contract"],
            "input_contract_sha256": inputs["input_contract_sha256"],
            "enriched_candidates_path": log_artifact["relative_path"],
            "enriched_candidates_sha256": log_artifact["sha256"],
            "candidate_count": len(candidates),
            "excluded_duplicate_count": excluded,
            "tool_call_count": calls["count"],
            "successful_tool_call_count": calls["successful"],
            "tool_counts": dict(sorted(calls["tool_counts"].items())),
            "execution": _attempt_execution_snapshot(
                database, case_id, task_key, attempt_id,
                _paper_route(routes, "paper"), "paper",
            ),
        }
        result_artifact = _register_json(
            database, workspace, case_id, task_key, attempt_id, attempt_dir,
            "result.json", "paper_result", result,
        )
    except Exception as error:
        terminate_attempt(
            database, case_id, task_key, attempt_id, "failed",
            error_class=_safe_error(str(error), "paper_validation_failed"),
        )
        raise
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        result_artifact["relative_path"], result_artifact["sha256"],
        actor="coordinator", expected_role="paper",
        required_task_keys=["task-info", "feature"],
    )
    return (
        current_selection(database, case_id, task_key), result, candidates
    )


def _pscreen_item(value: object, candidates: Mapping[str, dict], feature_ids: Sequence[str]) -> dict:
    if not isinstance(value, Mapping) or set(value) != {
        "external_doc_id", "npl_id", "doi", "matched_feature_ids", "reason_code",
    }:
        raise M2Error("PScreen item schema is invalid")
    external = _paper_safe_id(value["external_doc_id"])
    candidate = candidates.get(external)
    if candidate is None or value["npl_id"] != f"NPL:{external}":
        raise M2Error("PScreen item does not map to a Paper candidate")
    doi = _paper_doi(value["doi"])
    if doi != candidate["doi"]:
        raise M2Error("PScreen DOI does not match the Paper candidate")
    features = value["matched_feature_ids"]
    if (
        not isinstance(features, list)
        or len(features) != len(set(features))
        or any(item not in feature_ids for item in features)
    ):
        raise M2Error("PScreen matched_feature_ids are invalid")
    reason = value["reason_code"]
    if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
        raise M2Error("PScreen reason_code is invalid")
    return {
        "external_doc_id": external,
        "npl_id": f"NPL:{external}",
        "doi": doi,
        "matched_feature_ids": list(features),
        "reason_code": reason,
    }


def _pscreen_validate_agent_result(
    value: object, candidates: Sequence[dict], feature_ids: Sequence[str]
) -> dict:
    fields = {"schema_version", "status", "high_relevance", "not_relevant", "blocked_fulltext", "need_fulltext"}
    if not isinstance(value, Mapping) or set(value) != fields:
        raise M2Error("PScreen Agent result schema is invalid")
    if value["schema_version"] != 1 or value["status"] != "completed":
        raise M2Error("PScreen Agent result status is invalid")
    by_id = {item["external_doc_id"]: item for item in candidates}
    normalized = {}
    for category in ("high_relevance", "not_relevant", "blocked_fulltext", "need_fulltext"):
        items = value[category]
        if not isinstance(items, list):
            raise M2Error(f"PScreen {category} must be an array")
        normalized[category] = [_pscreen_item(item, by_id, feature_ids) for item in items]
    primary = [
        item for category in ("high_relevance", "not_relevant", "blocked_fulltext")
        for item in normalized[category]
    ]
    primary_ids = [item["external_doc_id"] for item in primary]
    expected_ids = set(by_id)
    if len(primary_ids) != len(set(primary_ids)) or set(primary_ids) != expected_ids:
        raise M2Error("PScreen categories do not cover every Paper candidate exactly once")
    high = {item["external_doc_id"]: item for item in normalized["high_relevance"]}
    for item in normalized["high_relevance"]:
        if item["doi"] is None or not item["matched_feature_ids"]:
            raise M2Error("high_relevance requires DOI and matched features")
    for item in normalized["not_relevant"]:
        if item["matched_feature_ids"]:
            raise M2Error("not_relevant cannot carry matched features")
    for item in normalized["blocked_fulltext"]:
        if item["doi"] is None and item["reason_code"] != "doi_missing":
            raise M2Error("missing DOI must use reason_code=doi_missing")
        if item["matched_feature_ids"]:
            raise M2Error("blocked_fulltext cannot carry matched features")
    need_ids = []
    for item in normalized["need_fulltext"]:
        external = item["external_doc_id"]
        need_ids.append(external)
        if item["doi"] is None or not item["matched_feature_ids"] or external not in high:
            raise M2Error("need_fulltext must map to high_relevance with DOI and features")
        if item["matched_feature_ids"] != high[external]["matched_feature_ids"]:
            raise M2Error("need_fulltext feature mapping does not match high_relevance")
    if len(need_ids) != len(set(need_ids)):
        raise M2Error("need_fulltext contains duplicate candidates")
    if set(need_ids) != set(high):
        raise M2Error("need_fulltext must contain every high_relevance candidate")
    blocked_ids = {item["external_doc_id"] for item in normalized["blocked_fulltext"]}
    for candidate in candidates:
        if candidate["doi"] is None and candidate["external_doc_id"] not in blocked_ids:
            raise M2Error("candidate without DOI must be blocked_fulltext")
    return normalized


def _pscreen_selected(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
    candidates: Sequence[dict],
    feature_ids: Sequence[str],
    paper_inputs: Mapping[str, object],
) -> tuple[dict, dict] | None:
    task_key = f"pscreen:{paper_round_id}"
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        return None
    selection, result = selected
    required = {
        "schema_version", "case_id", "task_key", "role", "status", "paper_round_id",
        "paper_result_path", "paper_result_sha256", "enriched_candidates_path",
        "enriched_candidates_sha256", "execution", "high_relevance", "not_relevant",
        "blocked_fulltext", "need_fulltext", "input_contract",
        "input_contract_sha256",
    }
    if (
        set(result) != required or result["schema_version"] != 1
        or result["case_id"] != case_id or result["task_key"] != task_key
        or result["role"] != "pscreen" or result["status"] != "completed"
        or result["paper_round_id"] != paper_round_id
        or result["paper_result_path"] != paper_selection["artifact_path"]
        or result["paper_result_sha256"] != paper_selection["artifact_sha256"]
        or result["enriched_candidates_path"] != paper_result["enriched_candidates_path"]
        or result["enriched_candidates_sha256"] != paper_result["enriched_candidates_sha256"]
    ):
        raise M2Error("selected PScreen result is invalid")
    expected_contract = _pscreen_input_contract(
        paper_inputs, paper_selection, paper_result,
    )
    _paper_assert_contract(
        result,
        {
            "input_contract": expected_contract,
            "input_contract_sha256": _paper_contract_sha256(expected_contract),
        },
        "selected PScreen result",
    )
    normalized = _pscreen_validate_agent_result(
        {"schema_version": 1, "status": "completed", **{
            category: result[category]
            for category in ("high_relevance", "not_relevant", "blocked_fulltext", "need_fulltext")
        }},
        candidates, feature_ids,
    )
    return selection, {**result, **normalized}


def _pscreen_stage(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    pscreen_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
    candidates: Sequence[dict],
    feature_ids: Sequence[str],
    paper_inputs: Mapping[str, object],
    *,
    paper_round_id: str,
) -> tuple[dict, dict]:
    existing = _pscreen_selected(
        database, workspace, case_id, paper_round_id,
        paper_selection, paper_result, candidates, feature_ids, paper_inputs,
    )
    if existing is not None:
        return existing
    task_key = f"pscreen:{paper_round_id}"
    read_hashes = {
        "task_info.json": paper_inputs["task_info_sha256"],
        paper_result["enriched_candidates_path"]: paper_result["enriched_candidates_sha256"],
        paper_selection["artifact_path"]: paper_selection["artifact_sha256"],
    }
    read_hashes[paper_inputs["feature_path"]] = paper_inputs["feature_sha256"]
    read_paths = list(read_hashes)
    read_artifacts = {
        **paper_inputs["_paper_read_artifact_paths"],
        paper_inputs["feature_path"]: paper_inputs["feature_path"],
        paper_result["enriched_candidates_path"]: paper_result["enriched_candidates_path"],
        paper_selection["artifact_path"]: paper_selection["artifact_path"],
    }
    input_contract = _pscreen_input_contract(
        paper_inputs, paper_selection, paper_result,
    )
    input_contract_sha256 = _paper_contract_sha256(input_contract)
    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        context["_paper_tool_seq"] = next_seq
        context["_paper_reads"] = set()
        context["_paper_required_paths"] = read_paths
        context["_paper_read_artifact_paths"] = read_artifacts
        context["_paper_read_hashes"] = read_hashes
        context["read_file"] = lambda path: _paper_read_file(
            workspace, context, path, next_seq()
        )
        return agent(context)

    context = {
        "case_id": case_id,
        "paper_round_id": paper_round_id,
        "paper_search_goal": paper_inputs["paper_search_goal"],
        "task_info_path": "task_info.json",
        "task_info_sha256": paper_inputs["task_info_sha256"],
        "feature_path": paper_inputs["feature_path"],
        "feature_sha256": paper_inputs["feature_sha256"],
        "paper_result_path": paper_selection["artifact_path"],
        "paper_result_sha256": paper_selection["artifact_sha256"],
        "enriched_candidates_path": paper_result["enriched_candidates_path"],
        "enriched_candidates_sha256": paper_result["enriched_candidates_sha256"],
        "known_paper_ids": paper_inputs["known_paper_ids"],
        "known_dois": paper_inputs["known_dois"],
        "input_contract": input_contract,
        "input_contract_sha256": input_contract_sha256,
        "execution_profile": profile,
        "workspace": str(workspace),
        "_paper_required_paths": read_paths,
        "_pscreen_candidates": list(candidates),
        "_pscreen_feature_ids": list(feature_ids),
    }
    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, task_key,
        _paper_route(routes, "pscreen"), profile, capacities["pscreen"],
        invoke,
        pscreen_agent,
        None if runtime_candidates is None else runtime_candidates.get("pscreen"),
        _pscreen_prompt(), context, "pscreen", create_langchain_pscreen_agent,
    )
    try:
        normalized = _pscreen_validate_agent_result(value, candidates, feature_ids)
        result = {
            "schema_version": 1,
            "case_id": case_id,
            "task_key": task_key,
            "role": "pscreen",
            "status": "completed",
            "paper_round_id": paper_round_id,
            "input_contract": input_contract,
            "input_contract_sha256": input_contract_sha256,
            "paper_result_path": paper_selection["artifact_path"],
            "paper_result_sha256": paper_selection["artifact_sha256"],
            "enriched_candidates_path": paper_result["enriched_candidates_path"],
            "enriched_candidates_sha256": paper_result["enriched_candidates_sha256"],
            **normalized,
            "execution": _attempt_execution_snapshot(
                database, case_id, task_key, attempt_id,
                _paper_route(routes, "pscreen"), "pscreen",
            ),
        }
        artifact = _register_json(
            database, workspace, case_id, task_key, attempt_id, attempt_dir,
            "result.json", "pscreen_result", result,
        )
    except Exception as error:
        terminate_attempt(
            database, case_id, task_key, attempt_id, "failed",
            error_class=_safe_error(str(error), "pscreen_validation_failed"),
        )
        raise
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="pscreen",
        required_task_keys=["task-info", "feature", f"paper:{paper_round_id}"],
    )
    return current_selection(database, case_id, task_key), result


def _m4_4_pointer(selection: Mapping[str, object], result: Mapping[str, object]) -> dict:
    return {
        "task_key": result["task_key"],
        "attempt_id": selection["attempt_id"],
        "artifact_path": selection["artifact_path"],
        "artifact_sha256": selection["artifact_sha256"],
    }


def _m4_4_candidate_snapshot(
    case_id: str,
    paper_round_id: str,
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
    pscreen_selection: Mapping[str, object],
    pscreen_result: Mapping[str, object],
    candidates: Sequence[dict],
) -> dict:
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": f"paper-candidates:{paper_round_id}",
        "paper_round_id": paper_round_id,
        "ordered_candidates": [
            {
                "external_doc_id": item["external_doc_id"],
                "npl_id": item["npl_id"],
                "doi": item["doi"],
                "title": item["title"],
            }
            for item in candidates
        ],
        "paper": _m4_4_pointer(paper_selection, paper_result),
        "pscreen": _m4_4_pointer(pscreen_selection, pscreen_result),
        "round_barrier": "closed",
        "advancement_authority": "validated_selected_paper_and_pscreen_only",
    }


def _m4_4_round_snapshot(
    case_id: str,
    paper_round_id: str,
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
    pscreen_selection: Mapping[str, object],
    pscreen_result: Mapping[str, object],
) -> dict:
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": f"paper-round:{paper_round_id}",
        "paper_round_id": paper_round_id,
        "selected": {
            "paper": _m4_4_pointer(paper_selection, paper_result),
            "pscreen": _m4_4_pointer(pscreen_selection, pscreen_result),
        },
        "candidate_snapshot": {
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
        "round_barrier": "closed",
        "advancement_authority": "validated_selected_paper_and_pscreen_only",
    }


def _m4_4_barrier_snapshot(
    case_id: str,
    paper_round_id: str,
    paper_selection: Mapping[str, object],
    paper_result: Mapping[str, object],
    pscreen_selection: Mapping[str, object],
    pscreen_result: Mapping[str, object],
    round_selection: Mapping[str, object],
    round_snapshot: Mapping[str, object],
) -> dict:
    need = sorted(
        [dict(item) for item in pscreen_result["need_fulltext"]],
        key=lambda item: item["external_doc_id"],
    )
    blocked = sorted(
        [dict(item) for item in pscreen_result["blocked_fulltext"]],
        key=lambda item: item["external_doc_id"],
    )
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "barrier:paper-pscreen",
        "paper_round_id": paper_round_id,
        "status": "closed",
        "round_barrier": "closed",
        "selected": {
            "paper": _m4_4_pointer(paper_selection, paper_result),
            "pscreen": _m4_4_pointer(pscreen_selection, pscreen_result),
        },
        "round_state": {
            "task_key": round_snapshot["task_key"],
            "attempt_id": round_selection["attempt_id"],
            "artifact_path": round_selection["artifact_path"],
            "artifact_sha256": round_selection["artifact_sha256"],
        },
        "need_fulltext": need,
        "blocked_fulltext": blocked,
        "advancement_authority": "validated_selected_paper_and_pscreen_only",
        "deferred": {
            "doi_fetch_compare": "not_started_m4_4",
            "additional_paper_rounds_and_stagnation": "not_started_m4_4",
            "manual_fulltext_barrier": "not_started_m4_4",
            "gap_source_routing_merge": "not_started_m4_4",
            "judge_report": "not_started_m5",
        },
    }


def _m48_round_token(paper_round_id: object) -> str:
    if not isinstance(paper_round_id, str) or not re.fullmatch(
        r"[A-Za-z0-9._-]{1,64}", paper_round_id
    ):
        raise M2Error("M4.8 paper round id is not path-safe")
    return paper_round_id


def _m48_external_doc_id(value: object) -> str:
    if not isinstance(value, str):
        raise M2Error("M4.8 doc_id is required")
    value = value.strip()
    if value.startswith("NPL:"):
        value = value[4:]
    return _paper_safe_id(value)


def _m48_namespace(paper_round_id: str, external_doc_id: str) -> dict[str, str]:
    round_token = _m48_round_token(paper_round_id)
    external = _paper_safe_id(external_doc_id)
    return {
        "fetch_task_key": f"fetch_NPL:{round_token}:{external}",
        "compare_task_key": f"compare_NPL:{round_token}:{external}",
        "input_task_key": f"paper-fetch-input:{round_token}:{external}",
        "candidate_task_key": f"candidate-state:m4-8:{round_token}:{external}",
        "barrier_task_key": f"barrier:paper-fetch-compare:m4-8:{round_token}:{external}",
        "manual_barrier_task_key": f"barrier:manual-paper-pdf:m4-8:{round_token}:{external}",
    }


def _m45_fetch_task_key(chain: Mapping[str, object]) -> str:
    value = chain.get("fetch_task_key")
    return value if isinstance(value, str) else f"fetch_NPL_{chain['external_doc_id']}"


def _m45_compare_task_key(chain: Mapping[str, object]) -> str:
    value = chain.get("compare_task_key")
    return value if isinstance(value, str) else f"compare_NPL_{chain['external_doc_id']}"


def _m45_candidate_task_key(chain: Mapping[str, object]) -> str:
    value = chain.get("candidate_task_key")
    return value if isinstance(value, str) else f"candidate-state:m4-6:{chain['paper_round_id']}"


def _m45_barrier_task_key(chain: Mapping[str, object]) -> str:
    value = chain.get("barrier_task_key")
    return value if isinstance(value, str) else f"barrier:paper-fetch-compare:m4-6:{chain['paper_round_id']}"


def _m47_manual_barrier_task_key(chain: Mapping[str, object]) -> str:
    value = chain.get("manual_barrier_task_key")
    return value if isinstance(value, str) else f"barrier:manual-paper-pdf:{chain['paper_round_id']}"


def _m45_selected_chain(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    *,
    external_doc_id: str | None = None,
    fanout_order: int | None = None,
) -> dict:
    paper_selected = _selection_json(database, workspace, case_id, f"paper:{paper_round_id}")
    if paper_selected is None:
        raise M2Error("M4.5 requires a selected Paper result")
    paper_selection, paper_result = paper_selected
    contract = paper_result.get("input_contract")
    if not isinstance(contract, Mapping):
        raise M2Error("M4.5 selected Paper input contract is missing")
    if paper_result.get("input_contract_sha256") != _paper_contract_sha256(contract):
        raise M2Error("M4.5 selected Paper input contract hash mismatch")
    gap = contract.get("gap")
    if gap is not None and not isinstance(gap, Mapping):
        raise M2Error("M4.5 selected Paper gap contract is invalid")
    paper_loop = contract.get("paper_loop")
    if paper_loop is not None and not isinstance(paper_loop, Mapping):
        raise M2Error("M4.11 selected Paper loop contract is invalid")
    if paper_round_id == "paper_round_002" and paper_loop is None:
        raise M2Error("M4.11 selected round2 loop contract is missing")
    inputs = _paper_inputs(
        database,
        workspace,
        case_id,
        paper_round_id,
        contract.get("paper_search_goal"),
        contract.get("known_paper_ids", ()),
        contract.get("known_dois", ()),
        gap,
        paper_loop,
    )
    paper_chain = _paper_selected(
        database, workspace, case_id, paper_round_id, inputs
    )
    if paper_chain is None:
        raise M2Error("M4.5 selected Paper chain disappeared")
    paper_selection, paper_result, candidates = paper_chain
    feature_ids = [item["feature_id"] for item in inputs["feature"]["features"]]
    pscreen_chain = _pscreen_selected(
        database, workspace, case_id, paper_round_id,
        paper_selection, paper_result, candidates, feature_ids, inputs,
    )
    if pscreen_chain is None:
        raise M2Error("M4.5 requires a selected PScreen result")
    pscreen_selection, pscreen_result = pscreen_chain
    need = pscreen_result["need_fulltext"]
    if external_doc_id is None and len(need) != 1:
        raise M2Error("M4.5 requires exactly one selected PScreen need_fulltext candidate")
    if external_doc_id is None:
        item = dict(need[0])
    else:
        selected_external = _m48_external_doc_id(external_doc_id)
        matches = [
            item for item in need
            if item.get("external_doc_id") == selected_external
        ]
        if len(matches) != 1:
            raise M2Error("M4.8 selected PScreen doc_id is not in this round")
        item = dict(matches[0])
    external_doc_id = _paper_safe_id(item["external_doc_id"])
    doi = _paper_doi(item["doi"])
    if doi is None or item["npl_id"] != f"NPL:{external_doc_id}":
        raise M2Error("M4.5 selected PScreen item has no exact NPL DOI identity")
    candidate = next(
        (dict(value) for value in candidates if value["external_doc_id"] == external_doc_id),
        None,
    )
    if candidate is None or candidate["doi"] != doi:
        raise M2Error("M4.5 selected PScreen item is not bound to its Paper candidate")
    result = {
        "paper_round_id": paper_round_id,
        "source_round_id": paper_round_id,
        "inputs": inputs,
        "paper_selection": paper_selection,
        "paper_result": paper_result,
        "pscreen_selection": pscreen_selection,
        "pscreen_result": pscreen_result,
        "pscreen_item": item,
        "candidate": candidate,
        "external_doc_id": external_doc_id,
        "doc_id": f"NPL:{external_doc_id}",
        "doi": doi,
        "matched_feature_ids": list(item["matched_feature_ids"]),
    }
    if fanout_order is not None:
        if not isinstance(fanout_order, int) or isinstance(fanout_order, bool) or fanout_order < 0:
            raise M2Error("M4.8 fan-out order is invalid")
        result.update(_m48_namespace(paper_round_id, item["external_doc_id"]))
        result["fanout_order"] = fanout_order
    return result


def _m45_doi_sha256(chain: Mapping[str, object]) -> str:
    return hashlib.sha256(str(chain["doi"]).encode()).hexdigest()


def _m45_candidate_identity_sha256(chain: Mapping[str, object]) -> str:
    candidate = chain["candidate"]
    return hashlib.sha256(json.dumps({
        "external_doc_id": candidate["external_doc_id"], "doi": candidate["doi"],
        "title": candidate["title"], "year": candidate["year"],
        "authors": candidate["authors"],
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _m45_input_snapshot(chain: Mapping[str, object], case_id: str) -> dict:
    inputs = chain["inputs"]
    paper_selection = chain["paper_selection"]
    paper_result = chain["paper_result"]
    pscreen_selection = chain["pscreen_selection"]
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"paper-fetch-input:{chain['paper_round_id']}",
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "selected": {
            "task_info": {
                "artifact_path": inputs["input_contract"]["selected_task_info"]["artifact_path"],
                "artifact_sha256": inputs["input_contract"]["selected_task_info"]["artifact_sha256"],
            },
            "feature": {
                "artifact_path": inputs["input_contract"]["selected_feature"]["artifact_path"],
                "artifact_sha256": inputs["input_contract"]["selected_feature"]["artifact_sha256"],
            },
            "paper": {
                "artifact_path": paper_selection["artifact_path"],
                "artifact_sha256": paper_selection["artifact_sha256"],
            },
            "paper_log": {
                "artifact_path": paper_result["enriched_candidates_path"],
                "artifact_sha256": paper_result["enriched_candidates_sha256"],
            },
            "pscreen": {
                "artifact_path": pscreen_selection["artifact_path"],
                "artifact_sha256": pscreen_selection["artifact_sha256"],
            },
        },
    }


def _m45_freeze_input(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    snapshot: dict,
) -> dict:
    current = _selection_json(database, workspace, case_id, snapshot["task_key"])
    if current is not None:
        if current[1] != snapshot:
            raise M2Error("M4.5 frozen input contract changed")
        return current[0]
    return _persist_m4_1_snapshot(
        database,
        workspace,
        case_id,
        route,
        snapshot,
        [
            "task-info",
            "feature",
            f"paper:{snapshot['paper_round_id']}",
            f"pscreen:{snapshot['paper_round_id']}",
        ],
    )


def _m45_fetch_packet_value(
    case_id: str,
    task_key: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": task_key,
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "source_round_id": chain["source_round_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "pscreen_path": chain["pscreen_selection"]["artifact_path"],
        "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
        "input_snapshot_path": input_snapshot["artifact_path"],
        "input_snapshot_sha256": input_snapshot["artifact_sha256"],
    }


def _m45_read_file(
    workspace: Path,
    context: dict,
    relative_path: str,
    call_seq: int,
) -> str:
    required = context.get("_m45_required_paths", {})
    if not isinstance(relative_path, str) or relative_path not in required:
        raise _AgentReadPathError("M4.5 read_file path is not Runner-approved")
    value = _read_agent_file(
        workspace, context, context["task_key"], call_seq, relative_path
    )
    artifact = _registered_artifact(
        context["_database"], workspace, context["case_id"],
        relative_path, required[relative_path],
    )
    if artifact["sha256"] != required[relative_path]:
        raise M2Error(f"M4.5 selected artifact hash mismatch: {relative_path}")
    state = context.get("_fetch_state")
    if isinstance(state, dict):
        if relative_path == context.get("pscreen_path"):
            state.setdefault("required_reads", set()).add("pscreen_read")
        if relative_path == context.get("input_packet_path"):
            state.setdefault("required_reads", set()).add("packet_read")
    context.setdefault("_m45_reads", set()).add(relative_path)
    return value


def _m45_identity_check(
    value: object,
    candidate: Mapping[str, object],
    doi: str,
) -> tuple[bool, str]:
    if not isinstance(value, Mapping) or _paper_doi(value.get("doi")) != doi:
        return False, "anna_identity_mismatch"
    title = value.get("title")
    if title is not None and (
        not isinstance(title, str) or not title.strip()
        or _paper_title_key(title) != _paper_title_key(str(candidate["title"]))
    ):
        return False, "anna_identity_mismatch"
    year = value.get("year")
    if year is not None and (
        not isinstance(year, int) or isinstance(year, bool)
        or (candidate.get("year") is not None and year != candidate["year"])
    ):
        return False, "anna_identity_mismatch"
    authors = value.get("authors")
    if not isinstance(authors, list) or any(
        not isinstance(item, str) or not item.strip() for item in authors
    ):
        return False, "anna_response_invalid"
    if authors and candidate.get("authors"):
        expected = {_paper_title_key(item) for item in candidate["authors"]}
        observed = {_paper_title_key(item) for item in authors}
        if expected.isdisjoint(observed):
            return False, "anna_identity_mismatch"
    return True, "identity_passed"


def _m45_text_is_html(value: str) -> bool:
    sample = value.lstrip().casefold()
    return sample.startswith("<!doctype html") or sample.startswith("<html") or (
        "<html" in sample[:500]
    )


def _m45_normalized_text(
    value: object,
    candidate: Mapping[str, object],
    doi: str,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise M2Error("anna_empty_fulltext")
    text = unicodedata.normalize("NFKC", value).strip()
    if _m45_text_is_html(text):
        raise M2Error("anna_html_content")
    normalized = _normalized_text(text).casefold()
    markers = (
        _normalized_text(doi).casefold(),
        _normalized_text(str(candidate["external_doc_id"])).casefold(),
        _paper_title_key(str(candidate["title"])),
    )
    if not any(marker and marker in normalized for marker in markers):
        raise M2Error("anna_fulltext_identity_mismatch")
    return text


def _m45_download_root(
    workspace: Path, attempt_dir: str, dirname: str = "anna-downloads"
) -> Path:
    root = secure_path(workspace, attempt_dir, must_exist=True) / dirname
    root.mkdir(exist_ok=False)
    return root.resolve(strict=True)


def _m45_downloaded_file(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise M2Error("anna_candidate_unreadable")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or ".." in path.parts:
        raise M2Error("anna_candidate_unreadable")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise M2Error("anna_candidate_unreadable") from None
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = None
    if relative is not None:
        current = root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise M2Error("anna_candidate_unreadable")
    if (
        not resolved.is_file()
        or resolved.is_symlink()
        or not stat.S_ISREG(resolved.stat().st_mode)
        or not resolved.is_relative_to(root)
    ):
        raise M2Error("anna_candidate_unreadable")
    return resolved


def _m45_adapter_response(
    value: object,
    context: Mapping[str, object],
) -> dict:
    if not isinstance(value, Mapping):
        raise M2Error("anna_response_invalid")
    if value.get("status") != "success":
        raise M2Error(_safe_error(value.get("error_class"), "anna_tool_failed"))
    required = {
        "schema_version", "status", "doi", "title", "year", "authors",
    }
    payloads = {"file_path", "normalized_fulltext"}
    if (
        not required <= set(value)
        or set(value) - required - payloads
        or len(payloads & set(value)) != 1
        or value.get("schema_version") != M45_ANNA_RESPONSE_SCHEMA_VERSION
    ):
        raise M2Error("anna_response_invalid")
    passed, reason = _m45_identity_check(
        value, context["candidate"], str(context["doi"])
    )
    if not passed:
        raise M2Error(reason)
    if "normalized_fulltext" in value and context["execution_profile"] != "fixture":
        raise M2Error("anna_normalization_unavailable")
    return dict(value)


def _m410_adapter_response(
    value: object,
    context: Mapping[str, object],
    root: Path,
) -> dict:
    if not isinstance(value, Mapping):
        raise M2Error("public_doi_response_invalid")
    if value.get("status") != "success":
        reason = _safe_error(value.get("error_class"), "public_doi_client_error")
        raise M2Error(
            reason if reason in PUBLIC_DOI_ERROR_CLASSES else "public_doi_client_error"
        )
    required = {
        "schema_version", "status", "doi", "title", "year", "authors", "file_path",
        "content_sha256", "content_size",
    }
    if set(value) != required or value.get("schema_version") != 1:
        raise M2Error("public_doi_response_invalid")
    if (
        not isinstance(value["content_sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", value["content_sha256"]) is None
        or isinstance(value["content_size"], bool)
        or not isinstance(value["content_size"], int)
    ):
        raise M2Error("public_doi_response_invalid")
    if not PUBLIC_DOI_MIN_BYTES <= value["content_size"] <= PUBLIC_DOI_MAX_BYTES:
        raise M2Error("public_doi_content_integrity_failed")
    passed, reason = _m45_identity_check(
        value, context["candidate"], str(context["doi"])
    )
    if not passed:
        raise M2Error(
            "public_doi_identity_mismatch"
            if reason == "anna_identity_mismatch"
            else "public_doi_response_invalid"
        )
    try:
        path = _m45_downloaded_file(value["file_path"], root)
    except M2Error as error:
        raise M2Error("public_doi_path_invalid") from error
    return {**dict(value), "file_path": str(path)}


def _m45_fetch_invoke(
    workspace: Path,
    context: dict,
    agent: Callable[[dict], object],
) -> object:
    state = context.setdefault("_fetch_state", {})
    if not isinstance(state, dict):
        raise M2Error("M4.5 Fetch state is invalid")
    state.clear()
    state.update({
        "required_reads": set(),
        "source_call_count": 0,
        "pending": None,
        "terminal": None,
        "fatal_error": None,
    })
    seq = 0

    def next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    input_packet = _m45_fetch_packet_value(
        context["case_id"], context["task_key"], context["chain"],
        context["input_snapshot"],
    )
    packet_artifact = _register_json(
        context["_database"], workspace, context["case_id"], context["task_key"],
        context["_attempt_id"], context["_attempt_dir"],
        "input_packet.json", "fetch_input_packet", input_packet,
    )
    context["input_packet_path"] = packet_artifact["relative_path"]
    context["input_packet_sha256"] = packet_artifact["sha256"]
    context["_m45_required_paths"] = {
        context["pscreen_path"]: context["pscreen_sha256"],
        context["input_packet_path"]: context["input_packet_sha256"],
    }
    context["_m3_read_artifact_paths"] = {
        path: path for path in context["_m45_required_paths"]
    }
    context["read_file"] = lambda path: _m45_read_file(
        workspace, context, path, next_seq()
    )
    download_root = _m45_download_root(workspace, context["_attempt_dir"])

    def remaining_budget() -> int:
        return max(0, FETCH_SOURCE_LIMIT - state["source_call_count"])

    def finish_tool(
        call_seq: int,
        result: Mapping[str, object],
        *,
        candidate: Mapping[str, object] | None = None,
        receipt_artifact: Mapping[str, object] | None = None,
    ) -> dict:
        status = result.get("status")
        summary = {
            "status": status,
            "source": "anna",
            "doc_id": context["doc_id"],
            "doi_sha256": context["doi_sha256"],
            "candidate_identity_sha256": context["candidate_identity_sha256"],
            "remaining_budget": remaining_budget(),
        }
        for key in (
            "receipt_id", "content_type", "identity_status", "reason_code",
            "error_class", "receipt_path", "receipt_sha256", "candidate_path",
            "candidate_sha256", "fulltext_path", "fulltext_sha256",
        ):
            if key in result:
                summary[key] = result[key]
        if receipt_artifact is not None:
            summary.update({
                "receipt_path": receipt_artifact["relative_path"],
                "receipt_sha256": receipt_artifact["sha256"],
            })
        if candidate is not None:
            summary.update({
                "candidate_path": candidate["relative_path"],
                "candidate_sha256": candidate["sha256"],
            })
        completed = status in {"success", "needs_normalization", "submitted", "needs_input"}
        _record_tool_end(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq,
            {"status": "success" if completed else "failed"},
            error_class=None if completed else _safe_error(
                result.get("error_class"), "anna_tool_failed"
            ),
            result_summary=summary,
            artifact=candidate if completed else None,
        )
        return dict(result)

    def record_terminal(tool_name: str, args: dict, result: dict) -> dict:
        call_seq = next_seq()
        args = {**args, "source": "anna"}
        _record_tool_start(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq, tool_name,
            execution_profile=context["execution_profile"], args=args,
        )
        return finish_tool(call_seq, result)

    def fetch_source(source: str, requested_doc_id: str) -> dict:
        call_seq = next_seq()
        args = {"source": source, "doc_id": requested_doc_id}
        _record_tool_start(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq, "fetch_source",
            execution_profile=context["execution_profile"], args=args,
        )
        state["source_call_count"] += 1

        def failed(error_class: str) -> dict:
            return finish_tool(call_seq, {
                "status": "failed",
                "error_class": error_class,
            })

        if state["source_call_count"] > FETCH_SOURCE_LIMIT:
            state["fatal_error"] = "fetch_source_budget_exhausted"
            return failed("fetch_source_budget_exhausted")
        if source != "anna":
            state["fatal_error"] = "source_not_allowed"
            return failed("source_not_allowed")
        if requested_doc_id != context["doc_id"]:
            state["fatal_error"] = "anna_doc_id_mismatch"
            return failed("anna_doc_id_mismatch")
        if {"pscreen_read", "packet_read"} - set(state["required_reads"]):
            state["fatal_error"] = "npl_fetch_input_read_required"
            return failed("npl_fetch_input_read_required")
        if state["terminal"] is not None:
            state["fatal_error"] = "fetch_source_already_called"
            return failed("fetch_source_already_called")
        if state.get("source_called"):
            state["fatal_error"] = "fetch_source_already_called"
            return failed("fetch_source_already_called")
        state["source_called"] = True
        adapter = context.get("anna_tools", {}).get("fetch_source")
        if not callable(adapter):
            return failed("anna_mcp_unavailable")
        try:
            raw = adapter({
                "doi": context["doi"],
                "download_root": str(download_root),
            })
        except Exception as error:
            return failed(_safe_error(
                getattr(error, "error_class", None), "anna_tool_failed"
            ))
        if not isinstance(raw, Mapping) or raw.get("status") != "success":
            return failed(_safe_error(
                raw.get("error_class") if isinstance(raw, Mapping) else None,
                "anna_tool_failed",
            ))
        try:
            response = _m45_adapter_response(raw, context)
            if "normalized_fulltext" in response:
                text = _m45_normalized_text(
                    response["normalized_fulltext"], context["candidate"], context["doi"]
                )
                candidate = _register_bytes(
                    context["_database"], workspace, context["case_id"],
                    context["task_key"], context["_attempt_id"], context["_attempt_dir"],
                    "fulltext_candidate.md", "npl_fulltext_candidate", text.encode("utf-8"),
                )
                fulltext = _register_bytes(
                    context["_database"], workspace, context["case_id"],
                    context["task_key"], context["_attempt_id"], context["_attempt_dir"],
                    "fulltext.md", "npl_fulltext", text.encode("utf-8"),
                )
                outcome = "success"
                content_type = "normalized_text"
            else:
                path = _m45_downloaded_file(response["file_path"], download_root)
                content = path.read_bytes()
                if not content:
                    raise M2Error("anna_empty_content")
                if not content.startswith(b"%PDF-"):
                    raise M2Error("anna_invalid_content")
                candidate = _register_bytes(
                    context["_database"], workspace, context["case_id"],
                    context["task_key"], context["_attempt_id"], context["_attempt_dir"],
                    "candidate.pdf", "npl_candidate_pdf", content,
                )
                fulltext = None
                outcome = "needs_normalization"
                content_type = "pdf"
        except Exception as error:
            return failed(_safe_error(
                str(error) if isinstance(error, (M2Error, OSError, UnicodeError)) else None,
                "anna_candidate_registration_failed",
            ))

        receipt = {
            "schema_version": M45_SCHEMA_VERSION,
            "receipt_id": f"{context['task_key']}:{context['_attempt_id']}:receipt",
            "case_id": context["case_id"],
            "task_key": context["task_key"],
            "attempt_id": context["_attempt_id"],
            "source": "anna",
            "operation": "fetch_source",
            "status": outcome,
            "doc_type": context["doc_type"],
            "source_round_id": context["source_round_id"],
            "doc_id": context["doc_id"],
            "external_doc_id": context["external_doc_id"],
            "doi_sha256": context["doi_sha256"],
            "candidate_identity_sha256": context["candidate_identity_sha256"],
            "matched_feature_count": context["matched_feature_count"],
            "content_type": content_type,
            "identity_status": "passed",
            "input_snapshot_path": context["input_snapshot_path"],
            "input_snapshot_sha256": context["input_snapshot_sha256"],
            "input_packet_path": context["input_packet_path"],
            "input_packet_sha256": context["input_packet_sha256"],
            "pscreen_path": context["pscreen_path"],
            "pscreen_sha256": context["pscreen_sha256"],
            "tool_call_seq": call_seq,
            "candidate_path": candidate["relative_path"],
            "candidate_sha256": candidate["sha256"],
        }
        if fulltext is not None:
            receipt.update({
                "fulltext_path": fulltext["relative_path"],
                "fulltext_sha256": fulltext["sha256"],
                "content_sha256": fulltext["sha256"],
            })
        receipt_artifact = _register_json(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"],
            "receipt.json", "fetch_receipt", receipt,
        )
        result = {
            "status": outcome,
            "receipt_id": receipt["receipt_id"],
            "content_type": content_type,
            "identity_status": "passed",
            "remaining_budget": remaining_budget(),
        }
        finished = finish_tool(
            call_seq, result, candidate=candidate, receipt_artifact=receipt_artifact
        )
        state["pending"] = {
            "receipt": receipt,
            "receipt_artifact": receipt_artifact,
            "candidate": candidate,
            "fulltext": fulltext,
            "outcome": outcome,
        }
        return finished

    def submit_fetch(receipt_id: str) -> dict:
        pending = state.get("pending")
        if state["terminal"] is not None:
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": "attempt_already_submitted",
            })
        if state.get("fatal_error") is not None:
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": state["fatal_error"],
            })
        if (
            not isinstance(pending, Mapping)
            or pending.get("outcome") != "success"
            or receipt_id != pending["receipt"]["receipt_id"]
        ):
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": "anna_receipt_mismatch",
            })
        terminal = {
            "status": "submitted",
            "receipt_id": receipt_id,
            "content_type": "normalized_text",
            "identity_status": "passed",
            "receipt_path": pending["receipt_artifact"]["relative_path"],
            "receipt_sha256": pending["receipt_artifact"]["sha256"],
            "candidate_path": pending["candidate"]["relative_path"],
            "candidate_sha256": pending["candidate"]["sha256"],
            "fulltext_path": pending["fulltext"]["relative_path"],
            "fulltext_sha256": pending["fulltext"]["sha256"],
        }
        state["terminal"] = terminal
        context["_fetch_terminal"] = terminal
        return record_terminal("submit_fetch", {"receipt_id": receipt_id}, terminal)

    def finish_fetch(status: str, reason_code: str) -> dict:
        pending = state.get("pending")
        if state["terminal"] is not None:
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": "attempt_already_submitted"})
        if state.get("fatal_error") is not None:
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": state["fatal_error"]})
        if (
            status != "needs_input"
            or not isinstance(reason_code, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason_code) is None
        ):
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": "invalid_fetch_terminal"})
        terminal = {"status": "needs_input", "reason_code": reason_code}
        if isinstance(pending, Mapping) and pending.get("outcome") == "needs_normalization":
            if reason_code != "needs_normalization":
                return record_terminal("finish_fetch", {
                    "status": status, "reason_code": reason_code,
                }, {"status": "failed", "error_class": "invalid_fetch_terminal"})
            terminal.update({
                "receipt_id": pending["receipt"]["receipt_id"],
                "content_type": "pdf",
                "identity_status": "passed",
                "receipt_path": pending["receipt_artifact"]["relative_path"],
                "receipt_sha256": pending["receipt_artifact"]["sha256"],
                "candidate_path": pending["candidate"]["relative_path"],
                "candidate_sha256": pending["candidate"]["sha256"],
            })
        state["terminal"] = terminal
        context["_fetch_terminal"] = terminal
        return record_terminal("finish_fetch", {
            "status": status, "reason_code": reason_code,
        }, terminal)

    context["fetch_source"] = fetch_source
    context["submit_fetch"] = submit_fetch
    context["finish_fetch"] = finish_fetch
    return agent(context)


def _m45_validate_required_reads(
    database: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    required_paths: Mapping[str, str],
    *,
    before_call_seq: int | None = None,
) -> None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT call_seq, status, args_json, result_summary_json, artifact_path,
                   artifact_sha256, error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
              AND tool_name = 'read_file'
            ORDER BY call_seq
            """,
            (case_id, task_key, attempt_id),
        ).fetchall()
    observed = set()
    for call_seq, status, args_json, summary_json, artifact_path, artifact_sha256, error_class in rows:
        try:
            args = json.loads(args_json)
            summary = json.loads(summary_json)
        except (TypeError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("M4.5 read history is invalid") from error
        if (
            status != "completed"
            or error_class is not None
            or not isinstance(args, Mapping)
            or not isinstance(summary, Mapping)
            or set(args) != {"case_id", "execution_profile", "relative_path"}
            or args.get("case_id") != case_id
            or args.get("execution_profile") not in EXECUTION_PROFILES
            or not isinstance(args.get("relative_path"), str)
            or args["relative_path"] not in required_paths
            or artifact_path != args["relative_path"]
            or artifact_sha256 != required_paths[args["relative_path"]]
            or set(summary) != {"status", "error", "size_bytes"}
            or summary.get("status") != "success"
            or summary.get("error") is not None
            or not isinstance(summary.get("size_bytes"), int)
            or summary["size_bytes"] < 0
            or (before_call_seq is not None and call_seq >= before_call_seq)
        ):
            raise M2Error("M4.5 read history is invalid")
        observed.add(args["relative_path"])
    if observed != set(required_paths):
        raise M2Error("M4.5 required read history is incomplete")


def _m45_validate_receipt(
    database: Path,
    workspace: Path,
    case_id: str,
    task_key: str,
    attempt_id: str,
    receipt_path: str,
    receipt_sha256: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    *,
    _seen: set[tuple[str, str]] | None = None,
) -> tuple[dict, dict, dict | None]:
    receipt_artifact = _registered_artifact(
        database, workspace, case_id, receipt_path, receipt_sha256
    )
    if (
        receipt_artifact["task_key"] != task_key
        or receipt_artifact["attempt_id"] != attempt_id
        or receipt_artifact["kind"] != "fetch_receipt"
    ):
        raise M2Error("M4.5 receipt is not bound to its Fetch attempt")
    marker = (attempt_id, receipt_path)
    if _seen is not None and marker in _seen:
        raise M2Error("M4.5 receipt reuse chain is cyclic")
    seen = set() if _seen is None else set(_seen)
    seen.add(marker)
    try:
        receipt = json.loads(
            secure_path(workspace, receipt_path, must_exist=True).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("M4.5 receipt is unreadable") from error
    common = {
        "schema_version", "receipt_id", "case_id", "task_key", "attempt_id",
        "source", "operation", "status", "doc_type", "source_round_id", "doc_id",
        "external_doc_id", "doi_sha256", "candidate_identity_sha256",
        "matched_feature_count", "content_type", "identity_status",
        "input_snapshot_path", "input_snapshot_sha256", "input_packet_path",
        "input_packet_sha256", "pscreen_path", "pscreen_sha256",
        "candidate_path", "candidate_sha256",
    }
    success_fields = {"fulltext_path", "fulltext_sha256", "content_sha256"}
    reuse_fields = {
        "source_attempt_id", "source_receipt_path", "source_receipt_sha256",
    }
    if not isinstance(receipt, Mapping):
        raise M2Error("M4.5 receipt schema is invalid")
    status = receipt.get("status")
    operation = receipt.get("operation")
    required = common | (success_fields if status == "success" else set())
    if operation == "fetch_source":
        required |= {"tool_call_seq"}
    elif operation == "reuse":
        required |= reuse_fields
    else:
        raise M2Error("M4.5 receipt operation is invalid")
    if status not in {"success", "needs_normalization"} or set(receipt) != required:
        raise M2Error("M4.5 receipt schema is invalid")
    if (
        receipt["schema_version"] != M45_SCHEMA_VERSION
        or receipt["receipt_id"] != f"{task_key}:{attempt_id}:receipt"
        or receipt["case_id"] != case_id
        or receipt["task_key"] != task_key
        or receipt["attempt_id"] != attempt_id
        or receipt["source"] != "anna"
        or receipt["doc_type"] != "scholar_paper"
        or receipt["source_round_id"] != chain["source_round_id"]
        or receipt["doc_id"] != chain["doc_id"]
        or receipt["external_doc_id"] != chain["external_doc_id"]
        or receipt["doi_sha256"] != _m45_doi_sha256(chain)
        or receipt["candidate_identity_sha256"] != _m45_candidate_identity_sha256(chain)
        or receipt["matched_feature_count"] != len(chain["matched_feature_ids"])
        or receipt["input_snapshot_path"] != input_snapshot["artifact_path"]
        or receipt["input_snapshot_sha256"] != input_snapshot["artifact_sha256"]
        or receipt["pscreen_path"] != chain["pscreen_selection"]["artifact_path"]
        or receipt["pscreen_sha256"] != chain["pscreen_selection"]["artifact_sha256"]
        or receipt["identity_status"] != "passed"
        or (status == "success" and receipt["content_type"] != "normalized_text")
        or (status == "needs_normalization" and receipt["content_type"] != "pdf")
    ):
        raise M2Error("M4.5 receipt identity or input binding is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id,
        receipt["input_packet_path"], receipt["input_packet_sha256"],
    )
    if (
        packet_artifact["task_key"] != task_key
        or packet_artifact["attempt_id"] != attempt_id
        or packet_artifact["kind"] != "fetch_input_packet"
    ):
        raise M2Error("M4.5 receipt input packet binding is invalid")
    try:
        packet = json.loads(
            secure_path(workspace, packet_artifact["relative_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("M4.5 input packet is unreadable") from error
    if packet != _m45_fetch_packet_value(case_id, task_key, chain, input_snapshot):
        raise M2Error("M4.5 input packet changed")
    candidate_artifact = _registered_artifact(
        database, workspace, case_id,
        receipt["candidate_path"], receipt["candidate_sha256"],
    )
    if (
        candidate_artifact["task_key"] != task_key
        or candidate_artifact["attempt_id"] != attempt_id
        or candidate_artifact["kind"] != (
            "npl_fulltext_candidate" if status == "success" else "npl_candidate_pdf"
        )
    ):
        raise M2Error("M4.5 candidate artifact is not bound to its Fetch attempt")
    fulltext_artifact = None
    if status == "success":
        fulltext_artifact = _registered_artifact(
            database, workspace, case_id,
            receipt["fulltext_path"], receipt["fulltext_sha256"],
        )
        if (
            fulltext_artifact["task_key"] != task_key
            or fulltext_artifact["attempt_id"] != attempt_id
            or fulltext_artifact["kind"] != "npl_fulltext"
            or receipt["content_sha256"] != fulltext_artifact["sha256"]
        ):
            raise M2Error("M4.5 receipt fulltext binding is invalid")
        try:
            text = secure_path(
                workspace, fulltext_artifact["relative_path"], must_exist=True
            ).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise M2Error("M4.5 fulltext is unreadable") from error
        _m45_normalized_text(text, chain["candidate"], chain["doi"])
    else:
        try:
            candidate_bytes = secure_path(
                workspace, candidate_artifact["relative_path"], must_exist=True
            ).read_bytes()
        except OSError as error:
            raise M2Error("M4.5 candidate is unreadable") from error
        if not candidate_bytes.startswith(b"%PDF-"):
            raise M2Error("M4.5 candidate content is invalid")

    if operation == "fetch_source":
        call_seq = receipt["tool_call_seq"]
        if not isinstance(call_seq, int) or isinstance(call_seq, bool) or call_seq < 1:
            raise M2Error("M4.5 receipt tool binding is invalid")
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute(
                """
                SELECT status, args_json, result_summary_json, artifact_path, artifact_sha256,
                       error_class
                FROM tool_calls
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
                """,
                (case_id, task_key, attempt_id, call_seq),
            ).fetchone()
        if row is None or row[0] != "completed" or row[5] is not None:
            raise M2Error("M4.5 receipt tool binding is invalid")
        try:
            args = json.loads(row[1])
            summary = json.loads(row[2])
        except (TypeError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("M4.5 receipt tool binding is invalid") from error
        if (
            not isinstance(args, Mapping)
            or not isinstance(summary, Mapping)
            or set(args) != {"case_id", "execution_profile", "source", "doc_id"}
            or args["case_id"] != case_id
            or args["execution_profile"] not in EXECUTION_PROFILES
            or args["source"] != "anna"
            or args["doc_id"] != chain["doc_id"]
            or row[3] != candidate_artifact["relative_path"]
            or row[4] != candidate_artifact["sha256"]
            or set(summary) != {
                "status", "source", "doc_id", "doi_sha256",
                "candidate_identity_sha256", "remaining_budget", "receipt_id",
                "content_type", "identity_status", "receipt_path",
                "receipt_sha256", "candidate_path", "candidate_sha256",
                "size_bytes",
            }
            or summary.get("status") != status
            or summary.get("source") != "anna"
            or summary.get("doc_id") != chain["doc_id"]
            or summary.get("doi_sha256") != receipt["doi_sha256"]
            or summary.get("candidate_identity_sha256")
            != receipt["candidate_identity_sha256"]
            or summary.get("receipt_id") != receipt["receipt_id"]
            or summary.get("receipt_path") != receipt_path
            or summary.get("receipt_sha256") != receipt_sha256
            or summary.get("candidate_path") != candidate_artifact["relative_path"]
            or summary.get("candidate_sha256") != candidate_artifact["sha256"]
            or summary.get("content_type") != receipt["content_type"]
            or summary.get("identity_status") != "passed"
            or not isinstance(summary.get("remaining_budget"), int)
            or not isinstance(summary.get("size_bytes"), int)
        ):
            raise M2Error("M4.5 receipt tool binding is invalid")
        _m45_validate_required_reads(
            database, case_id, task_key, attempt_id,
            {
                receipt["pscreen_path"]: receipt["pscreen_sha256"],
                receipt["input_packet_path"]: receipt["input_packet_sha256"],
            },
            before_call_seq=call_seq,
        )
    else:
        source_attempt_id = receipt["source_attempt_id"]
        if (
            not isinstance(source_attempt_id, str)
            or source_attempt_id == attempt_id
            or not isinstance(receipt["source_receipt_path"], str)
            or not isinstance(receipt["source_receipt_sha256"], str)
        ):
            raise M2Error("M4.5 receipt reuse binding is invalid")
        source, source_candidate, source_fulltext = _m45_validate_receipt(
            database, workspace, case_id, task_key, source_attempt_id,
            receipt["source_receipt_path"], receipt["source_receipt_sha256"],
            chain, input_snapshot, _seen=seen,
        )
        if status == "success":
            if (
                source["status"] != "success"
                or source_fulltext is None
                or source["content_sha256"] != receipt["content_sha256"]
                or source_fulltext["sha256"] != receipt["fulltext_sha256"]
            ):
                raise M2Error("M4.5 receipt reuse binding is invalid")
        elif (
            source["status"] != "needs_normalization"
            or source["operation"] != "fetch_source"
            or source_fulltext is not None
            or source["content_type"] != receipt["content_type"]
            or source_candidate["sha256"] != candidate_artifact["sha256"]
        ):
            raise M2Error("M4.5 receipt reuse binding is invalid")
    return dict(receipt), candidate_artifact, fulltext_artifact


def _m45_fetch_result_base(
    case_id: str,
    task_key: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": task_key,
        "role": "fetch",
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "source_round_id": chain["source_round_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_snapshot_path": input_snapshot["artifact_path"],
        "input_snapshot_sha256": input_snapshot["artifact_sha256"],
        "pscreen_path": chain["pscreen_selection"]["artifact_path"],
        "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
    }


def _m45_validate_fetch_result_value(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    result: Mapping[str, object],
) -> tuple[dict, dict | None, dict | None]:
    task_key = _m45_fetch_task_key(chain)
    base = _m45_fetch_result_base(case_id, task_key, chain, input_snapshot)
    status = result.get("status") if isinstance(result, Mapping) else None
    success_fields = {
        "status", "receipt_id", "receipt_path", "receipt_sha256",
        "candidate_path", "candidate_sha256", "fulltext_path", "fulltext_sha256",
        "content_type", "identity_status", "execution",
    }
    failure_fields = {
        "status", "reason_code", "receipt_path", "receipt_sha256",
        "candidate_path", "candidate_sha256", "content_type", "identity_status",
        "execution",
    }
    required = set(base) | (success_fields if status == "completed" else failure_fields)
    if not isinstance(result, Mapping) or set(result) != required:
        raise M2Error("M4.5 Fetch result schema is invalid")
    if (
        any(result[key] != value for key, value in base.items())
        or not isinstance(result["execution"], Mapping)
    ):
        raise M2Error("M4.5 Fetch result input binding is invalid")
    if status == "completed":
        if (
            result["content_type"] != "normalized_text"
            or result["identity_status"] != "passed"
            or result["receipt_id"] != f"{task_key}:{attempt_id}:receipt"
            or not all(isinstance(result[key], str) for key in (
                "receipt_path", "receipt_sha256", "candidate_path", "candidate_sha256",
                "fulltext_path", "fulltext_sha256",
            ))
        ):
            raise M2Error("M4.5 Fetch result identity binding is invalid")
        receipt, candidate, fulltext = _m45_validate_receipt(
            database, workspace, case_id, task_key, attempt_id,
            result["receipt_path"], result["receipt_sha256"], chain, input_snapshot,
        )
        if (
            receipt["status"] != "success"
            or receipt["receipt_id"] != result["receipt_id"]
            or candidate["relative_path"] != result["candidate_path"]
            or candidate["sha256"] != result["candidate_sha256"]
            or fulltext is None
            or fulltext["relative_path"] != result["fulltext_path"]
            or fulltext["sha256"] != result["fulltext_sha256"]
        ):
            raise M2Error("M4.5 Fetch result receipt binding is invalid")
        return dict(result), candidate, fulltext
    if status != "needs_normalization":
        if (
            status != "failed"
            or not isinstance(result["reason_code"], str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", result["reason_code"]) is None
            or any(result[key] is not None for key in (
                "receipt_path", "receipt_sha256", "candidate_path", "candidate_sha256",
                "content_type",
            ))
            or result["identity_status"] != "unknown"
        ):
            raise M2Error("M4.5 Fetch failure result is invalid")
        return dict(result), None, None
    if (
        result["reason_code"] != "needs_normalization"
        or result["content_type"] != "pdf"
        or result["identity_status"] != "passed"
        or not all(isinstance(result[key], str) for key in (
            "receipt_path", "receipt_sha256", "candidate_path", "candidate_sha256",
        ))
    ):
        raise M2Error("M4.5 Fetch needs_normalization result is invalid")
    receipt, candidate, fulltext = _m45_validate_receipt(
        database, workspace, case_id, task_key, attempt_id,
        result["receipt_path"], result["receipt_sha256"], chain, input_snapshot,
    )
    if (
        receipt["status"] != "needs_normalization"
        or fulltext is not None
        or candidate["relative_path"] != result["candidate_path"]
        or candidate["sha256"] != result["candidate_sha256"]
    ):
        raise M2Error("M4.5 Fetch needs_normalization receipt binding is invalid")
    return dict(result), candidate, None


def _m45_validate_fetch_result(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    selection: Mapping[str, object],
    result: Mapping[str, object],
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    selected, _candidate, _fulltext = _m45_validate_fetch_result_value(
        database, workspace, case_id, chain, input_snapshot,
        selection["attempt_id"], result,
    )
    if selected["status"] != "completed":
        raise M2Error("M4.5 selected Fetch result is not completed")
    result_artifact = _registered_artifact(
        database, workspace, case_id, selection["artifact_path"], selection["artifact_sha256"]
    )
    if (
        result_artifact["task_key"] != task_key
        or result_artifact["attempt_id"] != selection["attempt_id"]
        or result_artifact["kind"] != "fetch_result"
    ):
        raise M2Error("M4.5 selected Fetch result belongs to another attempt")
    return selected


def _m45_validate_fetch_terminal_history(
    database: Path,
    case_id: str,
    task_key: str,
    chain: Mapping[str, object],
    receipts: Mapping[tuple[str, str], tuple[dict, dict, dict | None, dict]],
    results: Sequence[Mapping[str, object]],
) -> None:
    """Bind terminal tool rows to the already validated immutable Fetch artifacts."""
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT attempt_id, call_seq, tool_name, status, args_json,
                   result_summary_json, artifact_path, artifact_sha256, error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = ?
            ORDER BY attempt_id, call_seq
            """,
            (case_id, task_key),
        ).fetchall()
    calls_by_attempt: dict[str, list[dict]] = {}
    for attempt_id, call_seq, tool_name, status, args_json, summary_json, path, sha256, error in rows:
        try:
            args = json.loads(args_json)
            summary = json.loads(summary_json)
        except (TypeError, UnicodeError, json.JSONDecodeError) as exception:
            raise M2Error("fetch_receipt_integrity_failed") from exception
        if (
            not isinstance(attempt_id, str)
            or not isinstance(call_seq, int)
            or isinstance(call_seq, bool)
            or call_seq < 1
            or not isinstance(tool_name, str)
            or not isinstance(args, Mapping)
            or not isinstance(summary, Mapping)
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        calls_by_attempt.setdefault(attempt_id, []).append({
            "call_seq": call_seq,
            "tool_name": tool_name,
            "status": status,
            "args": dict(args),
            "summary": dict(summary),
            "artifact_path": path,
            "artifact_sha256": sha256,
            "error_class": error,
        })

    results_by_attempt: dict[str, Mapping[str, object]] = {}
    for item in results:
        attempt_id = item.get("attempt_id") if isinstance(item, Mapping) else None
        result = item.get("result") if isinstance(item, Mapping) else None
        if (
            not isinstance(attempt_id, str)
            or not isinstance(result, Mapping)
            or attempt_id in results_by_attempt
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        results_by_attempt[attempt_id] = result

    receipts_by_attempt: dict[str, list[tuple[dict, dict, dict | None, dict]]] = {}
    for (attempt_id, _path), record in receipts.items():
        if not isinstance(attempt_id, str):
            raise M2Error("fetch_receipt_integrity_failed")
        receipts_by_attempt.setdefault(attempt_id, []).append(record)

    def receipt_for(
        attempt_id: str, result: Mapping[str, object],
    ) -> tuple[dict, dict, dict | None, dict]:
        matches = [
            record for record in receipts_by_attempt.get(attempt_id, [])
            if record[3]["relative_path"] == result.get("receipt_path")
            and record[3]["sha256"] == result.get("receipt_sha256")
        ]
        if len(matches) != 1 or len(receipts_by_attempt.get(attempt_id, [])) != 1:
            raise M2Error("fetch_receipt_integrity_failed")
        return matches[0]

    def summary_common(remaining_budget: int) -> dict:
        return {
            "source": "anna",
            "doc_id": chain["doc_id"],
            "doi_sha256": _m45_doi_sha256(chain),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "remaining_budget": remaining_budget,
        }

    def validate_terminal(
        calls: Sequence[Mapping[str, object]],
        terminals: Sequence[Mapping[str, object]],
        *,
        tool_name: str,
        args_extra: Mapping[str, object],
        expected_summary: Mapping[str, object],
        source_call_seq: int | None,
    ) -> None:
        if len(terminals) != 1:
            raise M2Error("fetch_receipt_integrity_failed")
        terminal = terminals[0]
        args = terminal["args"]
        summary = terminal["summary"]
        expected_keys = {"case_id", "execution_profile", "source"} | set(args_extra)
        if (
            terminal["tool_name"] != tool_name
            or terminal["status"] != "completed"
            or terminal["error_class"] is not None
            or terminal["artifact_path"] is not None
            or terminal["artifact_sha256"] is not None
            or not isinstance(args, Mapping)
            or set(args) != expected_keys
            or args.get("case_id") != case_id
            or args.get("execution_profile") not in EXECUTION_PROFILES
            or args.get("source") != "anna"
            or any(args.get(key) != value for key, value in args_extra.items())
            or not isinstance(summary, Mapping)
            or set(summary) != set(expected_summary)
            or summary != expected_summary
            or not isinstance(summary.get("remaining_budget"), int)
            or isinstance(summary.get("remaining_budget"), bool)
            or terminal["call_seq"] != calls[-1]["call_seq"]
            or (
                source_call_seq is not None
                and terminal["call_seq"] <= source_call_seq
            )
        ):
            raise M2Error("fetch_receipt_integrity_failed")

    allowed_tools = {"read_file", "fetch_source", "submit_fetch", "finish_fetch"}
    relevant_attempts = set(calls_by_attempt) | set(receipts_by_attempt) | set(results_by_attempt)
    for attempt_id in relevant_attempts:
        calls = calls_by_attempt.get(attempt_id, [])
        if any(call["tool_name"] not in allowed_tools for call in calls):
            raise M2Error("fetch_receipt_integrity_failed")
        if any(
            current["call_seq"] <= previous["call_seq"]
            for previous, current in zip(calls, calls[1:])
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        source_calls = [call for call in calls if call["tool_name"] == "fetch_source"]
        for index, source_call in enumerate(source_calls, start=1):
            remaining_budget = source_call["summary"].get("remaining_budget")
            if (
                not isinstance(remaining_budget, int)
                or isinstance(remaining_budget, bool)
                or remaining_budget != max(0, FETCH_SOURCE_LIMIT - index)
            ):
                raise M2Error("fetch_receipt_integrity_failed")
        terminals = [
            call for call in calls
            if call["tool_name"] in {"submit_fetch", "finish_fetch"}
        ]
        result = results_by_attempt.get(attempt_id)
        attempt_receipts = receipts_by_attempt.get(attempt_id, [])

        if result is None:
            if not attempt_receipts:
                if terminals:
                    raise M2Error("fetch_receipt_integrity_failed")
                continue
            if len(attempt_receipts) != 1:
                raise M2Error("fetch_receipt_integrity_failed")
            receipt, candidate, fulltext, receipt_artifact = attempt_receipts[0]
            if receipt["operation"] != "fetch_source":
                raise M2Error("fetch_receipt_integrity_failed")
            remaining_budget = max(0, FETCH_SOURCE_LIMIT - len(source_calls))
            if receipt["status"] == "success":
                if fulltext is None:
                    raise M2Error("fetch_receipt_integrity_failed")
                if not terminals:
                    continue  # A crash after a fully validated source receipt remains reusable.
                validate_terminal(
                    calls, terminals,
                    tool_name="submit_fetch",
                    args_extra={"receipt_id": receipt["receipt_id"]},
                    expected_summary={
                        **summary_common(remaining_budget),
                        "status": "submitted",
                        "receipt_id": receipt["receipt_id"],
                        "content_type": "normalized_text",
                        "identity_status": "passed",
                        "receipt_path": receipt_artifact["relative_path"],
                        "receipt_sha256": receipt_artifact["sha256"],
                        "candidate_path": candidate["relative_path"],
                        "candidate_sha256": candidate["sha256"],
                        "fulltext_path": fulltext["relative_path"],
                        "fulltext_sha256": fulltext["sha256"],
                    },
                    source_call_seq=receipt["tool_call_seq"],
                )
                continue
            if receipt["status"] != "needs_normalization" or fulltext is not None:
                raise M2Error("fetch_receipt_integrity_failed")
            if not terminals:
                continue
            validate_terminal(
                calls, terminals,
                tool_name="finish_fetch",
                args_extra={"status": "needs_input", "reason_code": "needs_normalization"},
                expected_summary={
                    **summary_common(remaining_budget),
                    "status": "needs_input",
                    "reason_code": "needs_normalization",
                    "receipt_id": receipt["receipt_id"],
                    "content_type": "pdf",
                    "identity_status": "passed",
                    "receipt_path": receipt_artifact["relative_path"],
                    "receipt_sha256": receipt_artifact["sha256"],
                    "candidate_path": candidate["relative_path"],
                    "candidate_sha256": candidate["sha256"],
                },
                source_call_seq=receipt["tool_call_seq"],
            )
            continue

        status = result["status"]
        if status == "completed":
            receipt, candidate, fulltext, receipt_artifact = receipt_for(attempt_id, result)
            if (
                receipt["status"] != "success"
                or fulltext is None
                or result["receipt_id"] != receipt["receipt_id"]
                or result["candidate_path"] != candidate["relative_path"]
                or result["candidate_sha256"] != candidate["sha256"]
                or result["fulltext_path"] != fulltext["relative_path"]
                or result["fulltext_sha256"] != fulltext["sha256"]
            ):
                raise M2Error("fetch_receipt_integrity_failed")
            if receipt["operation"] == "reuse":
                if calls or terminals:
                    raise M2Error("fetch_receipt_integrity_failed")
                continue
            if receipt["operation"] != "fetch_source":
                raise M2Error("fetch_receipt_integrity_failed")
            validate_terminal(
                calls, terminals,
                tool_name="submit_fetch",
                args_extra={"receipt_id": receipt["receipt_id"]},
                expected_summary={
                    **summary_common(max(0, FETCH_SOURCE_LIMIT - len(source_calls))),
                    "status": "submitted",
                    "receipt_id": receipt["receipt_id"],
                    "content_type": "normalized_text",
                    "identity_status": "passed",
                    "receipt_path": receipt_artifact["relative_path"],
                    "receipt_sha256": receipt_artifact["sha256"],
                    "candidate_path": candidate["relative_path"],
                    "candidate_sha256": candidate["sha256"],
                    "fulltext_path": fulltext["relative_path"],
                    "fulltext_sha256": fulltext["sha256"],
                },
                source_call_seq=receipt["tool_call_seq"],
            )
            continue

        if status == "needs_normalization":
            receipt, candidate, fulltext, receipt_artifact = receipt_for(attempt_id, result)
            if (
                receipt["status"] != "needs_normalization"
                or fulltext is not None
                or result["candidate_path"] != candidate["relative_path"]
                or result["candidate_sha256"] != candidate["sha256"]
            ):
                raise M2Error("fetch_receipt_integrity_failed")
            if receipt["operation"] == "reuse":
                if calls or terminals:
                    raise M2Error("fetch_receipt_integrity_failed")
                continue
            if receipt["operation"] != "fetch_source":
                raise M2Error("fetch_receipt_integrity_failed")
            validate_terminal(
                calls, terminals,
                tool_name="finish_fetch",
                args_extra={"status": "needs_input", "reason_code": "needs_normalization"},
                expected_summary={
                    **summary_common(max(0, FETCH_SOURCE_LIMIT - len(source_calls))),
                    "status": "needs_input",
                    "reason_code": "needs_normalization",
                    "receipt_id": receipt["receipt_id"],
                    "content_type": "pdf",
                    "identity_status": "passed",
                    "receipt_path": receipt_artifact["relative_path"],
                    "receipt_sha256": receipt_artifact["sha256"],
                    "candidate_path": candidate["relative_path"],
                    "candidate_sha256": candidate["sha256"],
                },
                source_call_seq=receipt["tool_call_seq"],
            )
            continue

        if status != "failed":
            raise M2Error("fetch_receipt_integrity_failed")
        reason_code = result["reason_code"]
        validate_terminal(
            calls, terminals,
            tool_name="finish_fetch",
            args_extra={"status": "needs_input", "reason_code": reason_code},
            expected_summary={
                **summary_common(max(0, FETCH_SOURCE_LIMIT - len(source_calls))),
                "status": "needs_input",
                "reason_code": reason_code,
            },
            source_call_seq=(source_calls[-1]["call_seq"] if source_calls else None),
        )


def _m45_selected_fetch(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> tuple[dict, dict] | None:
    task_key = _m45_fetch_task_key(chain)
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        return None
    selection, result = selected
    return {**selection, "task_key": task_key}, _m45_validate_fetch_result(
        database, workspace, case_id, chain, input_snapshot, selection, result
    )


def _m45_fetch_history(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    with closing(sqlite3.connect(database)) as connection:
        attempts = connection.execute(
            """
            SELECT attempt_id, status FROM attempts
            WHERE case_id = ? AND task_key = ?
            ORDER BY started_at DESC, attempt_id DESC
            """,
            (case_id, task_key),
        ).fetchall()
        artifact_rows = connection.execute(
            """
            SELECT attempt_id, relative_path, sha256, kind
            FROM artifacts
            WHERE case_id = ? AND task_key = ?
              AND kind IN ('fetch_receipt', 'fetch_result')
            ORDER BY rowid DESC
            """,
            (case_id, task_key),
        ).fetchall()
        source_rows = connection.execute(
            """
            SELECT attempt_id, call_seq, status, args_json, result_summary_json,
                   artifact_path, artifact_sha256, error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = ? AND tool_name = 'fetch_source'
            ORDER BY rowid DESC
            """,
            (case_id, task_key),
        ).fetchall()
    if any(status == "running" for _attempt_id, status in attempts):
        raise M2Error("fetch_source_uncertain")
    if any(status not in {"completed", "partial", "failed", "cancelled"} for _attempt_id, status in attempts):
        raise M2Error("fetch_receipt_integrity_failed")
    error, _records = _validated_history_tool_calls(
        database, case_id, task_key, uncertain_error="fetch_source_uncertain",
    )
    if error is not None:
        raise M2Error(error)

    receipts: dict[tuple[str, str], tuple[dict, dict, dict | None, dict]] = {}
    results: list[dict] = []
    for expected_kind in ("fetch_receipt", "fetch_result"):
        for attempt_id, path, sha256, kind in artifact_rows:
            if kind != expected_kind:
                continue
            try:
                artifact = _registered_artifact(database, workspace, case_id, path, sha256)
                value = json.loads(
                    secure_path(workspace, artifact["relative_path"], must_exist=True)
                    .read_text(encoding="utf-8")
                )
                if kind == "fetch_receipt":
                    receipt, candidate, fulltext = _m45_validate_receipt(
                        database, workspace, case_id, task_key, attempt_id,
                        path, sha256, chain, input_snapshot,
                    )
                    receipts[(attempt_id, path)] = (receipt, candidate, fulltext, artifact)
                else:
                    result, candidate, fulltext = _m45_validate_fetch_result_value(
                        database, workspace, case_id, chain, input_snapshot,
                        attempt_id, value,
                    )
                    results.append({
                        "attempt_id": attempt_id,
                        "result": result,
                        "artifact": artifact,
                        "candidate": candidate,
                        "fulltext": fulltext,
                    })
            except (
                ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError,
            ) as error:
                error_class = (
                    "fetch_receipt_integrity_failed"
                    if kind == "fetch_receipt" else "fetch_result_integrity_failed"
                )
                raise M2Error(error_class) from error

    result_attempt_ids = {item["attempt_id"] for item in results}
    success_receipt_attempt_ids = {
        receipt["attempt_id"]
        for receipt, _candidate, fulltext, _artifact in receipts.values()
        if receipt["status"] == "success" and fulltext is not None
    }
    for attempt_id, call_seq, status, args_json, summary_json, artifact_path, artifact_sha256, error_class in source_rows:
        try:
            args = json.loads(args_json)
            summary = json.loads(summary_json)
        except (TypeError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("fetch_receipt_integrity_failed") from error
        if (
            not isinstance(args, Mapping)
            or not isinstance(summary, Mapping)
            or set(args) != {"case_id", "execution_profile", "source", "doc_id"}
            or args.get("case_id") != case_id
            or args.get("execution_profile") not in EXECUTION_PROFILES
            or args.get("source") != "anna"
            or args.get("doc_id") != chain["doc_id"]
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        if status == "failed":
            if (
                not isinstance(error_class, str)
                or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", error_class) is None
                or summary.get("error_class") != error_class
                or set(summary) != {
                    "status", "source", "doc_id", "doi_sha256",
                    "candidate_identity_sha256", "remaining_budget", "error_class",
                }
                or summary.get("status") != "failed"
                or artifact_path is not None
                or artifact_sha256 is not None
            ):
                raise M2Error("fetch_receipt_integrity_failed")
            if (
                attempt_id not in result_attempt_ids
                or attempt_id in success_receipt_attempt_ids
            ):
                raise M2Error("fetch_source_uncertain")
            continue
        if status != "completed":
            raise M2Error("fetch_source_uncertain")
        receipt_path = summary.get("receipt_path")
        receipt_sha256 = summary.get("receipt_sha256")
        if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
            raise M2Error("fetch_receipt_integrity_failed")
        record = receipts.get((attempt_id, receipt_path))
        if record is None or receipt_sha256 != record[3]["sha256"]:
            raise M2Error("fetch_receipt_integrity_failed")
        receipt, candidate, _fulltext, _artifact = record
        if (
            receipt.get("operation") != "fetch_source"
            or receipt.get("tool_call_seq") != call_seq
            or summary.get("status") != receipt.get("status")
            or artifact_path != candidate["relative_path"]
            or artifact_sha256 != candidate["sha256"]
        ):
            raise M2Error("fetch_receipt_integrity_failed")

    _m45_validate_fetch_terminal_history(
        database, case_id, task_key, chain, receipts, results,
    )

    terminal = next(
        (item for item in results if item["result"]["status"] in {
            "needs_normalization", "failed",
        }),
        None,
    )
    success = next(
        (
            {
                "attempt_id": receipt["attempt_id"],
                "receipt": receipt,
                "receipt_artifact": artifact,
                "candidate": candidate,
                "fulltext": fulltext,
            }
            for receipt, candidate, fulltext, artifact in receipts.values()
            if receipt["status"] == "success" and fulltext is not None
        ),
        None,
    )
    normalization = next(
        (
            {
                "attempt_id": receipt["attempt_id"],
                "receipt": receipt,
                "receipt_artifact": artifact,
                "candidate": candidate,
            }
            for receipt, candidate, fulltext, artifact in receipts.values()
            if (
                receipt["status"] == "needs_normalization"
                and receipt["operation"] == "fetch_source"
                and fulltext is None
                and receipt["attempt_id"] not in result_attempt_ids
            )
        ),
        None,
    )
    return {"terminal": terminal, "success": success, "normalization": normalization}


def _m45_reuse_source(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    history: Mapping[str, object] | None = None,
) -> dict | None:
    value = (
        _m45_fetch_history(database, workspace, case_id, chain, input_snapshot)
        if history is None else history
    )
    source = value.get("success") if isinstance(value, Mapping) else None
    return dict(source) if isinstance(source, Mapping) else None


def _attempt_is_running(database: Path, case_id: str, task_key: str, attempt_id: str) -> bool:
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute(
            "SELECT status FROM attempts WHERE case_id = ? AND task_key = ? AND attempt_id = ?",
            (case_id, task_key, attempt_id),
        ).fetchone()
    return row is not None and row[0] == "running"


def _m45_fetch_success(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    attempt_dir: str,
    receipt: Mapping[str, object],
    candidate: Mapping[str, object],
    fulltext: Mapping[str, object],
) -> tuple[dict, dict]:
    task_key = _m45_fetch_task_key(chain)
    result = {
        **_m45_fetch_result_base(case_id, task_key, chain, input_snapshot),
        "status": "completed",
        "receipt_id": receipt["receipt_id"],
        "receipt_path": receipt["receipt_path"],
        "receipt_sha256": receipt["receipt_sha256"],
        "candidate_path": candidate["relative_path"],
        "candidate_sha256": candidate["sha256"],
        "fulltext_path": fulltext["relative_path"],
        "fulltext_sha256": fulltext["sha256"],
        "content_type": "normalized_text",
        "identity_status": "passed",
        "execution": _attempt_execution_snapshot(
            database, case_id, task_key, attempt_id, route, "fetch"
        ),
    }
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json", "fetch_result", result,
    )
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="fetch",
        required_task_keys=[
            "task-info", "feature", f"paper:{chain['paper_round_id']}",
            f"pscreen:{chain['paper_round_id']}", input_snapshot["task_key"],
        ],
    )
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        raise M2Error("M4.5 Fetch selection disappeared")
    return {**selected[0], "task_key": task_key}, selected[1]


def _m45_fetch_failure(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    attempt_dir: str,
    status: str,
    reason_code: str,
    receipt: Mapping[str, object] | None = None,
    receipt_artifact: Mapping[str, object] | None = None,
    candidate: Mapping[str, object] | None = None,
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    is_normalization = status == "needs_normalization"
    result = {
        **_m45_fetch_result_base(case_id, task_key, chain, input_snapshot),
        "status": status,
        "reason_code": reason_code,
        "receipt_path": (
            receipt_artifact["relative_path"] if receipt_artifact is not None else None
        ),
        "receipt_sha256": receipt_artifact["sha256"] if receipt_artifact is not None else None,
        "candidate_path": candidate["relative_path"] if candidate is not None else None,
        "candidate_sha256": candidate["sha256"] if candidate is not None else None,
        "content_type": "pdf" if is_normalization else None,
        "identity_status": "passed" if is_normalization else "unknown",
        "execution": _attempt_execution_snapshot(
            database, case_id, task_key, attempt_id, route, "fetch"
        ),
    }
    if (
        is_normalization
        and (
            receipt is None
            or receipt_artifact is None
            or candidate is None
            or receipt.get("status") != "needs_normalization"
        )
    ):
        raise M2Error("M4.5 needs_normalization receipt is missing")
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json", "fetch_result", result,
    )
    terminate_status = "partial" if is_normalization else "failed"
    terminate_attempt(
        database, case_id, task_key, attempt_id, terminate_status,
        error_class=None if is_normalization else reason_code,
    )
    return {"result": result, "artifact": artifact}


def _m45_reuse_fetch(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    capacities: Mapping[str, threading.BoundedSemaphore],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    source: Mapping[str, object],
) -> tuple[dict, dict]:
    task_key = _m45_fetch_task_key(chain)
    with capacities["fetch"]:
        attempt_id, attempt_dir = _start_attempt(
            database, workspace, case_id, task_key, "fetch", route,
            execution_mode="reuse", source_attempt_id=source["attempt_id"],
        )
        try:
            packet = _register_json(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "input_packet.json", "fetch_input_packet",
                _m45_fetch_packet_value(case_id, task_key, chain, input_snapshot),
            )
            candidate_bytes = secure_path(
                workspace, source["candidate"]["relative_path"], must_exist=True
            ).read_bytes()
            fulltext_bytes = secure_path(
                workspace, source["fulltext"]["relative_path"], must_exist=True
            ).read_bytes()
            candidate = _register_bytes(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "fulltext_candidate.md", "npl_fulltext_candidate", candidate_bytes,
            )
            fulltext = _register_bytes(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "fulltext.md", "npl_fulltext", fulltext_bytes,
            )
            receipt = {
                "schema_version": M45_SCHEMA_VERSION,
                "receipt_id": f"{task_key}:{attempt_id}:receipt",
                "case_id": case_id,
                "task_key": task_key,
                "attempt_id": attempt_id,
                "source": "anna",
                "operation": "reuse",
                "status": "success",
                "doc_type": "scholar_paper",
                "source_round_id": chain["source_round_id"],
                "doc_id": chain["doc_id"],
                "external_doc_id": chain["external_doc_id"],
                "doi_sha256": _m45_doi_sha256(chain),
                "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
                "matched_feature_count": len(chain["matched_feature_ids"]),
                "content_type": "normalized_text",
                "identity_status": "passed",
                "input_snapshot_path": input_snapshot["artifact_path"],
                "input_snapshot_sha256": input_snapshot["artifact_sha256"],
                "input_packet_path": packet["relative_path"],
                "input_packet_sha256": packet["sha256"],
                "pscreen_path": chain["pscreen_selection"]["artifact_path"],
                "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
                "candidate_path": candidate["relative_path"],
                "candidate_sha256": candidate["sha256"],
                "fulltext_path": fulltext["relative_path"],
                "fulltext_sha256": fulltext["sha256"],
                "content_sha256": fulltext["sha256"],
                "source_attempt_id": source["attempt_id"],
                "source_receipt_path": source["receipt_artifact"]["relative_path"],
                "source_receipt_sha256": source["receipt_artifact"]["sha256"],
            }
            receipt_artifact = _register_json(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "receipt.json", "fetch_receipt", receipt,
            )
            receipt = {
                **receipt,
                "receipt_path": receipt_artifact["relative_path"],
                "receipt_sha256": receipt_artifact["sha256"],
            }
            return _m45_fetch_success(
                database, workspace, case_id, route, chain, input_snapshot,
                attempt_id, attempt_dir, receipt, candidate, fulltext,
            )
        except Exception:
            if _attempt_is_running(database, case_id, task_key, attempt_id):
                terminate_attempt(
                    database, case_id, task_key, attempt_id, "failed",
                    error_class="fetch_reuse_failed",
                )
            raise


def _m45_reuse_needs_normalization(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    capacities: Mapping[str, threading.BoundedSemaphore],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    source: Mapping[str, object],
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    with capacities["fetch"]:
        attempt_id, attempt_dir = _start_attempt(
            database, workspace, case_id, task_key, "fetch", route,
            execution_mode="reuse", source_attempt_id=source["attempt_id"],
        )
        try:
            packet = _register_json(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "input_packet.json", "fetch_input_packet",
                _m45_fetch_packet_value(case_id, task_key, chain, input_snapshot),
            )
            candidate = _register_bytes(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "candidate.pdf", "npl_candidate_pdf",
                secure_path(
                    workspace, source["candidate"]["relative_path"], must_exist=True
                ).read_bytes(),
            )
            receipt = {
                "schema_version": M45_SCHEMA_VERSION,
                "receipt_id": f"{task_key}:{attempt_id}:receipt",
                "case_id": case_id,
                "task_key": task_key,
                "attempt_id": attempt_id,
                "source": "anna",
                "operation": "reuse",
                "status": "needs_normalization",
                "doc_type": "scholar_paper",
                "source_round_id": chain["source_round_id"],
                "doc_id": chain["doc_id"],
                "external_doc_id": chain["external_doc_id"],
                "doi_sha256": _m45_doi_sha256(chain),
                "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
                "matched_feature_count": len(chain["matched_feature_ids"]),
                "content_type": "pdf",
                "identity_status": "passed",
                "input_snapshot_path": input_snapshot["artifact_path"],
                "input_snapshot_sha256": input_snapshot["artifact_sha256"],
                "input_packet_path": packet["relative_path"],
                "input_packet_sha256": packet["sha256"],
                "pscreen_path": chain["pscreen_selection"]["artifact_path"],
                "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
                "candidate_path": candidate["relative_path"],
                "candidate_sha256": candidate["sha256"],
                "source_attempt_id": source["attempt_id"],
                "source_receipt_path": source["receipt_artifact"]["relative_path"],
                "source_receipt_sha256": source["receipt_artifact"]["sha256"],
            }
            receipt_artifact = _register_json(
                database, workspace, case_id, task_key, attempt_id, attempt_dir,
                "receipt.json", "fetch_receipt", receipt,
            )
            return _m45_fetch_failure(
                database, workspace, case_id, route, chain, input_snapshot,
                attempt_id, attempt_dir, "needs_normalization", "needs_normalization",
                receipt, receipt_artifact, candidate,
            )
        except Exception:
            if _attempt_is_running(database, case_id, task_key, attempt_id):
                terminate_attempt(
                    database, case_id, task_key, attempt_id, "failed",
                    error_class="fetch_reuse_failed",
                )
            raise


def _m45_fetch_stage(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    m45_fetch_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> tuple[dict, dict] | dict:
    task_key = _m45_fetch_task_key(chain)
    route = _m3_route(routes, "fetch")
    history = _m45_fetch_history(
        database, workspace, case_id, chain, input_snapshot
    )
    existing = _m45_selected_fetch(database, workspace, case_id, chain, input_snapshot)
    if existing is not None:
        return existing
    terminal = history["terminal"]
    if isinstance(terminal, Mapping):
        return {"result": terminal["result"], "artifact": terminal["artifact"]}
    reuse = _m45_reuse_source(
        database, workspace, case_id, chain, input_snapshot, history
    )
    if reuse is not None:
        return _m45_reuse_fetch(
            database, workspace, case_id, route, capacities,
            chain, input_snapshot, reuse,
        )
    normalization = history.get("normalization")
    if isinstance(normalization, Mapping):
        return _m45_reuse_needs_normalization(
            database, workspace, case_id, route, capacities,
            chain, input_snapshot, normalization,
        )

    context = {
        "case_id": case_id,
        "task_key": task_key,
        "execution_profile": profile,
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi": chain["doi"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "source_round_id": chain["source_round_id"],
        "candidate": chain["candidate"],
        "pscreen_path": chain["pscreen_selection"]["artifact_path"],
        "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
        "input_snapshot_path": input_snapshot["artifact_path"],
        "input_snapshot_sha256": input_snapshot["artifact_sha256"],
        "input_snapshot": input_snapshot,
        "chain": chain,
        "anna_tools": anna_tools or {},
        "_fetch_state": {},
    }

    def invoke(attempt_context: dict, agent: Callable[[dict], object]) -> object:
        return _m45_fetch_invoke(workspace, attempt_context, agent)

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, task_key, route, profile, capacities["fetch"],
        invoke, m45_fetch_agent,
        None if runtime_candidates is None else runtime_candidates.get("fetch"),
        M45_FETCH_PROMPT, context, "fetch",
        lambda model, case_workspace, prompt: create_langchain_m3_agent(
            "npl_fetch", model, case_workspace, prompt
        ),
    )
    terminal = value if isinstance(value, Mapping) else {}
    if terminal.get("status") == "submitted":
        receipt_path = terminal.get("receipt_path")
        receipt_sha256 = terminal.get("receipt_sha256")
        if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="fetch_receipt_invalid",
            )
            raise M2Error("M4.5 Fetch submitted receipt is incomplete")
        try:
            receipt_artifact = _registered_artifact(
                database, workspace, case_id, receipt_path, receipt_sha256
            )
            receipt, candidate, fulltext = _m45_validate_receipt(
                database, workspace, case_id, task_key, attempt_id,
                receipt_path, receipt_sha256, chain, input_snapshot,
            )
            if (
                receipt["status"] != "success"
                or fulltext is None
                or terminal.get("candidate_path") != candidate["relative_path"]
                or terminal.get("candidate_sha256") != candidate["sha256"]
                or terminal.get("fulltext_path") != fulltext["relative_path"]
                or terminal.get("fulltext_sha256") != fulltext["sha256"]
            ):
                raise M2Error("M4.5 Fetch terminal binding is invalid")
        except M2Error as error:
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="fetch_receipt_invalid",
            )
            raise M2Error("M4.5 Fetch receipt is invalid") from error
        receipt = {
            **receipt,
            "receipt_path": receipt_artifact["relative_path"],
            "receipt_sha256": receipt_artifact["sha256"],
        }
        try:
            return _m45_fetch_success(
                database, workspace, case_id, route, chain, input_snapshot,
                attempt_id, attempt_dir, receipt, candidate, fulltext,
            )
        except Exception:
            if _attempt_is_running(database, case_id, task_key, attempt_id):
                terminate_attempt(
                    database, case_id, task_key, attempt_id, "failed",
                    error_class="fetch_validation_failed",
                )
            raise
    if terminal.get("status") == "needs_input":
        reason = _safe_error(terminal.get("reason_code"), "fetch_needs_input")
        if reason != "needs_normalization":
            return _m45_fetch_failure(
                database, workspace, case_id, route, chain, input_snapshot,
                attempt_id, attempt_dir, "failed", reason,
            )
        receipt_path = terminal.get("receipt_path")
        receipt_sha256 = terminal.get("receipt_sha256")
        try:
            if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
                raise M2Error("M4.5 Fetch needs_normalization receipt is incomplete")
            receipt_artifact = _registered_artifact(
                database, workspace, case_id, receipt_path, receipt_sha256
            )
            receipt, candidate, fulltext = _m45_validate_receipt(
                database, workspace, case_id, task_key, attempt_id,
                receipt_path, receipt_sha256, chain, input_snapshot,
            )
            if (
                receipt["status"] != "needs_normalization"
                or fulltext is not None
                or terminal.get("candidate_path") != candidate["relative_path"]
                or terminal.get("candidate_sha256") != candidate["sha256"]
            ):
                raise M2Error("M4.5 Fetch needs_normalization terminal is invalid")
        except M2Error as error:
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="fetch_receipt_invalid",
            )
            raise M2Error("M4.5 Fetch receipt is invalid") from error
        return _m45_fetch_failure(
            database, workspace, case_id, route, chain, input_snapshot,
            attempt_id, attempt_dir, "needs_normalization", reason,
            receipt, receipt_artifact, candidate,
        )
    if _attempt_is_running(database, case_id, task_key, attempt_id):
        terminate_attempt(
            database, case_id, task_key, attempt_id, "failed",
            error_class="fetch_terminal_missing",
        )
    raise M2Error("M4.5 Fetch terminal result is invalid")

def _m45_compare_packet(
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": chain["inputs"]["case_id"],
        "task_key": _m45_compare_task_key(chain),
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "source_round_id": chain["source_round_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_contract_path": input_snapshot["artifact_path"],
        "input_contract_sha256": input_snapshot["artifact_sha256"],
        "inputs": {
            "task_info": [
                chain["inputs"]["input_contract"]["selected_task_info"]["artifact_path"],
                chain["inputs"]["input_contract"]["selected_task_info"]["artifact_sha256"],
            ],
            "feature": [
                chain["inputs"]["input_contract"]["selected_feature"]["artifact_path"],
                chain["inputs"]["input_contract"]["selected_feature"]["artifact_sha256"],
            ],
            "pscreen": [
                chain["pscreen_selection"]["artifact_path"],
                chain["pscreen_selection"]["artifact_sha256"],
            ],
            "fetch": [fetch_selection["artifact_path"], fetch_selection["artifact_sha256"]],
            "fulltext": [fetch_result["fulltext_path"], fetch_result["fulltext_sha256"]],
        },
    }


def _m45_compare_invoke(
    workspace: Path,
    context: dict,
    agent: Callable[[dict], object],
) -> object:
    packet = context["packet"]
    packet_artifact = _register_json(
        context["_database"], workspace, context["case_id"], context["task_key"],
        context["_attempt_id"], context["_attempt_dir"],
        "packet.json", "compare_packet", packet,
    )
    context["packet_path"] = packet_artifact["relative_path"]
    context["packet_sha256"] = packet_artifact["sha256"]
    packet_state = context.get("_m45_packet_state")
    if isinstance(packet_state, dict):
        packet_state.update({
            "packet_path": packet_artifact["relative_path"],
            "packet_sha256": packet_artifact["sha256"],
        })
    required = {
        value[0]: value[1]
        for value in packet["inputs"].values()
    }
    context["_m45_compare_required_paths"] = required
    context["_m3_read_artifact_paths"] = {path: path for path in required}
    context["_m45_compare_reads"] = set()
    seq = 0

    def read_file(path: str) -> str:
        nonlocal seq
        seq += 1
        if path not in required:
            raise _AgentReadPathError("M4.5 Compare read_file path is not Runner-approved")
        value = _read_agent_file(
            workspace, context, context["task_key"], seq, path
        )
        artifact = _registered_artifact(
            context["_database"], workspace, context["case_id"], path, required[path]
        )
        if artifact["sha256"] != required[path]:
            raise M2Error(f"M4.5 Compare selected artifact hash mismatch: {path}")
        context["_m45_compare_reads"].add(path)
        return value

    context["read_file"] = read_file
    value = agent(context)
    if set(context["_m45_compare_reads"]) != set(required):
        raise _M3RequiredArtifactReadError("M4.5 Compare required artifact reads were incomplete")
    return value


def _m45_restricted_identity_text(chain: Mapping[str, object]) -> tuple[str, ...]:
    candidate = chain["candidate"]
    values = [str(chain["doi"]), str(candidate["title"]), *candidate["authors"]]
    return tuple(
        normalized for value in values
        if (normalized := _normalized_text(value).casefold())
    )


def _m45_compare_value(
    value: object,
    feature_ids: Sequence[str],
    *,
    restricted_identity_text: Sequence[str] = (),
    forbidden_fulltext: str | None = None,
) -> dict:
    if not isinstance(value, Mapping) or set(value) != {"feature_comparisons"}:
        raise M2Error("M4.5 Compare result schema is invalid")
    comparisons = value["feature_comparisons"]
    if not isinstance(comparisons, list) or len(comparisons) != len(feature_ids):
        raise M2Error("M4.5 Compare must cover every Feature exactly once")
    normalized = []
    seen = set()
    for item in comparisons:
        if not isinstance(item, Mapping) or set(item) != {"feature_id", "conclusion", "evidence"}:
            raise M2Error("M4.5 Compare feature comparison schema is invalid")
        if (
            not isinstance(item["feature_id"], str)
            or item["feature_id"] not in feature_ids
            or item["feature_id"] in seen
            or item["conclusion"] not in {"disclosed", "not_disclosed", "uncertain"}
            or not isinstance(item["evidence"], str)
            or not item["evidence"].strip()
        ):
            raise M2Error("M4.5 Compare feature comparison is invalid")
        evidence = _normalized_text(item["evidence"]).casefold()
        if any(value in evidence for value in restricted_identity_text):
            raise M2Error("M4.5 Compare result contains restricted identity")
        if (
            isinstance(forbidden_fulltext, str)
            and len(evidence) >= 24
            and evidence in _normalized_text(forbidden_fulltext).casefold()
        ):
            raise M2Error("M4.5 Compare result contains raw fulltext")
        seen.add(item["feature_id"])
        normalized.append(dict(item))
    if seen != set(feature_ids):
        raise M2Error("M4.5 Compare did not cover every selected Feature")
    if [item["feature_id"] for item in normalized] != list(feature_ids):
        raise M2Error("M4.5 Compare Feature order is not deterministic")
    return {"feature_comparisons": normalized}


def _m45_compare_result_base(
    case_id: str,
    task_key: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": task_key,
        "role": "compare",
        "status": "completed",
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "source_round_id": chain["source_round_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_contract_path": input_snapshot["artifact_path"],
        "input_contract_sha256": input_snapshot["artifact_sha256"],
        "fetch_path": fetch_selection["artifact_path"],
        "fetch_sha256": fetch_selection["artifact_sha256"],
        "fulltext_path": fetch_result["fulltext_path"],
        "fulltext_sha256": fetch_result["fulltext_sha256"],
    }


def _m45_validate_compare_result_value(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
    attempt_id: str,
    result: Mapping[str, object],
) -> dict:
    task_key = _m45_compare_task_key(chain)
    base = _m45_compare_result_base(
        case_id, task_key, chain, input_snapshot, fetch_selection, fetch_result
    )
    required = set(base) | {
        "packet_path", "packet_sha256", "feature_comparisons", "execution",
    }
    if (
        not isinstance(result, Mapping)
        or set(result) != required
        or any(result[key] != value for key, value in base.items())
        or not isinstance(result["execution"], Mapping)
        or not isinstance(result["packet_path"], str)
        or not isinstance(result["packet_sha256"], str)
    ):
        raise M2Error("M4.5 Compare result input binding is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, result["packet_path"], result["packet_sha256"]
    )
    if (
        packet_artifact["task_key"] != task_key
        or packet_artifact["attempt_id"] != attempt_id
        or packet_artifact["kind"] != "compare_packet"
    ):
        raise M2Error("M4.5 Compare packet belongs to another attempt")
    try:
        packet = json.loads(
            secure_path(workspace, packet_artifact["relative_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("M4.5 Compare packet is unreadable") from error
    if packet != _m45_compare_packet(chain, input_snapshot, fetch_selection, fetch_result):
        raise M2Error("M4.5 Compare packet changed")
    with closing(sqlite3.connect(database)) as connection:
        attempt = connection.execute(
            """
            SELECT execution_mode, source_attempt_id FROM attempts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ?
            """,
            (case_id, task_key, attempt_id),
        ).fetchone()
    if attempt is None:
        raise M2Error("M4.5 Compare attempt is missing")
    if attempt[0] == "run":
        _m45_validate_required_reads(
            database, case_id, task_key, attempt_id,
            {value[0]: value[1] for value in packet["inputs"].values()},
        )
    elif attempt[0] != "reuse" or not isinstance(attempt[1], str):
        raise M2Error("M4.5 Compare attempt mode is invalid")
    fulltext = _registered_artifact(
        database, workspace, case_id,
        fetch_result["fulltext_path"], fetch_result["fulltext_sha256"],
    )
    if fulltext["kind"] != "npl_fulltext":
        raise M2Error("M4.5 Compare fulltext binding is invalid")
    try:
        fulltext_value = secure_path(
            workspace, fulltext["relative_path"], must_exist=True
        ).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise M2Error("M4.5 Compare fulltext is unreadable") from error
    _m45_compare_value(
        {"feature_comparisons": result["feature_comparisons"]},
        chain["matched_feature_ids"],
        restricted_identity_text=_m45_restricted_identity_text(chain),
        forbidden_fulltext=fulltext_value,
    )
    return dict(result)


def _m45_validate_compare_result(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
    selection: Mapping[str, object],
    result: Mapping[str, object],
) -> dict:
    task_key = _m45_compare_task_key(chain)
    selected = _m45_validate_compare_result_value(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result, selection["attempt_id"], result,
    )
    result_artifact = _registered_artifact(
        database, workspace, case_id, selection["artifact_path"], selection["artifact_sha256"]
    )
    if (
        result_artifact["task_key"] != task_key
        or result_artifact["attempt_id"] != selection["attempt_id"]
        or result_artifact["kind"] != "compare_result"
    ):
        raise M2Error("M4.5 selected Compare result belongs to another attempt")
    return selected


def _m45_selected_compare(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> tuple[dict, dict] | None:
    task_key = _m45_compare_task_key(chain)
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        return None
    selection, result = selected
    return {**selection, "task_key": task_key}, _m45_validate_compare_result(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result, selection, result,
    )


def _m45_compare_history(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> list[dict]:
    task_key = _m45_compare_task_key(chain)
    with closing(sqlite3.connect(database)) as connection:
        attempts = connection.execute(
            """
            SELECT attempt_id, status FROM attempts
            WHERE case_id = ? AND task_key = ?
            ORDER BY started_at DESC, attempt_id DESC
            """,
            (case_id, task_key),
        ).fetchall()
        rows = connection.execute(
            """
            SELECT attempt_id, relative_path, sha256
            FROM artifacts
            WHERE case_id = ? AND task_key = ? AND kind = 'compare_result'
            ORDER BY rowid DESC
            """,
            (case_id, task_key),
        ).fetchall()
    if any(status == "running" for _attempt_id, status in attempts):
        raise M2Error("compare_history_uncertain")
    if any(status not in {"completed", "partial", "failed", "cancelled"} for _attempt_id, status in attempts):
        raise M2Error("compare_result_integrity_failed")
    error, _records = _validated_history_tool_calls(
        database, case_id, task_key, uncertain_error="compare_history_uncertain",
    )
    if error is not None:
        raise M2Error(error)
    records = []
    for attempt_id, path, sha256 in rows:
        try:
            artifact = _registered_artifact(database, workspace, case_id, path, sha256)
            value = json.loads(
                secure_path(workspace, artifact["relative_path"], must_exist=True)
                .read_text(encoding="utf-8")
            )
            result = _m45_validate_compare_result_value(
                database, workspace, case_id, chain, input_snapshot,
                fetch_selection, fetch_result, attempt_id, value,
            )
        except (
            ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError,
        ) as error:
            raise M2Error("compare_result_integrity_failed") from error
        records.append({
            "attempt_id": attempt_id,
            "result": result,
            "artifact": artifact,
        })
    return records


def _m45_compare_reuse_source(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
    history: Sequence[Mapping[str, object]] | None = None,
) -> tuple[str, dict] | None:
    records = (
        _m45_compare_history(
            database, workspace, case_id, chain, input_snapshot,
            fetch_selection, fetch_result,
        ) if history is None else history
    )
    for item in records:
        if (
            isinstance(item, Mapping)
            and isinstance(item.get("attempt_id"), str)
            and isinstance(item.get("result"), Mapping)
            and item["result"].get("status") == "completed"
        ):
            return item["attempt_id"], dict(item["result"])
    return None


def _m45_compare_success(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
    attempt_id: str,
    attempt_dir: str,
    packet_artifact: Mapping[str, object],
    comparisons: Mapping[str, object],
) -> tuple[dict, dict]:
    task_key = _m45_compare_task_key(chain)
    result = {
        **_m45_compare_result_base(
            case_id, task_key, chain, input_snapshot, fetch_selection, fetch_result
        ),
        "packet_path": packet_artifact["relative_path"],
        "packet_sha256": packet_artifact["sha256"],
        "feature_comparisons": comparisons["feature_comparisons"],
        "execution": _attempt_execution_snapshot(
            database, case_id, task_key, attempt_id, route, "compare"
        ),
    }
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json", "compare_result", result,
    )
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="compare",
        required_task_keys=[
            "task-info", "feature", f"paper:{chain['paper_round_id']}",
            f"pscreen:{chain['paper_round_id']}", input_snapshot["task_key"],
            _m45_fetch_task_key(chain),
        ],
    )
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        raise M2Error("M4.5 Compare selection disappeared")
    return {**selected[0], "task_key": task_key}, selected[1]


def _m45_compare_stage(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    m45_compare_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> tuple[dict, dict]:
    task_key = _m45_compare_task_key(chain)
    route = _m3_route(routes, "compare")
    history = _m45_compare_history(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result,
    )
    existing = _m45_selected_compare(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result,
    )
    if existing is not None:
        return existing
    reuse = _m45_compare_reuse_source(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result, history,
    )
    if reuse is not None:
        source_attempt_id, source_result = reuse
        with capacities["compare"]:
            attempt_id, attempt_dir = _start_attempt(
                database, workspace, case_id, task_key, "compare", route,
                execution_mode="reuse", source_attempt_id=source_attempt_id,
            )
            try:
                packet_artifact = _register_json(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "packet.json", "compare_packet",
                    _m45_compare_packet(
                        chain, input_snapshot, fetch_selection, fetch_result
                    ),
                )
                return _m45_compare_success(
                    database, workspace, case_id, route, chain, input_snapshot,
                    fetch_selection, fetch_result, attempt_id, attempt_dir,
                    packet_artifact,
                    {"feature_comparisons": source_result["feature_comparisons"]},
                )
            except Exception:
                if _attempt_is_running(database, case_id, task_key, attempt_id):
                    terminate_attempt(
                        database, case_id, task_key, attempt_id, "failed",
                        error_class="compare_reuse_failed",
                    )
                raise

    packet = _m45_compare_packet(chain, input_snapshot, fetch_selection, fetch_result)
    context = {
        "case_id": case_id,
        "task_key": task_key,
        "execution_profile": profile,
        "packet": packet,
        "_m45_packet_state": {},
    }

    def invoke(attempt_context: dict, agent: Callable[[dict], object]) -> object:
        return _m45_compare_invoke(workspace, attempt_context, agent)

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, task_key, route, profile, capacities["compare"],
        invoke, m45_compare_agent,
        None if runtime_candidates is None else runtime_candidates.get("compare"),
        M45_COMPARE_PROMPT, context, "compare",
        lambda model, case_workspace, prompt: create_langchain_m3_agent(
            "compare", model, case_workspace, prompt
        ),
    )
    try:
        fulltext_value = secure_path(
            workspace, fetch_result["fulltext_path"], must_exist=True
        ).read_text(encoding="utf-8")
        comparisons = _m45_compare_value(
            value, chain["matched_feature_ids"],
            restricted_identity_text=_m45_restricted_identity_text(chain),
            forbidden_fulltext=fulltext_value,
        )
        packet_state = context["_m45_packet_state"]
        packet_artifact = _registered_artifact(
            database, workspace, case_id, packet_state["packet_path"], packet_state["packet_sha256"]
        )
        return _m45_compare_success(
            database, workspace, case_id, route, chain, input_snapshot,
            fetch_selection, fetch_result, attempt_id, attempt_dir,
            packet_artifact, comparisons,
        )
    except Exception:
        if _attempt_is_running(database, case_id, task_key, attempt_id):
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="compare_validation_failed",
            )
        raise

def _m45_candidate_snapshot(
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch: Mapping[str, object] | None,
    compare: Mapping[str, object] | None,
    *,
    status: str,
    reason_code: str | None = None,
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"candidate-state:m4-5:{chain['paper_round_id']}",
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_snapshot": {
            "task_key": input_snapshot["task_key"],
            "attempt_id": input_snapshot["attempt_id"],
            "artifact_path": input_snapshot["artifact_path"],
            "artifact_sha256": input_snapshot["artifact_sha256"],
        },
        "fetch": None if fetch is None else {
            "task_key": fetch["task_key"],
            "attempt_id": fetch["attempt_id"],
            "artifact_path": fetch["artifact_path"],
            "artifact_sha256": fetch["artifact_sha256"],
        },
        "compare": None if compare is None else {
            "task_key": compare["task_key"],
            "attempt_id": compare["attempt_id"],
            "artifact_path": compare["artifact_path"],
            "artifact_sha256": compare["artifact_sha256"],
        },
        "status": status,
        "reason_code": reason_code,
        "round_barrier": "closed" if compare is not None else "open",
        "advancement_authority": "validated_selected_fetch_and_compare_only",
    }


def _m45_barrier_snapshot(
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
    fetch: Mapping[str, object] | None,
    compare: Mapping[str, object] | None,
    *,
    status: str,
    reason_code: str | None = None,
) -> dict:
    return {
        "schema_version": M45_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"barrier:paper-fetch-compare:{chain['paper_round_id']}",
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "status": status,
        "round_barrier": "closed" if compare is not None else "open",
        "selected": {
            "input_snapshot": {
                "task_key": input_snapshot["task_key"],
                "attempt_id": input_snapshot["attempt_id"],
                "artifact_path": input_snapshot["artifact_path"],
                "artifact_sha256": input_snapshot["artifact_sha256"],
            },
            "candidate_snapshot": {
                "task_key": candidate_snapshot["task_key"],
                "attempt_id": candidate_selection["attempt_id"],
                "artifact_path": candidate_selection["artifact_path"],
                "artifact_sha256": candidate_selection["artifact_sha256"],
            },
            "fetch": None if fetch is None else {
                "task_key": fetch["task_key"],
                "attempt_id": fetch["attempt_id"],
                "artifact_path": fetch["artifact_path"],
                "artifact_sha256": fetch["artifact_sha256"],
            },
            "compare": None if compare is None else {
                "task_key": compare["task_key"],
                "attempt_id": compare["attempt_id"],
                "artifact_path": compare["artifact_path"],
                "artifact_sha256": compare["artifact_sha256"],
            },
        },
        "candidate": {
            "doc_type": "scholar_paper",
            "doc_id": chain["doc_id"],
            "external_doc_id": chain["external_doc_id"],
            "doi_sha256": _m45_doi_sha256(chain),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "matched_feature_count": len(chain["matched_feature_ids"]),
        },
        "overall_m4_coverage": "unchanged",
        "advancement_authority": "validated_selected_fetch_and_compare_only",
        "reason_code": reason_code,
        "deferred": {
            "additional_paper_candidates_and_rounds": "deferred",
            "public_doi_fallback": "deferred_m4_5",
            "manual_fulltext_and_user_recovery": "deferred_m4_5",
            "gap_source_routing_merge": "deferred_m4_5",
            "m4_overall_coverage": "not_closed_by_m4_5",
            "judge_report": "not_started_m5",
        },
    }


def _m46_safe_reason(value: object, default: str) -> str:
    return _safe_error(value, default)


def _m46_fd_flags(*, directory: bool) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if (
        not isinstance(nofollow, int)
        or nofollow == 0
        or os.open not in getattr(os, "supports_dir_fd", ())
    ):
        raise M2Error("side_effect_fd_unsupported")
    flags = os.O_RDONLY | nofollow
    cloexec = getattr(os, "O_CLOEXEC", 0)
    if isinstance(cloexec, int):
        flags |= cloexec
    if directory:
        directory_flag = getattr(os, "O_DIRECTORY", None)
        if not isinstance(directory_flag, int) or directory_flag == 0:
            raise M2Error("side_effect_fd_unsupported")
        flags |= directory_flag
    return flags


def _m46_fd_snapshot(
    fd: int,
    *,
    expected_size: int | None = None,
    max_bytes: int | None = None,
) -> tuple[os.stat_result, bytes, str]:
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise M2Error("side_effect_file_invalid")
        if (
            expected_size is not None
            and (isinstance(expected_size, bool) or not isinstance(expected_size, int))
        ) or (
            max_bytes is not None
            and (isinstance(max_bytes, bool) or not isinstance(max_bytes, int))
        ):
            raise M2Error("side_effect_file_invalid")
        if expected_size is not None and info.st_size != expected_size:
            raise M2Error("side_effect_file_invalid")
        if max_bytes is not None and info.st_size > max_bytes:
            raise M2Error("side_effect_file_invalid")
        os.lseek(fd, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if (
                expected_size is not None and size > expected_size
            ) or (max_bytes is not None and size > max_bytes):
                raise M2Error("side_effect_file_invalid")
            digest.update(chunk)
            chunks.append(chunk)
        if expected_size is not None and size != expected_size:
            raise M2Error("side_effect_file_invalid")
        return info, b"".join(chunks), digest.hexdigest()
    except OSError as error:
        raise M2Error("side_effect_file_invalid") from error
    finally:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            pass


def _m46_root_visible(root: Mapping[str, object]) -> None:
    path = root["path"]
    try:
        info = path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or path.is_symlink()
            or (info.st_dev, info.st_ino) != root["identity"]
            or path.resolve(strict=True) != root["resolved"]
        ):
            raise M2Error("side_effect_root_invalid")
        visible_fd = os.open(str(path), _m46_fd_flags(directory=True))
        try:
            visible = os.fstat(visible_fd)
        finally:
            os.close(visible_fd)
        if (visible.st_dev, visible.st_ino) != root["identity"]:
            raise M2Error("side_effect_root_invalid")
    except M2Error:
        raise
    except (OSError, ValueError) as error:
        raise M2Error("side_effect_root_invalid") from error


def _m46_target_parts(root: Mapping[str, object], value: object) -> tuple[str, ...]:
    if not isinstance(value, (str, Path)):
        raise M2Error("side_effect_path_invalid")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise M2Error("side_effect_path_invalid")
    try:
        relative = path.relative_to(root["path"])
        resolved = path.resolve(strict=True)
    except (OSError, ValueError) as error:
        raise M2Error("side_effect_path_invalid") from error
    if not relative.parts or not resolved.is_relative_to(root["resolved"]):
        raise M2Error("side_effect_path_invalid")
    return relative.parts


def _m46_open_dirs(
    root_fd: int,
    parts: Sequence[str],
    *,
    identity_sink: list[tuple[int, int, int]] | None = None,
    descriptor_sink: list[int] | None = None,
) -> int:
    current = os.dup(root_fd)
    sink_start = 0 if descriptor_sink is None else len(descriptor_sink)
    try:
        for part in parts:
            next_fd = os.open(
                part, _m46_fd_flags(directory=True), dir_fd=current
            )
            try:
                if identity_sink is not None:
                    info = os.fstat(next_fd)
                    if not stat.S_ISDIR(info.st_mode):
                        raise OSError("opened path component is not a directory")
                    identity_sink.append(
                        (info.st_dev, info.st_ino, info.st_ctime_ns)
                    )
                if descriptor_sink is not None:
                    descriptor_sink.append(next_fd)
                if descriptor_sink is None or current not in descriptor_sink:
                    os.close(current)
                current = next_fd
            except OSError:
                if descriptor_sink is None or next_fd not in descriptor_sink:
                    try:
                        os.close(next_fd)
                    except OSError:
                        pass
                raise
        return current
    except OSError:
        if descriptor_sink is None or current not in descriptor_sink:
            try:
                os.close(current)
            except OSError:
                pass
        if descriptor_sink is not None:
            for descriptor in reversed(descriptor_sink[sink_start:]):
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            del descriptor_sink[sink_start:]
        raise


def _m46_open_target(root_fd: int, parts: Sequence[str]) -> int:
    if not parts:
        raise M2Error("side_effect_path_invalid")
    parent_fd = _m46_open_dirs(root_fd, parts[:-1])
    try:
        return os.open(
            parts[-1], _m46_fd_flags(directory=False), dir_fd=parent_fd
        )
    finally:
        os.close(parent_fd)


@contextmanager
def _m46_side_effect_root(path: Path):
    fd = -1
    try:
        _m46_fd_flags(directory=True)
        info = path.lstat()
        resolved = path.resolve(strict=True)
        if not path.is_absolute() or not stat.S_ISDIR(info.st_mode) or path.is_symlink():
            raise M2Error("side_effect_root_invalid")
        fd = os.open(str(path), _m46_fd_flags(directory=True))
        opened = os.fstat(fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
        ):
            raise M2Error("side_effect_root_invalid")
        root = {
            "path": path,
            "resolved": resolved,
            "fd": fd,
            "identity": (opened.st_dev, opened.st_ino),
        }
    except M2Error:
        if fd >= 0:
            os.close(fd)
        raise
    except (OSError, ValueError) as error:
        if fd >= 0:
            os.close(fd)
        raise M2Error("side_effect_root_invalid") from error
    try:
        yield root
    finally:
        os.close(root["fd"])


@contextmanager
def _m46_side_effect_file(root: Mapping[str, object], value: object):
    _m46_root_visible(root)
    parts = _m46_target_parts(root, value)
    fd = -1
    try:
        fd = _m46_open_target(root["fd"], parts)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise M2Error("side_effect_file_invalid")
        yield {"fd": fd, "parts": parts, "identity": (info.st_dev, info.st_ino)}
    except M2Error:
        raise
    except (OSError, ValueError) as error:
        raise M2Error("side_effect_file_invalid") from error
    finally:
        if fd >= 0:
            os.close(fd)


def _m46_read_post_call(root: Mapping[str, object], value: object) -> bytes:
    with _m46_side_effect_file(root, value) as target:
        _info, data, _sha256 = _m46_fd_snapshot(target["fd"])
    _m46_root_visible(root)
    return data


def _m46_verify_input_file(
    root: Mapping[str, object], target: Mapping[str, object], expected_sha256: str
) -> None:
    _m46_root_visible(root)
    visible_fd = -1
    try:
        visible_fd = _m46_open_target(root["fd"], target["parts"])
        visible = os.fstat(visible_fd)
        if (
            not stat.S_ISREG(visible.st_mode)
            or (visible.st_dev, visible.st_ino) != target["identity"]
        ):
            raise M2Error("mcp_pdf_input_integrity_failed")
    except M2Error:
        raise
    except (OSError, ValueError) as error:
        raise M2Error("mcp_pdf_input_integrity_failed") from error
    finally:
        if visible_fd >= 0:
            os.close(visible_fd)
    info, _data, sha256 = _m46_fd_snapshot(target["fd"])
    if (info.st_dev, info.st_ino) != target["identity"] or sha256 != expected_sha256:
        raise M2Error("mcp_pdf_input_integrity_failed")
    _m46_root_visible(root)


def _m46_unlink_post_call(root: Mapping[str, object], value: object) -> None:
    if os.unlink not in getattr(os, "supports_dir_fd", ()):
        raise M2Error("side_effect_fd_unsupported")
    _m46_root_visible(root)
    parts = _m46_target_parts(root, value)
    parent_fd = -1
    try:
        parent_fd = _m46_open_dirs(root["fd"], parts[:-1])
        os.unlink(parts[-1], dir_fd=parent_fd)
    except (OSError, ValueError) as error:
        raise M2Error("side_effect_file_cleanup_failed") from error
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)
    _m46_root_visible(root)


def _m46_normalized_text(
    value: object,
    candidate: Mapping[str, object],
    doi: str,
) -> str:
    text = _m45_normalized_text(value, candidate, doi)
    if text.casefold().startswith(("error:", "traceback", "access denied", "not found:")):
        raise M2Error("fulltext_error_page")
    if "\ufffd" in text or any(
        ord(char) < 32 and char not in "\r\n\t" for char in text
    ):
        raise M2Error("fulltext_encoding_invalid")
    return text


def _m46_read_receipt(
    database: Path,
    workspace: Path,
    case_id: str,
    receipt_path: str,
    receipt_sha256: str,
) -> tuple[dict, dict]:
    artifact = _registered_artifact(database, workspace, case_id, receipt_path, receipt_sha256)
    if artifact["kind"] != "fetch_receipt":
        raise M2Error("fetch_receipt_integrity_failed")
    try:
        value = json.loads(
            secure_path(workspace, receipt_path, must_exist=True).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("fetch_receipt_integrity_failed") from error
    if not isinstance(value, dict):
        raise M2Error("fetch_receipt_integrity_failed")
    return value, artifact


def _m46_prior_receipt(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    receipt: Mapping[str, object],
    *,
    seen: set[tuple[str, str]] | None = None,
) -> tuple[dict, dict, dict | None, dict | None, dict]:
    path = receipt.get("prior_receipt_path")
    sha256 = receipt.get("prior_receipt_sha256")
    if path is None or sha256 is None:
        raise M2Error("fetch_receipt_integrity_failed")
    if not isinstance(path, str) or not isinstance(sha256, str):
        raise M2Error("fetch_receipt_integrity_failed")
    marker = (str(receipt.get("attempt_id")), path)
    if seen is not None and marker in seen:
        raise M2Error("fetch_receipt_integrity_failed")
    nested_seen = set() if seen is None else set(seen)
    nested_seen.add(marker)
    previous, artifact = _m46_read_receipt(database, workspace, case_id, path, sha256)
    if previous.get("schema_version") == M45_SCHEMA_VERSION:
        try:
            validated, candidate, fulltext = _m45_validate_receipt(
                database, workspace, case_id, receipt["task_key"],
                previous["attempt_id"], path, sha256, chain, input_snapshot,
            )
        except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("fetch_receipt_integrity_failed") from error
        return validated, artifact, candidate, fulltext, nested_seen
    if previous.get("schema_version") != M46_SCHEMA_VERSION:
        raise M2Error("fetch_receipt_integrity_failed")
    validated, candidate, fulltext, pdf, _ = _m46_validate_receipt(
        database, workspace, case_id, chain, input_snapshot,
        previous["attempt_id"], path, sha256, _seen=nested_seen,
    )
    return validated, artifact, candidate, fulltext, pdf


def _m46_receipt_value(
    context: Mapping[str, object],
    *,
    call_seq: int | None,
    source: str,
    operation: str,
    status: str,
    phase: str,
    content_type: str | None,
    identity_status: str,
    source_attempt_id: str,
    prior: Mapping[str, object] | None,
    pdf_candidate: Mapping[str, object] | None,
    candidate: Mapping[str, object] | None,
    fulltext: Mapping[str, object] | None,
    reason_code: str | None,
    receipt_id: str,
) -> dict:
    prior_path = None if prior is None else prior["receipt_path"]
    prior_sha256 = None if prior is None else prior["receipt_sha256"]
    pdf_path = None if pdf_candidate is None else pdf_candidate["relative_path"]
    pdf_sha256 = None if pdf_candidate is None else pdf_candidate["sha256"]
    candidate_path = None if candidate is None else candidate["relative_path"]
    candidate_sha256 = None if candidate is None else candidate["sha256"]
    fulltext_path = None if fulltext is None else fulltext["relative_path"]
    fulltext_sha256 = None if fulltext is None else fulltext["sha256"]
    return {
        "schema_version": M46_SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "case_id": context["case_id"],
        "task_key": context["task_key"],
        "attempt_id": context["_attempt_id"],
        "source": source,
        "operation": operation,
        "status": status,
        "doc_type": context["doc_type"],
        "source_round_id": context["source_round_id"],
        "doc_id": context["doc_id"],
        "external_doc_id": context["external_doc_id"],
        "doi_sha256": context["doi_sha256"],
        "candidate_identity_sha256": context["candidate_identity_sha256"],
        "matched_feature_count": context["matched_feature_count"],
        "phase": phase,
        "content_type": content_type,
        "identity_status": identity_status,
        "reason_code": reason_code,
        "input_snapshot_path": context["input_snapshot_path"],
        "input_snapshot_sha256": context["input_snapshot_sha256"],
        "input_packet_path": context["input_packet_path"],
        "input_packet_sha256": context["input_packet_sha256"],
        "pscreen_path": context["pscreen_path"],
        "pscreen_sha256": context["pscreen_sha256"],
        "tool_call_seq": call_seq,
        "source_attempt_id": source_attempt_id,
        "prior_receipt_path": prior_path,
        "prior_receipt_sha256": prior_sha256,
        "pdf_candidate_path": pdf_path,
        "pdf_candidate_sha256": pdf_sha256,
        "candidate_path": candidate_path,
        "candidate_sha256": candidate_sha256,
        "fulltext_path": fulltext_path,
        "fulltext_sha256": fulltext_sha256,
        "content_sha256": fulltext_sha256,
    }


def _m46_receipt_context(
    receipt: Mapping[str, object],
    artifact: Mapping[str, object],
) -> dict:
    return {
        **dict(receipt),
        "receipt_path": artifact["relative_path"],
        "receipt_sha256": artifact["sha256"],
    }


def _m46_validate_receipt(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    receipt_path: str,
    receipt_sha256: str,
    *,
    _seen: set[tuple[str, str]] | None = None,
) -> tuple[dict, dict | None, dict | None, dict | None, dict]:
    receipt, receipt_artifact = _m46_read_receipt(
        database, workspace, case_id, receipt_path, receipt_sha256
    )
    if (
        receipt.get("schema_version") != M46_SCHEMA_VERSION
        or receipt.get("case_id") != case_id
        or receipt.get("task_key") != _m45_fetch_task_key(chain)
        or receipt.get("attempt_id") != attempt_id
        or receipt_artifact["task_key"] != receipt["task_key"]
        or receipt_artifact["attempt_id"] != attempt_id
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    expected_keys = {
        "schema_version", "receipt_id", "case_id", "task_key", "attempt_id",
        "source", "operation", "status", "doc_type", "source_round_id", "doc_id",
        "external_doc_id", "doi_sha256", "candidate_identity_sha256",
        "matched_feature_count", "phase", "content_type", "identity_status",
        "reason_code", "input_snapshot_path", "input_snapshot_sha256",
        "input_packet_path", "input_packet_sha256", "pscreen_path", "pscreen_sha256",
        "tool_call_seq", "source_attempt_id", "prior_receipt_path",
        "prior_receipt_sha256", "pdf_candidate_path", "pdf_candidate_sha256",
        "candidate_path", "candidate_sha256", "fulltext_path", "fulltext_sha256",
        "content_sha256",
    }
    if set(receipt) != expected_keys:
        raise M2Error("fetch_receipt_integrity_failed")
    source = receipt["source"]
    status = receipt["status"]
    operation = receipt["operation"]
    if source not in {*M46_SOURCES, "manual_pdf"} or operation not in {
        "fetch_source", "manual_input", "reuse"
    }:
        raise M2Error("fetch_receipt_integrity_failed")
    phases = {
        "anna": ("acquire", {"candidate", "failed"}),
        "public_doi": ("public_doi", {"candidate", "failed"}),
        "mcp_pdf": ("text_extraction", {"no_text", "success", "failed"}),
        "paddleocr_vl": ("ocr", {"success", "failed"}),
        "deepseek_ocr_2": ("ocr", {"success", "failed"}),
        "manual_pdf": ("manual_input", {"candidate"}),
        "manual_markdown": ("manual_input", {"candidate", "success"}),
    }
    expected_phase, allowed_statuses = phases[source]
    if receipt["phase"] != expected_phase or status not in allowed_statuses:
        raise M2Error("fetch_receipt_integrity_failed")
    if (
        receipt["source_round_id"] != chain["source_round_id"]
        or receipt["doc_type"] != "scholar_paper"
        or receipt["doc_id"] != chain["doc_id"]
        or receipt["external_doc_id"] != chain["external_doc_id"]
        or receipt["doi_sha256"] != _m45_doi_sha256(chain)
        or receipt["candidate_identity_sha256"] != _m45_candidate_identity_sha256(chain)
        or receipt["matched_feature_count"] != len(chain["matched_feature_ids"])
        or receipt["input_snapshot_path"] != input_snapshot["artifact_path"]
        or receipt["input_snapshot_sha256"] != input_snapshot["artifact_sha256"]
        or receipt["pscreen_path"] != chain["pscreen_selection"]["artifact_path"]
        or receipt["pscreen_sha256"] != chain["pscreen_selection"]["artifact_sha256"]
        or receipt["identity_status"] not in {"passed", "unknown"}
        or (
            operation == "fetch_source"
            and (
                not isinstance(receipt["tool_call_seq"], int)
                or receipt["tool_call_seq"] < 1
                or receipt["receipt_id"] != (
                    f"{receipt['task_key']}:{attempt_id}:{receipt['tool_call_seq']}:{source}"
                )
            )
        )
        or (
            operation == "manual_input"
            and (
                receipt["tool_call_seq"] is not None
                or receipt["receipt_id"] != (
                    f"{receipt['task_key']}:{attempt_id}:"
                    f"{'manual_markdown' if source == 'manual_markdown' else 'manual_pdf'}"
                )
            )
        )
        or (
            operation == "reuse"
            and (
                receipt["tool_call_seq"] is not None
                or receipt["receipt_id"] != f"{receipt['task_key']}:{attempt_id}:reuse:{source}"
            )
        )
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    if not isinstance(receipt["source_attempt_id"], str) or re.fullmatch(
        r"attempt_[0-9]+", receipt["source_attempt_id"]
    ) is None:
        raise M2Error("fetch_receipt_integrity_failed")
    if status == "success":
        if receipt["content_type"] != "normalized_text" or receipt["identity_status"] != "passed":
            raise M2Error("fetch_receipt_integrity_failed")
    elif receipt["content_type"] != "pdf" and not (
        source in {"anna", "public_doi"}
        and status == "failed"
        and receipt["content_type"] is None
    ) and not (
        source == "manual_markdown"
        and status in {"candidate", "success"}
        and receipt["content_type"] in {"markdown", "normalized_text"}
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    if status == "no_text" and receipt["reason_code"] != "no_text":
        raise M2Error("fetch_receipt_integrity_failed")
    if status == "failed":
        if _m46_safe_reason(receipt["reason_code"], "") != receipt["reason_code"]:
            raise M2Error("fetch_receipt_integrity_failed")
        if source == "public_doi" and receipt["reason_code"] not in PUBLIC_DOI_ERROR_CLASSES:
            raise M2Error("fetch_receipt_integrity_failed")
    if status not in {"failed", "no_text"} and receipt["reason_code"] is not None:
        raise M2Error("fetch_receipt_integrity_failed")

    packet_artifact = _registered_artifact(
        database, workspace, case_id,
        receipt["input_packet_path"], receipt["input_packet_sha256"],
    )
    if (
        packet_artifact["task_key"] != receipt["task_key"]
        or packet_artifact["attempt_id"] != attempt_id
        or packet_artifact["kind"] != "fetch_input_packet"
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    try:
        packet = json.loads(
            secure_path(workspace, packet_artifact["relative_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("fetch_receipt_integrity_failed") from error
    if packet != _m45_fetch_packet_value(case_id, receipt["task_key"], chain, input_snapshot):
        raise M2Error("fetch_receipt_integrity_failed")

    pdf_artifact = None
    if receipt["pdf_candidate_path"] is not None:
        if not isinstance(receipt["pdf_candidate_sha256"], str):
            raise M2Error("fetch_receipt_integrity_failed")
        pdf_artifact = _registered_artifact(
            database, workspace, case_id,
            receipt["pdf_candidate_path"], receipt["pdf_candidate_sha256"],
        )
        if (
            pdf_artifact["task_key"] != receipt["task_key"]
            or pdf_artifact["attempt_id"] != attempt_id
            or pdf_artifact["kind"] != "npl_candidate_pdf"
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        try:
            if not secure_path(workspace, pdf_artifact["relative_path"], must_exist=True).read_bytes().startswith(b"%PDF-"):
                raise M2Error("fetch_receipt_integrity_failed")
        except OSError as error:
            raise M2Error("fetch_receipt_integrity_failed") from error
    elif not (
        source == "manual_markdown" and status in {"candidate", "success"}
    ) and (source not in {"anna", "public_doi"} or status != "failed"):
        raise M2Error("fetch_receipt_integrity_failed")

    candidate_artifact = None
    if receipt["candidate_path"] is not None:
        if not isinstance(receipt["candidate_sha256"], str):
            raise M2Error("fetch_receipt_integrity_failed")
        candidate_artifact = _registered_artifact(
            database, workspace, case_id,
            receipt["candidate_path"], receipt["candidate_sha256"],
        )
        expected_kind = (
            "npl_fulltext_candidate"
            if status == "success"
            else "npl_manual_markdown"
            if source == "manual_markdown" and operation == "manual_input"
            else "npl_candidate_pdf"
        )
        if (
            candidate_artifact["task_key"] != receipt["task_key"]
            or candidate_artifact["attempt_id"] != attempt_id
            or candidate_artifact["kind"] != expected_kind
        ):
            raise M2Error("fetch_receipt_integrity_failed")
    if status == "success":
        if candidate_artifact is None or (
            pdf_artifact is None and source != "manual_markdown"
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        fulltext_artifact = _registered_artifact(
            database, workspace, case_id,
            receipt["fulltext_path"], receipt["fulltext_sha256"],
        )
        if (
            fulltext_artifact["task_key"] != receipt["task_key"]
            or fulltext_artifact["attempt_id"] != attempt_id
            or fulltext_artifact["kind"] != "npl_fulltext"
            or receipt["content_sha256"] != fulltext_artifact["sha256"]
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        try:
            text = secure_path(
                workspace, fulltext_artifact["relative_path"], must_exist=True
            ).read_text(encoding="utf-8")
            _m46_normalized_text(text, chain["candidate"], chain["doi"])
        except (OSError, UnicodeError, M2Error) as error:
            raise M2Error("fetch_receipt_integrity_failed") from error
    else:
        fulltext_artifact = None
        if any(receipt[key] is not None for key in ("fulltext_path", "fulltext_sha256", "content_sha256")):
            raise M2Error("fetch_receipt_integrity_failed")

    prior_record = None
    if operation == "reuse":
        if not isinstance(receipt["prior_receipt_path"], str) or not isinstance(
            receipt["prior_receipt_sha256"], str
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        prior_record, prior_artifact, prior_candidate, _prior_fulltext, _ = _m46_prior_receipt(
            database, workspace, case_id, chain, input_snapshot, receipt, seen=_seen
        )
        if (
            prior_record.get("status") != "success"
            or prior_record.get("source") != source
            or pdf_artifact is None
            or prior_record.get("pdf_candidate_sha256") != pdf_artifact["sha256"]
            or receipt["source_attempt_id"] != prior_record.get(
                "source_attempt_id", prior_record["attempt_id"]
            )
        ):
            raise M2Error("fetch_receipt_integrity_failed")
    elif source in {"anna", "manual_pdf", "manual_markdown"}:
        if source == "manual_markdown" and operation == "fetch_source":
            if not isinstance(receipt["prior_receipt_path"], str) or not isinstance(
                receipt["prior_receipt_sha256"], str
            ):
                raise M2Error("fetch_receipt_integrity_failed")
            prior_record, _prior_artifact, prior_candidate, _prior_fulltext, _ = _m46_prior_receipt(
                database, workspace, case_id, chain, input_snapshot, receipt, seen=_seen
            )
            if (
                receipt["source_attempt_id"] != prior_record.get(
                    "source_attempt_id", prior_record["attempt_id"]
                )
                or prior_record.get("source") != "manual_markdown"
                or prior_record.get("status") != "candidate"
                or prior_candidate is None
                or pdf_artifact is not None
            ):
                raise M2Error("fetch_receipt_integrity_failed")
        elif receipt["prior_receipt_path"] is not None or receipt["prior_receipt_sha256"] is not None:
            raise M2Error("fetch_receipt_integrity_failed")
        if receipt["source_attempt_id"] != attempt_id and operation != "fetch_source":
            raise M2Error("fetch_receipt_integrity_failed")
    elif source == "public_doi":
        if not isinstance(receipt["prior_receipt_path"], str) or not isinstance(
            receipt["prior_receipt_sha256"], str
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        prior_record, prior_artifact, prior_candidate, _prior_fulltext, _ = _m46_prior_receipt(
            database, workspace, case_id, chain, input_snapshot, receipt, seen=_seen
        )
        if (
            receipt["source_attempt_id"] != prior_record.get(
                "source_attempt_id", prior_record["attempt_id"]
            )
            or prior_record.get("source") != "anna"
            or prior_record.get("status") != "failed"
            or prior_record.get("reason_code") not in M410_ANNA_PUBLIC_FALLBACK_ERROR_CLASSES
            or prior_candidate is not None
            or (status == "candidate" and pdf_artifact is None)
            or (status == "failed" and pdf_artifact is not None)
        ):
            raise M2Error("fetch_receipt_integrity_failed")
    else:
        if not isinstance(receipt["prior_receipt_path"], str) or not isinstance(
            receipt["prior_receipt_sha256"], str
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        prior_record, prior_artifact, prior_candidate, _prior_fulltext, _ = _m46_prior_receipt(
            database, workspace, case_id, chain, input_snapshot, receipt, seen=_seen
        )
        if (
            receipt["source_attempt_id"] != prior_record.get("source_attempt_id", prior_record["attempt_id"])
            or pdf_artifact is None
            or prior_candidate is None
            or pdf_artifact["sha256"] != prior_record.get("pdf_candidate_sha256")
            and pdf_artifact["sha256"] != prior_candidate["sha256"]
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        if source == "mcp_pdf" and not (
            (
                prior_record.get("source") in {"anna", "public_doi", "manual_pdf"}
                and prior_record.get("status") in {"candidate", "needs_normalization"}
            )
            or (prior_record.get("source") == source and prior_record.get("status") == "success")
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        if source in M46_OCR_SOURCES and not (
            (
                prior_record.get("source") == "mcp_pdf"
                and prior_record.get("status") in {"no_text", "failed"}
            )
            or (prior_record.get("source") == source and prior_record.get("status") == "success")
        ):
            raise M2Error("fetch_receipt_integrity_failed")
    if operation == "manual_input":
        return dict(receipt), candidate_artifact, fulltext_artifact, pdf_artifact, receipt_artifact
    if operation == "fetch_source" and (
        not isinstance(receipt["tool_call_seq"], int) or receipt["tool_call_seq"] < 1
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    if operation == "reuse":
        return dict(receipt), candidate_artifact, fulltext_artifact, pdf_artifact, receipt_artifact
    _m45_validate_required_reads(
        database, case_id, receipt["task_key"], attempt_id,
        {
            receipt["pscreen_path"]: receipt["pscreen_sha256"],
            receipt["input_packet_path"]: receipt["input_packet_sha256"],
        },
        before_call_seq=receipt["tool_call_seq"],
    )
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute(
            """
            SELECT status, args_json, result_summary_json, artifact_path, artifact_sha256,
                   error_class
            FROM tool_calls
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND call_seq = ?
            """,
            (case_id, receipt["task_key"], attempt_id, receipt["tool_call_seq"]),
        ).fetchone()
    if row is None:
        raise M2Error("fetch_receipt_integrity_failed")
    try:
        args = json.loads(row[1])
        summary = json.loads(row[2])
    except (TypeError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("fetch_receipt_integrity_failed") from error
    if (
        not isinstance(args, Mapping)
        or set(args) != {"case_id", "execution_profile", "source", "doc_id"}
        or args["case_id"] != case_id
        or args["execution_profile"] not in EXECUTION_PROFILES
        or args["source"] != source
        or args["doc_id"] != chain["doc_id"]
        or not isinstance(summary, Mapping)
        or summary.get("receipt_id") != receipt["receipt_id"]
        or summary.get("receipt_path") != receipt_path
        or summary.get("receipt_sha256") != receipt_sha256
        or summary.get("status") != status
        or summary.get("source") != source
        or summary.get("doc_id") != chain["doc_id"]
        or summary.get("phase") != receipt["phase"]
        or summary.get("candidate_path") != receipt["candidate_path"]
        or summary.get("candidate_sha256") != receipt["candidate_sha256"]
        or summary.get("pdf_candidate_path") != receipt["pdf_candidate_path"]
        or summary.get("pdf_candidate_sha256") != receipt["pdf_candidate_sha256"]
        or summary.get("remaining_budget") is None
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    if status == "failed":
        if row[0] != "failed" or row[5] != receipt["reason_code"] or summary.get("error_class") != row[5]:
            raise M2Error("fetch_receipt_integrity_failed")
    elif row[0] != "completed" or row[5] is not None:
        raise M2Error("fetch_receipt_integrity_failed")
    if row[3] != (candidate_artifact["relative_path"] if candidate_artifact else None) or row[4] != (
        candidate_artifact["sha256"] if candidate_artifact else None
    ):
        raise M2Error("fetch_receipt_integrity_failed")
    return dict(receipt), candidate_artifact, fulltext_artifact, pdf_artifact, receipt_artifact


def _m46_fetch_invoke(
    workspace: Path,
    context: dict,
    agent: Callable[[dict], object],
) -> object:
    state = context.setdefault("_fetch_state", {})
    if not isinstance(state, dict):
        raise M2Error("M4.6 Fetch state is invalid")
    state.clear()
    state.update({
        "required_reads": set(),
        "source_call_count": 0,
        "source_called": set(),
        "used_sources": set(),
        "pending": None,
        "terminal": None,
        "fatal_error": None,
        "pdf_candidate": None,
        "markdown_candidate": None,
        "prior_receipt": None,
        "source_attempt_id": context["_attempt_id"],
        "public_doi_enabled": context.get("_m410_public_doi") is True,
        "allowed_sources": ["anna"],
    })
    context["remaining_budget"] = FETCH_SOURCE_LIMIT
    context["phase"] = "acquire"
    seq = 0

    def next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    packet_artifact = _register_json(
        context["_database"], workspace, context["case_id"], context["task_key"],
        context["_attempt_id"], context["_attempt_dir"], "input_packet.json",
        "fetch_input_packet",
        _m45_fetch_packet_value(
            context["case_id"], context["task_key"], context["chain"],
            context["input_snapshot"],
        ),
    )
    context["input_packet_path"] = packet_artifact["relative_path"]
    context["input_packet_sha256"] = packet_artifact["sha256"]
    context["_m45_required_paths"] = {
        context["pscreen_path"]: context["pscreen_sha256"],
        context["input_packet_path"]: context["input_packet_sha256"],
    }
    context["_m3_read_artifact_paths"] = {
        path: path for path in context["_m45_required_paths"]
    }
    context["read_file"] = lambda path: _m45_read_file(
        workspace, context, path, next_seq()
    )

    manual_pdf_path = context.get("_m47_manual_pdf_path")
    if manual_pdf_path is not None:
        if not isinstance(manual_pdf_path, str):
            raise M2Error("manual PDF path is invalid")
        manual_path = Path(manual_pdf_path)
        _validate_pdf(manual_path)
        manual_candidate = _register_bytes(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"], "candidate.pdf",
            "npl_candidate_pdf", manual_path.read_bytes(),
        )
        manual_receipt = _m46_receipt_value(
            context, call_seq=None, source="manual_pdf", operation="manual_input",
            status="candidate", phase="manual_input", content_type="pdf",
            identity_status="passed", source_attempt_id=context["_attempt_id"],
            prior=None, pdf_candidate=manual_candidate, candidate=manual_candidate,
            fulltext=None, reason_code=None,
            receipt_id=f"{context['task_key']}:{context['_attempt_id']}:manual_pdf",
        )
        manual_receipt_artifact = _register_json(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"],
            "receipts/00-manual_pdf.json", "fetch_receipt", manual_receipt,
        )
        state["pdf_candidate"] = manual_candidate
        state["prior_receipt"] = _m46_receipt_context(
            manual_receipt, manual_receipt_artifact
        )
        state["allowed_sources"] = ["mcp_pdf"]
        context["phase"] = "text_extraction"

    manual_markdown_path = context.get("_m412b2_manual_markdown_path")
    if manual_markdown_path is not None:
        if not isinstance(manual_markdown_path, str):
            raise M2Error("manual Markdown path is invalid")
        manual_path = Path(manual_markdown_path)
        try:
            markdown_bytes = manual_path.read_bytes()
            markdown_bytes.decode("utf-8")
        except (OSError, UnicodeError) as error:
            raise M2Error("manual Markdown input is invalid") from error
        manual_candidate = _register_bytes(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"], "candidate.md",
            "npl_manual_markdown", markdown_bytes,
        )
        manual_receipt = _m46_receipt_value(
            context, call_seq=None, source="manual_markdown", operation="manual_input",
            status="candidate", phase="manual_input", content_type="markdown",
            identity_status="passed", source_attempt_id=context["_attempt_id"],
            prior=None, pdf_candidate=None, candidate=manual_candidate,
            fulltext=None, reason_code=None,
            receipt_id=f"{context['task_key']}:{context['_attempt_id']}:manual_markdown",
        )
        manual_receipt_artifact = _register_json(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"],
            "receipts/00-manual_markdown.json", "fetch_receipt", manual_receipt,
        )
        state["markdown_candidate"] = manual_candidate
        state["prior_receipt"] = _m46_receipt_context(
            manual_receipt, manual_receipt_artifact
        )
        state["allowed_sources"] = ["manual_markdown"]
        context["phase"] = "manual_input"

    resume_source = context.get("_m46_resume_source")
    if manual_pdf_path is None and isinstance(resume_source, Mapping):
        try:
            source_candidate = resume_source.get("candidate")
            if not isinstance(source_candidate, Mapping):
                raise M2Error("fetch_candidate_reuse_failed")
            source_bytes = secure_path(
                workspace, source_candidate["relative_path"], must_exist=True
            ).read_bytes()
            pdf_candidate = _register_bytes(
                context["_database"], workspace, context["case_id"], context["task_key"],
                context["_attempt_id"], context["_attempt_dir"], "candidate.pdf",
                "npl_candidate_pdf", source_bytes,
            )
        except (ArtifactError, KeyError, OSError) as error:
            raise M2Error("fetch_candidate_reuse_failed") from error
        state["pdf_candidate"] = pdf_candidate
        prior = dict(resume_source["receipt"])
        prior["receipt_path"] = resume_source["receipt_artifact"]["relative_path"]
        prior["receipt_sha256"] = resume_source["receipt_artifact"]["sha256"]
        state["prior_receipt"] = prior
        source_attempt_id = prior.get("source_attempt_id") or prior.get("attempt_id")
        if not isinstance(source_attempt_id, str):
            raise M2Error("fetch_candidate_reuse_failed")
        state["source_attempt_id"] = source_attempt_id
        state["used_sources"] = {
            item["source"] for item in context.get("_m46_prior_receipts", ())
            if isinstance(item, Mapping) and isinstance(item.get("source"), str)
        }
        if prior.get("status") == "success":
            fulltext_candidate = resume_source.get("fulltext_candidate")
            fulltext = resume_source.get("fulltext")
            if not isinstance(fulltext_candidate, Mapping) or not isinstance(fulltext, Mapping):
                raise M2Error("fetch_candidate_reuse_failed")
            copied_candidate = _register_bytes(
                context["_database"], workspace, context["case_id"], context["task_key"],
                context["_attempt_id"], context["_attempt_dir"], "fulltext_candidate.md",
                "npl_fulltext_candidate",
                secure_path(
                    workspace, fulltext_candidate["relative_path"], must_exist=True
                ).read_bytes(),
            )
            copied_fulltext = _register_bytes(
                context["_database"], workspace, context["case_id"], context["task_key"],
                context["_attempt_id"], context["_attempt_dir"], "fulltext.md",
                "npl_fulltext",
                secure_path(
                    workspace, fulltext["relative_path"], must_exist=True
                ).read_bytes(),
            )
            state["m46_reuse_pending"] = {
                "source": prior["source"],
                "candidate": copied_candidate,
                "fulltext": copied_fulltext,
            }
            state["allowed_sources"] = [prior["source"]]
            context["phase"] = "complete"
        elif prior.get("source") == "anna":
            state["allowed_sources"] = ["mcp_pdf"]
            context["phase"] = "text_extraction"
        elif prior.get("source") == "public_doi":
            state["allowed_sources"] = ["mcp_pdf"]
            context["phase"] = "text_extraction"
        elif prior.get("source") == "mcp_pdf":
            state["allowed_sources"] = list(M46_OCR_SOURCES)
            context["phase"] = "ocr"
        else:
            state["allowed_sources"] = []

    context["candidate_path"] = (
        None if state["pdf_candidate"] is None
        else state["pdf_candidate"]["relative_path"]
    )
    context["allowed_sources"] = list(state["allowed_sources"])
    context["source_priority"] = list(state["allowed_sources"])
    context["existing_receipts"] = [
        {
            key: item[key] for key in (
                "receipt_id", "source", "status", "phase", "reason_code",
                "candidate_path", "candidate_sha256",
            ) if key in item
        }
        for item in context.get("_m46_prior_receipts", ())
        if isinstance(item, Mapping)
    ]

    def remaining_budget() -> int:
        return max(0, FETCH_SOURCE_LIMIT - state["source_call_count"])

    def receipt_summary(receipt: Mapping[str, object], receipt_artifact: Mapping[str, object]) -> dict:
        summary = {
            "status": receipt["status"],
            "source": receipt["source"],
            "doc_id": context["doc_id"],
            "doi_sha256": context["doi_sha256"],
            "candidate_identity_sha256": context["candidate_identity_sha256"],
            "phase": receipt["phase"],
            "remaining_budget": remaining_budget(),
            "receipt_id": receipt["receipt_id"],
            "receipt_path": receipt_artifact["relative_path"],
            "receipt_sha256": receipt_artifact["sha256"],
            "candidate_path": receipt["candidate_path"],
            "candidate_sha256": receipt["candidate_sha256"],
            "pdf_candidate_path": receipt["pdf_candidate_path"],
            "pdf_candidate_sha256": receipt["pdf_candidate_sha256"],
            "content_type": receipt["content_type"],
            "identity_status": receipt["identity_status"],
        }
        if receipt["reason_code"] is not None:
            summary["reason_code"] = receipt["reason_code"]
        if receipt["status"] == "failed":
            summary["error_class"] = receipt["reason_code"]
        return summary

    def finish_source_call(
        call_seq: int,
        source: str,
        receipt: Mapping[str, object],
        receipt_artifact: Mapping[str, object],
        candidate: Mapping[str, object] | None,
    ) -> dict:
        result_summary = receipt_summary(receipt, receipt_artifact)
        valid = receipt["status"] != "failed"
        _record_tool_end(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq,
            {"status": "success"} if valid else {"status": "failed"},
            error_class=None if valid else receipt["reason_code"],
            result_summary=result_summary,
            artifact=candidate,
        )
        state["pending"] = {
            "receipt": _m46_receipt_context(receipt, receipt_artifact),
            "receipt_artifact": receipt_artifact,
            "pdf_candidate": state["pdf_candidate"],
            "candidate": candidate,
            "fulltext": None,
            "outcome": receipt["status"],
        }
        if receipt["status"] == "success":
            state["pending"]["fulltext"] = _registered_artifact(
                context["_database"], workspace, context["case_id"],
                receipt["fulltext_path"], receipt["fulltext_sha256"],
            )
        state["prior_receipt"] = state["pending"]["receipt"]
        state["used_sources"].add(source)
        if state["pdf_candidate"] is not None:
            state["m46_resume_source"] = {
                "attempt_id": context["_attempt_id"],
                "receipt": state["pending"]["receipt"],
                "receipt_artifact": receipt_artifact,
                "candidate": state["pdf_candidate"],
                "fulltext_candidate": state["pending"]["candidate"],
                "fulltext": state["pending"]["fulltext"],
            }
        if source == "anna":
            if valid:
                state["allowed_sources"] = ["mcp_pdf"]
                context["phase"] = "text_extraction"
            elif (
                state["public_doi_enabled"]
                and receipt["reason_code"] in M410_ANNA_PUBLIC_FALLBACK_ERROR_CLASSES
            ):
                state["allowed_sources"] = ["public_doi"]
                context["phase"] = "public_doi"
            else:
                if state["public_doi_enabled"]:
                    state["fatal_error"] = receipt["reason_code"]
                state["allowed_sources"] = []
                context["phase"] = "acquire"
        elif source == "public_doi":
            if receipt["status"] == "candidate":
                state["allowed_sources"] = ["mcp_pdf"]
                context["phase"] = "text_extraction"
            else:
                if receipt["reason_code"] not in M410_PUBLIC_RECOVERABLE_ERROR_CLASSES:
                    state["fatal_error"] = receipt["reason_code"]
                state["allowed_sources"] = []
                context["phase"] = "public_doi"
        elif source == "mcp_pdf":
            state["allowed_sources"] = [] if receipt["status"] == "success" else [
                item for item in M46_OCR_SOURCES if item not in state["used_sources"]
            ]
            context["phase"] = "complete" if receipt["status"] == "success" else "ocr"
        else:
            state["allowed_sources"] = []
            context["phase"] = "complete" if receipt["status"] == "success" else "ocr"
        context["allowed_sources"] = list(state["allowed_sources"])
        context["source_priority"] = list(state["allowed_sources"])
        context["remaining_budget"] = remaining_budget()
        return {
            "status": (
                "success" if receipt["status"] == "success"
                else "needs_normalization" if receipt["status"] == "candidate"
                else receipt["status"]
            ),
            "receipt_id": receipt["receipt_id"],
            "content_type": receipt["content_type"],
            "identity_status": receipt["identity_status"],
            "reason_code": receipt["reason_code"],
            "remaining_budget": remaining_budget(),
            "allowed_sources": list(state["allowed_sources"]),
            "phase": context["phase"],
        }

    def failed_without_receipt(call_seq: int, source: str, error_class: str) -> dict:
        summary = {
            "status": "failed",
            "source": source,
            "doc_id": context["doc_id"],
            "doi_sha256": context["doi_sha256"],
            "candidate_identity_sha256": context["candidate_identity_sha256"],
            "remaining_budget": remaining_budget(),
            "error_class": error_class,
        }
        _record_tool_end(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq, {"status": "failed"},
            error_class=error_class, result_summary=summary,
        )
        return {"status": "failed", "error_class": error_class}

    def make_receipt(
        call_seq: int,
        source: str,
        status: str,
        phase: str,
        content_type: str | None,
        identity_status: str,
        reason_code: str | None,
        candidate: Mapping[str, object] | None,
        fulltext: Mapping[str, object] | None = None,
    ) -> tuple[dict, dict]:
        receipt_id = f"{context['task_key']}:{context['_attempt_id']}:{call_seq}:{source}"
        receipt = _m46_receipt_value(
            context, call_seq=call_seq, source=source, operation="fetch_source",
            status=status, phase=phase, content_type=content_type,
            identity_status=identity_status,
            source_attempt_id=state["source_attempt_id"],
            prior=state.get("prior_receipt"), pdf_candidate=state.get("pdf_candidate"),
            candidate=candidate, fulltext=fulltext, reason_code=reason_code,
            receipt_id=receipt_id,
        )
        artifact = _register_json(
            context["_database"], workspace, context["case_id"], context["task_key"],
            context["_attempt_id"], context["_attempt_dir"],
            f"receipts/{call_seq:02d}-{source}.json", "fetch_receipt", receipt,
        )
        return receipt, artifact

    def fetch_source(source: str, requested_doc_id: str) -> dict:
        call_seq = next_seq()
        _record_tool_start(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq, "fetch_source",
            execution_profile=context["execution_profile"],
            args={"source": source, "doc_id": requested_doc_id},
        )
        state["source_call_count"] += 1
        context["remaining_budget"] = remaining_budget()
        if state["source_call_count"] > FETCH_SOURCE_LIMIT:
            state["fatal_error"] = "fetch_source_budget_exhausted"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        if requested_doc_id != context["doc_id"]:
            state["fatal_error"] = "fetch_doc_id_mismatch"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        if source not in M46_SOURCES or source not in state["allowed_sources"]:
            state["fatal_error"] = "source_phase_not_allowed"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        if {"pscreen_read", "packet_read"} - set(state["required_reads"]):
            state["fatal_error"] = "npl_fetch_input_read_required"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        if state["terminal"] is not None:
            state["fatal_error"] = "fetch_source_after_terminal"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        if source in state["source_called"]:
            state["fatal_error"] = "fetch_source_repeated"
            return failed_without_receipt(call_seq, source, state["fatal_error"])
        state["source_called"].add(source)

        pdf_candidate = state.get("pdf_candidate")
        candidate = None
        fulltext = None
        status = "failed"
        reason_code = "source_unavailable"
        content_type = "pdf" if pdf_candidate is not None else None
        identity_status = "passed" if pdf_candidate is not None else "unknown"
        phase = {
            "anna": "acquire", "public_doi": "public_doi",
            "mcp_pdf": "text_extraction",
            "paddleocr_vl": "ocr", "deepseek_ocr_2": "ocr",
            "manual_markdown": "manual_input",
        }.get(source, "acquire")
        try:
            reuse = state.pop("m46_reuse_pending", None)
            if reuse is not None:
                if reuse.get("source") != source:
                    raise M2Error("fetch_source_reuse_mismatch")
                candidate = reuse["candidate"]
                fulltext = reuse["fulltext"]
                status, content_type, reason_code = "success", "normalized_text", None
            elif source == "anna":
                adapter = context.get("anna_tools", {}).get("fetch_source")
                if not callable(adapter):
                    raise M2Error("anna_mcp_unavailable")
                root = _m45_download_root(workspace, context["_attempt_dir"])
                with _m46_side_effect_root(root) as stable_root:
                    raw = adapter({"doi": context["doi"], "download_root": str(root)})
                    response = _m45_adapter_response(raw, context)
                    if "normalized_fulltext" in response:
                        raise M2Error("anna_normalization_unavailable")
                    content = _m46_read_post_call(
                        stable_root, response["file_path"]
                    )
                if not content or not content.startswith(b"%PDF-"):
                    raise M2Error("anna_invalid_content")
                pdf_candidate = _register_bytes(
                    context["_database"], workspace, context["case_id"], context["task_key"],
                    context["_attempt_id"], context["_attempt_dir"], "candidate.pdf",
                    "npl_candidate_pdf", content,
                )
                state["pdf_candidate"] = pdf_candidate
                content_type = "pdf"
                identity_status = "passed"
                status = "candidate"
                reason_code = None
            elif source == "public_doi":
                adapter = context.get("public_doi_tools", {}).get("fetch_source")
                if not callable(adapter):
                    raise M2Error("public_doi_unavailable")
                root = _m45_download_root(
                    workspace, context["_attempt_dir"], "public-doi-downloads"
                )
                with _m46_side_effect_root(root) as stable_root:
                    expected_dev, expected_ino = stable_root["identity"]
                    raw = adapter({
                        "doi": context["doi"],
                        "download_root": str(root),
                        "expected_root_dev": expected_dev,
                        "expected_root_ino": expected_ino,
                    })
                    response = _m410_adapter_response(raw, context, root)
                    try:
                        with _m46_side_effect_file(
                            stable_root, response["file_path"]
                        ) as target:
                            try:
                                info, content, content_sha256 = _m46_fd_snapshot(
                                    target["fd"],
                                    expected_size=response["content_size"],
                                    max_bytes=PUBLIC_DOI_MAX_BYTES,
                                )
                            except M2Error as error:
                                raise M2Error(
                                    "public_doi_content_integrity_failed"
                                ) from error
                    except M2Error as error:
                        if str(error) in {
                            "side_effect_file_invalid",
                            "side_effect_path_invalid",
                            "side_effect_root_invalid",
                        }:
                            raise M2Error("public_doi_path_invalid") from error
                        raise
                    try:
                        _m46_root_visible(stable_root)
                    except M2Error as error:
                        raise M2Error("public_doi_path_invalid") from error
                    if (
                        info.st_size != len(content)
                        or response["content_size"] != len(content)
                        or response["content_sha256"] != content_sha256
                    ):
                        raise M2Error("public_doi_content_integrity_failed")
                if not content or not content.startswith(b"%PDF-"):
                    raise M2Error("public_doi_pdf_magic_mismatch")
                pdf_candidate = _register_bytes(
                    context["_database"], workspace, context["case_id"], context["task_key"],
                    context["_attempt_id"], context["_attempt_dir"], "candidate.pdf",
                    "npl_candidate_pdf", content,
                )
                state["pdf_candidate"] = pdf_candidate
                content_type = "pdf"
                identity_status = "passed"
                status = "candidate"
                reason_code = None
            elif source == "manual_markdown":
                markdown_candidate = state.get("markdown_candidate")
                if markdown_candidate is None:
                    raise M2Error("manual_markdown_candidate_missing")
                markdown_path = secure_path(
                    workspace, markdown_candidate["relative_path"], must_exist=True
                )
                text = markdown_path.read_text(encoding="utf-8")
                text = _m46_normalized_text(text, context["candidate"], context["doi"])
                candidate = _register_bytes(
                    context["_database"], workspace, context["case_id"], context["task_key"],
                    context["_attempt_id"], context["_attempt_dir"],
                    "fulltext_candidate.md", "npl_fulltext_candidate", text.encode("utf-8"),
                )
                fulltext = _register_bytes(
                    context["_database"], workspace, context["case_id"], context["task_key"],
                    context["_attempt_id"], context["_attempt_dir"],
                    "fulltext.md", "npl_fulltext", text.encode("utf-8"),
                )
                status, content_type, identity_status, reason_code = (
                    "success", "normalized_text", "passed", None
                )
            elif source == "mcp_pdf":
                if pdf_candidate is None:
                    raise M2Error("pdf_candidate_missing")
                adapter = context.get("pdf_tools", {}).get("mcp_pdf")
                if not callable(adapter):
                    raise M2Error("mcp_pdf_unavailable")
                attempt_root = secure_path(
                    workspace, context["_attempt_dir"], must_exist=True
                )
                pdf_path = secure_path(
                    workspace, pdf_candidate["relative_path"], must_exist=True
                )
                with _m46_side_effect_root(attempt_root) as stable_root:
                    with _m46_side_effect_file(stable_root, pdf_path) as target:
                        _info, _data, before_sha256 = _m46_fd_snapshot(target["fd"])
                        if before_sha256 != pdf_candidate["sha256"]:
                            raise M2Error("mcp_pdf_input_integrity_failed")
                        raw = adapter({"file_path": str(pdf_path)})
                        _m46_verify_input_file(
                            stable_root, target, pdf_candidate["sha256"]
                        )
                if not isinstance(raw, Mapping):
                    raise M2Error("mcp_pdf_response_invalid")
                if raw.get("status") == "no_text":
                    status, reason_code = "no_text", "no_text"
                elif raw.get("status") == "success":
                    text = _m46_normalized_text(raw.get("text"), context["candidate"], context["doi"])
                    candidate = _register_bytes(
                        context["_database"], workspace, context["case_id"], context["task_key"],
                        context["_attempt_id"], context["_attempt_dir"],
                        "fulltext_candidate.md", "npl_fulltext_candidate", text.encode("utf-8"),
                    )
                    fulltext = _register_bytes(
                        context["_database"], workspace, context["case_id"], context["task_key"],
                        context["_attempt_id"], context["_attempt_dir"],
                        "fulltext.md", "npl_fulltext", text.encode("utf-8"),
                    )
                    status, content_type, reason_code = "success", "normalized_text", None
                else:
                    reason_code = _m46_safe_reason(raw.get("error_class"), "mcp_pdf_failed")
            else:
                if pdf_candidate is None:
                    raise M2Error("pdf_candidate_missing")
                adapter = context.get("pdf_tools", {}).get(source)
                if not callable(adapter):
                    raise M2Error("ocr_mcp_unavailable")
                output_root_relative = f"{context['_attempt_dir']}/ocr"
                output_root = secure_path(
                    workspace, output_root_relative, must_exist=False
                )
                output_root.mkdir(exist_ok=False)
                output_root = secure_path(workspace, output_root_relative, must_exist=True)
                output_relative = f"{output_root_relative}/{source}.txt"
                output_path = secure_path(workspace, output_relative, must_exist=False)
                with _m46_side_effect_root(output_root) as stable_root:
                    raw = adapter({
                        "input_data": str(secure_path(workspace, pdf_candidate["relative_path"], must_exist=True)),
                        "output_file": str(output_path),
                        "file_type": "pdf",
                    })
                    if not isinstance(raw, Mapping) or raw.get("status") != "success":
                        reason_code = _m46_safe_reason(
                            raw.get("error_class") if isinstance(raw, Mapping) else None,
                            "ocr_tool_failed",
                        )
                    elif raw.get("output_file") != str(output_path):
                        reason_code = "ocr_output_path_mismatch"
                    else:
                        text = _m46_read_post_call(
                            stable_root, raw["output_file"]
                        ).decode("utf-8")
                        text = _m46_normalized_text(text, context["candidate"], context["doi"])
                        _m46_unlink_post_call(stable_root, raw["output_file"])
                        candidate = _register_bytes(
                            context["_database"], workspace, context["case_id"], context["task_key"],
                            context["_attempt_id"], context["_attempt_dir"],
                            "fulltext_candidate.md", "npl_fulltext_candidate", text.encode("utf-8"),
                        )
                        fulltext = _register_bytes(
                            context["_database"], workspace, context["case_id"], context["task_key"],
                            context["_attempt_id"], context["_attempt_dir"],
                            "fulltext.md", "npl_fulltext", text.encode("utf-8"),
                        )
                        status, content_type, reason_code = "success", "normalized_text", None
        except Exception as error:
            reason_code = _m46_safe_reason(str(error), "source_validation_failed")
            status = "failed"
            candidate = None
            fulltext = None
        if status == "candidate":
            candidate = pdf_candidate
        elif status in {"no_text", "failed"}:
            candidate = pdf_candidate
        receipt, receipt_artifact = make_receipt(
            call_seq, source, status, phase, content_type, identity_status,
            reason_code, candidate, fulltext,
        )
        return finish_source_call(call_seq, source, receipt, receipt_artifact, candidate)

    def record_terminal(tool_name: str, args: dict, result: dict) -> dict:
        call_seq = next_seq()
        prior_receipt = state.get("prior_receipt") or {}
        _record_tool_start(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq, tool_name,
            execution_profile=context["execution_profile"],
            args={**args, "source": prior_receipt.get("source", "anna")},
        )
        _record_tool_end(
            context["_database"], context["case_id"], context["task_key"],
            context["_attempt_id"], call_seq,
            {"status": "success"} if result.get("status") in {"submitted", "needs_input"}
            else {"status": "failed"},
            error_class=None if result.get("status") in {"submitted", "needs_input"}
            else _m46_safe_reason(result.get("error_class"), "fetch_terminal_failed"),
            result_summary={
                "status": result.get("status"),
                "source": prior_receipt.get("source", "anna"),
                "doc_id": context["doc_id"],
                "doi_sha256": context["doi_sha256"],
                "candidate_identity_sha256": context["candidate_identity_sha256"],
                "remaining_budget": remaining_budget(),
                **{
                    key: result[key] for key in (
                        "reason_code", "receipt_id", "content_type", "identity_status",
                        "receipt_path", "receipt_sha256", "candidate_path",
                        "candidate_sha256", "fulltext_path", "fulltext_sha256",
                    ) if key in result
                },
            },
        )
        return result

    def submit_fetch(receipt_id: str) -> dict:
        pending = state.get("pending")
        if state["terminal"] is not None:
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": "attempt_already_submitted",
            })
        if state.get("fatal_error") is not None:
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": state["fatal_error"],
            })
        if (
            not isinstance(pending, Mapping)
            or pending.get("outcome") != "success"
            or receipt_id != pending["receipt"]["receipt_id"]
        ):
            return record_terminal("submit_fetch", {"receipt_id": receipt_id}, {
                "status": "failed", "error_class": "fetch_receipt_mismatch",
            })
        terminal = {
            "status": "submitted",
            "receipt_id": receipt_id,
            "content_type": "normalized_text",
            "identity_status": "passed",
            "receipt_path": pending["receipt_artifact"]["relative_path"],
            "receipt_sha256": pending["receipt_artifact"]["sha256"],
            "candidate_path": pending["candidate"]["relative_path"],
            "candidate_sha256": pending["candidate"]["sha256"],
            "fulltext_path": pending["fulltext"]["relative_path"],
            "fulltext_sha256": pending["fulltext"]["sha256"],
        }
        state["terminal"] = terminal
        context["_fetch_terminal"] = terminal
        return record_terminal("submit_fetch", {"receipt_id": receipt_id}, terminal)

    def finish_fetch(status: str, reason_code: str) -> dict:
        pending = state.get("pending")
        if state["terminal"] is not None:
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": "attempt_already_submitted"})
        if state.get("fatal_error") is not None:
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": state["fatal_error"]})
        if (
            status != "needs_input"
            or not isinstance(reason_code, str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason_code) is None
        ):
            return record_terminal("finish_fetch", {
                "status": status, "reason_code": reason_code,
            }, {"status": "failed", "error_class": "invalid_fetch_terminal"})
        if isinstance(pending, Mapping) and pending.get("outcome") in {"candidate", "no_text"}:
            if reason_code not in M47_MANUAL_REASON_CODES:
                return record_terminal("finish_fetch", {
                    "status": status, "reason_code": reason_code,
                }, {"status": "failed", "error_class": "invalid_fetch_terminal"})
            terminal = {
                "status": "needs_input",
                "reason_code": reason_code,
                "receipt_id": pending["receipt"]["receipt_id"],
                "content_type": "pdf",
                "identity_status": "passed",
                "receipt_path": pending["receipt_artifact"]["relative_path"],
                "receipt_sha256": pending["receipt_artifact"]["sha256"],
                "candidate_path": pending["candidate"]["relative_path"],
                "candidate_sha256": pending["candidate"]["sha256"],
            }
        else:
            terminal = {"status": "needs_input", "reason_code": reason_code}
        state["terminal"] = terminal
        context["_fetch_terminal"] = terminal
        return record_terminal(
            "finish_fetch", {"status": status, "reason_code": reason_code}, terminal
        )

    context["fetch_source"] = fetch_source
    context["submit_fetch"] = submit_fetch
    context["finish_fetch"] = finish_fetch
    return agent(context)


def _m46_validate_fetch_result_value(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    result: Mapping[str, object],
) -> tuple[dict, dict | None, dict | None, dict | None]:
    task_key = _m45_fetch_task_key(chain)
    base = _m45_fetch_result_base(case_id, task_key, chain, input_snapshot)
    status = result.get("status") if isinstance(result, Mapping) else None
    success_fields = {
        "status", "receipt_id", "receipt_path", "receipt_sha256",
        "candidate_path", "candidate_sha256", "fulltext_path", "fulltext_sha256",
        "content_type", "identity_status", "execution",
    }
    partial_fields = {
        "status", "reason_code", "receipt_path", "receipt_sha256",
        "candidate_path", "candidate_sha256", "content_type", "identity_status",
        "execution",
    }
    failure_fields = {
        "status", "reason_code", "receipt_path", "receipt_sha256",
        "candidate_path", "candidate_sha256", "content_type", "identity_status",
        "execution",
    }
    fields = success_fields if status == "completed" else partial_fields if status == "needs_normalization" else failure_fields
    if not isinstance(result, Mapping) or set(result) != set(base) | fields:
        raise M2Error("fetch_result_integrity_failed")
    if any(result[key] != value for key, value in base.items()) or not isinstance(
        result["execution"], Mapping
    ):
        raise M2Error("fetch_result_integrity_failed")
    receipt_path = result["receipt_path"]
    receipt_sha256 = result["receipt_sha256"]
    if status in {"completed", "needs_normalization"} and (
        not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str)
    ):
        raise M2Error("fetch_result_integrity_failed")
    candidate = fulltext = pdf = None
    if isinstance(receipt_path, str) and isinstance(receipt_sha256, str):
        receipt, receipt_artifact = _m46_read_receipt(
            database, workspace, case_id, receipt_path, receipt_sha256
        )
        if receipt.get("schema_version") == M45_SCHEMA_VERSION:
            try:
                receipt, candidate, fulltext = _m45_validate_receipt(
                    database, workspace, case_id, task_key, attempt_id,
                    receipt_path, receipt_sha256, chain, input_snapshot,
                )
            except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError) as error:
                raise M2Error("fetch_result_integrity_failed") from error
            if status == "completed":
                if receipt["status"] != "success" or fulltext is None:
                    raise M2Error("fetch_result_integrity_failed")
            elif status != "needs_normalization" or receipt["status"] != "needs_normalization":
                raise M2Error("fetch_result_integrity_failed")
        elif receipt.get("schema_version") == M46_SCHEMA_VERSION:
            receipt, candidate, fulltext, pdf, receipt_artifact = _m46_validate_receipt(
                database, workspace, case_id, chain, input_snapshot,
                attempt_id, receipt_path, receipt_sha256,
            )
            if status == "completed" and receipt["status"] != "success":
                raise M2Error("fetch_result_integrity_failed")
            if status == "needs_normalization" and (
                receipt["status"] not in {"candidate", "no_text"}
                or pdf is None
                or fulltext is not None
            ):
                raise M2Error("fetch_result_integrity_failed")
            if status == "failed" and receipt["status"] != "failed":
                raise M2Error("fetch_result_integrity_failed")
            if status not in {"completed", "needs_normalization", "failed"}:
                raise M2Error("fetch_result_integrity_failed")
        else:
            raise M2Error("fetch_result_integrity_failed")
        if (
            result["receipt_id"] if status == "completed" else receipt["receipt_id"]
        ) != receipt["receipt_id"]:
            raise M2Error("fetch_result_integrity_failed")
        if status == "completed":
            if (
                candidate is None or fulltext is None
                or result["candidate_path"] != candidate["relative_path"]
                or result["candidate_sha256"] != candidate["sha256"]
                or result["fulltext_path"] != fulltext["relative_path"]
                or result["fulltext_sha256"] != fulltext["sha256"]
                or result["content_type"] != "normalized_text"
                or result["identity_status"] != "passed"
            ):
                raise M2Error("fetch_result_integrity_failed")
        elif status == "needs_normalization":
            if (
                pdf is None
                or result["candidate_path"] != pdf["relative_path"]
                or result["candidate_sha256"] != pdf["sha256"]
                or result["content_type"] != "pdf"
                or result["identity_status"] != "passed"
                or result["reason_code"] not in M47_MANUAL_REASON_CODES
            ):
                raise M2Error("fetch_result_integrity_failed")
        elif status == "failed":
            if result["reason_code"] != receipt["reason_code"]:
                raise M2Error("fetch_result_integrity_failed")
            if pdf is None:
                if result["candidate_path"] is not None or result["candidate_sha256"] is not None:
                    raise M2Error("fetch_result_integrity_failed")
            elif (
                result["candidate_path"] != pdf["relative_path"]
                or result["candidate_sha256"] != pdf["sha256"]
            ):
                raise M2Error("fetch_result_integrity_failed")
    elif status != "failed":
        raise M2Error("fetch_result_integrity_failed")
    if status == "failed" and (
        not isinstance(result["reason_code"], str)
        or _m46_safe_reason(result["reason_code"], "") != result["reason_code"]
    ):
        raise M2Error("fetch_result_integrity_failed")
    return dict(result), candidate, fulltext, pdf


def _m46_validate_fetch_result(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    selection: Mapping[str, object],
    result: Mapping[str, object],
) -> dict:
    selected, _candidate, _fulltext, _pdf = _m46_validate_fetch_result_value(
        database, workspace, case_id, chain, input_snapshot,
        selection["attempt_id"], result,
    )
    if selected["status"] != "completed":
        raise M2Error("selected_fetch_not_completed")
    result_artifact = _registered_artifact(
        database, workspace, case_id,
        selection["artifact_path"], selection["artifact_sha256"],
    )
    task_key = _m45_fetch_task_key(chain)
    if (
        result_artifact["task_key"] != task_key
        or result_artifact["attempt_id"] != selection["attempt_id"]
        or result_artifact["kind"] != "fetch_result"
    ):
        raise M2Error("fetch_result_integrity_failed")
    return selected


def _m46_selected_fetch(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> tuple[dict, dict] | None:
    task_key = _m45_fetch_task_key(chain)
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        return None
    selection, result = selected
    receipt_path = result.get("receipt_path") if isinstance(result, Mapping) else None
    if isinstance(receipt_path, str):
        receipt, _artifact = _m46_read_receipt(
            database, workspace, case_id, receipt_path, result["receipt_sha256"]
        )
        if receipt.get("schema_version") == M45_SCHEMA_VERSION:
            validated = _m45_validate_fetch_result(
                database, workspace, case_id, chain, input_snapshot, selection, result
            )
        else:
            validated = _m46_validate_fetch_result(
                database, workspace, case_id, chain, input_snapshot, selection, result
            )
    else:
        raise M2Error("fetch_result_integrity_failed")
    return {**selection, "task_key": task_key}, validated


def _m46_fetch_history(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    with closing(sqlite3.connect(database)) as connection:
        attempts = connection.execute(
            "SELECT attempt_id, status FROM attempts WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchall()
        artifact_rows = connection.execute(
            """
            SELECT attempt_id, relative_path, sha256, kind
            FROM artifacts
            WHERE case_id = ? AND task_key = ?
              AND kind IN ('fetch_receipt', 'fetch_result')
            ORDER BY rowid DESC
            """,
            (case_id, task_key),
        ).fetchall()
        calls = connection.execute(
            """
            SELECT attempt_id, call_seq, tool_name, status, args_json,
                   result_summary_json, artifact_path, artifact_sha256, error_class
            FROM tool_calls WHERE case_id = ? AND task_key = ? ORDER BY attempt_id, call_seq
            """,
            (case_id, task_key),
        ).fetchall()
    if any(status == "running" for _attempt_id, status in attempts):
        raise M2Error("fetch_source_uncertain")
    if any(status not in {"completed", "partial", "failed", "cancelled"} for _attempt_id, status in attempts):
        raise M2Error("fetch_receipt_integrity_failed")
    error, _records = _validated_history_tool_calls(
        database, case_id, task_key, uncertain_error="fetch_source_uncertain",
    )
    if error is not None:
        raise M2Error(error)

    receipts: list[dict] = []
    receipts_by_call: dict[tuple[str, int], dict] = {}
    results: list[dict] = []
    result_by_attempt: dict[str, dict] = {}
    for attempt_id, path, sha256, kind in artifact_rows:
        try:
            artifact = _registered_artifact(database, workspace, case_id, path, sha256)
            value = json.loads(
                secure_path(workspace, path, must_exist=True).read_text(encoding="utf-8")
            )
            if kind == "fetch_receipt":
                if value.get("schema_version") == M45_SCHEMA_VERSION:
                    receipt, candidate, fulltext = _m45_validate_receipt(
                        database, workspace, case_id, task_key, attempt_id,
                        path, sha256, chain, input_snapshot,
                    )
                    record = {
                        "attempt_id": attempt_id, "receipt": receipt,
                        "receipt_artifact": artifact, "candidate": candidate,
                        "fulltext": fulltext,
                        "pdf": candidate if receipt["status"] == "needs_normalization" else None,
                        "schema_version": M45_SCHEMA_VERSION,
                    }
                else:
                    receipt, candidate, fulltext, pdf, receipt_artifact = _m46_validate_receipt(
                        database, workspace, case_id, chain, input_snapshot,
                        attempt_id, path, sha256,
                    )
                    record = {
                        "attempt_id": attempt_id,
                        "receipt": _m46_receipt_context(receipt, receipt_artifact),
                        "receipt_artifact": receipt_artifact, "candidate": candidate,
                        "fulltext": fulltext, "pdf": pdf,
                        "schema_version": M46_SCHEMA_VERSION,
                    }
                receipts.append(record)
                call_seq = record["receipt"].get("tool_call_seq")
                if isinstance(call_seq, int):
                    key = (attempt_id, call_seq)
                    if key in receipts_by_call:
                        raise M2Error("fetch_receipt_integrity_failed")
                    receipts_by_call[key] = record
            else:
                receipt_path = value.get("receipt_path") if isinstance(value, Mapping) else None
                receipt_schema = None
                if isinstance(receipt_path, str):
                    receipt_value, _receipt_artifact = _m46_read_receipt(
                        database, workspace, case_id, receipt_path, value.get("receipt_sha256")
                    )
                    receipt_schema = receipt_value.get("schema_version")
                if receipt_schema == M45_SCHEMA_VERSION:
                    result, candidate, fulltext = _m45_validate_fetch_result_value(
                        database, workspace, case_id, chain, input_snapshot, attempt_id, value,
                    )
                    pdf = candidate if result["status"] == "needs_normalization" else None
                    schema_version = M45_SCHEMA_VERSION
                elif receipt_schema == M46_SCHEMA_VERSION or value.get("status") == "failed":
                    result, candidate, fulltext, pdf = _m46_validate_fetch_result_value(
                        database, workspace, case_id, chain, input_snapshot, attempt_id, value,
                    )
                    schema_version = M46_SCHEMA_VERSION
                else:
                    raise M2Error("fetch_result_integrity_failed")
                record = {
                    "attempt_id": attempt_id, "result": result, "artifact": artifact,
                    "candidate": candidate, "fulltext": fulltext, "pdf": pdf,
                    "schema_version": schema_version,
                }
                if attempt_id in result_by_attempt:
                    raise M2Error("fetch_result_integrity_failed")
                result_by_attempt[attempt_id] = record
                results.append(record)
        except (
            ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError,
        ) as error:
            raise M2Error(
                "fetch_receipt_integrity_failed" if kind == "fetch_receipt"
                else "fetch_result_integrity_failed"
            ) from error

    calls_by_attempt: dict[str, list[dict]] = {}
    for attempt_id, call_seq, tool_name, status, args_json, summary_json, path, sha256, error_class in calls:
        try:
            args = json.loads(args_json)
            summary = json.loads(summary_json)
        except (TypeError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("fetch_receipt_integrity_failed") from error
        if (
            not isinstance(args, Mapping) or not isinstance(summary, Mapping)
            or not isinstance(call_seq, int) or call_seq < 1
            or tool_name not in {"read_file", "fetch_source", "submit_fetch", "finish_fetch"}
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        calls_by_attempt.setdefault(attempt_id, []).append({
            "call_seq": call_seq, "tool_name": tool_name, "status": status,
            "args": dict(args), "summary": dict(summary),
            "artifact_path": path, "artifact_sha256": sha256, "error_class": error_class,
        })
    for attempt_id, attempt_calls in calls_by_attempt.items():
        if any(
            current["call_seq"] <= previous["call_seq"]
            for previous, current in zip(attempt_calls, attempt_calls[1:])
        ):
            raise M2Error("fetch_receipt_integrity_failed")
        source_calls = [item for item in attempt_calls if item["tool_name"] == "fetch_source"]
        seen_sources = set()
        for index, call in enumerate(source_calls, 1):
            args = call["args"]
            summary = call["summary"]
            if (
                set(args) != {"case_id", "execution_profile", "source", "doc_id"}
                or args.get("case_id") != case_id
                or args.get("execution_profile") not in EXECUTION_PROFILES
                or args.get("doc_id") != chain["doc_id"]
                or args.get("source") not in M46_SOURCES
                or summary.get("remaining_budget") != max(0, FETCH_SOURCE_LIMIT - index)
            ):
                raise M2Error("fetch_receipt_integrity_failed")
            source = args["source"]
            if source in seen_sources:
                raise M2Error("fetch_receipt_integrity_failed")
            seen_sources.add(source)
            record = receipts_by_call.get((attempt_id, call["call_seq"]))
            if record is not None:
                receipt = record["receipt"]
                if (
                    summary.get("receipt_id") != receipt["receipt_id"]
                    or summary.get("status") != receipt["status"]
                    or call["artifact_path"] != (
                        record["candidate"]["relative_path"]
                        if record["candidate"] is not None else None
                    )
                ):
                    raise M2Error("fetch_receipt_integrity_failed")
            elif (
                call["status"] != "failed"
                or not isinstance(call["error_class"], str)
                or summary.get("status") != "failed"
                or summary.get("error_class") != call["error_class"]
                or call["artifact_path"] is not None
            ):
                raise M2Error("fetch_receipt_integrity_failed")
        terminals = [
            item for item in attempt_calls
            if item["tool_name"] in {"submit_fetch", "finish_fetch"}
        ]
        if len(terminals) > 1:
            raise M2Error("fetch_receipt_integrity_failed")
        result_record = result_by_attempt.get(attempt_id)
        if result_record is not None:
            result_status = result_record["result"]["status"]
            result_receipt = None
            result_receipt_path = result_record["result"].get("receipt_path")
            result_receipt_sha256 = result_record["result"].get("receipt_sha256")
            if isinstance(result_receipt_path, str) and isinstance(result_receipt_sha256, str):
                result_receipt = next(
                    (
                        record for record in receipts
                        if record["attempt_id"] == attempt_id
                        and record["receipt_artifact"]["relative_path"] == result_receipt_path
                        and record["receipt_artifact"]["sha256"] == result_receipt_sha256
                    ),
                    None,
                )
            if result_receipt is not None and result_receipt["receipt"].get("operation") == "reuse":
                if attempt_calls or terminals:
                    raise M2Error("fetch_receipt_integrity_failed")
            else:
                if len(terminals) != 1 or terminals[0]["status"] != "completed":
                    raise M2Error("fetch_receipt_integrity_failed")
                terminal = terminals[0]
                source = (
                    result_receipt["receipt"]["source"]
                    if result_receipt is not None
                    else source_calls[-1]["args"].get("source")
                    if source_calls else "anna"
                )
                execution_profile = terminal["args"].get("execution_profile")
                if execution_profile not in EXECUTION_PROFILES:
                    raise M2Error("fetch_receipt_integrity_failed")
                summary = {
                    "status": "submitted" if result_status == "completed" else "needs_input",
                    "source": source,
                    "doc_id": chain["doc_id"],
                    "doi_sha256": (
                        result_receipt["receipt"]["doi_sha256"]
                        if result_receipt is not None else _m45_doi_sha256(chain)
                    ),
                    "candidate_identity_sha256": (
                        result_receipt["receipt"]["candidate_identity_sha256"]
                        if result_receipt is not None
                        else _m45_candidate_identity_sha256(chain)
                    ),
                    "remaining_budget": max(0, FETCH_SOURCE_LIMIT - len(source_calls)),
                }
                if result_status == "completed":
                    if result_receipt is None or terminal["tool_name"] != "submit_fetch":
                        raise M2Error("fetch_receipt_integrity_failed")
                    summary.update({
                        "receipt_id": result_receipt["receipt"]["receipt_id"],
                        "content_type": "normalized_text",
                        "identity_status": "passed",
                        "receipt_path": result_receipt["receipt_artifact"]["relative_path"],
                        "receipt_sha256": result_receipt["receipt_artifact"]["sha256"],
                        "candidate_path": result_record["result"]["candidate_path"],
                        "candidate_sha256": result_record["result"]["candidate_sha256"],
                        "fulltext_path": result_record["result"]["fulltext_path"],
                        "fulltext_sha256": result_record["result"]["fulltext_sha256"],
                    })
                    args = {
                        "case_id": case_id,
                        "execution_profile": execution_profile,
                        "source": source,
                        "receipt_id": result_receipt["receipt"]["receipt_id"],
                    }
                elif result_status in {"needs_normalization", "failed"}:
                    if terminal["tool_name"] != "finish_fetch":
                        raise M2Error("fetch_receipt_integrity_failed")
                    args = {
                        "case_id": case_id,
                        "execution_profile": execution_profile,
                        "source": source,
                        "status": "needs_input",
                        "reason_code": result_record["result"]["reason_code"],
                    }
                    summary["reason_code"] = result_record["result"]["reason_code"]
                    if result_status == "needs_normalization":
                        if result_receipt is None:
                            raise M2Error("fetch_receipt_integrity_failed")
                        summary.update({
                            "receipt_id": result_receipt["receipt"]["receipt_id"],
                            "content_type": "pdf",
                            "identity_status": "passed",
                            "receipt_path": result_receipt["receipt_artifact"]["relative_path"],
                            "receipt_sha256": result_receipt["receipt_artifact"]["sha256"],
                            "candidate_path": result_record["result"]["candidate_path"],
                            "candidate_sha256": result_record["result"]["candidate_sha256"],
                        })
                else:
                    raise M2Error("fetch_receipt_integrity_failed")
                if (
                    terminal["status"] != "completed"
                    or terminal["error_class"] is not None
                    or terminal["artifact_path"] is not None
                    or terminal["artifact_sha256"] is not None
                    or set(terminal["args"]) != set(args)
                    or terminal["args"] != args
                    or terminal["summary"] != summary
                    or terminal["call_seq"] != attempt_calls[-1]["call_seq"]
                    or (
                        source_calls
                        and terminal["call_seq"] <= source_calls[-1]["call_seq"]
                    )
                ):
                    raise M2Error("fetch_receipt_integrity_failed")
        elif terminals:
            raise M2Error("fetch_source_uncertain")

    result_terminal = next(
        (item for item in results if item["result"]["status"] == "failed"), None
    )
    success = next(
        (
            item for item in receipts
            if item["receipt"]["status"] == "success"
            and item["fulltext"] is not None
            and result_by_attempt.get(item["attempt_id"], {}).get("result", {}).get("status") != "failed"
        ),
        None,
    )
    normalization = next(
        (
            item for item in receipts
            if item["pdf"] is not None
            and item["receipt"]["status"] in {"candidate", "no_text", "failed", "needs_normalization"}
            and item["attempt_id"] not in {
                value["attempt_id"] for value in results
                if value["result"]["status"] == "failed"
            }
        ),
        None,
    )
    fatal_error = next(
        (
            item["receipt"]["reason_code"]
            for item in receipts
            if item["receipt"].get("status") == "failed"
            and (
                (
                    item["receipt"].get("source") == "public_doi"
                    and item["receipt"].get("reason_code") in M410_PUBLIC_FATAL_ERROR_CLASSES
                )
                or (
                    item["receipt"].get("source") == "anna"
                    and item["receipt"].get("reason_code") in M410_ANNA_FATAL_ERROR_CLASSES
                )
            )
        ),
        None,
    )
    return {
        "terminal": result_terminal,
        "success": success,
        "normalization": normalization,
        "receipts": receipts,
        "results": results,
        "fatal_error": fatal_error,
    }


def _m46_fetch_success(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    attempt_dir: str,
    receipt: Mapping[str, object],
    candidate: Mapping[str, object],
    fulltext: Mapping[str, object],
) -> tuple[dict, dict]:
    task_key = _m45_fetch_task_key(chain)
    result = {
        **_m45_fetch_result_base(case_id, task_key, chain, input_snapshot),
        "status": "completed",
        "receipt_id": receipt["receipt_id"],
        "receipt_path": receipt["receipt_path"],
        "receipt_sha256": receipt["receipt_sha256"],
        "candidate_path": candidate["relative_path"],
        "candidate_sha256": candidate["sha256"],
        "fulltext_path": fulltext["relative_path"],
        "fulltext_sha256": fulltext["sha256"],
        "content_type": "normalized_text",
        "identity_status": "passed",
        "execution": _attempt_execution_snapshot(
            database, case_id, task_key, attempt_id, route, "fetch"
        ),
    }
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json", "fetch_result", result,
    )
    terminate_attempt(database, case_id, task_key, attempt_id, "completed")
    select_attempt(
        database, workspace, case_id, task_key, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="fetch",
        required_task_keys=[
            "task-info", "feature", f"paper:{chain['paper_round_id']}",
            f"pscreen:{chain['paper_round_id']}", input_snapshot["task_key"],
        ],
    )
    selected = _selection_json(database, workspace, case_id, task_key)
    if selected is None:
        raise M2Error("M4.6 Fetch selection disappeared")
    return {**selected[0], "task_key": task_key}, selected[1]


def _m46_fetch_failure(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    attempt_id: str,
    attempt_dir: str,
    status: str,
    reason_code: str,
    receipt: Mapping[str, object] | None = None,
    receipt_artifact: Mapping[str, object] | None = None,
    candidate: Mapping[str, object] | None = None,
) -> dict:
    task_key = _m45_fetch_task_key(chain)
    result = {
        **_m45_fetch_result_base(case_id, task_key, chain, input_snapshot),
        "status": status,
        "reason_code": reason_code,
        "receipt_path": (
            receipt_artifact["relative_path"] if receipt_artifact is not None else None
        ),
        "receipt_sha256": receipt_artifact["sha256"] if receipt_artifact is not None else None,
        "candidate_path": candidate["relative_path"] if candidate is not None else None,
        "candidate_sha256": candidate["sha256"] if candidate is not None else None,
        "content_type": "pdf" if status == "needs_normalization" or candidate is not None else None,
        "identity_status": "passed" if candidate is not None else "unknown",
        "execution": _attempt_execution_snapshot(
            database, case_id, task_key, attempt_id, route, "fetch"
        ),
    }
    if status == "needs_normalization" and (
        receipt is None or receipt_artifact is None or candidate is None
        or receipt.get("status") not in {"candidate", "no_text"}
    ):
        raise M2Error("M4.6 normalization receipt is missing")
    artifact = _register_json(
        database, workspace, case_id, task_key, attempt_id, attempt_dir,
        "result.json", "fetch_result", result,
    )
    terminate_attempt(
        database, case_id, task_key, attempt_id,
        "partial" if status == "needs_normalization" else "failed",
        error_class=None if status == "needs_normalization" else reason_code,
    )
    return {
        "result": result,
        "artifact": {**artifact, "task_key": task_key, "attempt_id": attempt_id},
    }


def _m46_fetch_stage(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    m46_fetch_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    manual_pdf_path: Path | None = None,
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    manual_markdown_path: Path | None = None,
) -> tuple[dict, dict] | dict:
    if manual_pdf_path is not None and manual_markdown_path is not None:
        raise M2Error("M4.12b2 manual source is ambiguous")
    task_key = _m45_fetch_task_key(chain)
    route = _m3_route(routes, "fetch")
    history = _m46_fetch_history(database, workspace, case_id, chain, input_snapshot)
    if isinstance(history.get("fatal_error"), str):
        raise M2Error(history["fatal_error"])
    if manual_pdf_path is None and manual_markdown_path is None:
        existing = _m46_selected_fetch(database, workspace, case_id, chain, input_snapshot)
        if existing is not None:
            return existing
        if isinstance(history.get("terminal"), Mapping):
            return {
                "result": history["terminal"]["result"],
                "artifact": history["terminal"]["artifact"],
            }
    success = history.get("success") if manual_pdf_path is None and manual_markdown_path is None else None
    if isinstance(success, Mapping):
        if success.get("schema_version") == M45_SCHEMA_VERSION:
            return _m45_reuse_fetch(
                database, workspace, case_id, route, capacities,
                chain, input_snapshot, success,
            )
        with capacities["fetch"]:
            attempt_id, attempt_dir = _start_attempt(
                database, workspace, case_id, task_key, "fetch", route,
                execution_mode="reuse", source_attempt_id=success["attempt_id"],
            )
            try:
                packet = _register_json(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "input_packet.json", "fetch_input_packet",
                    _m45_fetch_packet_value(case_id, task_key, chain, input_snapshot),
                )
                candidate = _register_bytes(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "candidate.pdf", "npl_candidate_pdf",
                    secure_path(workspace, success["pdf"]["relative_path"], must_exist=True).read_bytes(),
                )
                fulltext_candidate = _register_bytes(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "fulltext_candidate.md", "npl_fulltext_candidate",
                    secure_path(workspace, success["candidate"]["relative_path"], must_exist=True).read_bytes(),
                )
                fulltext = _register_bytes(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    "fulltext.md", "npl_fulltext",
                    secure_path(workspace, success["fulltext"]["relative_path"], must_exist=True).read_bytes(),
                )
                receipt_value = _m46_receipt_value(
                    {
                        "case_id": case_id, "task_key": task_key, "_attempt_id": attempt_id,
                        "doc_type": "scholar_paper", "source_round_id": chain["source_round_id"],
                        "doc_id": chain["doc_id"], "external_doc_id": chain["external_doc_id"],
                        "doi_sha256": _m45_doi_sha256(chain),
                        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
                        "matched_feature_count": len(chain["matched_feature_ids"]),
                        "input_snapshot_path": input_snapshot["artifact_path"],
                        "input_snapshot_sha256": input_snapshot["artifact_sha256"],
                        "input_packet_path": packet["relative_path"],
                        "input_packet_sha256": packet["sha256"],
                        "pscreen_path": chain["pscreen_selection"]["artifact_path"],
                        "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
                    },
                    call_seq=None, source=success["receipt"]["source"], operation="reuse", status="success",
                    phase=success["receipt"]["phase"], content_type="normalized_text", identity_status="passed",
                    source_attempt_id=success["receipt"].get("source_attempt_id", success["attempt_id"]),
                    prior=success["receipt"], pdf_candidate=candidate,
                    candidate=fulltext_candidate, fulltext=fulltext,
                    reason_code=None,
                    receipt_id=f"{task_key}:{attempt_id}:reuse:{success['receipt']['source']}",
                )
                # ponytail: reuse has no MCP side effect; its copied artifacts are the only new evidence.
                receipt_artifact = _register_json(
                    database, workspace, case_id, task_key, attempt_id, attempt_dir,
                    f"receipts/reuse-{success['receipt']['source']}.json",
                    "fetch_receipt", receipt_value,
                )
                receipt = _m46_receipt_context(receipt_value, receipt_artifact)
                return _m46_fetch_success(
                    database, workspace, case_id, route, chain, input_snapshot,
                    attempt_id, attempt_dir, receipt, fulltext_candidate, fulltext,
                )
            except Exception:
                if _attempt_is_running(database, case_id, task_key, attempt_id):
                    terminate_attempt(database, case_id, task_key, attempt_id, "failed", error_class="fetch_reuse_failed")
                raise
    normalization = history.get("normalization") if manual_pdf_path is None and manual_markdown_path is None else None
    context = {
        "case_id": case_id,
        "task_key": task_key,
        "execution_profile": profile,
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi": chain["doi"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "source_round_id": chain["source_round_id"],
        "candidate": chain["candidate"],
        "pscreen_path": chain["pscreen_selection"]["artifact_path"],
        "pscreen_sha256": chain["pscreen_selection"]["artifact_sha256"],
        "input_snapshot_path": input_snapshot["artifact_path"],
        "input_snapshot_sha256": input_snapshot["artifact_sha256"],
        "input_snapshot": input_snapshot,
        "chain": chain,
        "anna_tools": anna_tools or {},
        "public_doi_tools": public_doi_tools or {},
        "pdf_tools": pdf_tools or {},
        "_m410_public_doi": public_doi_tools is not None,
        "_m46": True,
        "_fetch_state": {},
    }
    if manual_pdf_path is not None:
        context["_m47_manual_pdf_path"] = str(manual_pdf_path)
    if manual_markdown_path is not None:
        context["_m412b2_manual_markdown_path"] = str(manual_markdown_path)
    if isinstance(normalization, Mapping):
        context["_m46_resume_source"] = normalization
        context["_m46_prior_receipts"] = [
            item["receipt"] for item in history["receipts"]
            if isinstance(item, Mapping) and isinstance(item.get("receipt"), Mapping)
        ]
    def invoke(attempt_context: dict, agent: Callable[[dict], object]) -> object:
        return _m46_fetch_invoke(workspace, attempt_context, agent)

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, task_key, route, profile, capacities["fetch"],
        invoke, m46_fetch_agent,
        None if runtime_candidates is None else runtime_candidates.get("fetch"),
        M47_MANUAL_FETCH_PROMPT
        if manual_pdf_path is not None
        else M412B2_MANUAL_MARKDOWN_FETCH_PROMPT
        if manual_markdown_path is not None
        else M46_FETCH_PROMPT,
        context, "fetch",
        lambda model, case_workspace, prompt: create_langchain_m3_agent(
            "npl_fetch", model, case_workspace, prompt
        ),
    )
    terminal = value if isinstance(value, Mapping) else {}
    if terminal.get("status") == "submitted":
        receipt_path = terminal.get("receipt_path")
        receipt_sha256 = terminal.get("receipt_sha256")
        if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
            terminate_attempt(database, case_id, task_key, attempt_id, "failed", error_class="fetch_receipt_invalid")
            raise M2Error("M4.6 Fetch submitted receipt is incomplete")
        try:
            receipt_value, candidate, fulltext, _pdf, receipt_artifact = _m46_validate_receipt(
                database, workspace, case_id, chain, input_snapshot,
                attempt_id, receipt_path, receipt_sha256,
            )
            if (
                receipt_value["status"] != "success" or fulltext is None
                or terminal.get("candidate_path") != candidate["relative_path"]
                or terminal.get("candidate_sha256") != candidate["sha256"]
                or terminal.get("fulltext_path") != fulltext["relative_path"]
                or terminal.get("fulltext_sha256") != fulltext["sha256"]
            ):
                raise M2Error("M4.6 Fetch terminal binding is invalid")
        except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError) as error:
            terminate_attempt(database, case_id, task_key, attempt_id, "failed", error_class="fetch_receipt_invalid")
            raise M2Error("M4.6 Fetch receipt is invalid") from error
        return _m46_fetch_success(
            database, workspace, case_id, route, chain, input_snapshot,
            attempt_id, attempt_dir,
            _m46_receipt_context(receipt_value, receipt_artifact), candidate, fulltext,
        )
    if terminal.get("status") == "needs_input":
        reason = _m46_safe_reason(terminal.get("reason_code"), "fetch_needs_input")
        receipt_path = terminal.get("receipt_path")
        receipt_sha256 = terminal.get("receipt_sha256")
        receipt_value = receipt_artifact = candidate = None
        if isinstance(receipt_path, str) and isinstance(receipt_sha256, str):
            try:
                receipt_value, candidate, fulltext, _pdf, receipt_artifact = _m46_validate_receipt(
                    database, workspace, case_id, chain, input_snapshot,
                    attempt_id, receipt_path, receipt_sha256,
                )
                if fulltext is not None:
                    raise M2Error("M4.6 normalization terminal contains fulltext")
                if terminal.get("candidate_path") != candidate["relative_path"]:
                    raise M2Error("M4.6 normalization terminal candidate mismatch")
            except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError) as error:
                terminate_attempt(database, case_id, task_key, attempt_id, "failed", error_class="fetch_receipt_invalid")
                raise M2Error("M4.6 Fetch receipt is invalid") from error
        status = (
            "needs_normalization"
            if reason in M47_MANUAL_REASON_CODES and candidate is not None
            else "failed"
        )
        return _m46_fetch_failure(
            database, workspace, case_id, route, chain, input_snapshot,
            attempt_id, attempt_dir, status, reason,
            _m46_receipt_context(receipt_value, receipt_artifact)
            if receipt_value is not None and receipt_artifact is not None else None,
            receipt_artifact, candidate,
        )
    if _attempt_is_running(database, case_id, task_key, attempt_id):
        terminate_attempt(database, case_id, task_key, attempt_id, "failed", error_class="fetch_terminal_missing")
    raise M2Error("M4.6 Fetch terminal result is invalid")


def _m46_candidate_snapshot(
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    fetch: Mapping[str, object] | None,
    compare: Mapping[str, object] | None,
    *,
    status: str,
    reason_code: str | None = None,
) -> dict:
    return {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": _m45_candidate_task_key(chain),
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_snapshot": {
            "task_key": input_snapshot["task_key"],
            "attempt_id": input_snapshot["attempt_id"],
            "artifact_path": input_snapshot["artifact_path"],
            "artifact_sha256": input_snapshot["artifact_sha256"],
        },
        "fetch": None if fetch is None else {
            "task_key": fetch["task_key"], "attempt_id": fetch["attempt_id"],
            "artifact_path": fetch["artifact_path"], "artifact_sha256": fetch["artifact_sha256"],
        },
        "compare": None if compare is None else {
            "task_key": compare["task_key"], "attempt_id": compare["attempt_id"],
            "artifact_path": compare["artifact_path"], "artifact_sha256": compare["artifact_sha256"],
        },
        "status": status,
        "reason_code": reason_code,
        "round_barrier": "closed" if compare is not None else "open",
        "advancement_authority": "validated_selected_fetch_and_compare_only",
    }


def _m46_barrier_snapshot(
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
    fetch: Mapping[str, object] | None,
    compare: Mapping[str, object] | None,
    *,
    status: str,
    reason_code: str | None = None,
) -> dict:
    return {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": _m45_barrier_task_key(chain),
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "status": status,
        "round_barrier": "closed" if compare is not None else "open",
        "selected": {
            "input_snapshot": {
                "task_key": input_snapshot["task_key"],
                "attempt_id": input_snapshot["attempt_id"],
                "artifact_path": input_snapshot["artifact_path"],
                "artifact_sha256": input_snapshot["artifact_sha256"],
            },
            "candidate_snapshot": {
                "task_key": candidate_snapshot["task_key"],
                "attempt_id": candidate_selection["attempt_id"],
                "artifact_path": candidate_selection["artifact_path"],
                "artifact_sha256": candidate_selection["artifact_sha256"],
            },
            "fetch": None if fetch is None else {
                "task_key": fetch["task_key"], "attempt_id": fetch["attempt_id"],
                "artifact_path": fetch["artifact_path"], "artifact_sha256": fetch["artifact_sha256"],
            },
            "compare": None if compare is None else {
                "task_key": compare["task_key"], "attempt_id": compare["attempt_id"],
                "artifact_path": compare["artifact_path"], "artifact_sha256": compare["artifact_sha256"],
            },
        },
        "candidate": {
            "doc_type": "scholar_paper", "doc_id": chain["doc_id"],
            "external_doc_id": chain["external_doc_id"],
            "doi_sha256": _m45_doi_sha256(chain),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "matched_feature_count": len(chain["matched_feature_ids"]),
        },
        "overall_m4_coverage": "unchanged",
        "advancement_authority": "validated_selected_fetch_and_compare_only",
        "reason_code": reason_code,
        "deferred": {
            "public_doi_fallback": "deferred_m4_6",
            "additional_paper_candidates_and_rounds": "deferred_m4_6",
            "manual_fulltext_and_user_recovery": "deferred_m4_6",
            "gap_source_routing_merge": "deferred_m4_6",
            "m4_overall_coverage": "not_closed_by_m4_6",
            "judge_report": "not_started_m5",
        },
    }


def _m47_fetch_pointer(fetch_value: Mapping[str, object]) -> dict:
    result = fetch_value["result"]
    artifact = fetch_value["artifact"]
    attempt_id = artifact.get("attempt_id") or Path(artifact["relative_path"]).parent.name
    return {
        "task_key": result["task_key"],
        "attempt_id": attempt_id,
        "artifact_path": artifact["relative_path"],
        "artifact_sha256": artifact["sha256"],
        "status": result["status"],
        "reason_code": result.get("reason_code"),
    }


def _m47_manual_pdf_pointer(
    database: Path,
    workspace: Path,
    case_id: str,
    fetch_selection: Mapping[str, object],
    fetch_result: Mapping[str, object],
) -> dict | None:
    receipt_path = fetch_result.get("receipt_path")
    receipt_sha256 = fetch_result.get("receipt_sha256")
    if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
        return None
    receipt, _artifact = _m46_read_receipt(
        database, workspace, case_id, receipt_path, receipt_sha256
    )
    seen = set()
    manual_receipt = receipt
    manual_artifact = _artifact
    while manual_receipt.get("source") != "manual_pdf":
        prior_path = manual_receipt.get("prior_receipt_path")
        prior_sha256 = manual_receipt.get("prior_receipt_sha256")
        if (
            not isinstance(prior_path, str)
            or not isinstance(prior_sha256, str)
            or (prior_path, prior_sha256) in seen
        ):
            return None
        seen.add((prior_path, prior_sha256))
        manual_receipt, manual_artifact = _m46_read_receipt(
            database, workspace, case_id, prior_path, prior_sha256
        )
    if manual_receipt.get("operation") != "manual_input":
        raise M2Error("manual PDF receipt binding is invalid")
    candidate_path = manual_receipt.get("pdf_candidate_path")
    candidate_sha256 = manual_receipt.get("pdf_candidate_sha256")
    if not isinstance(candidate_path, str) or not isinstance(candidate_sha256, str):
        raise M2Error("manual PDF candidate binding is invalid")
    candidate = _registered_artifact(
        database, workspace, case_id, candidate_path, candidate_sha256
    )
    if candidate["attempt_id"] != fetch_selection["attempt_id"]:
        raise M2Error("manual PDF candidate attempt binding is invalid")
    return {
        "receipt": {
            "task_key": manual_artifact["task_key"],
            "attempt_id": manual_artifact["attempt_id"],
            "artifact_path": manual_artifact["relative_path"],
            "artifact_sha256": manual_artifact["sha256"],
        },
        "candidate": {
            "task_key": candidate["task_key"],
            "attempt_id": candidate["attempt_id"],
            "artifact_path": candidate["relative_path"],
            "artifact_sha256": candidate["sha256"],
        },
    }


def _m47_manual_barrier_snapshot(
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    candidate_selection: Mapping[str, object],
    candidate_snapshot: Mapping[str, object],
    upstream_fetch: Mapping[str, object],
    *,
    status: str,
    reason_code: str,
    manual_pdf: Mapping[str, object] | None = None,
    fetch: Mapping[str, object] | None = None,
    compare: Mapping[str, object] | None = None,
) -> dict:
    pointer = lambda value: None if value is None else {
        "task_key": value["task_key"], "attempt_id": value["attempt_id"],
        "artifact_path": value["artifact_path"], "artifact_sha256": value["artifact_sha256"],
    }
    return {
        "schema_version": M47_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": _m47_manual_barrier_task_key(chain),
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "status": status,
        "waiting_input_type": "manual_paper_pdf",
        "round_barrier": "closed" if compare is not None else "open",
        "selected": {
            "input_snapshot": pointer(input_snapshot),
            "candidate_snapshot": {
                "task_key": candidate_snapshot["task_key"],
                "selection_seq": candidate_selection["selection_seq"],
                "attempt_id": candidate_selection["attempt_id"],
                "artifact_path": candidate_selection["artifact_path"],
                "artifact_sha256": candidate_selection["artifact_sha256"],
            },
            "upstream_fetch": dict(upstream_fetch),
            "manual_pdf": None if manual_pdf is None else {
                "receipt": pointer(manual_pdf["receipt"]),
                "candidate": pointer(manual_pdf["candidate"]),
            },
            "fetch": pointer(fetch),
            "compare": pointer(compare),
        },
        "candidate": {
            "doc_type": "scholar_paper", "doc_id": chain["doc_id"],
            "external_doc_id": chain["external_doc_id"],
            "doi_sha256": _m45_doi_sha256(chain),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "matched_feature_count": len(chain["matched_feature_ids"]),
        },
        "input_contract_sha256": chain["paper_result"]["input_contract_sha256"],
        "overall_m4_coverage": "unchanged",
        "advancement_authority": "validated_selected_fetch_and_compare_only",
        "reason_code": reason_code,
        "deferred": {
            "public_doi_fallback": "deferred_m4_7",
            "additional_paper_candidates_and_rounds": "deferred_m4_7",
            "automatic_next_paper_round_and_stagnation": "deferred_m4_7",
            "gap_source_routing_merge": "deferred_m4_7",
            "m4_overall_coverage": "not_closed_by_m4_7",
            "judge_report": "not_started_m5",
        },
    }


def _m47_manual_barrier(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    input_selection: Mapping[str, object],
    *,
    allow_closed: bool = False,
) -> tuple[dict, dict]:
    selected = _selection_json(
        database, workspace, case_id,
        _m47_manual_barrier_task_key(chain),
    )
    if selected is None:
        raise M2Error("manual paper PDF barrier is missing")
    selection, value = selected
    selected_value = value.get("selected")
    if selection.get("action") != "select" or not isinstance(selected_value, Mapping):
        raise M2Error("manual paper PDF barrier selection is invalid")
    barrier_task_key = _m47_manual_barrier_task_key(chain)
    barrier_artifact = _registered_artifact(
        database, workspace, case_id,
        selection["artifact_path"], selection["artifact_sha256"],
    )
    if (
        value.get("task_key") != barrier_task_key
        or barrier_artifact["task_key"] != barrier_task_key
        or barrier_artifact["attempt_id"] != selection["attempt_id"]
        or barrier_artifact["kind"] != "barrier_snapshot"
    ):
        raise M2Error("manual paper PDF barrier selection is invalid")
    if value.get("status") == "closed" and not allow_closed:
        raise M2Error("manual paper PDF barrier is already closed")
    expected_status = "closed" if allow_closed else "open"
    expected_round_barrier = "closed" if allow_closed else "open"
    if (
        value.get("schema_version") != M47_SCHEMA_VERSION
        or value.get("waiting_input_type") != "manual_paper_pdf"
        or value.get("status") != expected_status
        or value.get("round_barrier") != expected_round_barrier
        or value.get("paper_round_id") != chain["paper_round_id"]
        or value.get("source_round_id") != chain["source_round_id"]
        or value.get("candidate") != {
            "doc_type": "scholar_paper", "doc_id": chain["doc_id"],
            "external_doc_id": chain["external_doc_id"],
            "doi_sha256": _m45_doi_sha256(chain),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "matched_feature_count": len(chain["matched_feature_ids"]),
        }
        or value.get("input_contract_sha256") != chain["paper_result"]["input_contract_sha256"]
        or selected_value.get("input_snapshot") != {
            "task_key": input_snapshot["task_key"],
            "attempt_id": input_selection["attempt_id"],
            "artifact_path": input_selection["artifact_path"],
            "artifact_sha256": input_selection["artifact_sha256"],
        }
    ):
        raise M2Error("manual paper PDF barrier binding is invalid")
    input_artifact = _registered_artifact(
        database, workspace, case_id,
        input_selection["artifact_path"], input_selection["artifact_sha256"],
    )
    try:
        input_value = json.loads(
            secure_path(workspace, input_selection["artifact_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("manual paper PDF input snapshot is invalid") from error
    if (
        input_artifact["task_key"] != input_snapshot["task_key"]
        or input_artifact["attempt_id"] != input_selection["attempt_id"]
        or input_artifact["kind"] != "barrier_snapshot"
        or input_value != input_snapshot
    ):
        raise M2Error("manual paper PDF input snapshot is invalid")

    upstream = selected_value.get("upstream_fetch")
    if (
        not isinstance(upstream, Mapping)
        or set(upstream) != {
            "task_key", "attempt_id", "artifact_path", "artifact_sha256",
            "status", "reason_code",
        }
        or upstream["task_key"] != _m45_fetch_task_key(chain)
    ):
        raise M2Error("manual paper PDF upstream Fetch binding is invalid")
    try:
        upstream_artifact = _registered_artifact(
            database, workspace, case_id,
            upstream["artifact_path"], upstream["artifact_sha256"],
        )
        upstream_value = json.loads(
            secure_path(workspace, upstream["artifact_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
        if not isinstance(upstream_value, Mapping):
            raise M2Error("manual paper PDF upstream Fetch result is invalid")
        validated_upstream, _candidate, _fulltext, _pdf = _m46_validate_fetch_result_value(
            database, workspace, case_id, chain, input_selection,
            upstream["attempt_id"], upstream_value,
        )
    except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("manual paper PDF upstream Fetch binding is invalid") from error
    if (
        upstream_artifact["task_key"] != upstream["task_key"]
        or upstream_artifact["attempt_id"] != upstream["attempt_id"]
        or upstream_artifact["kind"] != "fetch_result"
        or validated_upstream["status"] != upstream["status"]
        or validated_upstream.get("reason_code") != upstream["reason_code"]
    ):
        raise M2Error("manual paper PDF upstream Fetch binding is invalid")

    candidate_pointer = selected_value.get("candidate_snapshot")
    if not isinstance(candidate_pointer, Mapping):
        raise M2Error("manual paper PDF candidate selection is missing")
    candidate_task_key = _m45_candidate_task_key(chain)
    pointer_keys = {
        "task_key", "attempt_id", "artifact_path", "artifact_sha256",
    }
    selection_seq = candidate_pointer.get("selection_seq")
    if selection_seq is not None:
        pointer_keys.add("selection_seq")
    if (
        set(candidate_pointer) != pointer_keys
        or candidate_pointer.get("task_key") != candidate_task_key
        or not isinstance(candidate_pointer.get("attempt_id"), str)
        or not isinstance(candidate_pointer.get("artifact_path"), str)
        or not isinstance(candidate_pointer.get("artifact_sha256"), str)
        or (
            selection_seq is not None
            and (not isinstance(selection_seq, int) or isinstance(selection_seq, bool))
        )
    ):
        raise M2Error("manual paper PDF candidate selection is invalid")
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        if selection_seq is None:
            historical_rows = connection.execute(
                "SELECT selection_seq, action, attempt_id, artifact_path, artifact_sha256, actor "
                "FROM task_selections WHERE case_id = ? AND task_key = ? "
                "AND action = 'select' AND attempt_id = ? AND artifact_path = ? "
                "AND artifact_sha256 = ?",
                (
                    case_id, candidate_task_key, candidate_pointer["attempt_id"],
                    candidate_pointer["artifact_path"], candidate_pointer["artifact_sha256"],
                ),
            ).fetchall()
        else:
            historical_rows = connection.execute(
                "SELECT selection_seq, action, attempt_id, artifact_path, artifact_sha256, actor "
                "FROM task_selections WHERE case_id = ? AND task_key = ? "
                "AND selection_seq = ? AND action = 'select'",
                (case_id, candidate_task_key, selection_seq),
            ).fetchall()
    if len(historical_rows) != 1:
        raise M2Error("manual paper PDF candidate selection is missing")
    candidate_selection = dict(historical_rows[0])
    if any(
        candidate_selection[key] != candidate_pointer[key]
        for key in ("attempt_id", "artifact_path", "artifact_sha256")
    ) or (
        selection_seq is not None
        and candidate_selection["selection_seq"] != selection_seq
    ):
        raise M2Error("manual paper PDF candidate selection is invalid")
    candidate_artifact = _registered_artifact(
        database, workspace, case_id,
        candidate_pointer["artifact_path"], candidate_pointer["artifact_sha256"],
    )
    try:
        candidate_value = json.loads(
            secure_path(workspace, candidate_pointer["artifact_path"], must_exist=True)
            .read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("manual paper PDF candidate snapshot is invalid") from error
    expected_candidate_fields = {
        "schema_version", "case_id", "task_key", "paper_round_id", "source_round_id",
        "doc_type", "doc_id", "external_doc_id", "doi_sha256",
        "candidate_identity_sha256", "matched_feature_count", "input_snapshot", "fetch",
        "compare", "status", "reason_code", "round_barrier", "advancement_authority",
    }
    expected_candidate_identity = {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": candidate_task_key,
        "paper_round_id": chain["paper_round_id"],
        "source_round_id": chain["source_round_id"],
        "doc_type": "scholar_paper",
        "doc_id": chain["doc_id"],
        "external_doc_id": chain["external_doc_id"],
        "doi_sha256": _m45_doi_sha256(chain),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "matched_feature_count": len(chain["matched_feature_ids"]),
        "input_snapshot": dict(selected_value["input_snapshot"]),
        "advancement_authority": "validated_selected_fetch_and_compare_only",
    }
    if (
        candidate_artifact["task_key"] != candidate_task_key
        or candidate_artifact["attempt_id"] != candidate_pointer["attempt_id"]
        or candidate_artifact["kind"] != "candidate_queue_snapshot"
        or not isinstance(candidate_value, Mapping)
        or set(candidate_value) != expected_candidate_fields
        or any(candidate_value[key] != expected for key, expected in expected_candidate_identity.items())
        or candidate_value["status"] not in {"failed", "needs_normalization", "selected"}
        or candidate_value["round_barrier"] != (
            "closed" if candidate_value["status"] == "selected" else "open"
        )
    ):
        raise M2Error("manual paper PDF candidate binding is invalid")
    if allow_closed:
        manual_pdf = selected_value.get("manual_pdf")
        fetch_pointer = selected_value.get("fetch")
        compare_pointer = selected_value.get("compare")
        if not isinstance(manual_pdf, Mapping) or not isinstance(fetch_pointer, Mapping) or not isinstance(compare_pointer, Mapping):
            raise M2Error("manual paper PDF closed barrier binding is invalid")
        validation_input = {
            **input_snapshot,
            "artifact_path": input_selection["artifact_path"],
            "artifact_sha256": input_selection["artifact_sha256"],
        }
        fetch_value = _m46_selected_fetch(
            database, workspace, case_id, chain, validation_input,
        )
        if fetch_value is None:
            raise M2Error("manual paper PDF closed Fetch binding is invalid")
        fetch_selection, fetch_result = fetch_value
        compare_value = _m45_selected_compare(
            database, workspace, case_id, chain, validation_input,
            fetch_selection, fetch_result,
        )
        if compare_value is None:
            raise M2Error("manual paper PDF closed Compare binding is invalid")
        compare_selection, _compare_result = compare_value
        expected_fetch = {
            "task_key": fetch_selection["task_key"],
            "attempt_id": fetch_selection["attempt_id"],
            "artifact_path": fetch_selection["artifact_path"],
            "artifact_sha256": fetch_selection["artifact_sha256"],
        }
        expected_compare = {
            "task_key": compare_selection["task_key"],
            "attempt_id": compare_selection["attempt_id"],
            "artifact_path": compare_selection["artifact_path"],
            "artifact_sha256": compare_selection["artifact_sha256"],
        }
        if fetch_pointer != expected_fetch or compare_pointer != expected_compare:
            raise M2Error("manual paper PDF closed barrier binding is invalid")
        expected_manual = _m47_manual_pdf_pointer(
            database, workspace, case_id, fetch_selection, fetch_result,
        )
        if expected_manual is None or manual_pdf != {
            "receipt": expected_manual["receipt"],
            "candidate": expected_manual["candidate"],
        }:
            raise M2Error("manual paper PDF closed input binding is invalid")
    return selection, value


def _m47_manual_reuse_result(
    case_id: str,
    paper_round_id: str,
    chain: Mapping[str, object],
    barrier_selection: Mapping[str, object],
    barrier: Mapping[str, object],
    manual_record: Mapping[str, object],
    history: Mapping[str, object],
) -> dict:
    result_record = next(
        (
            item for item in history["results"]
            if item.get("attempt_id") == manual_record.get("attempt_id")
        ),
        None,
    )
    result = None if result_record is None else result_record.get("result")
    artifact = None if result_record is None else result_record.get("artifact")
    status = (
        "m4_6_fetch_needs_normalization"
        if isinstance(result, Mapping) and result.get("status") == "needs_normalization"
        else "m4_6_fetch_failed"
        if isinstance(result, Mapping) and result.get("status") == "failed"
        else "m4_7_manual_pdf_reused"
    )
    pdf = manual_record.get("pdf")
    return {
        "case_id": case_id,
        "status": status,
        "paper_round_id": paper_round_id,
        "doc_id": chain["doc_id"],
        "fetch_result_path": None if artifact is None else artifact["relative_path"],
        "fetch_result_sha256": None if artifact is None else artifact["sha256"],
        "barrier_path": barrier_selection["artifact_path"],
        "barrier_sha256": barrier_selection["artifact_sha256"],
        "waiting_input_type": "manual_paper_pdf",
        "manual_barrier_path": barrier_selection["artifact_path"],
        "manual_barrier_sha256": barrier_selection["artifact_sha256"],
        "manual_pdf_attempt_id": manual_record["attempt_id"],
        "manual_pdf_candidate_path": None if not isinstance(pdf, Mapping) else pdf["relative_path"],
        "manual_pdf_candidate_sha256": None if not isinstance(pdf, Mapping) else pdf["sha256"],
        "deferred": barrier["deferred"],
    }


def _m47_close_selected_manual(
    database: Path,
    workspace: Path,
    case_id: str,
    routes: Mapping[str, dict],
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    manual_pdf_sha256: str,
    *,
    update_case_status: bool = True,
) -> dict | None:
    fetch_value = _m46_selected_fetch(
        database, workspace, case_id, chain, input_snapshot,
    )
    if fetch_value is None:
        return None
    fetch_selection, fetch_result = fetch_value
    compare_value = _m45_selected_compare(
        database, workspace, case_id, chain, input_snapshot,
        fetch_selection, fetch_result,
    )
    if compare_value is None:
        return None
    compare_selection, _compare_result = compare_value
    candidate_snapshot = _m46_candidate_snapshot(
        case_id, chain, input_snapshot, fetch_selection, compare_selection,
        status="selected",
    )
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], candidate_snapshot,
        [input_snapshot["task_key"], fetch_selection["task_key"], compare_selection["task_key"]],
    )
    barrier = _m46_barrier_snapshot(
        case_id, chain, input_snapshot, candidate_selection, candidate_snapshot,
        fetch_selection, compare_selection, status="closed",
    )
    barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], barrier,
        [candidate_snapshot["task_key"]],
    )
    manual_pdf = _m47_manual_pdf_pointer(
        database, workspace, case_id, fetch_selection, fetch_result,
    )
    if manual_pdf is None:
        raise M2Error("manual PDF receipt is not bound to selected Fetch")
    if manual_pdf["candidate"]["artifact_sha256"] != manual_pdf_sha256:
        return None
    manual_barrier = _m47_manual_barrier_snapshot(
        case_id, chain, input_snapshot, candidate_selection, candidate_snapshot,
        _m47_fetch_pointer({
            "result": fetch_result,
            "artifact": {
                "attempt_id": fetch_selection["attempt_id"],
                "relative_path": fetch_selection["artifact_path"],
                "sha256": fetch_selection["artifact_sha256"],
            },
        }),
        status="closed", reason_code="manual_fulltext", manual_pdf=manual_pdf,
        fetch=fetch_selection, compare=compare_selection,
    )
    manual_barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], manual_barrier,
        [candidate_snapshot["task_key"]],
    )
    if update_case_status:
        _update_case(database, case_id, "active", "m4_7_manual_paper_pdf_resumed")
    return {
        "case_id": case_id,
        "status": "m4_6_npl_fetch_compare_selected",
        "paper_round_id": chain["paper_round_id"],
        "doc_id": chain["doc_id"],
        "fetch_result_path": fetch_selection["artifact_path"],
        "fetch_result_sha256": fetch_selection["artifact_sha256"],
        "compare_result_path": compare_selection["artifact_path"],
        "compare_result_sha256": compare_selection["artifact_sha256"],
        "barrier_path": barrier_selection["artifact_path"],
        "barrier_sha256": barrier_selection["artifact_sha256"],
        "deferred": barrier["deferred"],
        "manual_barrier_path": manual_barrier_selection["artifact_path"],
        "manual_barrier_sha256": manual_barrier_selection["artifact_sha256"],
    }


def _m47_manual_recovery_allowed(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_snapshot: Mapping[str, object],
    failure: Mapping[str, object],
    *,
    strict: bool = False,
) -> bool:
    if failure.get("status") == "needs_normalization":
        if strict and failure.get("reason_code") not in {"no_text", "needs_normalization"}:
            return False
        if not isinstance(failure.get("candidate_path"), str):
            return False
        receipt_path = failure.get("receipt_path")
        receipt_sha256 = failure.get("receipt_sha256")
        if not isinstance(receipt_path, str) or not isinstance(receipt_sha256, str):
            return False
        task_key = _m45_fetch_task_key(chain)
        with closing(sqlite3.connect(database)) as connection:
            attempt = connection.execute(
                "SELECT attempt_id FROM attempts WHERE case_id = ? AND task_key = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (case_id, task_key),
            ).fetchone()
        if attempt is None:
            return False
        try:
            receipt, _candidate, _fulltext, _pdf, _artifact = _m46_validate_receipt(
                database, workspace, case_id, chain, input_snapshot,
                attempt[0], receipt_path, receipt_sha256,
            )
        except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError):
            return False
        if not (receipt["source"] == "mcp_pdf" and receipt["status"] == "no_text"):
            return False
        if not strict:
            return True
        try:
            history = _m46_fetch_history(
                database, workspace, case_id, chain, input_snapshot,
            )
        except (ArtifactError, KeyError, M2Error, OSError, UnicodeError, json.JSONDecodeError):
            return False
        normalization = history.get("normalization")
        if (
            history.get("fatal_error") is not None
            or not isinstance(normalization, Mapping)
            or normalization.get("receipt", {}).get("source") != "mcp_pdf"
            or normalization.get("receipt", {}).get("status") not in {
                "no_text", "needs_normalization",
            }
        ):
            return False
        with closing(sqlite3.connect(database)) as connection:
            rows = connection.execute(
                "SELECT status, args_json, error_class FROM tool_calls "
                "WHERE case_id = ? AND task_key = ? AND attempt_id = ? "
                "AND tool_name = 'fetch_source' ORDER BY call_seq",
                (case_id, task_key, attempt[0]),
            ).fetchall()
        try:
            calls = [(status, json.loads(args), error_class) for status, args, error_class in rows]
        except (TypeError, UnicodeError, json.JSONDecodeError):
            return False
        if not all(
            isinstance(args, Mapping)
            for _status, args, _error_class in calls
        ):
            return False
        return [
            (status, args["source"], error_class)
            for status, args, error_class in calls
        ] in (
            [
                ("completed", "anna", None),
                ("completed", "mcp_pdf", None),
            ],
            [
                ("failed", "anna", "anna_no_exact_match"),
                ("completed", "public_doi", None),
                ("completed", "mcp_pdf", None),
            ],
        )
    if failure.get("status") != "failed":
        return False
    if strict and failure.get("reason_code") != "sources_exhausted":
        return False
    if failure.get("candidate_path") is not None:
        return False
    if failure.get("content_type") is not None or failure.get("identity_status") != "unknown":
        return False
    task_key = _m45_fetch_task_key(chain)
    with closing(sqlite3.connect(database)) as connection:
        attempt = connection.execute(
            "SELECT attempt_id FROM attempts WHERE case_id = ? AND task_key = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (case_id, task_key),
        ).fetchone()
        rows = [] if attempt is None else connection.execute(
        "SELECT status, args_json, error_class FROM tool_calls "
            "WHERE case_id = ? AND task_key = ? AND attempt_id = ? "
            "AND tool_name = 'fetch_source' ORDER BY call_seq",
            (case_id, task_key, attempt[0]),
        ).fetchall()
    try:
        sources = [(status, json.loads(args), error_class) for status, args, error_class in rows]
    except (TypeError, UnicodeError, json.JSONDecodeError):
        return False
    if not sources or any(not isinstance(args, Mapping) for _status, args, _error_class in sources):
        return False
    if len(sources) == 1:
        status, args, error_class = sources[0]
        return (
            not strict
            and status == "failed"
            and args.get("source") == "anna"
            and error_class in M47_ANNA_MANUAL_ERROR_CLASSES
        )
    if len(sources) == 2:
        first, second = sources
        anna_errors = (
            M47_ANNA_MANUAL_ERROR_CLASSES
            if strict else M410_ANNA_PUBLIC_FALLBACK_ERROR_CLASSES
        )
        public_errors = (
            {"public_doi_unavailable"}
            if strict else M410_PUBLIC_RECOVERABLE_ERROR_CLASSES
        )
        return (
            first[0] == second[0] == "failed"
            and first[1].get("source") == "anna"
            and first[2] in anna_errors
            and second[1].get("source") == "public_doi"
            and second[2] in public_errors
        )
    return False


def _run_m4_6(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    m46_fetch_agent: Callable[[dict], object] | None,
    m46_compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    manual_pdf_path: Path | None = None,
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    chain: Mapping[str, object] | None = None,
    input_snapshot: Mapping[str, object] | None = None,
    input_selection: Mapping[str, object] | None = None,
    update_case_status: bool = True,
    defer_manual_barrier: bool = False,
) -> dict:
    chain = (
        dict(chain)
        if chain is not None
        else _m45_selected_chain(database, workspace, case_id, paper_round_id)
    )
    snapshot = (
        dict(input_snapshot)
        if input_snapshot is not None
        else _m45_input_snapshot(chain, case_id)
    )
    if input_selection is None:
        input_selection = _m45_freeze_input(
            database, workspace, case_id, routes["coordinator"], snapshot
        )
    input_selection = {**input_selection, "task_key": snapshot["task_key"]}
    fetch_value = _m46_fetch_stage(
        database, workspace, case_id, profile, routes, capacities,
        m46_fetch_agent, anna_tools, pdf_tools, runtime_candidates,
        chain, input_selection,
        manual_pdf_path,
        public_doi_tools,
    )
    if not isinstance(fetch_value, tuple):
        failure = fetch_value["result"]
        manual_allowed = None
        if defer_manual_barrier and manual_pdf_path is None:
            manual_allowed = _m47_manual_recovery_allowed(
                database, workspace, case_id, chain, input_selection, failure,
                strict=True,
            )
            if not manual_allowed:
                raise M2Error("M4.12b1 manual recovery result is not allowlisted")
        candidate_snapshot = _m46_candidate_snapshot(
            case_id, chain, input_selection, None, None,
            status=failure["status"], reason_code=failure.get("reason_code"),
        )
        candidate_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], candidate_snapshot,
            [input_selection["task_key"]],
        )
        barrier = _m46_barrier_snapshot(
            case_id, chain, input_selection, candidate_selection, candidate_snapshot,
            None, None, status="open", reason_code=failure.get("reason_code"),
        )
        barrier_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], barrier,
            [candidate_snapshot["task_key"]],
        )
        manual_barrier_selection = None
        manual_barrier = None
        if not defer_manual_barrier:
            manual_allowed = _m47_manual_recovery_allowed(
                database, workspace, case_id, chain, input_selection, failure,
            )
        deferred_manual = None
        if defer_manual_barrier and manual_pdf_path is None and manual_allowed:
            fetch_artifact = fetch_value["artifact"]
            fetch_selection = {
                "task_key": fetch_artifact["task_key"],
                "attempt_id": fetch_artifact["attempt_id"],
                "artifact_path": fetch_artifact["relative_path"],
                "artifact_sha256": fetch_artifact["sha256"],
            }
            pointer_keys = ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            deferred_manual = {
                "status": "deferred",
                "failure_status": failure["status"],
                "reason_code": failure["reason_code"],
                "fetch": {key: fetch_selection[key] for key in pointer_keys},
                "receipt": (
                    {
                        "task_key": _m45_fetch_task_key(chain),
                        "attempt_id": fetch_selection["attempt_id"],
                        "artifact_path": failure["receipt_path"],
                        "artifact_sha256": failure["receipt_sha256"],
                    }
                    if isinstance(failure.get("receipt_path"), str)
                    and isinstance(failure.get("receipt_sha256"), str)
                    else None
                ),
                "candidate": {
                    "task_key": candidate_snapshot["task_key"],
                    **{key: candidate_selection[key] for key in pointer_keys if key != "task_key"},
                },
                "barrier": {
                    "task_key": barrier["task_key"],
                    **{key: barrier_selection[key] for key in pointer_keys if key != "task_key"},
                },
            }
        elif manual_pdf_path is None and manual_allowed:
            manual_barrier = _m47_manual_barrier_snapshot(
                case_id, chain, input_selection, candidate_selection, candidate_snapshot,
                _m47_fetch_pointer(fetch_value), status="open",
                reason_code=failure["reason_code"],
            )
            manual_barrier_selection = _persist_m4_1_snapshot(
                database, workspace, case_id, routes["coordinator"], manual_barrier,
                [candidate_snapshot["task_key"]],
            )
            if update_case_status:
                _update_case(database, case_id, "waiting_user", "manual_paper_pdf")
        elif manual_pdf_path is not None:
            current_manual = _selection_json(
                database, workspace, case_id,
                _m47_manual_barrier_task_key(chain),
            )
            if current_manual is None or current_manual[1].get("status") != "open":
                raise M2Error("manual paper PDF barrier is not open")
            manual_barrier = _m47_manual_barrier_snapshot(
                case_id, chain, input_selection, candidate_selection, candidate_snapshot,
                _m47_fetch_pointer(fetch_value), status="open",
                reason_code=current_manual[1].get("reason_code") or "manual_fulltext",
            )
            manual_barrier_selection = _persist_m4_1_snapshot(
                database, workspace, case_id, routes["coordinator"], manual_barrier,
                [candidate_snapshot["task_key"]],
            )
            if update_case_status:
                _update_case(database, case_id, "waiting_user", "manual_paper_pdf")
        return {
            "case_id": case_id,
            "status": "m4_6_fetch_needs_normalization"
            if failure["status"] == "needs_normalization" else "m4_6_fetch_failed",
            "paper_round_id": paper_round_id,
            "doc_id": chain["doc_id"],
            "fetch_result_path": fetch_value["artifact"]["relative_path"],
            "fetch_result_sha256": fetch_value["artifact"]["sha256"],
            "barrier_path": barrier_selection["artifact_path"],
            "barrier_sha256": barrier_selection["artifact_sha256"],
            "deferred": barrier["deferred"],
            **({"deferred_manual": deferred_manual} if deferred_manual is not None else {}),
            **({
                "waiting_input_type": "manual_paper_pdf",
                "manual_barrier_path": manual_barrier_selection["artifact_path"],
                "manual_barrier_sha256": manual_barrier_selection["artifact_sha256"],
            } if manual_barrier_selection is not None else {}),
        }
    fetch_selection, fetch_result = fetch_value
    compare_selection, compare_result = _m45_compare_stage(
        database, workspace, case_id, profile, routes, capacities,
        m46_compare_agent, runtime_candidates, chain, input_selection,
        fetch_selection, fetch_result,
    )
    candidate_snapshot = _m46_candidate_snapshot(
        case_id, chain, input_selection, fetch_selection, compare_selection,
        status="selected",
    )
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], candidate_snapshot,
        [input_selection["task_key"], fetch_selection["task_key"], compare_selection["task_key"]],
    )
    barrier = _m46_barrier_snapshot(
        case_id, chain, input_selection, candidate_selection, candidate_snapshot,
        fetch_selection, compare_selection, status="closed",
    )
    barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], barrier,
        [candidate_snapshot["task_key"]],
    )
    manual_barrier_selection = None
    if manual_pdf_path is not None:
        manual_pdf = _m47_manual_pdf_pointer(
            database, workspace, case_id, fetch_selection, fetch_result
        )
        if manual_pdf is None:
            raise M2Error("manual PDF receipt is not bound to selected Fetch")
        manual_barrier = _m47_manual_barrier_snapshot(
            case_id, chain, input_selection, candidate_selection, candidate_snapshot,
            _m47_fetch_pointer({
                "result": fetch_result,
                "artifact": {
                    "attempt_id": fetch_selection["attempt_id"],
                    "relative_path": fetch_selection["artifact_path"],
                    "sha256": fetch_selection["artifact_sha256"],
                },
            }),
            status="closed", reason_code="manual_fulltext", manual_pdf=manual_pdf,
            fetch=fetch_selection, compare=compare_selection,
        )
        manual_barrier_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], manual_barrier,
            [candidate_snapshot["task_key"]],
        )
        if update_case_status:
            _update_case(database, case_id, "active", "m4_7_manual_paper_pdf_resumed")
    return {
        "case_id": case_id,
        "status": "m4_6_npl_fetch_compare_selected",
        "paper_round_id": paper_round_id,
        "doc_id": chain["doc_id"],
        "fetch_result_path": fetch_selection["artifact_path"],
        "fetch_result_sha256": fetch_selection["artifact_sha256"],
        "compare_result_path": compare_selection["artifact_path"],
        "compare_result_sha256": compare_selection["artifact_sha256"],
        "barrier_path": barrier_selection["artifact_path"],
        "barrier_sha256": barrier_selection["artifact_sha256"],
        "deferred": barrier["deferred"],
        **({
            "manual_barrier_path": manual_barrier_selection["artifact_path"],
            "manual_barrier_sha256": manual_barrier_selection["artifact_sha256"],
        } if manual_barrier_selection is not None else {}),
    }


def _m48_pointer(selection: Mapping[str, object], task_key: str | None = None) -> dict:
    selected_task_key = selection.get("task_key", task_key)
    if not isinstance(selected_task_key, str):
        raise M2Error("M4.8 selection task key is missing")
    return {
        "task_key": selected_task_key,
        "attempt_id": selection["attempt_id"],
        "artifact_path": selection["artifact_path"],
        "artifact_sha256": selection["artifact_sha256"],
    }


def _m48_input_snapshot(chain: Mapping[str, object], case_id: str) -> dict:
    return {
        **_m45_input_snapshot(chain, case_id),
        "task_key": chain["input_task_key"],
        "fanout_order": chain["fanout_order"],
    }


def _m48_document_snapshot(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    result: Mapping[str, object],
    *,
    defer_manual_barrier: bool = False,
) -> dict:
    input_selected = _selection_json(
        database, workspace, case_id, chain["input_task_key"]
    )
    if input_selected is None:
        raise M2Error("M4.8 selected input pointer is missing")
    input_selection, input_value = input_selected
    if defer_manual_barrier and isinstance(result.get("deferred_manual"), Mapping):
        deferred = result["deferred_manual"]
        if result.get("status") not in {
            "m4_6_fetch_failed", "m4_6_fetch_needs_normalization",
        }:
            raise M2Error("M4.12b1 deferred document result is invalid")
        if _selection_json(
            database, workspace, case_id, _m47_manual_barrier_task_key(chain)
        ) is not None:
            raise M2Error("M4.12b1 created an old manual barrier")
        selected = {}
        values = {}
        fetch_task_key = _m45_fetch_task_key(chain)
        fetch_selected = _selection_json(database, workspace, case_id, fetch_task_key)
        fetch_pointer = deferred.get("fetch")
        if not isinstance(fetch_pointer, Mapping):
            raise M2Error("M4.12b1 deferred Fetch pointer is invalid")
        if fetch_selected is None:
            selected["fetch"] = _m411_pointer(
                database, workspace, case_id, fetch_pointer, "deferred Fetch"
            )
            try:
                values["fetch"] = json.loads(
                    secure_path(
                        workspace, selected["fetch"]["artifact_path"], must_exist=True
                    ).read_text(encoding="utf-8")
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise M2Error("M4.12b1 deferred Fetch result is unreadable") from error
        else:
            selected["fetch"], values["fetch"] = fetch_selected
            if any(
                fetch_pointer.get(key) != selected["fetch"].get(key)
                for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            ):
                raise M2Error("M4.12b1 deferred Fetch pointer changed")
        for name, task_key in (
            ("candidate", _m45_candidate_task_key(chain)),
            ("barrier", _m45_barrier_task_key(chain)),
        ):
            current = _selection_json(database, workspace, case_id, task_key)
            if current is None:
                raise M2Error(f"M4.12b1 deferred {name} selection is missing")
            selected[name], values[name] = current
            selected[name] = {"task_key": task_key, **selected[name]}
            selected_pointer = selected[name]
            pointer = deferred.get(name)
            if not isinstance(pointer, Mapping) or any(
                pointer.get(key) != selected_pointer.get(key)
                for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            ):
                raise M2Error(f"M4.12b1 deferred {name} pointer changed")
        fetch_value, _candidate, _fulltext, _pdf = _m46_validate_fetch_result_value(
            database, workspace, case_id, chain,
            {**input_selection, "task_key": chain["input_task_key"]},
            selected["fetch"]["attempt_id"], values["fetch"],
        )
        expected_result_status = (
            "m4_6_fetch_needs_normalization"
            if fetch_value["status"] == "needs_normalization"
            else "m4_6_fetch_failed"
        )
        if expected_result_status != result["status"]:
            raise M2Error("M4.12b1 deferred Fetch status changed")
        expected_candidate = _m46_candidate_snapshot(
            case_id, chain,
            {**input_selection, "task_key": chain["input_task_key"]},
            None, None,
            status=fetch_value["status"], reason_code=fetch_value.get("reason_code"),
        )
        if values["candidate"] != expected_candidate:
            raise M2Error("M4.12b1 deferred candidate changed")
        expected_barrier = _m46_barrier_snapshot(
            case_id, chain,
            {**input_selection, "task_key": chain["input_task_key"]},
            selected["candidate"], values["candidate"],
            None, None, status="open", reason_code=fetch_value.get("reason_code"),
        )
        if values["barrier"] != expected_barrier:
            raise M2Error("M4.12b1 deferred Fetch barrier changed")
        pointer_keys = ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
        return {
            "order": chain["fanout_order"],
            "doc_identity_sha256": hashlib.sha256(str(chain["doc_id"]).encode()).hexdigest(),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "external_doc_id": chain["external_doc_id"],
            "matched_feature_ids": list(chain["matched_feature_ids"]),
            "input": _m48_pointer(input_selection, chain["input_task_key"]),
            "fetch": {key: selected["fetch"][key] for key in pointer_keys},
            "compare": None,
            "candidate": {key: selected["candidate"][key] for key in pointer_keys},
            "barrier": {key: selected["barrier"][key] for key in pointer_keys},
            "manual_barrier": None,
            "deferred_manual": dict(deferred),
            "status": "deferred_manual",
        }
    manual_selected = _selection_json(
        database, workspace, case_id, _m47_manual_barrier_task_key(chain)
    )
    if manual_selected is not None and manual_selected[1].get("status") == "open":
        _m47_manual_barrier(
            database, workspace, case_id, chain, input_value,
            {**input_selection, "task_key": chain["input_task_key"]},
        )
        upstream = manual_selected[1]["selected"]["upstream_fetch"]
        candidate = manual_selected[1]["selected"]["candidate_snapshot"]
        barrier = _selection_json(
            database, workspace, case_id, _m45_barrier_task_key(chain)
        )
        if barrier is None or barrier[1].get("round_barrier") != "open":
            raise M2Error("M4.8 manual document barrier is invalid")
        if result.get("status") not in {
            "m4_6_fetch_failed", "m4_6_fetch_needs_normalization",
            "m4_6_npl_fetch_compare_selected",
        }:
            raise M2Error("M4.8 manual document result is invalid")
        return {
            "order": chain["fanout_order"],
            "doc_identity_sha256": hashlib.sha256(str(chain["doc_id"]).encode()).hexdigest(),
            "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
            "input": _m48_pointer(input_selection, chain["input_task_key"]),
            "fetch": {
                key: upstream[key]
                for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            },
            "compare": None,
            "candidate": {
                key: candidate[key]
                for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            },
            "barrier": _m48_pointer(barrier[0], _m45_barrier_task_key(chain)),
            "manual_barrier": _m48_pointer(
                manual_selected[0], _m47_manual_barrier_task_key(chain)
            ),
            "status": "waiting_manual_pdf",
        }
    if manual_selected is not None and manual_selected[1].get("status") != "closed":
        raise M2Error("M4.8 manual document barrier is invalid")
    if result.get("status") != "m4_6_npl_fetch_compare_selected":
        raise M2Error("M4.8 document did not reach selected Compare")
    selections = {}
    values = {}
    for name, task_key in (
        ("input", chain["input_task_key"]),
        ("fetch", _m45_fetch_task_key(chain)),
        ("compare", _m45_compare_task_key(chain)),
        ("candidate", _m45_candidate_task_key(chain)),
        ("barrier", _m45_barrier_task_key(chain)),
    ):
        selected = _selection_json(database, workspace, case_id, task_key)
        if selected is None:
            raise M2Error(f"M4.8 selected {name} pointer is missing")
        selections[name], values[name] = selected
    if (
        values["fetch"].get("status") != "completed"
        or values["compare"].get("status") != "completed"
        or values["candidate"].get("status") != "selected"
        or values["barrier"].get("status") != "closed"
    ):
        raise M2Error("M4.8 document selection is not terminal and validated")
    document = {
        "order": chain["fanout_order"],
        "doc_identity_sha256": hashlib.sha256(str(chain["doc_id"]).encode()).hexdigest(),
        "candidate_identity_sha256": _m45_candidate_identity_sha256(chain),
        "input": _m48_pointer(selections["input"], chain["input_task_key"]),
        "fetch": _m48_pointer(selections["fetch"], _m45_fetch_task_key(chain)),
        "compare": _m48_pointer(selections["compare"], _m45_compare_task_key(chain)),
        "candidate": _m48_pointer(selections["candidate"], _m45_candidate_task_key(chain)),
        "barrier": _m48_pointer(selections["barrier"], _m45_barrier_task_key(chain)),
        "status": "selected_compare",
    }
    document["manual_barrier"] = (
        None if manual_selected is None else _m48_pointer(
            manual_selected[0], _m47_manual_barrier_task_key(chain)
        )
    )
    if manual_selected is not None:
        _m47_manual_barrier(
            database, workspace, case_id, chain, input_value,
            {**input_selection, "task_key": chain["input_task_key"]},
            allow_closed=True,
        )
    return document


def _m48_run_document(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    fetch_agent: Callable[[dict], object] | None,
    compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    chain: Mapping[str, object],
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    defer_manual_barrier: bool = False,
) -> dict:
    snapshot = _m48_input_snapshot(chain, case_id)
    input_selection = _m45_freeze_input(
        database, workspace, case_id, routes["coordinator"], snapshot
    )
    return _run_m4_6(
        database, workspace, case_id, profile, routes, capacities,
        fetch_agent, compare_agent, anna_tools, pdf_tools, runtime_candidates,
        paper_round_id=chain["paper_round_id"], chain=chain,
        input_snapshot=snapshot, input_selection=input_selection,
        update_case_status=False, public_doi_tools=public_doi_tools,
        defer_manual_barrier=defer_manual_barrier,
    )


def _run_m4_8(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    fetch_agent: Callable[[dict], object] | None,
    compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    defer_manual_barrier: bool = False,
) -> dict:
    pscreen_selected = _selection_json(
        database, workspace, case_id, f"pscreen:{paper_round_id}"
    )
    if pscreen_selected is None:
        raise M2Error("M4.8 selected PScreen result is missing")
    pscreen_selection, pscreen_result = pscreen_selected
    round_namespace = (
        M412B1_NAMESPACE if defer_manual_barrier
        else "m4-10" if public_doi_tools is not None else "m4-8"
    )
    need = pscreen_result.get("need_fulltext")
    if not isinstance(need, list):
        raise M2Error("M4.8 selected PScreen need_fulltext is invalid")
    paper_selected = _selection_json(
        database, workspace, case_id, f"paper:{paper_round_id}"
    )
    if paper_selected is None:
        raise M2Error("M4.8 selected Paper result is missing")
    paper_pointer = _m4_4_pointer(paper_selected[0], paper_selected[1])
    pscreen_pointer = _m4_4_pointer(pscreen_selection, pscreen_result)
    chains = [
        _m45_selected_chain(
            database, workspace, case_id, paper_round_id,
            external_doc_id=item.get("external_doc_id"), fanout_order=order,
        )
        for order, item in enumerate(need)
    ]
    if chains:
        with ThreadPoolExecutor(max_workers=min(11, len(chains))) as executor:
            futures = []
            for chain in chains:
                args = (
                    database, workspace, case_id, profile, routes, capacities,
                    fetch_agent, compare_agent, anna_tools, pdf_tools,
                    runtime_candidates, chain,
                )
                kwargs = {"defer_manual_barrier": defer_manual_barrier}
                if public_doi_tools is not None:
                    kwargs["public_doi_tools"] = public_doi_tools
                futures.append(
                    _submit_with_context(
                        executor,
                        _m48_run_document,
                        *args,
                        **kwargs,
                    )
                )
            results = [future.result() for future in futures]
    else:
        results = []
    documents = [
        _m48_document_snapshot(
            database, workspace, case_id, chain, result,
            defer_manual_barrier=defer_manual_barrier,
        )
        for chain, result in zip(chains, results)
    ]
    selected_documents = [
        item for item in documents if item["status"] == "selected_compare"
    ]
    waiting_documents = [
        item for item in documents if item["status"] == "waiting_manual_pdf"
    ]
    deferred_documents = [
        item for item in documents if item["status"] == "deferred_manual"
    ]
    counts = {
        "need_fulltext": len(documents),
        "selected_compare": len(selected_documents),
        "waiting_manual_pdf": len(waiting_documents),
        "failed": 0,
    }
    if defer_manual_barrier:
        counts["deferred_manual"] = len(deferred_documents)
    completed_orders = [item["order"] for item in selected_documents]
    waiting_orders = [item["order"] for item in waiting_documents]
    round_barrier = "closed" if defer_manual_barrier or not waiting_documents else "open"
    advancement_authority = (
        "validated_selected_compare_only"
        if defer_manual_barrier
        else "validated_selected_compare_for_all_need_fulltext"
        if round_barrier == "closed"
        else "validated_selected_compare_or_manual_barrier_for_all_need_fulltext"
    )
    deferred = {
        "provider_public_doi_fallback": (
            "implemented_m4_10" if public_doi_tools is not None else "deferred_m4_9"
        ),
        "automatic_next_paper_round": (
            "deferred_m4_10" if public_doi_tools is not None else "deferred_m4_9"
        ),
        "gap_source_routing_merge": (
            "deferred_m4_10" if public_doi_tools is not None else "deferred_m4_9"
        ),
        "judge_report": "not_started_m5",
    }
    required_common = ["task-info", "feature", paper_pointer["task_key"], pscreen_pointer["task_key"]]
    candidate_snapshot = {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"candidate-state:{round_namespace}:{paper_round_id}",
        "paper_round_id": paper_round_id,
        "selected": {"paper": paper_pointer, "pscreen": pscreen_pointer},
        "documents": documents,
        "counts": counts,
        "completed_orders": completed_orders,
        "waiting_orders": waiting_orders,
        "failed": [],
        "round_barrier": round_barrier,
        "overall_m4_coverage": "unchanged",
        "advancement_authority": advancement_authority,
    }
    if defer_manual_barrier:
        candidate_snapshot["deferred_orders"] = [
            item["order"] for item in deferred_documents
        ]
    candidate_required = required_common[:]
    for document in documents:
        names = ["input", "candidate", "barrier", "manual_barrier"]
        if document["status"] == "selected_compare":
            names[1:1] = ["fetch", "compare"]
        candidate_required.extend(
            document[name]["task_key"]
            for name in names
            if document.get(name) is not None
        )
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"],
        candidate_snapshot, list(dict.fromkeys(candidate_required)),
    )
    round_snapshot = {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"paper-round:{round_namespace}:{paper_round_id}",
        "paper_round_id": paper_round_id,
        "selected": {"paper": paper_pointer, "pscreen": pscreen_pointer},
        "pscreen_input_contract": {
            "task_key": pscreen_result["task_key"],
            "artifact_path": pscreen_selected[0]["artifact_path"],
            "artifact_sha256": pscreen_selected[0]["artifact_sha256"],
            "input_contract_sha256": pscreen_result["input_contract_sha256"],
        },
        "candidate_snapshot": {
            "task_key": candidate_snapshot["task_key"],
            "attempt_id": candidate_selection["attempt_id"],
            "artifact_path": candidate_selection["artifact_path"],
            "artifact_sha256": candidate_selection["artifact_sha256"],
        },
        "documents": documents,
        "counts": counts,
        "completed_orders": completed_orders,
        "waiting_orders": waiting_orders,
        "failed": [],
        "round_barrier": round_barrier,
        "overall_m4_coverage": "unchanged",
        "advancement_authority": advancement_authority,
        "deferred": deferred,
    }
    if defer_manual_barrier:
        round_snapshot["deferred_orders"] = [
            item["order"] for item in deferred_documents
        ]
    round_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], round_snapshot,
        [candidate_snapshot["task_key"]]
        + [
            item[name]["task_key"]
            for item in documents
            for name in (
                ("fetch", "compare", "manual_barrier")
                if item["status"] == "selected_compare"
                else ("manual_barrier",)
            )
            if item.get(name) is not None
        ],
    )
    barrier_snapshot = {
        "schema_version": M46_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": f"barrier:paper-fetch-compare:{round_namespace}:{paper_round_id}",
        "paper_round_id": paper_round_id,
        "status": round_barrier,
        "round_barrier": round_barrier,
        "selected": {"paper": paper_pointer, "pscreen": pscreen_pointer},
        "round_state": {
            "task_key": round_snapshot["task_key"],
            "attempt_id": round_selection["attempt_id"],
            "artifact_path": round_selection["artifact_path"],
            "artifact_sha256": round_selection["artifact_sha256"],
        },
        "documents": documents,
        "counts": counts,
        "completed_orders": completed_orders,
        "waiting_orders": waiting_orders,
        "failed": [],
        "overall_m4_coverage": "unchanged",
        "advancement_authority": advancement_authority,
        "deferred": deferred,
    }
    if defer_manual_barrier:
        barrier_snapshot["deferred_orders"] = [
            item["order"] for item in deferred_documents
        ]
    barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], barrier_snapshot,
        [round_snapshot["task_key"]],
    )
    _update_case(
        database, case_id,
        "active" if defer_manual_barrier or round_barrier == "closed" else "waiting_user",
        (
            "m4_12b1_npl_round_closed"
            if defer_manual_barrier
            else
            "m4_10_npl_round_closed"
            if public_doi_tools is not None and round_barrier == "closed"
            else "m4_9_npl_round_closed"
            if round_barrier == "closed"
            else "manual_paper_pdf"
        ),
    )
    return {
        "case_id": case_id,
        "status": (
            "m4_12b1_npl_round_barrier_closed"
            if defer_manual_barrier
            else
            "m4_10_npl_round_barrier_closed"
            if public_doi_tools is not None and round_barrier == "closed"
            else "m4_8_npl_round_barrier_closed"
            if round_barrier == "closed"
            else "m4_10_npl_round_barrier_open"
            if public_doi_tools is not None
            else "m4_8_npl_round_barrier_open"
        ),
        "paper_round_id": paper_round_id,
        "documents": documents,
        "round_barrier_path": barrier_selection["artifact_path"],
        "round_barrier_sha256": barrier_selection["artifact_sha256"],
        "counts": counts,
        "completed_orders": completed_orders,
        "waiting_orders": waiting_orders,
        "round_barrier": round_barrier,
        "deferred": round_snapshot["deferred"],
    }


def _m411_round_state(
    database: Path,
    workspace: Path,
    case_id: str,
    paper_round_id: str,
    known_paper_ids: Sequence[str] | None = None,
    known_dois: Sequence[str] | None = None,
    aggregate_namespace: str = "m4-10",
    defer_manual_barrier: bool = False,
) -> dict:
    aggregate_key = f"paper-round:{aggregate_namespace}:{paper_round_id}"
    aggregate_selected = _selection_json(database, workspace, case_id, aggregate_key)
    if aggregate_selected is None:
        raise M2Error("M4.11 selected round aggregate is missing")
    aggregate_selection, aggregate = aggregate_selected
    if (
        aggregate.get("task_key") != aggregate_key
        or aggregate.get("paper_round_id") != paper_round_id
        or not isinstance(aggregate.get("selected"), Mapping)
        or not isinstance(aggregate.get("documents"), list)
        or not isinstance(aggregate.get("counts"), Mapping)
        or aggregate.get("failed") != []
        or aggregate.get("round_barrier") not in {"open", "closed"}
        or aggregate.get("overall_m4_coverage") != "unchanged"
    ):
        raise M2Error("M4.11 round aggregate is invalid")
    paper_selected = _selection_json(
        database, workspace, case_id, f"paper:{paper_round_id}"
    )
    pscreen_selected = _selection_json(
        database, workspace, case_id, f"pscreen:{paper_round_id}"
    )
    if paper_selected is None or pscreen_selected is None:
        raise M2Error("M4.11 selected Paper/PScreen chain is missing")
    paper_selection, paper_result = paper_selected
    pscreen_selection, pscreen_result = pscreen_selected
    contract = paper_result.get("input_contract")
    if not isinstance(contract, Mapping):
        raise M2Error("M4.11 selected Paper contract is missing")
    gap = contract.get("gap")
    if gap is not None and not isinstance(gap, Mapping):
        raise M2Error("M4.11 selected Paper gap contract is invalid")
    paper_loop = contract.get("paper_loop")
    if paper_loop is not None and not isinstance(paper_loop, Mapping):
        raise M2Error("M4.11 selected Paper loop contract is invalid")
    contract_ids = contract.get("known_paper_ids")
    contract_dois = contract.get("known_dois")
    if paper_round_id == "paper_round_002":
        if not isinstance(known_paper_ids, Sequence) or isinstance(known_paper_ids, (str, bytes)):
            raise M2Error("M4.11 round2 known Paper IDs are missing")
        if not isinstance(known_dois, Sequence) or isinstance(known_dois, (str, bytes)):
            raise M2Error("M4.11 round2 known DOIs are missing")
        if contract_ids != {
            "count": len(known_paper_ids),
            "sha256": _m411_ids_hash(known_paper_ids),
        } or contract_dois != {
            "count": len(known_dois),
            "sha256": _m411_ids_hash(known_dois, doi=True),
        }:
            raise M2Error("M4.11 round2 known identity summary changed")
        input_known_ids = known_paper_ids
        input_known_dois = known_dois
    else:
        input_known_ids = contract_ids
        input_known_dois = contract_dois
    if defer_manual_barrier and isinstance(paper_loop, Mapping):
        paper_loop = {**paper_loop, "aggregate_namespace": aggregate_namespace}
    inputs = _paper_inputs(
        database, workspace, case_id, paper_round_id,
        contract.get("paper_search_goal"),
        input_known_ids, input_known_dois,
        gap, paper_loop,
    )
    paper_chain = _paper_selected(
        database, workspace, case_id, paper_round_id, inputs
    )
    if paper_chain is None:
        raise M2Error("M4.11 selected Paper chain disappeared")
    paper_selection, paper_result, candidates = paper_chain
    feature_ids = [item["feature_id"] for item in inputs["feature"]["features"]]
    pscreen_chain = _pscreen_selected(
        database, workspace, case_id, paper_round_id,
        paper_selection, paper_result, candidates, feature_ids, inputs,
    )
    if pscreen_chain is None:
        raise M2Error("M4.11 selected PScreen chain disappeared")
    pscreen_selection, pscreen_result = pscreen_chain
    expected_selected = {
        "paper": _m4_4_pointer(paper_selection, paper_result),
        "pscreen": _m4_4_pointer(pscreen_selection, pscreen_result),
    }
    if aggregate["selected"] != expected_selected:
        raise M2Error("M4.11 round aggregate selected pointers changed")
    need = pscreen_result["need_fulltext"]
    documents = aggregate["documents"]
    if len(documents) != len(need):
        raise M2Error("M4.11 round aggregate document count changed")
    states = []
    evidence = []
    for order, item in enumerate(need):
        stored = documents[order]
        if not isinstance(stored, Mapping) or stored.get("order") != order:
            raise M2Error("M4.11 round aggregate document order is invalid")
        status = stored.get("status")
        if status == "selected_compare":
            result_status = "m4_6_npl_fetch_compare_selected"
        elif status == "waiting_manual_pdf" and not defer_manual_barrier:
            result_status = "m4_6_fetch_failed"
        elif status == "deferred_manual" and defer_manual_barrier:
            deferred_value = stored.get("deferred_manual")
            failure_status = (
                deferred_value.get("failure_status")
                if isinstance(deferred_value, Mapping) else None
            )
            if failure_status not in {"failed", "needs_normalization"}:
                raise M2Error("M4.12b1 deferred Fetch status is invalid")
            result_status = (
                "m4_6_fetch_needs_normalization"
                if failure_status == "needs_normalization"
                else "m4_6_fetch_failed"
            )
        else:
            raise M2Error("M4.11 round aggregate document status is invalid")
        chain = _m45_selected_chain(
            database, workspace, case_id, paper_round_id,
            external_doc_id=item.get("external_doc_id"), fanout_order=order,
        )
        result_value = {"status": result_status}
        if status == "deferred_manual":
            result_value["deferred_manual"] = stored.get("deferred_manual")
        expected_document = _m48_document_snapshot(
            database, workspace, case_id, chain, result_value,
            defer_manual_barrier=defer_manual_barrier,
        )
        if dict(stored) != expected_document:
            raise M2Error("M4.11 round aggregate document pointer changed")
        input_selected = _selection_json(
            database, workspace, case_id, chain["input_task_key"]
        )
        if input_selected is None:
            raise M2Error("M4.11 selected document input is missing")
        input_selection = {**input_selected[0], "task_key": chain["input_task_key"]}
        _m46_fetch_history(
            database, workspace, case_id, chain, input_selection
        )
        compare = None
        if status == "selected_compare":
            fetch = _m46_selected_fetch(
                database, workspace, case_id, chain, input_selection
            )
            if fetch is None:
                raise M2Error("M4.11 selected Fetch is missing")
            fetch_selection, fetch_result = fetch
            compare = _m45_selected_compare(
                database, workspace, case_id, chain, input_selection,
                fetch_selection, fetch_result,
            )
            if compare is None:
                raise M2Error("M4.11 selected Compare is missing")
            _m45_compare_history(
                database, workspace, case_id, chain, input_selection,
                fetch_selection, fetch_result,
            )
            comparisons = compare[1].get("feature_comparisons")
            if (
                not isinstance(comparisons, list)
                or [item["feature_id"] for item in comparisons]
                != list(chain["matched_feature_ids"])
            ):
                raise M2Error("M4.11 Compare Feature order is invalid")
            compare_pointer = _m411_pointer(
                database, workspace, case_id, stored["compare"],
                "selected Compare evidence",
            )
            if compare_pointer != {
                key: compare[0][key]
                for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
            }:
                raise M2Error("M4.11 selected Compare pointer changed")
            evidence.append(compare_pointer)
        states.append({
            "round_id": paper_round_id,
            "inputs": inputs,
            "compare": compare,
        })
    expected_counts = {
        "need_fulltext": len(documents),
        "selected_compare": sum(item["status"] == "selected_compare" for item in documents),
        "waiting_manual_pdf": sum(item["status"] == "waiting_manual_pdf" for item in documents),
        "failed": 0,
    }
    deferred_orders = [item["order"] for item in documents if item["status"] == "deferred_manual"]
    if defer_manual_barrier:
        expected_counts["deferred_manual"] = len(deferred_orders)
    if aggregate["counts"] != expected_counts:
        raise M2Error("M4.11 round aggregate counts changed")
    waiting_orders = [item["order"] for item in documents if item["status"] == "waiting_manual_pdf"]
    completed_orders = [item["order"] for item in documents if item["status"] == "selected_compare"]
    if aggregate.get("completed_orders") != completed_orders or aggregate.get("waiting_orders") != waiting_orders:
        raise M2Error("M4.11 round aggregate completion order changed")
    if defer_manual_barrier and aggregate.get("deferred_orders") != deferred_orders:
        raise M2Error("M4.12b1 deferred document order changed")
    expected_barrier = "closed" if defer_manual_barrier or not waiting_orders else "open"
    if aggregate.get("round_barrier") != expected_barrier:
        raise M2Error("M4.11 round aggregate barrier changed")
    expected_authority = (
        "validated_selected_compare_only"
        if defer_manual_barrier
        else "validated_selected_compare_for_all_need_fulltext"
        if expected_barrier == "closed"
        else "validated_selected_compare_or_manual_barrier_for_all_need_fulltext"
    )
    if aggregate.get("advancement_authority") != expected_authority:
        raise M2Error("M4.11 round aggregate authority changed")
    coverage = _m4_1_coverage_snapshot(case_id, states) if states else {
        "covered_feature_ids": [],
        "gap_feature_ids": list(feature_ids),
        "selected_compare_evidence": [],
        "status": "open",
    }
    return {
        "round_id": paper_round_id,
        "aggregate_selection": aggregate_selection,
        "aggregate": aggregate,
        "aggregate_pointer": _m411_pointer(
            database, workspace, case_id,
            {
                "task_key": aggregate_key,
                "attempt_id": aggregate_selection["attempt_id"],
                "artifact_path": aggregate_selection["artifact_path"],
                "artifact_sha256": aggregate_selection["artifact_sha256"],
            },
            "round aggregate",
        ),
        "paper_selection": paper_selection,
        "paper_result": paper_result,
        "pscreen_selection": pscreen_selection,
        "pscreen_result": pscreen_result,
        "inputs": inputs,
        "candidates": candidates,
        "feature_ids": feature_ids,
        "coverage": coverage,
        "selected_compare_evidence": evidence,
    }


def _m411_loop_snapshot(
    case_id: str,
    feature_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
    *,
    status: str,
    termination_reason: str,
    next_state: str | None,
) -> dict:
    covered = set()
    evidence = []
    round_values = []
    for item in rounds:
        coverage = item["coverage"]
        covered.update(coverage["covered_feature_ids"])
        evidence.extend(item["selected_compare_evidence"])
        round_values.append({
            "round_id": item["round_id"],
            "round_aggregate": item["aggregate_pointer"],
            "covered_feature_ids": list(coverage["covered_feature_ids"]),
            "gap_feature_ids": list(coverage["gap_feature_ids"]),
            "selected_compare_evidence": list(item["selected_compare_evidence"]),
            "round_barrier": item["aggregate"].get("round_barrier"),
        })
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    known_id_set = {_paper_safe_id(item).casefold() for item in known_paper_ids}
    known_doi_set = {
        normalized for item in known_dois
        if (normalized := _paper_doi(item)) is not None
    }
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": "barrier:paper-loop",
        "rounds": round_values,
        "covered_feature_ids": covered_ids,
        "gap_feature_ids": gap_ids,
        "selected_compare_evidence": evidence,
        "known_paper_ids_count": len(known_id_set),
        "known_paper_ids_sha256": _m411_ids_hash(known_paper_ids),
        "known_dois_count": len(known_doi_set),
        "known_dois_sha256": _m411_ids_hash(known_dois, doi=True),
        "round_count": len(round_values),
        "status": status,
        "termination_reason": termination_reason,
        "next_state": next_state,
        "advancement_authority": "validated_selected_compare_only",
    }


def _loop_selection_records(
    database: Path,
    workspace: Path,
    case_id: str,
    task_key: str,
    error_message: str,
) -> dict | None:
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT selection_seq, action, attempt_id, artifact_path,
                   artifact_sha256, actor
            FROM task_selections
            WHERE case_id = ? AND task_key = ?
            ORDER BY selection_seq
            """,
            (case_id, task_key),
        ).fetchall()
    if not rows:
        return None
    selections, values = [], []
    for expected_seq, row in enumerate(rows, 1):
        selection = dict(row)
        if (
            selection["selection_seq"] != expected_seq
            or selection["action"] != "select"
            or selection["actor"] != "coordinator"
            or not isinstance(selection["attempt_id"], str)
            or not isinstance(selection["artifact_path"], str)
            or not isinstance(selection["artifact_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", selection["artifact_sha256"]) is None
        ):
            raise M2Error(error_message)
        try:
            artifact = _registered_artifact(
                database, workspace, case_id,
                selection["artifact_path"], selection["artifact_sha256"],
            )
            value = json.loads(
                secure_path(workspace, selection["artifact_path"], must_exist=True)
                .read_text(encoding="utf-8")
            )
        except Exception as error:
            raise M2Error(error_message) from error
        if (
            artifact["task_key"] != task_key
            or artifact["attempt_id"] != selection["attempt_id"]
            or artifact["relative_path"] != selection["artifact_path"]
            or artifact["kind"] != "barrier_snapshot"
            or not isinstance(value, Mapping)
            or value.get("schema_version") != 1
            or value.get("case_id") != case_id
            or value.get("task_key") != task_key
        ):
            raise M2Error(error_message)
        selections.append(selection)
        values.append(dict(value))
    return {"selections": selections, "values": values}


def _m411_loop_selection_history(
    database: Path,
    workspace: Path,
    case_id: str,
) -> dict | None:
    records = _loop_selection_records(
        database, workspace, case_id, "barrier:paper-loop",
        "M4.11 paper-loop selection history integrity failure",
    )
    if records is None:
        return None
    states = []
    for value in records["values"]:
        status = value.get("status")
        reason = value.get("termination_reason")
        next_state = value.get("next_state")
        round_count = value.get("round_count")
        if (
            status == "open"
            and reason == "paper_round_002_pending"
            and next_state == "paper_round_002"
            and round_count == 1
        ):
            state = "pending"
        elif (
            isinstance(round_count, int)
            and not isinstance(round_count, bool)
            and isinstance(reason, str)
            and round_count in {1, 2}
            and (
                (
                    status == "closed"
                    and reason in {"coverage_confirmed", "no_relevant_candidates"}
                    and next_state is None
                )
                or (
                    status == "open"
                    and reason in {
                        "manual_scheduling_deferred_m4_12",
                        "paper_round_003_deferred_m4_12",
                    }
                    and next_state == reason
                )
            )
        ):
            state = "terminal"
        else:
            raise M2Error("M4.11 paper-loop selection history integrity failure")
        states.append(state)
    if tuple(states) not in {
        ("terminal",), ("pending",), ("pending", "terminal"),
    }:
        raise M2Error("M4.11 paper-loop selection history integrity failure")
    return {
        "states": tuple(states),
        "selection": records["selections"][-1],
        "value": records["values"][-1],
    }


def _m411_persist_loop(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    snapshot: dict,
    required_task_keys: Sequence[str],
) -> dict:
    history = _m411_loop_selection_history(database, workspace, case_id)
    current = None if history is None else (history["selection"], history["value"])
    if current is not None:
        previous = current[1]
        if previous == snapshot:
            return current[0]
        previous_count = previous.get("round_count")
        previous_rounds = previous.get("rounds")
        previous_covered = []
        previous_evidence = []
        previous_coherent = isinstance(previous_rounds, list)
        if previous_coherent:
            for round_value in previous_rounds:
                if not isinstance(round_value, Mapping):
                    previous_coherent = False
                    break
                covered = round_value.get("covered_feature_ids")
                gap = round_value.get("gap_feature_ids")
                evidence = round_value.get("selected_compare_evidence")
                if (
                    not isinstance(covered, list)
                    or not all(isinstance(value, str) for value in covered)
                    or not isinstance(gap, list)
                    or not all(isinstance(value, str) for value in gap)
                    or not isinstance(evidence, list)
                ):
                    previous_coherent = False
                    break
                previous_covered.extend(covered)
                previous_evidence.extend(evidence)
        previous_coherent = previous_coherent and bool(previous_rounds) and (
            previous.get("covered_feature_ids") == list(dict.fromkeys(previous_covered))
            and previous.get("selected_compare_evidence") == previous_evidence
            and previous.get("gap_feature_ids") == previous_rounds[-1].get("gap_feature_ids", [])
        )
        allowed_progression = (
            previous.get("status") == "open"
            and previous.get("next_state") == "paper_round_002"
            and history["states"] == ("pending",)
            and previous_coherent
            and isinstance(previous_count, int)
            and not isinstance(previous_count, bool)
            and snapshot.get("rounds", [])[:previous_count] == previous_rounds
            and snapshot.get("round_count") == previous_count + 1
        )
        if not allowed_progression:
            raise M2Error("M4.11 paper-loop barrier changed")
    return _persist_m4_1_snapshot(
        database, workspace, case_id, route, snapshot,
        list(dict.fromkeys(required_task_keys)),
    )


def _m411_known_candidates(
    database: Path,
    workspace: Path,
    case_id: str,
    caller_ids: Sequence[str],
    caller_dois: Sequence[str],
) -> tuple[list[str], list[str]]:
    historical = _paper_prior_candidates(
        database, workspace, case_id, "paper:paper_round_002"
    )
    ids = {
        _paper_safe_id(value).casefold()
        for value in [*caller_ids, *(item["paper_id"] for item in historical)]
    }
    dois = {
        normalized
        for value in [*caller_dois, *(item["doi"] for item in historical)]
        if (normalized := _paper_doi(value)) is not None
    }
    return sorted(ids, key=str.casefold), sorted(dois)


def _m411_return(
    case_id: str,
    loop_selection: Mapping[str, object],
    loop: Mapping[str, object],
    status: str,
) -> dict:
    return {
        "case_id": case_id,
        "status": status,
        "paper_loop_path": loop_selection["artifact_path"],
        "paper_loop_sha256": loop_selection["artifact_sha256"],
        "paper_loop": dict(loop),
        "covered_feature_ids": list(loop["covered_feature_ids"]),
        "gap_feature_ids": list(loop["gap_feature_ids"]),
        "round_count": loop["round_count"],
        "termination_reason": loop["termination_reason"],
        "next_state": loop["next_state"],
    }


def _m411_finish(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    feature_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
    known_ids: Sequence[str],
    known_dois: Sequence[str],
    *,
    status: str,
    reason: str,
    next_state: str | None,
    case_state: str,
    case_phase: str,
    result_status: str,
) -> dict:
    loop = _m411_loop_snapshot(
        case_id, feature_ids, rounds, known_ids, known_dois,
        status=status, termination_reason=reason, next_state=next_state,
    )
    required = [
        item["aggregate_pointer"]["task_key"] for item in rounds
    ] + [
        evidence["task_key"]
        for round_state in rounds
        for evidence in round_state["selected_compare_evidence"]
    ]
    selection = _m411_persist_loop(
        database, workspace, case_id, route, loop, required
    )
    _update_case(database, case_id, case_state, case_phase)
    return _m411_return(
        case_id, selection, loop, result_status
    )


def _run_m4_11(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    paper_agent: Callable[[dict], object] | None,
    pscreen_agent: Callable[[dict], object] | None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None,
    fetch_agent: Callable[[dict], object] | None,
    compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    public_doi_tools: Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> dict:
    if paper_round_id != "paper_round_001" or paper_search_goal != "novelty_search":
        raise M2Error("M4.11 requires paper_round_001 novelty_search input")
    if not callable(public_doi_tools.get("fetch_source")):
        raise M2Error("M4.11 requires the public_doi adapter")
    paper_selected = _selection_json(database, workspace, case_id, "paper:paper_round_001")
    pscreen_selected = _selection_json(database, workspace, case_id, "pscreen:paper_round_001")
    if paper_selected is None or pscreen_selected is None:
        _run_m4_4(
            database, workspace, case_id, profile, routes, capacities,
            paper_agent, pscreen_agent, paper_tools, runtime_candidates,
            paper_round_id="paper_round_001", paper_search_goal="novelty_search",
            known_paper_ids=known_paper_ids, known_dois=known_dois,
            gap_context=None,
        )
    if _selection_json(database, workspace, case_id, "paper-round:m4-10:paper_round_001") is None:
        _run_m4_8(
            database, workspace, case_id, profile, routes, capacities,
            fetch_agent, compare_agent, anna_tools, pdf_tools, runtime_candidates,
            paper_round_id="paper_round_001", public_doi_tools=public_doi_tools,
        )
    round_one = _m411_round_state(
        database, workspace, case_id, "paper_round_001"
    )
    feature_ids = round_one["feature_ids"]
    known_ids, known_dois_normalized = _m411_known_candidates(
        database, workspace, case_id, known_paper_ids, known_dois
    )
    if round_one["aggregate"]["round_barrier"] == "open":
        return _m411_finish(
            database, workspace, case_id, routes["coordinator"], feature_ids,
            [round_one], known_ids, known_dois_normalized,
            status="open", reason="manual_scheduling_deferred_m4_12",
            next_state="manual_scheduling_deferred_m4_12",
            case_state="waiting_user", case_phase="manual_paper_pdf",
            result_status="m4_11_manual_scheduling_deferred",
        )
    if not round_one["aggregate"]["documents"]:
        return _m411_finish(
            database, workspace, case_id, routes["coordinator"], feature_ids,
            [round_one], known_ids, known_dois_normalized,
            status="closed", reason="no_relevant_candidates", next_state=None,
            case_state="active", case_phase="m4_11_no_relevant_candidates",
            result_status="m4_11_no_relevant_candidates",
        )
    if not round_one["coverage"]["gap_feature_ids"]:
        return _m411_finish(
            database, workspace, case_id, routes["coordinator"], feature_ids,
            [round_one], known_ids, known_dois_normalized,
            status="closed", reason="coverage_confirmed", next_state=None,
            case_state="active", case_phase="m4_11_coverage_confirmed",
            result_status="m4_11_coverage_confirmed",
        )
    if not round_one["selected_compare_evidence"]:
        raise M2Error("M4.11 gap has no validated selected Compare evidence")

    loop_context = {
        "source_round_id": "paper_round_001",
        "selected_paper": _m4_4_pointer(round_one["paper_selection"], round_one["paper_result"]),
        "selected_pscreen": _m4_4_pointer(round_one["pscreen_selection"], round_one["pscreen_result"]),
        "selected_round_aggregate": round_one["aggregate_pointer"],
        "previous_a_result_files": list(round_one["selected_compare_evidence"]),
        "covered_feature_ids": list(round_one["coverage"]["covered_feature_ids"]),
        "gap_feature_ids": list(round_one["coverage"]["gap_feature_ids"]),
    }
    round_two_aggregate = _selection_json(
        database, workspace, case_id, "paper-round:m4-10:paper_round_002"
    )
    if round_two_aggregate is not None:
        round_two = _m411_round_state(
            database, workspace, case_id, "paper_round_002",
            known_paper_ids=known_ids,
            known_dois=known_dois_normalized,
        )
        if round_two["inputs"].get("paper_loop") != loop_context:
            raise M2Error("M4.11 round2 loop binding changed")
        if round_two["aggregate"]["round_barrier"] == "open":
            reason = "manual_scheduling_deferred_m4_12"
            next_state = "manual_scheduling_deferred_m4_12"
            status = "open"
            case_phase = "manual_paper_pdf"
            case_status_value = "waiting_user"
            result_status = "m4_11_manual_scheduling_deferred"
        elif not round_two["aggregate"]["documents"]:
            reason = "no_relevant_candidates"
            next_state = None
            status = "closed"
            case_phase = "m4_11_no_relevant_candidates"
            case_status_value = "active"
            result_status = "m4_11_no_relevant_candidates"
        else:
            covered_after_round_two = set(round_one["coverage"]["covered_feature_ids"])
            covered_after_round_two.update(round_two["coverage"]["covered_feature_ids"])
            remaining_gaps = [
                feature_id for feature_id in feature_ids
                if feature_id not in covered_after_round_two
            ]
            if not remaining_gaps:
                reason = "coverage_confirmed"
                next_state = None
                status = "closed"
                case_phase = "m4_11_coverage_confirmed"
                case_status_value = "active"
                result_status = "m4_11_coverage_confirmed"
            else:
                reason = "paper_round_003_deferred_m4_12"
                next_state = "paper_round_003_deferred_m4_12"
                status = "open"
                case_phase = "m4_11_round_002_closed_deferred"
                case_status_value = "active"
                result_status = "m4_11_round_003_deferred"
        loop_known_ids, loop_known_dois = _m411_known_candidates(
            database, workspace, case_id,
            [*known_ids, *(item["paper_id"] for item in round_two["candidates"])],
            [*known_dois_normalized, *(item["doi"] for item in round_two["candidates"] if item["doi"] is not None)],
        )
        return _m411_finish(
            database, workspace, case_id, routes["coordinator"], feature_ids,
            [round_one, round_two], loop_known_ids, loop_known_dois,
            status=status, reason=reason, next_state=next_state,
            case_state=case_status_value, case_phase=case_phase,
            result_status=result_status,
        )

    loop = _m411_loop_snapshot(
        case_id, feature_ids, [round_one], known_ids, known_dois_normalized,
        status="open", termination_reason="paper_round_002_pending",
        next_state="paper_round_002",
    )
    _m411_persist_loop(
        database, workspace, case_id, routes["coordinator"], loop,
        [round_one["aggregate_pointer"]["task_key"], *(
            item["task_key"] for item in round_one["selected_compare_evidence"]
        )],
    )
    paper_selection, paper_result, candidates = _paper_stage(
        database, workspace, case_id, profile, routes, capacities,
        paper_agent, paper_tools, runtime_candidates,
        paper_round_id="paper_round_002", paper_search_goal="novelty_search",
        known_paper_ids=known_ids, known_dois=known_dois_normalized,
        gap_context=None, paper_loop_context=loop_context,
    )
    paper_inputs = _paper_inputs(
        database, workspace, case_id, "paper_round_002", "novelty_search",
        known_ids, known_dois_normalized, None, loop_context,
    )
    pscreen_selection, pscreen_result = _pscreen_stage(
        database, workspace, case_id, profile, routes, capacities,
        pscreen_agent, runtime_candidates,
        paper_selection, paper_result, candidates,
        feature_ids, paper_inputs, paper_round_id="paper_round_002",
    )
    _run_m4_8(
        database, workspace, case_id, profile, routes, capacities,
        fetch_agent, compare_agent, anna_tools, pdf_tools, runtime_candidates,
        paper_round_id="paper_round_002", public_doi_tools=public_doi_tools,
    )
    return _run_m4_11(
        database, workspace, case_id, profile, routes, capacities,
        paper_agent, pscreen_agent, paper_tools, fetch_agent, compare_agent,
        anna_tools, pdf_tools, public_doi_tools, runtime_candidates,
        paper_round_id=paper_round_id, paper_search_goal=paper_search_goal,
        known_paper_ids=known_paper_ids, known_dois=known_dois,
    )


M412A_TASK_KEY = "barrier:paper-loop:m4-12a"
M412A_MANUAL_STATE = "manual_scheduling_deferred_m4_12b"
M412B1_TASK_KEY = "barrier:paper-loop:m4-12b1"
M412B1_MANUAL_TASK_KEY = "barrier:manual-paper-fulltext:m4-12b1"
M412B2_TASK_KEY = "barrier:manual-paper-fulltext:m4-12b2"
M412B1_NAMESPACE = "m4-12b1"
M412B2_MANUAL_MARKDOWN_MAX_BYTES = 16 * 1024 * 1024
M412B2_DECLINE_REASONS = {"user_declined", "manual_abandoned"}


def _m412a_order_hash(values: Sequence[str]) -> str:
    return hashlib.sha256(
        json.dumps(list(values), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _m412a_known_identities(rounds: Sequence[Mapping[str, object]]) -> dict:
    candidates = [
        candidate
        for round_state in rounds[:2]
        for candidate in round_state["candidates"]
    ]
    paper_ids = sorted({_paper_safe_id(item["paper_id"]).casefold() for item in candidates})
    dois = sorted({doi for item in candidates if (doi := _paper_doi(item.get("doi"))) is not None})
    titles = sorted({_paper_title_key(str(item["title"])) for item in candidates})
    return {
        "paper_ids": {"count": len(paper_ids), "sha256": _m411_ids_hash(paper_ids)},
        "dois": {"count": len(dois), "sha256": _m411_ids_hash(dois, doi=True)},
        "titles": {"count": len(titles), "sha256": _m412a_titles_hash(titles)},
    }


def _m412a_round_value(round_state: Mapping[str, object]) -> dict:
    return {
        "round_id": round_state["round_id"],
        "selected_paper": _m4_4_pointer(
            round_state["paper_selection"], round_state["paper_result"]
        ),
        "selected_pscreen": _m4_4_pointer(
            round_state["pscreen_selection"], round_state["pscreen_result"]
        ),
        "selected_round_aggregate": round_state["aggregate_pointer"],
        "selected_compare_evidence": list(round_state["selected_compare_evidence"]),
        "covered_feature_ids": list(round_state["coverage"]["covered_feature_ids"]),
        "gap_feature_ids": list(round_state["coverage"]["gap_feature_ids"]),
        "round_barrier": round_state["aggregate"].get("round_barrier"),
    }


def _m412a_loop_snapshot(
    case_id: str,
    feature_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
    adopted_m411_terminal: Mapping[str, object],
    *,
    phase: str,
    status: str,
    termination_reason: str,
    next_state: str | None,
    task_key: str = M412A_TASK_KEY,
    adopted_field: str = "adopted_m4_11_terminal",
    source_round_id: str = "paper_round_002",
    round_value_fn: Callable[[Mapping[str, object]], dict] | None = None,
) -> dict:
    value_fn = _m412a_round_value if round_value_fn is None else round_value_fn
    values = [value_fn(item) for item in rounds]
    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"]) for item in rounds
    )) if rounds else set()
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    first = rounds[0]
    input_contract = first["inputs"]["input_contract"]
    previous = [
        pointer
        for item in values[:2]
        for pointer in item["selected_compare_evidence"]
    ]
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": task_key,
        "phase": phase,
        "status": status,
        adopted_field: dict(adopted_m411_terminal),
        "selected_task_info": dict(input_contract["selected_task_info"]),
        "selected_feature": dict(input_contract["selected_feature"]),
        "source_round_id": source_round_id,
        "paper_search_goal": "novelty_search",
        "rounds": values,
        "previous_a_result_files": previous,
        "known_identities": _m412a_known_identities(rounds),
        "feature_order": {
            "count": len(feature_ids),
            "sha256": _m412a_order_hash(feature_ids),
        },
        "covered_feature_ids": covered_ids,
        "gap_feature_ids": gap_ids,
        "coverage_status": "complete" if not gap_ids else "incomplete",
        "round_count": len(values),
        "termination_reason": termination_reason,
        "next_state": next_state,
        "advancement_authority": "validated_selected_compare_only",
    }


def _m412a_terminal_rounds(
    database: Path,
    workspace: Path,
    case_id: str,
    snapshot: Mapping[str, object],
    validated_rounds: Sequence[Mapping[str, object]] | None,
) -> list[Mapping[str, object]]:
    if validated_rounds is None:
        old = _m412a_validate_old_m411(database, workspace, case_id, (), ())
        rounds = list(old["rounds"])
    else:
        rounds = list(validated_rounds)
    if snapshot.get("phase") in {"terminal", "waiting"} and len(rounds) == 2:
        try:
            rounds.append(_m411_round_state(
                database, workspace, case_id, "paper_round_003",
            ))
        except M2Error as error:
            raise M2Error("M4.12a terminal semantics invalid") from error
    return rounds


def _m412a_terminal_semantics(
    feature_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
) -> dict:
    if len(rounds) != 3 or any(
        item["feature_ids"] != list(feature_ids) for item in rounds
    ):
        raise M2Error("M4.12a terminal semantics invalid")
    if any(item["aggregate"]["round_barrier"] != "closed" for item in rounds[:2]):
        raise M2Error("M4.12a terminal semantics invalid")
    round_three_barrier = rounds[2]["aggregate"]["round_barrier"]
    if round_three_barrier not in {"open", "closed"}:
        raise M2Error("M4.12a terminal semantics invalid")
    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"]) for item in rounds
    ))
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    if round_three_barrier == "open":
        if not gap_ids:
            raise M2Error("M4.12a terminal semantics invalid")
        phase, status = "waiting", "open"
        reason = next_state = M412A_MANUAL_STATE
    elif gap_ids:
        phase, status = "terminal", "closed"
        reason, next_state = "max_rounds", M412A_MANUAL_STATE
    else:
        phase, status = "terminal", "closed"
        reason, next_state = "coverage_confirmed", None
    return {
        "phase": phase,
        "status": status,
        "termination_reason": reason,
        "next_state": next_state,
        "covered_feature_ids": covered_ids,
        "gap_feature_ids": gap_ids,
        "coverage_status": "complete" if not gap_ids else "incomplete",
        "round_count": 3,
        "rounds": [_m412a_round_value(item) for item in rounds],
    }


def _m412a_validate_terminal_semantics(
    database: Path,
    workspace: Path,
    case_id: str,
    snapshot: Mapping[str, object],
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
) -> dict | None:
    if snapshot.get("phase") not in {"terminal", "waiting"}:
        return None
    rounds = _m412a_terminal_rounds(
        database, workspace, case_id, snapshot, validated_rounds,
    )
    feature_ids = rounds[0]["feature_ids"] if rounds else []
    expected = _m412a_terminal_semantics(feature_ids, rounds)
    expected_feature_order = {
        "count": len(feature_ids),
        "sha256": _m412a_order_hash(feature_ids),
    }
    if (
        any(snapshot.get(key) != expected[key] for key in (
            "phase", "status", "termination_reason", "next_state",
            "covered_feature_ids", "gap_feature_ids", "coverage_status",
            "round_count", "rounds",
        ))
        or snapshot.get("feature_order") != expected_feature_order
    ):
        raise M2Error("M4.12a terminal semantics invalid")
    if expected["phase"] == "waiting":
        with closing(sqlite3.connect(database)) as connection:
            current_case = connection.execute(
                "SELECT status, phase FROM cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        case_waiting = current_case in {
            ("waiting_user", "manual_paper_pdf"),
            ("active", "m4_11_round_002_closed_deferred"),
        }
        if not case_waiting:
            raise M2Error("M4.12a terminal semantics invalid: case waiting state")
    return expected


def _m412a_loop_selection_history(
    database: Path,
    workspace: Path,
    case_id: str,
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
    task_key: str = M412A_TASK_KEY,
    variant: str = "m412a",
) -> dict | None:
    if variant not in {"m412a", "m412b1"}:
        raise M2Error("paper-loop selection history variant is invalid")
    b1 = variant == "m412b1"
    error_message = (
        "M4.12b1 paper-loop selection history integrity failure"
        if b1 else "M4.12a selection history integrity failure"
    )
    adopted_field = "adopted_source_terminal" if b1 else "adopted_m4_11_terminal"
    records = _loop_selection_records(
        database, workspace, case_id, task_key, error_message,
    )
    if records is None:
        return None
    fields = {
        "schema_version", "case_id", "task_key", "phase", "status",
        adopted_field, "selected_task_info", "selected_feature",
        "source_round_id", "paper_search_goal", "rounds",
        "previous_a_result_files", "known_identities", "feature_order",
        "covered_feature_ids", "gap_feature_ids",
        "coverage_status", "round_count", "termination_reason", "next_state",
        "advancement_authority",
    }
    values = records["values"]
    if any(not isinstance(value, Mapping) or set(value) != fields for value in values):
        raise M2Error(error_message)
    adopted = values[0]
    adopted_valid = (
        len(values) <= 2
        and adopted["phase"] == "adopted"
        and adopted["status"] == "open"
        and (
            (
                not b1
                and adopted["round_count"] == 2
                and adopted["termination_reason"] == "paper_round_003_pending"
                and adopted["next_state"] == "paper_round_003"
            )
            or (
                b1
                and adopted["round_count"] in {1, 2, 3}
                and adopted["termination_reason"] == "automatic_rounds_pending"
                and adopted["next_state"] in {
                    "paper_round_002", "paper_round_003", "automatic_path_terminal",
                }
            )
        )
    )
    if not adopted_valid:
        raise M2Error(error_message)
    if len(values) == 2:
        final = values[1]
        if b1:
            valid = (
                final["phase"] == "terminal"
                and final["status"] == "closed"
                and final["round_count"] in {1, 2, 3}
                and final["termination_reason"] in {
                    "coverage_confirmed", "max_rounds", "no_relevant_candidates",
                }
            )
        else:
            waiting = (
                final["phase"] == "waiting"
                and final["status"] == "open"
                and final["termination_reason"] == M412A_MANUAL_STATE
                and final["next_state"] == M412A_MANUAL_STATE
            )
            terminal = (
                final["phase"] == "terminal"
                and final["status"] == "closed"
                and final["round_count"] == 3
                and (
                    final["termination_reason"] == "coverage_confirmed"
                    and final["next_state"] is None
                    or final["termination_reason"] == "max_rounds"
                    and final["next_state"] == M412A_MANUAL_STATE
                )
            )
            valid = waiting or terminal
        if not valid:
            raise M2Error(error_message)
        if not b1:
            _m412a_validate_terminal_semantics(
                database, workspace, case_id, final,
                validated_rounds=validated_rounds,
            )
    return {
        "selection": records["selections"][-1],
        "value": values[-1],
        "values": values,
    }


def _m412a_persist_loop(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    snapshot: dict,
    required_task_keys: Sequence[str],
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
    task_key: str = M412A_TASK_KEY,
    variant: str = "m412a",
) -> dict:
    if variant == "m412a":
        _m412a_validate_terminal_semantics(
            database, workspace, case_id, snapshot,
            validated_rounds=validated_rounds,
        )
    history = _m412a_loop_selection_history(
        database, workspace, case_id, validated_rounds=validated_rounds,
        task_key=task_key, variant=variant,
    )
    if history is not None:
        previous = history["value"]
        current = history["selection"]
        if previous == snapshot:
            return current
        if variant == "m412b1":
            valid_progression = (
                previous["phase"] == "adopted"
                and snapshot["phase"] == "terminal"
                and snapshot["adopted_source_terminal"] == previous["adopted_source_terminal"]
                and snapshot["rounds"][:previous["round_count"]] == previous["rounds"]
                and snapshot["round_count"] >= previous["round_count"]
            )
            error_message = "M4.12b1 paper-loop barrier changed or rolled back"
        else:
            valid_progression = (
                previous["phase"] == "adopted"
                and snapshot["phase"] in {"terminal", "waiting"}
                and snapshot["adopted_m4_11_terminal"] == previous["adopted_m4_11_terminal"]
                and snapshot["rounds"][:2] == previous["rounds"]
                and snapshot["previous_a_result_files"] == previous["previous_a_result_files"]
            )
            error_message = "M4.12a barrier changed or rolled back"
        if not valid_progression:
            raise M2Error(error_message)
    return _persist_m4_1_snapshot(
        database, workspace, case_id, route, snapshot,
        list(dict.fromkeys(required_task_keys)),
    )


def _m412a_known_inputs(
    caller_ids: Sequence[str],
    caller_dois: Sequence[str],
    candidates: Sequence[Mapping[str, object]],
) -> tuple[list[str], list[str]]:
    ids = {
        _paper_safe_id(value).casefold()
        for value in [*caller_ids, *(item["paper_id"] for item in candidates)]
    }
    dois = {
        normalized
        for value in [*caller_dois, *(item.get("doi") for item in candidates)]
        if (normalized := _paper_doi(value)) is not None
    }
    return sorted(ids), sorted(dois)


def _m412a_paper_loop_context(
    rounds: Sequence[Mapping[str, object]],
    known_title_keys: Sequence[str],
    *,
    round_value_fn: Callable[[Mapping[str, object]], dict] = _m412a_round_value,
    aggregate_namespace: str | None = None,
) -> dict:
    values = [round_value_fn(item) for item in rounds]
    if len(values) == 1:
        value = values[0]
        context = {
            "source_round_id": "paper_round_001",
            "selected_paper": value["selected_paper"],
            "selected_pscreen": value["selected_pscreen"],
            "selected_round_aggregate": value["selected_round_aggregate"],
            "previous_a_result_files": list(value["selected_compare_evidence"]),
            "covered_feature_ids": list(value["covered_feature_ids"]),
            "gap_feature_ids": list(value["gap_feature_ids"]),
        }
        if aggregate_namespace is not None:
            context["aggregate_namespace"] = aggregate_namespace
        return context
    selected_rounds = [
        {
            key: value[key]
            for key in (
                "round_id", "selected_paper", "selected_pscreen",
                "selected_round_aggregate", "selected_compare_evidence",
                "covered_feature_ids", "gap_feature_ids", "round_barrier",
            )
        }
        for value in values
    ]
    context = {
        "source_round_id": "paper_round_002",
        "selected_rounds": selected_rounds,
        "previous_a_result_files": [
            pointer
            for item in selected_rounds
            for pointer in item["selected_compare_evidence"]
        ],
        "covered_feature_ids": list(selected_rounds[-1]["covered_feature_ids"]),
        "gap_feature_ids": list(selected_rounds[-1]["gap_feature_ids"]),
        "known_titles": {
            "count": len(set(known_title_keys)),
            "sha256": _m412a_titles_hash(known_title_keys),
        },
    }
    if aggregate_namespace is not None:
        context["aggregate_namespace"] = aggregate_namespace
    return context


def _m412a_validate_old_m411(
    database: Path,
    workspace: Path,
    case_id: str,
    caller_ids: Sequence[str],
    caller_dois: Sequence[str],
) -> dict:
    history = _m411_loop_selection_history(database, workspace, case_id)
    if history is None:
        raise M2Error("M4.12a requires a selected M4.11 terminal")
    value = history["value"]
    if history["states"] not in {("terminal",), ("pending", "terminal")}:
        raise M2Error("M4.12a requires a terminal M4.11 barrier")
    old_round_values = value.get("rounds")
    if not isinstance(old_round_values, list) or not old_round_values:
        raise M2Error("M4.12a M4.11 terminal rounds are missing")
    round_one = _m411_round_state(database, workspace, case_id, "paper_round_001")
    rounds = [round_one]
    if len(old_round_values) == 2:
        round_one_ids, round_one_dois = _m412a_known_inputs(
            caller_ids, caller_dois, round_one["candidates"]
        )
        rounds.append(_m411_round_state(
            database, workspace, case_id, "paper_round_002",
            known_paper_ids=round_one_ids, known_dois=round_one_dois,
        ))
    elif len(old_round_values) != 1:
        raise M2Error("M4.12a M4.11 terminal round count is invalid")
    feature_ids = rounds[0]["feature_ids"]
    known_ids, known_dois = _m412a_known_inputs(
        caller_ids, caller_dois,
        [candidate for round_state in rounds for candidate in round_state["candidates"]],
    )
    expected = _m411_loop_snapshot(
        case_id, feature_ids, rounds, known_ids, known_dois,
        status=value["status"], termination_reason=value["termination_reason"],
        next_state=value["next_state"],
    )
    if value != expected:
        raise M2Error("M4.12a adopted M4.11 terminal changed")
    old_pointer = _m411_pointer(
        database, workspace, case_id,
        {
            "task_key": "barrier:paper-loop",
            **{
                key: history["selection"][key]
                for key in ("attempt_id", "artifact_path", "artifact_sha256")
            },
        },
        "adopted_m4_11_terminal",
    )
    return {
        "history": history,
        "loop": value,
        "rounds": rounds,
        "feature_ids": feature_ids,
        "known_ids": known_ids,
        "known_dois": known_dois,
        "known_title_keys": sorted({
            _paper_title_key(str(candidate["title"]))
            for round_state in rounds
            for candidate in round_state["candidates"]
        }),
        "pointer": old_pointer,
    }


def _m412a_return(
    case_id: str,
    selection: Mapping[str, object] | None,
    loop: Mapping[str, object],
    status: str,
    barrier_selection: Mapping[str, object] | None = None,
) -> dict:
    return {
        "case_id": case_id,
        "status": status,
        **({
            "paper_loop_path": selection["artifact_path"],
            "paper_loop_sha256": selection["artifact_sha256"],
        } if selection is not None else {}),
        "paper_loop": dict(loop),
        "covered_feature_ids": list(loop["covered_feature_ids"]),
        "gap_feature_ids": list(loop["gap_feature_ids"]),
        "coverage_status": loop["coverage_status"],
        "round_count": loop["round_count"],
        "termination_reason": loop["termination_reason"],
        "next_state": loop["next_state"],
        **({
            "manual_barrier_path": barrier_selection["artifact_path"],
            "manual_barrier_sha256": barrier_selection["artifact_sha256"],
        } if barrier_selection is not None else {}),
    }


def _run_m4_12a(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    paper_agent: Callable[[dict], object] | None,
    pscreen_agent: Callable[[dict], object] | None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None,
    fetch_agent: Callable[[dict], object] | None,
    compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    public_doi_tools: Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> dict:
    if paper_round_id != "paper_round_001" or paper_search_goal != "novelty_search":
        raise M2Error("M4.12a requires paper_round_001 novelty_search input")
    if not callable(public_doi_tools.get("fetch_source")):
        raise M2Error("M4.12a requires the public_doi adapter")

    old = _m412a_validate_old_m411(
        database, workspace, case_id, known_paper_ids, known_dois,
    )
    old_loop = old["loop"]
    if old_loop["status"] == "closed":
        return _m412a_return(case_id, None, {
            **old_loop,
            "coverage_status": "complete" if not old_loop["gap_feature_ids"] else "incomplete",
        }, "m4_12a_not_needed")
    if old_loop["termination_reason"] != "paper_round_003_deferred_m4_12":
        return _m412a_return(
            case_id, None,
            {
                **old_loop,
                "coverage_status": "incomplete",
                "next_state": M412A_MANUAL_STATE,
            },
            "m4_12a_manual_scheduling_deferred",
        )
    if (
        old_loop["round_count"] != 2
        or not old_loop["gap_feature_ids"]
        or any(item["aggregate"]["round_barrier"] != "closed" for item in old["rounds"])
    ):
        raise M2Error("M4.12a M4.11 adoption eligibility is invalid")

    feature_ids = old["feature_ids"]
    loop_context = _m412a_paper_loop_context(
        old["rounds"], old["known_title_keys"],
    )
    adopted = _m412a_loop_snapshot(
        case_id, feature_ids, old["rounds"], old["pointer"],
        phase="adopted", status="open",
        termination_reason="paper_round_003_pending", next_state="paper_round_003",
    )
    history = _m412a_loop_selection_history(
        database, workspace, case_id, validated_rounds=old["rounds"],
    )
    if history is None:
        adoption_selection = _m412a_persist_loop(
            database, workspace, case_id, routes["coordinator"], adopted,
            ["task-info", "feature", "barrier:paper-loop"],
            validated_rounds=old["rounds"],
        )
        history = _m412a_loop_selection_history(
            database, workspace, case_id, validated_rounds=old["rounds"],
        )
    else:
        adoption_selection = history["selection"]
        if history["value"] != adopted and history["value"]["phase"] == "adopted":
            raise M2Error("M4.12a adoption snapshot changed")
    if history is None:
        raise M2Error("M4.12a adoption selection is missing")
    if history["value"]["phase"] != "adopted":
        # A terminal/waiting barrier is validated below without replaying round3.
        round_three = _m411_round_state(
            database, workspace, case_id, "paper_round_003",
        )
        all_rounds = [*old["rounds"], round_three]
        expected = _m412a_validate_terminal_semantics(
            database, workspace, case_id, history["value"],
            validated_rounds=all_rounds,
        )
        final = _m412a_loop_snapshot(
            case_id, feature_ids, all_rounds, old["pointer"],
            phase=expected["phase"], status=expected["status"],
            termination_reason=expected["termination_reason"],
            next_state=expected["next_state"],
        )
        _m412a_validate_terminal_semantics(
            database, workspace, case_id, final,
            validated_rounds=all_rounds,
        )
        if final != history["value"]:
            raise M2Error("M4.12a terminal barrier changed")
        if expected["phase"] == "waiting":
            _update_case(database, case_id, "waiting_user", "manual_paper_pdf")
            result_status = "m4_12a_manual_scheduling_deferred"
        else:
            reason = expected["termination_reason"]
            _update_case(database, case_id, "active", f"m4_12a_{reason}")
            result_status = f"m4_12a_{reason}"
        return _m412a_return(
            case_id, history["selection"], history["value"], result_status,
        )

    round_three_aggregate = _selection_json(
        database, workspace, case_id, "paper-round:m4-10:paper_round_003",
    )
    if round_three_aggregate is None:
        paper_selection, paper_result, candidates = _paper_stage(
            database, workspace, case_id, profile, routes, capacities,
            paper_agent, paper_tools, runtime_candidates,
            paper_round_id="paper_round_003", paper_search_goal="novelty_search",
            known_paper_ids=old["known_ids"], known_dois=old["known_dois"],
            gap_context=None, paper_loop_context=loop_context,
            known_title_keys=old["known_title_keys"],
        )
        paper_inputs = _paper_inputs(
            database, workspace, case_id, "paper_round_003", "novelty_search",
            old["known_ids"], old["known_dois"], None, loop_context,
            known_title_keys=old["known_title_keys"],
        )
        _pscreen_stage(
            database, workspace, case_id, profile, routes, capacities,
            pscreen_agent, runtime_candidates,
            paper_selection, paper_result, candidates, feature_ids, paper_inputs,
            paper_round_id="paper_round_003",
        )
        _run_m4_8(
            database, workspace, case_id, profile, routes, capacities,
            fetch_agent, compare_agent, anna_tools, pdf_tools, runtime_candidates,
            paper_round_id="paper_round_003", public_doi_tools=public_doi_tools,
        )
    round_three = _m411_round_state(
        database, workspace, case_id, "paper_round_003",
    )
    if round_three["aggregate"]["round_barrier"] == "open":
        waiting = _m412a_loop_snapshot(
            case_id, feature_ids, [*old["rounds"], round_three], old["pointer"],
            phase="waiting", status="open",
            termination_reason=M412A_MANUAL_STATE, next_state=M412A_MANUAL_STATE,
        )
        selection = _m412a_persist_loop(
            database, workspace, case_id, routes["coordinator"], waiting,
            ["paper-round:m4-10:paper_round_003"],
            validated_rounds=[*old["rounds"], round_three],
        )
        _update_case(database, case_id, "waiting_user", "manual_paper_pdf")
        return _m412a_return(
            case_id, selection, waiting, "m4_12a_manual_scheduling_deferred",
        )

    all_rounds = [*old["rounds"], round_three]
    gaps = _m412a_loop_snapshot(
        case_id, feature_ids, all_rounds, old["pointer"],
        phase="terminal", status="closed", termination_reason="max_rounds",
        next_state=M412A_MANUAL_STATE,
    )["gap_feature_ids"]
    if not gaps:
        reason, next_state, case_phase = "coverage_confirmed", None, "m4_12a_coverage_confirmed"
        result_status = "m4_12a_coverage_confirmed"
    else:
        reason = "max_rounds"
        next_state, case_phase = M412A_MANUAL_STATE, "m4_12a_max_rounds"
        result_status = "m4_12a_max_rounds"
    terminal = _m412a_loop_snapshot(
        case_id, feature_ids, all_rounds, old["pointer"],
        phase="terminal", status="closed", termination_reason=reason,
        next_state=next_state,
    )
    selection = _m412a_persist_loop(
        database, workspace, case_id, routes["coordinator"], terminal,
        ["paper-round:m4-10:paper_round_003"],
        validated_rounds=all_rounds,
    )
    _update_case(database, case_id, "active", case_phase)
    return _m412a_return(case_id, selection, terminal, result_status)


def _m412b1_round_value(round_state: Mapping[str, object]) -> dict:
    value = _m412a_round_value(round_state)
    value["round_barrier"] = "closed"
    return value


def _m412b1_deferred_values(
    database: Path,
    workspace: Path,
    case_id: str,
    round_state: Mapping[str, object],
) -> list[dict]:
    deferred = []
    need = round_state["pscreen_result"]["need_fulltext"]
    documents = round_state["aggregate"]["documents"]
    if len(need) != len(documents):
        raise M2Error("M4.12b1 deferred document count changed")
    for order, (item, document) in enumerate(zip(need, documents)):
        if document["status"] not in {"waiting_manual_pdf", "deferred_manual"}:
            continue
        chain = _m45_selected_chain(
            database, workspace, case_id, round_state["round_id"],
            external_doc_id=item.get("external_doc_id"), fanout_order=order,
        )
        selected_h = _m4_4_pointer(
            round_state["pscreen_selection"], round_state["pscreen_result"]
        )
        pointer_keys = ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
        if document["status"] == "deferred_manual":
            source = document.get("deferred_manual")
            if not isinstance(source, Mapping):
                raise M2Error("M4.12b1 deferred candidate pointer is missing")
            fetch = source.get("fetch")
            receipt = source.get("receipt")
            candidate = source.get("candidate")
            barrier = source.get("barrier")
            manual_barrier = None
        else:
            fetch = document.get("fetch")
            candidate = document.get("candidate")
            barrier = document.get("barrier")
            manual_barrier = document.get("manual_barrier")
            _m411_pointer(database, workspace, case_id, fetch, "historical Fetch")
            try:
                fetch_value = json.loads(
                    secure_path(workspace, fetch["artifact_path"], must_exist=True)
                    .read_text(encoding="utf-8")
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise M2Error("M4.12b1 historical Fetch receipt is unreadable") from error
            receipt = None
            if (
                isinstance(fetch_value.get("receipt_path"), str)
                and isinstance(fetch_value.get("receipt_sha256"), str)
            ):
                receipt = {
                    "task_key": _m45_fetch_task_key(chain),
                    "attempt_id": fetch["attempt_id"],
                    "artifact_path": fetch_value["receipt_path"],
                    "artifact_sha256": fetch_value["receipt_sha256"],
                }
        for name, pointer in (
            ("fetch", fetch), ("candidate", candidate), ("barrier", barrier),
        ):
            _m411_pointer(database, workspace, case_id, pointer, f"deferred {name}")
        if receipt is not None:
            _m411_pointer(database, workspace, case_id, receipt, "deferred receipt")
        if manual_barrier is not None:
            _m411_pointer(
                database, workspace, case_id, manual_barrier, "historical manual barrier"
            )
        features = item.get("matched_feature_ids")
        if not isinstance(features, list) or len(features) != len(set(features)):
            raise M2Error("M4.12b1 deferred feature mapping is invalid")
        deferred.append({
            "order": order,
            "external_doc_id": chain["external_doc_id"],
            "selected_h": selected_h,
            "fetch": {key: fetch[key] for key in pointer_keys},
            "receipt": None if receipt is None else {
                key: receipt[key] for key in pointer_keys
            },
        })
    return deferred


def _m412b1_source(
    database: Path,
    workspace: Path,
    case_id: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> dict:
    m412a_history = _m412a_loop_selection_history(database, workspace, case_id)
    if m412a_history is not None and m412a_history["value"]["phase"] in {
        "terminal", "waiting",
    }:
        old = _m412a_validate_old_m411(
            database, workspace, case_id, known_paper_ids, known_dois,
        )
        rounds = list(old["rounds"])
        if m412a_history["value"]["round_count"] == 3:
            rounds.append(_m411_round_state(
                database, workspace, case_id, "paper_round_003",
            ))
        expected = _m412a_validate_terminal_semantics(
            database, workspace, case_id, m412a_history["value"],
            validated_rounds=rounds,
        )
        if expected is None:
            raise M2Error("M4.12b1 M4.12a source terminal is invalid")
        source_selection = m412a_history["selection"]
        source_pointer = _m411_pointer(
            database, workspace, case_id,
            {"task_key": M412A_TASK_KEY, **{
                key: source_selection[key]
                for key in ("attempt_id", "artifact_path", "artifact_sha256")
            }},
            "adopted M4.12a terminal",
        )
        return {
            **old, "rounds": rounds, "source_pointer": source_pointer,
            "input_known_ids": list(known_paper_ids),
            "input_known_dois": list(known_dois),
        }
    old = _m412a_validate_old_m411(
        database, workspace, case_id, known_paper_ids, known_dois,
    )
    source_selection = old["history"]["selection"]
    source_pointer = _m411_pointer(
        database, workspace, case_id,
        {"task_key": "barrier:paper-loop", **{
            key: source_selection[key]
            for key in ("attempt_id", "artifact_path", "artifact_sha256")
        }},
        "adopted M4.11 terminal",
    )
    return {
        **old, "source_pointer": source_pointer,
        "input_known_ids": list(known_paper_ids),
        "input_known_dois": list(known_dois),
    }


def _m412b1_loop_snapshot(
    case_id: str,
    feature_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
    source_pointer: Mapping[str, object],
    *,
    phase: str,
    status: str,
    termination_reason: str,
    next_state: str | None,
) -> dict:
    return _m412a_loop_snapshot(
        case_id, feature_ids, rounds, source_pointer,
        phase=phase, status=status, termination_reason=termination_reason,
        next_state=next_state, task_key=M412B1_TASK_KEY,
        adopted_field="adopted_source_terminal", source_round_id="paper_round_001",
        round_value_fn=_m412b1_round_value,
    )


def _m412b1_rounds_for_snapshot(
    database: Path,
    workspace: Path,
    case_id: str,
    snapshot: Mapping[str, object],
    input_known_paper_ids: Sequence[str],
    input_known_dois: Sequence[str],
) -> list[dict]:
    values = snapshot.get("rounds")
    if not isinstance(values, list) or not values:
        raise M2Error("M4.12b1 paper-loop terminal rounds are invalid")
    return _m412b1_load_rounds(
        database, workspace, case_id, values,
        input_known_paper_ids, input_known_dois,
    )


def _m412b1_validate_loop_semantics(
    database: Path,
    workspace: Path,
    case_id: str,
    snapshot: Mapping[str, object],
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
    input_known_paper_ids: Sequence[str],
    input_known_dois: Sequence[str],
) -> dict:
    values = snapshot.get("rounds")
    if not isinstance(values, list) or not values:
        raise M2Error("M4.12b1 paper-loop terminal semantics invalid")
    rounds = (
        list(validated_rounds)
        if validated_rounds is not None and len(validated_rounds) == len(values)
        else _m412b1_rounds_for_snapshot(
            database, workspace, case_id, snapshot,
            input_known_paper_ids, input_known_dois,
        )
    )
    if len(rounds) != len(values) or len(rounds) not in {1, 2, 3}:
        raise M2Error("M4.12b1 paper-loop terminal semantics invalid")
    feature_ids = list(rounds[0]["feature_ids"])
    if any(item["feature_ids"] != feature_ids for item in rounds):
        raise M2Error("M4.12b1 paper-loop terminal semantics invalid")
    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"]) for item in rounds
    ))
    covered_ids = [feature_id for feature_id in feature_ids if feature_id in covered]
    gap_ids = [feature_id for feature_id in feature_ids if feature_id not in covered]
    phase = snapshot.get("phase")
    status = snapshot.get("status")
    if phase == "adopted":
        if len(rounds) < 3:
            reason, next_state = "automatic_rounds_pending", f"paper_round_{len(rounds) + 1:03d}"
        else:
            reason, next_state = "automatic_rounds_pending", "automatic_path_terminal"
    elif phase == "terminal":
        last = rounds[-1]
        if not gap_ids:
            reason, next_state = "coverage_confirmed", None
        elif len(rounds) == 3:
            reason, next_state = "max_rounds", "manual_paper_fulltext"
        elif not last["selected_compare_evidence"] or not last["aggregate"]["documents"]:
            reason, next_state = "no_relevant_candidates", "manual_paper_fulltext"
        else:
            raise M2Error("M4.12b1 paper-loop terminal eligibility changed")
    else:
        raise M2Error("M4.12b1 paper-loop terminal semantics invalid")
    expected = _m412b1_loop_snapshot(
        case_id, feature_ids, rounds, snapshot["adopted_source_terminal"],
        phase=phase, status="open" if phase == "adopted" else "closed",
        termination_reason=reason, next_state=next_state,
    )
    if snapshot != expected:
        raise M2Error("M4.12b1 paper-loop terminal semantics invalid")
    return expected


def _m412b1_loop_selection_history(
    database: Path,
    workspace: Path,
    case_id: str,
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
    input_known_paper_ids: Sequence[str],
    input_known_dois: Sequence[str],
) -> dict | None:
    history = _m412a_loop_selection_history(
        database, workspace, case_id,
        validated_rounds=validated_rounds,
        task_key=M412B1_TASK_KEY, variant="m412b1",
    )
    if history is not None:
        for value in history["values"]:
            _m412b1_validate_loop_semantics(
                database, workspace, case_id, value,
                validated_rounds=(
                    validated_rounds
                    if validated_rounds is not None
                    and len(validated_rounds) == len(value["rounds"])
                    else None
                ),
                input_known_paper_ids=input_known_paper_ids,
                input_known_dois=input_known_dois,
            )
    return history


def _m412b1_persist_loop(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    snapshot: dict,
    required_task_keys: Sequence[str],
    *,
    validated_rounds: Sequence[Mapping[str, object]] | None = None,
    input_known_paper_ids: Sequence[str],
    input_known_dois: Sequence[str],
) -> dict:
    _m412b1_validate_loop_semantics(
        database, workspace, case_id, snapshot,
        validated_rounds=validated_rounds,
        input_known_paper_ids=input_known_paper_ids,
        input_known_dois=input_known_dois,
    )
    return _m412a_persist_loop(
        database, workspace, case_id, route, snapshot, required_task_keys,
        task_key=M412B1_TASK_KEY, variant="m412b1",
        validated_rounds=validated_rounds,
    )


def _m412b1_load_rounds(
    database: Path,
    workspace: Path,
    case_id: str,
    round_values: Sequence[Mapping[str, object]],
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> list[dict]:
    rounds = []
    known_ids = list(known_paper_ids)
    known_doi_values = list(known_dois)
    for value in round_values:
        if not isinstance(value, Mapping):
            raise M2Error("M4.12b1 paper-loop terminal rounds are invalid")
        aggregate = value.get("selected_round_aggregate")
        if not isinstance(aggregate, Mapping):
            raise M2Error("M4.12b1 selected round aggregate is missing")
        task_key = aggregate.get("task_key")
        if not isinstance(task_key, str):
            raise M2Error("M4.12b1 selected round aggregate task is invalid")
        defer = task_key.startswith("paper-round:m4-12b1:")
        state = _m411_round_state(
            database, workspace, case_id, value.get("round_id"),
            known_paper_ids=known_ids,
            known_dois=known_doi_values,
            aggregate_namespace=M412B1_NAMESPACE if defer else "m4-10",
            defer_manual_barrier=defer,
        )
        if _m412b1_round_value(state) != dict(value):
            raise M2Error("M4.12b1 selected round pointer changed")
        rounds.append(state)
        known_ids, known_doi_values = _m412a_known_inputs(
            known_ids, known_doi_values, state["candidates"],
        )
    return rounds


def _m412b1_collect_manual_candidates(
    database: Path,
    workspace: Path,
    case_id: str,
    feature_ids: Sequence[str],
    gap_ids: Sequence[str],
    rounds: Sequence[Mapping[str, object]],
) -> list[dict]:
    compare_by_external: dict[str, list[dict]] = {}
    candidates = []
    seen = set()
    for round_state in rounds:
        for item, document in zip(
            round_state["pscreen_result"]["need_fulltext"],
            round_state["aggregate"]["documents"],
        ):
            if document["status"] != "selected_compare":
                continue
            compare = document.get("compare")
            if compare is not None:
                external = _paper_safe_id(item["external_doc_id"])
                compare_by_external.setdefault(external, []).append(
                    _m411_pointer(
                        database, workspace, case_id, compare,
                        "existing Compare pointer",
                    )
                )
    for round_state in rounds:
        need = round_state["pscreen_result"]["need_fulltext"]
        documents = round_state["aggregate"]["documents"]
        deferred = {
            item["order"]: item
            for item in _m412b1_deferred_values(
                database, workspace, case_id, round_state,
            )
        }
        for order, (item, document) in enumerate(zip(need, documents)):
            external = _paper_safe_id(item["external_doc_id"])
            if document["status"] == "selected_compare":
                continue
            if document["status"] not in {"waiting_manual_pdf", "deferred_manual"}:
                raise M2Error("M4.12b1 manual candidate status is invalid")
            matched = item.get("matched_feature_ids")
            if not isinstance(matched, list):
                raise M2Error("M4.12b1 manual candidate features are invalid")
            relevant = [feature for feature in feature_ids if feature in matched and feature in gap_ids]
            if not relevant or external in seen:
                continue
            deferred_item = deferred.get(order)
            if deferred_item is None:
                raise M2Error("M4.12b1 manual candidate binding is missing")
            seen.add(external)
            candidates.append({
                "external_doc_id": external,
                "selected_h": dict(deferred_item["selected_h"]),
                "fetch_receipt": {
                    "result": dict(deferred_item["fetch"]),
                    "receipt": None if deferred_item["receipt"] is None else dict(deferred_item["receipt"]),
                },
                "existing_compare": list(compare_by_external.get(external, ())),
                "gap_feature_ids": {
                    "count": len(relevant),
                    "sha256": _m412a_order_hash(relevant),
                },
            })
    return candidates


def _m412b1_barrier_snapshot(
    case_id: str,
    feature_ids: Sequence[str],
    gap_ids: Sequence[str],
    candidates: Sequence[Mapping[str, object]],
) -> dict:
    external_ids = [item["external_doc_id"] for item in candidates]
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": M412B1_MANUAL_TASK_KEY,
        "status": "open",
        "waiting_input_type": "manual_paper_pdf",
        "selected": [dict(item) for item in candidates],
        "gap_feature_ids": {
            "count": len(gap_ids),
            "sha256": _m412a_order_hash(gap_ids),
        },
        "candidate_count": len(candidates),
        "candidate_order_sha256": _m412a_order_hash(external_ids),
        "feature_order": {
            "count": len(feature_ids),
            "sha256": _m412a_order_hash(feature_ids),
        },
        "advancement_authority": "validated_selected_compare_only",
    }


def _m412b1_validate_barrier(
    database: Path,
    workspace: Path,
    case_id: str,
    value: Mapping[str, object],
) -> None:
    fields = {
        "schema_version", "case_id", "task_key", "status", "waiting_input_type",
        "selected", "gap_feature_ids", "candidate_count", "candidate_order_sha256",
        "feature_order", "advancement_authority",
    }
    if set(value) != fields or value.get("schema_version") != 1:
        raise M2Error("M4.12b1 consolidated manual barrier is invalid")
    if (
        value.get("case_id") != case_id
        or value.get("task_key") != M412B1_MANUAL_TASK_KEY
        or value.get("status") != "open"
        or value.get("waiting_input_type") != "manual_paper_pdf"
        or value.get("advancement_authority") != "validated_selected_compare_only"
    ):
        raise M2Error("M4.12b1 consolidated manual barrier is invalid")
    selected = value.get("selected")
    if not isinstance(selected, list):
        raise M2Error("M4.12b1 consolidated candidate list is invalid")
    external_ids = []
    for item in selected:
        item_fields = {
            "external_doc_id", "selected_h", "fetch_receipt",
            "existing_compare", "gap_feature_ids",
        }
        if not isinstance(item, Mapping) or set(item) != item_fields:
            raise M2Error("M4.12b1 consolidated candidate is invalid")
        external = _paper_safe_id(item["external_doc_id"])
        external_ids.append(external)
        _m411_pointer(database, workspace, case_id, item["selected_h"], "selected H")
        receipt = item["fetch_receipt"]
        if not isinstance(receipt, Mapping) or set(receipt) != {"result", "receipt"}:
            raise M2Error("M4.12b1 Fetch receipt pointer is invalid")
        _m411_pointer(database, workspace, case_id, receipt["result"], "Fetch result")
        if receipt["receipt"] is not None:
            _m411_pointer(database, workspace, case_id, receipt["receipt"], "Fetch receipt")
        compares = item["existing_compare"]
        if not isinstance(compares, list):
            raise M2Error("M4.12b1 Compare pointers are invalid")
        for pointer in compares:
            _m411_pointer(database, workspace, case_id, pointer, "existing Compare")
        gap = item["gap_feature_ids"]
        if (
            not isinstance(gap, Mapping) or set(gap) != {"count", "sha256"}
            or not isinstance(gap["count"], int) or isinstance(gap["count"], bool)
            or gap["count"] < 1
            or not isinstance(gap["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", gap["sha256"]) is None
        ):
            raise M2Error("M4.12b1 gap feature summary is invalid")
    for name, expected in (("gap_feature_ids", {"count", "sha256"}), ("feature_order", {"count", "sha256"})):
        summary = value[name]
        if (
            not isinstance(summary, Mapping) or set(summary) != expected
            or not isinstance(summary["count"], int) or isinstance(summary["count"], bool)
            or summary["count"] < 0
            or not isinstance(summary["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", summary["sha256"]) is None
        ):
            raise M2Error("M4.12b1 consolidated feature summary is invalid")
    if (
        value["candidate_count"] != len(selected)
        or value["candidate_order_sha256"] != _m412a_order_hash(external_ids)
        or len(external_ids) != len(set(external_ids))
    ):
        raise M2Error("M4.12b1 consolidated candidate order changed")


def _m412b1_persist_barrier(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    barrier: Mapping[str, object] | None,
    required_task_keys: Sequence[str],
) -> Mapping[str, object] | None:
    records = _loop_selection_records(
        database, workspace, case_id, M412B1_MANUAL_TASK_KEY,
        "M4.12b1 consolidated manual barrier history integrity failure",
    )
    if records is not None and len(records["values"]) != 1:
        raise M2Error("M4.12b1 consolidated manual barrier history integrity failure")
    current = None if records is None else (
        records["selections"][0], records["values"][0]
    )
    if barrier is None:
        if current is not None:
            raise M2Error("M4.12b1 consolidated manual barrier cannot be cleared")
        return None
    _m412b1_validate_barrier(database, workspace, case_id, barrier)
    if current is not None:
        if current[1] != barrier:
            raise M2Error("M4.12b1 consolidated manual barrier changed")
        return current[0]
    return _persist_m4_1_snapshot(
        database, workspace, case_id, route, dict(barrier),
        list(dict.fromkeys(required_task_keys)),
    )


def _m412b2_validate_token(
    database: Path,
    workspace: Path,
    case_id: str,
    barrier_path: str | None,
    barrier_sha256: str | None,
) -> tuple[dict, dict]:
    selected = _selection_json(
        database, workspace, case_id, M412B1_MANUAL_TASK_KEY
    )
    if selected is None:
        raise M2Error("M4.12b2 requires the current M4.12b1 manual barrier")
    _m412b1_validate_barrier(database, workspace, case_id, selected[1])
    pointers = [selected[0]]
    current_b2 = _selection_json(database, workspace, case_id, M412B2_TASK_KEY)
    if current_b2 is not None:
        pointers.append(current_b2[0])
    if not isinstance(barrier_sha256, str):
        raise M2Error("M4.12b2 barrier token is missing or stale")
    if barrier_path is None:
        valid = any(pointer["artifact_sha256"] == barrier_sha256 for pointer in pointers)
    else:
        valid = any(
            pointer["artifact_path"] == barrier_path
            and pointer["artifact_sha256"] == barrier_sha256
            for pointer in pointers
        )
    if not valid:
        raise M2Error("M4.12b2 barrier token is missing or stale")
    return selected


def _m412b2_binding(
    database: Path,
    workspace: Path,
    case_id: str,
    external_doc_id: str,
    barrier_path: str | None,
    barrier_sha256: str | None,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> tuple[dict, dict, dict, dict, dict]:
    selected = _m412b2_validate_token(
        database, workspace, case_id, barrier_path, barrier_sha256,
    )
    barrier_selection, barrier_value = selected
    barrier_history = _loop_selection_records(
        database, workspace, case_id, M412B1_MANUAL_TASK_KEY,
        "M4.12b2 M4.12b1 barrier history integrity failure",
    )
    if (
        barrier_history is None
        or len(barrier_history["values"]) != 1
        or barrier_history["selections"][-1] != barrier_selection
    ):
        raise M2Error("M4.12b2 M4.12b1 barrier history integrity failure")
    _m412b1_validate_barrier(database, workspace, case_id, barrier_value)

    source = _m412b1_source(
        database, workspace, case_id, known_paper_ids, known_dois,
    )
    loop_history = _m412b1_loop_selection_history(
        database, workspace, case_id,
        input_known_paper_ids=source["input_known_ids"],
        input_known_dois=source["input_known_dois"],
    )
    if loop_history is None:
        raise M2Error("M4.12b2 M4.12b1 loop selection is missing")
    loop_value = loop_history["value"]
    rounds = _m412b1_load_rounds(
        database, workspace, case_id, loop_value["rounds"],
        source["input_known_ids"], source["input_known_dois"],
    )
    _m412b1_validate_loop_semantics(
        database, workspace, case_id, loop_value, validated_rounds=rounds,
        input_known_paper_ids=source["input_known_ids"],
        input_known_dois=source["input_known_dois"],
    )
    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"]) for item in rounds
    ))
    gap_ids = [feature for feature in source["feature_ids"] if feature not in covered]
    candidates = _m412b1_collect_manual_candidates(
        database, workspace, case_id, source["feature_ids"], gap_ids, rounds,
    )
    expected_barrier = _m412b1_barrier_snapshot(
        case_id, source["feature_ids"], gap_ids, candidates,
    )
    if barrier_value != expected_barrier:
        raise M2Error("M4.12b2 M4.12b1 barrier changed")
    normalized = _m48_external_doc_id(external_doc_id)
    matches = [item for item in candidates if item["external_doc_id"] == normalized]
    if len(matches) != 1:
        raise M2Error("M4.12b2 candidate is not a unique unresolved barrier item")
    candidate = matches[0]
    chain = None
    for round_state in rounds:
        need = round_state["pscreen_result"]["need_fulltext"]
        documents = round_state["aggregate"]["documents"]
        for order, item in enumerate(need):
            if _paper_safe_id(item["external_doc_id"]) != normalized:
                continue
            if order >= len(documents) or documents[order]["status"] not in {
                "waiting_manual_pdf", "deferred_manual",
            }:
                raise M2Error("M4.12b2 candidate is already resolved")
            chain = _m45_selected_chain(
                database, workspace, case_id, round_state["round_id"],
                external_doc_id=normalized, fanout_order=order,
            )
            break
        if chain is not None:
            break
    if chain is None:
        raise M2Error("M4.12b2 candidate chain is missing")
    chain["fetch_task_key"] = (
        f"fetch_NPL:m4-12b2:{chain['paper_round_id']}:{chain['external_doc_id']}"
    )
    chain["compare_task_key"] = (
        f"compare_NPL:m4-12b2:{chain['paper_round_id']}:{chain['external_doc_id']}"
    )
    input_snapshot = _m48_input_snapshot(chain, case_id)
    input_selected = _selection_json(
        database, workspace, case_id, input_snapshot["task_key"]
    )
    if input_selected is None:
        raise M2Error("M4.12b2 selected manual input snapshot is missing")
    return (
        barrier_selection,
        barrier_value,
        candidate,
        chain,
        {**input_selected[0], "task_key": input_snapshot["task_key"]},
    )


def _m412b2_barrier_snapshot(
    case_id: str,
    barrier_selection: Mapping[str, object],
    barrier_value: Mapping[str, object],
    resolution: Mapping[str, object],
    feature_ids: Sequence[str],
    prior_covered: set[str],
) -> dict:
    if resolution.get("action") == "submitted":
        compare_value = resolution.get("_compare_value")
        if not isinstance(compare_value, Mapping):
            raise M2Error("M4.12b2 selected Compare coverage is missing")
        disclosed = {
            item["feature_id"]
            for item in compare_value["feature_comparisons"]
            if item["conclusion"] == "disclosed"
        }
        persisted_resolution = {
            key: value for key, value in resolution.items() if key != "_compare_value"
        }
    elif resolution.get("action") == "declined":
        disclosed = set()
        persisted_resolution = dict(resolution)
    else:
        raise M2Error("M4.12b2 resolution action is invalid")
    covered = prior_covered | disclosed
    previous = barrier_value.get("resolutions", ())
    if not isinstance(previous, list):
        raise M2Error("M4.12b2 resolution history is invalid")
    resolutions = [*previous, persisted_resolution]
    candidate_count = barrier_value["candidate_count"]
    resolved = [
        item for item in resolutions if item.get("action") == "submitted"
    ]
    declined = [
        item["external_doc_id"] for item in resolutions
        if item.get("action") == "declined"
    ]
    remaining = [feature for feature in feature_ids if feature not in covered]
    closed = len(resolutions) == candidate_count
    return {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": M412B2_TASK_KEY,
        "status": "closed" if closed else "open",
        "waiting_input_type": None if closed else "manual_paper_pdf",
        "original_barrier": {
            "task_key": M412B1_MANUAL_TASK_KEY,
            "artifact_path": barrier_selection["artifact_path"],
            "artifact_sha256": barrier_selection["artifact_sha256"],
        },
        "candidate_count": barrier_value["candidate_count"],
        "candidate_order_sha256": barrier_value["candidate_order_sha256"],
        "resolutions": resolutions,
        "resolved_count": len(resolved),
        "declined_count": {
            "count": len(declined),
            "sha256": _m412a_order_hash(declined),
        },
        "remaining_gap_feature_ids": {
            "count": len(remaining),
            "sha256": _m412a_order_hash(remaining),
        },
        "coverage_status": "complete" if not remaining else "incomplete",
        "termination_reason": (
            "manual_exhausted" if closed and remaining
            else "candidate_resolution_complete" if closed and declined
            else "coverage_confirmed" if closed
            else None
        ),
        "advancement_authority": "validated_selected_compare_only",
    }


def _m412b2_pointer_equal(left: Mapping[str, object], right: Mapping[str, object]) -> bool:
    return all(left.get(key) == right.get(key) for key in (
        "task_key", "attempt_id", "artifact_path", "artifact_sha256"
    ))


def _m412b2_compare_coverage(
    database: Path,
    workspace: Path,
    case_id: str,
    external_doc_id: str,
    chain: Mapping[str, object],
    input_selection: Mapping[str, object],
    fetch_pointer: Mapping[str, object],
    compare_pointer: Mapping[str, object],
) -> tuple[dict, list[str], tuple[dict, dict]]:
    fetch = _m411_pointer(database, workspace, case_id, fetch_pointer, "b2 Fetch")
    if fetch["task_key"] != _m45_fetch_task_key(chain):
        raise M2Error("M4.12b2 Fetch task is not bound to the candidate")
    selected_fetch = _m46_selected_fetch(
        database, workspace, case_id, chain, input_selection,
    )
    if selected_fetch is None or not _m412b2_pointer_equal(selected_fetch[0], fetch):
        raise M2Error("M4.12b2 Fetch pointer is not selected")
    compare = _m411_pointer(database, workspace, case_id, compare_pointer, "b2 Compare")
    if compare["task_key"] != _m45_compare_task_key(chain):
        raise M2Error("M4.12b2 Compare task is not bound to the candidate")
    selected_compare = _m45_selected_compare(
        database, workspace, case_id, chain, input_selection,
        selected_fetch[0], selected_fetch[1],
    )
    if selected_compare is None or not _m412b2_pointer_equal(selected_compare[0], compare):
        raise M2Error("M4.12b2 Compare pointer is not selected")
    result = selected_compare[1]
    if result.get("external_doc_id") != external_doc_id:
        raise M2Error("M4.12b2 Compare candidate binding is invalid")
    disclosed = [
        item["feature_id"] for item in result["feature_comparisons"]
        if item["conclusion"] == "disclosed"
    ]
    return dict(result), disclosed, selected_fetch


def _m412b2_manual_input_binding(
    database: Path,
    workspace: Path,
    case_id: str,
    chain: Mapping[str, object],
    input_selection: Mapping[str, object],
    fetch_selection: Mapping[str, object],
    manual_sha256: str,
    manual_size: int,
    supplied: Mapping[str, object] | None = None,
) -> dict:
    if (
        not isinstance(manual_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", manual_sha256) is None
        or not isinstance(manual_size, int)
        or isinstance(manual_size, bool)
        or manual_size < 1
    ):
        raise M2Error("M4.12b2 manual input binding is invalid")
    expected_input = {
        key: input_selection[key]
        for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
    }
    _m411_pointer(
        database, workspace, case_id, expected_input, "b2 manual input snapshot"
    )
    if fetch_selection.get("task_key") != _m45_fetch_task_key(chain):
        raise M2Error("M4.12b2 manual input Fetch task is invalid")
    history = _m46_fetch_history(
        database, workspace, case_id, chain, input_selection,
    )
    manual_records = [
        record for record in history["receipts"]
        if record["attempt_id"] == fetch_selection["attempt_id"]
        and record["receipt"].get("operation") == "manual_input"
        and record["receipt"].get("source") in {"manual_pdf", "manual_markdown"}
    ]
    if len(manual_records) != 1:
        raise M2Error("M4.12b2 manual input receipt binding is invalid")
    record = manual_records[0]
    receipt = record["receipt"]
    candidate = record.get("candidate")
    receipt_artifact = record["receipt_artifact"]
    if not isinstance(candidate, Mapping):
        raise M2Error("M4.12b2 manual input candidate is missing")
    receipt_pointer = {
        "task_key": receipt_artifact["task_key"],
        "attempt_id": receipt_artifact["attempt_id"],
        "artifact_path": receipt_artifact["relative_path"],
        "artifact_sha256": receipt_artifact["sha256"],
    }
    candidate_pointer = {
        "task_key": candidate["task_key"],
        "attempt_id": candidate["attempt_id"],
        "artifact_path": candidate["relative_path"],
        "artifact_sha256": candidate["sha256"],
    }
    expected = {
        "source": receipt["source"],
        "external_doc_id": chain["external_doc_id"],
        "receipt": receipt_pointer,
        "candidate": candidate_pointer,
        "input_snapshot": expected_input,
    }
    if supplied is not None:
        if set(supplied) != set(expected) or any(
            supplied.get(key) != value for key, value in expected.items()
        ):
            raise M2Error("M4.12b2 manual input pointer changed")
    if (
        receipt.get("external_doc_id") != chain["external_doc_id"]
        or receipt.get("operation") != "manual_input"
        or receipt.get("candidate_path") != candidate["relative_path"]
        or receipt.get("candidate_sha256") != candidate["sha256"]
        or receipt.get("source") == "manual_pdf"
        and (
            receipt.get("pdf_candidate_path") != candidate["relative_path"]
            or receipt.get("pdf_candidate_sha256") != candidate["sha256"]
        )
        or receipt.get("source") == "manual_markdown"
        and receipt.get("pdf_candidate_path") is not None
        or candidate["size_bytes"] != manual_size
        or candidate["sha256"] != manual_sha256
    ):
        raise M2Error("M4.12b2 manual input artifact binding is invalid")
    return expected


def _m412b2_base_coverage(
    database: Path,
    workspace: Path,
    case_id: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> tuple[list[str], set[str]]:
    source = _m412b1_source(
        database, workspace, case_id, known_paper_ids, known_dois,
    )
    loop_history = _m412b1_loop_selection_history(
        database, workspace, case_id,
        input_known_paper_ids=source["input_known_ids"],
        input_known_dois=source["input_known_dois"],
    )
    if loop_history is None:
        raise M2Error("M4.12b2 M4.12b1 coverage history is missing")
    rounds = _m412b1_load_rounds(
        database, workspace, case_id, loop_history["value"]["rounds"],
        source["input_known_ids"], source["input_known_dois"],
    )
    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"]) for item in rounds
    ))
    return list(rounds[0]["feature_ids"]), covered


def _m412b2_validate_snapshot(
    database: Path,
    workspace: Path,
    case_id: str,
    value: Mapping[str, object],
    barrier_selection: Mapping[str, object],
    barrier_value: Mapping[str, object],
    known_paper_ids: Sequence[str] = (),
    known_dois: Sequence[str] = (),
    base_coverage: tuple[list[str], set[str]] | None = None,
    validated_resolutions: dict[str, dict] | None = None,
) -> None:
    fields = {
        "schema_version", "case_id", "task_key", "status", "waiting_input_type",
        "original_barrier", "candidate_count", "candidate_order_sha256",
        "resolutions", "resolved_count", "declined_count",
        "remaining_gap_feature_ids", "coverage_status", "termination_reason",
        "advancement_authority",
    }
    if set(value) != fields or value.get("schema_version") != 1:
        raise M2Error("M4.12b2 resolution barrier is invalid")
    original = value.get("original_barrier")
    if (
        not isinstance(original, Mapping)
        or set(original) != {"task_key", "artifact_path", "artifact_sha256"}
        or original["task_key"] != M412B1_MANUAL_TASK_KEY
        or original["artifact_path"] != barrier_selection["artifact_path"]
        or original["artifact_sha256"] != barrier_selection["artifact_sha256"]
    ):
        raise M2Error("M4.12b2 original barrier binding is invalid")
    selected = barrier_value.get("selected")
    if (
        value.get("case_id") != case_id
        or value.get("task_key") != M412B2_TASK_KEY
        or value.get("candidate_count") != len(selected or ())
        or value.get("candidate_count") != barrier_value.get("candidate_count")
        or value.get("candidate_order_sha256") != barrier_value.get("candidate_order_sha256")
        or value.get("advancement_authority") != "validated_selected_compare_only"
    ):
        raise M2Error("M4.12b2 resolution barrier identity is invalid")
    if not isinstance(selected, list):
        raise M2Error("M4.12b2 b1 candidate list is invalid")
    allowed = [_paper_safe_id(item["external_doc_id"]) for item in selected]
    resolutions = value.get("resolutions")
    if not isinstance(resolutions, list) or not resolutions or len(resolutions) > len(allowed):
        raise M2Error("M4.12b2 resolution list is invalid")
    if base_coverage is None:
        base_coverage = _m412b2_base_coverage(
            database, workspace, case_id, known_paper_ids, known_dois,
        )
    feature_ids, base_covered = base_coverage
    rebuilt_covered = set(base_covered)
    seen = set()
    submitted = declined = 0
    declined_ids = []
    for resolution in resolutions:
        if not isinstance(resolution, Mapping) or not isinstance(
            resolution.get("external_doc_id"), str
        ):
            raise M2Error("M4.12b2 resolution item is invalid")
        external = _paper_safe_id(resolution["external_doc_id"])
        if external not in allowed or external in seen:
            raise M2Error("M4.12b2 resolution candidate order is invalid")
        seen.add(external)
        action = resolution.get("action")
        if action == "submitted":
            required = {
                "external_doc_id", "action", "manual_sha256", "manual_size",
                "manual_input", "fetch", "compare", "covered_feature_ids",
            }
            if set(resolution) != required:
                raise M2Error("M4.12b2 submitted resolution is invalid")
            if (
                not isinstance(resolution["manual_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", resolution["manual_sha256"]) is None
                or not isinstance(resolution["manual_size"], int)
                or isinstance(resolution["manual_size"], bool)
                or resolution["manual_size"] < 1
            ):
                raise M2Error("M4.12b2 manual input binding is invalid")
            (
                _old_barrier_selection, _old_barrier_value, _old_candidate,
                old_chain, old_input_selection,
            ) = _m412b2_binding(
                database, workspace, case_id, external,
                barrier_selection["artifact_path"],
                barrier_selection["artifact_sha256"],
                known_paper_ids, known_dois,
            )
            _compare_result, disclosed, old_fetch = _m412b2_compare_coverage(
                database, workspace, case_id, external,
                old_chain, old_input_selection,
                resolution["fetch"], resolution["compare"],
            )
            manual_input = _m412b2_manual_input_binding(
                database, workspace, case_id, old_chain, old_input_selection,
                old_fetch[0], resolution["manual_sha256"],
                resolution["manual_size"], resolution["manual_input"],
            )
            if any(feature not in feature_ids for feature in disclosed):
                raise M2Error("M4.12b2 Compare feature is outside the case")
            summary = resolution["covered_feature_ids"]
            ordered_disclosed = [
                feature for feature in feature_ids if feature in disclosed
            ]
            if (
                not isinstance(summary, Mapping)
                or set(summary) != {"count", "sha256"}
                or not isinstance(summary["count"], int)
                or isinstance(summary["count"], bool)
                or summary["count"] < 0
                or not isinstance(summary["sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", summary["sha256"]) is None
                or summary["count"] != len(ordered_disclosed)
                or summary["sha256"] != _m412a_order_hash(ordered_disclosed)
            ):
                raise M2Error("M4.12b2 coverage summary is invalid")
            if validated_resolutions is not None:
                validated_resolutions[external] = {
                    "manual_input": manual_input,
                    "disclosed": list(disclosed),
                }
            rebuilt_covered.update(disclosed)
            submitted += 1
        elif action == "declined":
            required = {"external_doc_id", "action", "reason_code", "receipt"}
            if set(resolution) != required or resolution["reason_code"] not in {
                "user_declined", "manual_abandoned",
            }:
                raise M2Error("M4.12b2 decline resolution is invalid")
            _m411_pointer(database, workspace, case_id, resolution["receipt"], "b2 decline receipt")
            declined += 1
            declined_ids.append(external)
        else:
            raise M2Error("M4.12b2 resolution action is invalid")
    declined_summary = value["declined_count"]
    if (
        not isinstance(declined_summary, Mapping)
        or set(declined_summary) != {"count", "sha256"}
        or declined_summary["count"] != declined
        or declined_summary["sha256"] != _m412a_order_hash(declined_ids)
    ):
        raise M2Error("M4.12b2 decline summary is invalid")
    remaining = value["remaining_gap_feature_ids"]
    if (
        not isinstance(remaining, Mapping)
        or set(remaining) != {"count", "sha256"}
        or not isinstance(remaining["count"], int)
        or isinstance(remaining["count"], bool)
        or remaining["count"] < 0
        or not isinstance(remaining["sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", remaining["sha256"]) is None
    ):
        raise M2Error("M4.12b2 remaining gap summary is invalid")
    rebuilt_remaining = [
        feature for feature in feature_ids if feature not in rebuilt_covered
    ]
    if (
        remaining["count"] != len(rebuilt_remaining)
        or remaining["sha256"] != _m412a_order_hash(rebuilt_remaining)
        or value["coverage_status"] != ("complete" if not rebuilt_remaining else "incomplete")
    ):
        raise M2Error("M4.12b2 coverage reconstruction is invalid")
    closed = len(resolutions) == len(allowed)
    termination_reason = (
        None if not closed
        else "manual_exhausted" if rebuilt_remaining
        else "candidate_resolution_complete" if declined
        else "coverage_confirmed"
    )
    if (
        value["resolved_count"] != submitted
        or value["status"] != ("closed" if closed else "open")
        or value["waiting_input_type"] != (None if closed else "manual_paper_pdf")
        or value["termination_reason"] != termination_reason
    ):
        raise M2Error("M4.12b2 resolution barrier state is invalid")


def _m412b2_history(
    database: Path,
    workspace: Path,
    case_id: str,
    barrier_selection: Mapping[str, object],
    barrier_value: Mapping[str, object],
    known_paper_ids: Sequence[str] = (),
    known_dois: Sequence[str] = (),
    base_coverage: tuple[list[str], set[str]] | None = None,
    validated_resolutions: dict[str, dict] | None = None,
) -> dict | None:
    records = _loop_selection_records(
        database, workspace, case_id, M412B2_TASK_KEY,
        "M4.12b2 resolution barrier history integrity failure",
    )
    if records is None:
        return None
    if base_coverage is None:
        base_coverage = _m412b2_base_coverage(
            database, workspace, case_id, known_paper_ids, known_dois,
        )
    previous = None
    for value in records["values"]:
        _m412b2_validate_snapshot(
            database, workspace, case_id, value, barrier_selection, barrier_value,
            known_paper_ids, known_dois, base_coverage, validated_resolutions,
        )
        if previous is not None:
            old = {item["external_doc_id"]: item for item in previous["resolutions"]}
            current = {item["external_doc_id"]: item for item in value["resolutions"]}
            if (
                len(current) != len(old) + 1
                or any(current.get(key) != item for key, item in old.items())
            ):
                raise M2Error("M4.12b2 resolution barrier history is not append-only")
        previous = value
    return records


def _m412b2_update_case(database: Path, case_id: str, value: Mapping[str, object]) -> None:
    if value["status"] == "closed":
        phase = (
            "m4_12b2_manual_exhausted"
            if value.get("termination_reason") == "manual_exhausted"
            else "m4_12b2_manual_fulltext"
        )
        _update_case(database, case_id, "active", phase)
    else:
        _update_case(database, case_id, "waiting_user", "manual_paper_pdf")


def _m412b2_prior_coverage(
    database: Path,
    workspace: Path,
    case_id: str,
    resolutions: Sequence[Mapping[str, object]],
    barrier_path: str | None,
    barrier_sha256: str | None,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
    base_coverage: tuple[list[str], set[str]] | None = None,
    validated_resolutions: Mapping[str, Mapping[str, object]] | None = None,
) -> tuple[list[str], set[str]]:
    if base_coverage is None:
        base_coverage = _m412b2_base_coverage(
            database, workspace, case_id, known_paper_ids, known_dois,
        )
    feature_ids, base_covered = base_coverage
    covered = set(base_covered)
    for prior in resolutions:
        if prior["action"] != "submitted":
            continue
        (
            _old_barrier_selection, _old_barrier_value, _old_candidate,
            old_chain, old_input_selection,
        ) = _m412b2_binding(
            database, workspace, case_id, prior["external_doc_id"],
            barrier_path, barrier_sha256, known_paper_ids, known_dois,
        )
        validated = (
            validated_resolutions.get(prior["external_doc_id"])
            if isinstance(validated_resolutions, Mapping)
            else None
        )
        if isinstance(validated, Mapping):
            if validated.get("manual_input") != prior.get("manual_input"):
                raise M2Error("M4.12b2 manual input binding is invalid")
            disclosed = validated.get("disclosed")
            if not isinstance(disclosed, list):
                raise M2Error("M4.12b2 prior coverage is not validated")
        else:
            _compare_result, disclosed, old_fetch = _m412b2_compare_coverage(
                database, workspace, case_id, prior["external_doc_id"],
                old_chain, old_input_selection, prior["fetch"], prior["compare"],
            )
            _m412b2_manual_input_binding(
                database, workspace, case_id, old_chain, old_input_selection,
                old_fetch[0], prior["manual_sha256"], prior["manual_size"],
                prior["manual_input"],
            )
        ordered_disclosed = [feature for feature in feature_ids if feature in disclosed]
        summary = prior.get("covered_feature_ids")
        if (
            not isinstance(summary, Mapping)
            or summary.get("count") != len(ordered_disclosed)
            or summary.get("sha256") != _m412a_order_hash(ordered_disclosed)
        ):
            raise M2Error("M4.12b2 prior coverage summary changed")
        covered.update(disclosed)
    return feature_ids, covered


@contextmanager
def _m412b2_locked_snapshot(
    case_workspace: Path,
    snapshot_context,
    preflight: Callable[[], dict],
):
    with case_lock(case_workspace):
        state = preflight()
        with snapshot_context as snapshot:
            yield state, snapshot


def submit_manual_fulltext(
    workspace_root: Path,
    identifier: str,
    external_doc_id: str,
    file_path: Path,
    *,
    barrier_path: str | None = None,
    barrier_sha256: str | None = None,
    m46_fetch_agent: Callable[[dict], object] | None = None,
    m46_compare_agent: Callable[[dict], object] | None = None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None = None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None = None,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
    known_paper_ids: Sequence[str] = (),
    known_dois: Sequence[str] = (),
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    suffix = Path(file_path).suffix.casefold()
    if suffix == ".pdf":
        is_markdown = False
    elif suffix in {".md", ".markdown"}:
        is_markdown = True
    else:
        raise M2Error("M4.12b2 manual fulltext suffix is unsupported")
    _m412b2_validate_token(
        database, case_workspace, case_id, barrier_path, barrier_sha256,
    )
    snapshot_context = (
        _manual_markdown_snapshot(file_path)
        if is_markdown else _pdf_snapshot(file_path)
    )
    def preflight() -> dict:
        (
            barrier_selection, barrier_value, _candidate, chain, input_selection,
        ) = _m412b2_binding(
            database, case_workspace, case_id, external_doc_id,
            barrier_path, barrier_sha256, known_paper_ids, known_dois,
        )
        base_coverage = _m412b2_base_coverage(
            database, case_workspace, case_id, known_paper_ids, known_dois,
        )
        existing = _selection_json(
            database, case_workspace, case_id, M412B2_TASK_KEY
        )
        validated_resolutions: dict[str, dict] = {}
        _m412b2_history(
            database, case_workspace, case_id,
            barrier_selection, barrier_value,
            known_paper_ids, known_dois, base_coverage, validated_resolutions,
        )
        return {
            "barrier_selection": barrier_selection,
            "barrier_value": barrier_value,
            "chain": chain,
            "input_selection": input_selection,
            "base_coverage": base_coverage,
            "existing": existing,
            "validated_resolutions": validated_resolutions,
        }

    with _m412b2_locked_snapshot(
        case_workspace, snapshot_context, preflight,
    ) as (preflight_state, snapshot):
        with nullcontext():
            barrier_selection = preflight_state["barrier_selection"]
            barrier_value = preflight_state["barrier_value"]
            chain = preflight_state["chain"]
            input_selection = preflight_state["input_selection"]
            base_coverage = preflight_state["base_coverage"]
            existing = preflight_state["existing"]
            validated_resolutions = preflight_state["validated_resolutions"]
            if is_markdown:
                manual_sha256, manual_size = sha256_file(snapshot)
            else:
                manual_sha256, manual_size = _validate_pdf(snapshot)
            existing_value = None
            if existing is not None:
                existing_value = existing[1]
                if existing_value.get("original_barrier", {}).get("artifact_sha256") != (
                    barrier_selection["artifact_sha256"]
                ):
                    raise M2Error("M4.12b2 resolution barrier binding is invalid")
                resolutions = existing_value.get("resolutions")
                if isinstance(resolutions, list):
                    same = [
                        item for item in resolutions
                        if isinstance(item, Mapping)
                        and item.get("external_doc_id") == _m48_external_doc_id(external_doc_id)
                    ]
                    if same:
                        _m412b2_prior_coverage(
                            database, case_workspace, case_id, resolutions,
                            barrier_path, barrier_sha256, known_paper_ids, known_dois,
                            base_coverage, validated_resolutions,
                        )
                        if same[0].get("manual_sha256") != manual_sha256:
                            raise M2Error("M4.12b2 candidate is already resolved")
                        _m412b2_update_case(database, case_id, existing_value)
                        return {
                            "case_id": case_id,
                            "status": "m4_12b2_manual_fulltext_resolved",
                            "external_doc_id": _m48_external_doc_id(external_doc_id),
                            "manual_sha256": manual_sha256,
                            "barrier_path": existing[0]["artifact_path"],
                            "barrier_sha256": existing[0]["artifact_sha256"],
                        }

            history = _m46_fetch_history(
                database, case_workspace, case_id, chain, input_selection,
            )
            reused = next(
                (
                    item for item in history["receipts"]
                    if item["receipt"].get("source") == (
                        "manual_markdown" if is_markdown else "manual_pdf"
                    )
                    and item["receipt"].get("operation") == "manual_input"
                    and (
                        item.get("candidate", {}) if is_markdown
                        else item.get("pdf", {})
                    ).get("sha256") == manual_sha256
                ),
                None,
            )
            if reused is not None:
                fetch_value = _m46_selected_fetch(
                    database, case_workspace, case_id, chain, input_selection,
                )
                if fetch_value is None:
                    terminal = history.get("terminal")
                    if not isinstance(terminal, Mapping):
                        raise M2Error("M4.12b2 same-SHA Fetch selection is missing")
                    return {
                        "case_id": case_id,
                        "status": "m4_12b2_manual_fulltext_pending",
                        "external_doc_id": _m48_external_doc_id(external_doc_id),
                        "fetch_result_path": terminal["artifact"]["relative_path"],
                        "fetch_result_sha256": terminal["artifact"]["sha256"],
                    }
            else:
                fetch_value = _m46_fetch_stage(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, _m3_capacities(), m46_fetch_agent, {},
                    pdf_tools, runtime_candidates, chain, input_selection,
                    None if is_markdown else snapshot,
                    manual_markdown_path=snapshot if is_markdown else None,
                )
            if not isinstance(fetch_value, tuple):
                return {
                    "case_id": case_id,
                    "status": "m4_12b2_manual_fulltext_pending",
                    "external_doc_id": _m48_external_doc_id(external_doc_id),
                    "fetch_result_path": fetch_value["artifact"]["relative_path"],
                    "fetch_result_sha256": fetch_value["artifact"]["sha256"],
                }
            fetch_selection, fetch_result = fetch_value
            manual_input = _m412b2_manual_input_binding(
                database, case_workspace, case_id, chain, input_selection,
                fetch_selection, manual_sha256, manual_size,
            )
            compare_selection, compare_result = _m45_compare_stage(
                database, case_workspace, case_id, execution_profile,
                route_snapshots, _m3_capacities(), m46_compare_agent,
                runtime_candidates, chain, input_selection,
                fetch_selection, fetch_result,
            )
            prior_resolutions = (
                [] if existing_value is None
                else list(existing_value["resolutions"])
            )
            feature_ids, prior_covered = _m412b2_prior_coverage(
                database, case_workspace, case_id, prior_resolutions,
                barrier_path, barrier_sha256, known_paper_ids, known_dois,
                base_coverage, validated_resolutions,
            )
            disclosed = {
                item["feature_id"]
                for item in compare_result["feature_comparisons"]
                if item["conclusion"] == "disclosed"
            }
            resolution = {
                "external_doc_id": _m48_external_doc_id(external_doc_id),
                "action": "submitted",
                "manual_sha256": manual_sha256,
                "manual_size": manual_size,
                "manual_input": manual_input,
                "fetch": {
                    key: fetch_selection[key]
                    for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
                },
                "compare": {
                    key: compare_selection[key]
                    for key in ("task_key", "attempt_id", "artifact_path", "artifact_sha256")
                },
                "covered_feature_ids": {
                    "count": len(disclosed),
                    "sha256": _m412a_order_hash([
                        feature for feature in feature_ids if feature in disclosed
                    ]),
                },
                "_compare_value": compare_result,
            }
            barrier_base = (
                existing_value
                if existing_value is not None
                else {
                    "candidate_count": barrier_value["candidate_count"],
                    "candidate_order_sha256": barrier_value["candidate_order_sha256"],
                    "resolutions": [],
                }
            )
            barrier = _m412b2_barrier_snapshot(
                case_id, barrier_selection, barrier_base,
                resolution,
                feature_ids, prior_covered,
            )
            _m412b2_validate_snapshot(
                database, case_workspace, case_id, barrier,
                barrier_selection, barrier_value, known_paper_ids, known_dois,
                base_coverage,
            )
            barrier_selection2 = _persist_m4_1_snapshot(
                database, case_workspace, case_id, route_snapshots["coordinator"],
                barrier,
                [
                    M412B1_MANUAL_TASK_KEY, input_selection["task_key"],
                    fetch_selection["task_key"], compare_selection["task_key"],
                ],
            )
            if barrier_selection2 is None:
                raise M2Error("M4.12b2 resolution barrier selection is missing")
            _m412b2_update_case(database, case_id, barrier)
            return {
                "case_id": case_id,
                "status": "m4_12b2_manual_fulltext_resolved",
                "external_doc_id": _m48_external_doc_id(external_doc_id),
                "manual_sha256": manual_sha256,
                "fetch_result_path": fetch_selection["artifact_path"],
                "fetch_result_sha256": fetch_selection["artifact_sha256"],
                "compare_result_path": compare_selection["artifact_path"],
                "compare_result_sha256": compare_selection["artifact_sha256"],
                "barrier_status": barrier["status"],
                "barrier_path": barrier_selection2["artifact_path"],
                "barrier_sha256": barrier_selection2["artifact_sha256"],
            }


def _m412b2_decline_receipt(
    database: Path,
    workspace: Path,
    case_id: str,
    route: Mapping[str, object],
    barrier_selection: Mapping[str, object],
    barrier_value: Mapping[str, object],
    external_doc_id: str,
    reason_code: str,
    sequence: int,
    declined_ids: Sequence[str],
) -> dict:
    task_key = f"manual-fulltext-receipt:{external_doc_id}"
    current = _selection_json(database, workspace, case_id, task_key)
    if current is not None:
        _m412b2_validate_decline_receipt(
            current[1], case_id, task_key, barrier_selection, barrier_value,
            external_doc_id, reason_code,
        )
        return current[0]
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            "SELECT attempt_id, relative_path, sha256 FROM artifacts "
            "WHERE case_id = ? AND task_key = ? AND kind = 'manual_decline_receipt' "
            "ORDER BY rowid",
            (case_id, task_key),
        ).fetchall()
        attempts = connection.execute(
            "SELECT attempt_id, status FROM attempts WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchall()
    if len(rows) > 1:
        raise M2Error("M4.12b2 decline receipt history is duplicated")
    if rows:
        attempt_id, path, sha256 = rows[0]
        artifact = _registered_artifact(database, workspace, case_id, path, sha256)
        if (
            artifact["kind"] != "manual_decline_receipt"
            or artifact["attempt_id"] != attempt_id
            or artifact["task_key"] != task_key
        ):
            raise M2Error("M4.12b2 decline receipt artifact is invalid")
        value = None
        try:
            value = json.loads(
                secure_path(workspace, path, must_exist=True).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("M4.12b2 decline receipt is unreadable") from error
        _m412b2_validate_decline_receipt(
            value, case_id, task_key, barrier_selection, barrier_value,
            external_doc_id, reason_code,
        )
        status = next((item[1] for item in attempts if item[0] == attempt_id), None)
        if status == "running":
            terminate_attempt(database, case_id, task_key, attempt_id, "completed")
        elif status != "completed":
            raise M2Error("M4.12b2 decline receipt attempt is not terminal")
        return select_attempt(
            database, workspace, case_id, task_key, attempt_id, path, sha256,
            actor="coordinator", expected_role="coordinator",
            required_task_keys=[M412B1_MANUAL_TASK_KEY],
        ) and {
            "task_key": task_key, "attempt_id": attempt_id,
            "artifact_path": path, "artifact_sha256": sha256,
        }
    attempt_id, attempt_dir = _start_attempt(
        database, workspace, case_id, task_key, "coordinator", route,
    )
    timestamp = datetime.now(timezone.utc).isoformat()
    receipt_base = {
        "schema_version": 1,
        "case_id": case_id,
        "task_key": task_key,
        "candidate_safe_id": external_doc_id,
        "original_barrier": {
            "task_key": M412B1_MANUAL_TASK_KEY,
            "artifact_sha256": barrier_selection["artifact_sha256"],
        },
        "reason_code": reason_code,
        "timestamp_utc": timestamp,
        "sequence": sequence,
        "candidate_count": barrier_value["candidate_count"],
        "candidate_order_sha256": barrier_value["candidate_order_sha256"],
        "declined_count": {
            "count": len(declined_ids),
            "sha256": _m412a_order_hash(declined_ids),
        },
    }
    receipt = {
        **receipt_base,
        "record_sha256": hashlib.sha256(
            json.dumps(
                receipt_base, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest(),
    }
    try:
        artifact = _register_json(
            database, workspace, case_id, task_key, attempt_id, attempt_dir,
            "receipt.json", "manual_decline_receipt", receipt,
        )
        terminate_attempt(database, case_id, task_key, attempt_id, "completed")
        select_attempt(
            database, workspace, case_id, task_key, attempt_id,
            artifact["relative_path"], artifact["sha256"],
            actor="coordinator", expected_role="coordinator",
            required_task_keys=[M412B1_MANUAL_TASK_KEY],
        )
        return {
            "task_key": task_key, "attempt_id": attempt_id,
            "artifact_path": artifact["relative_path"],
            "artifact_sha256": artifact["sha256"],
        }
    except Exception:
        if _attempt_is_running(database, case_id, task_key, attempt_id):
            terminate_attempt(
                database, case_id, task_key, attempt_id, "failed",
                error_class="decline_receipt_failed",
            )
        raise


def _m412b2_validate_decline_receipt(
    value: Mapping[str, object],
    case_id: str,
    task_key: str,
    barrier_selection: Mapping[str, object],
    barrier_value: Mapping[str, object],
    external_doc_id: str,
    reason_code: str,
) -> None:
    fields = {
        "schema_version", "case_id", "task_key", "candidate_safe_id",
        "original_barrier", "reason_code", "timestamp_utc", "sequence",
        "candidate_count", "candidate_order_sha256", "declined_count",
        "record_sha256",
    }
    if set(value) != fields or value.get("schema_version") != 1:
        raise M2Error("M4.12b2 decline receipt is invalid")
    base = {key: value[key] for key in fields if key != "record_sha256"}
    if (
        value.get("case_id") != case_id
        or value.get("task_key") != task_key
        or value.get("candidate_safe_id") != external_doc_id
        or value.get("reason_code") != reason_code
        or reason_code not in M412B2_DECLINE_REASONS
        or value.get("original_barrier") != {
            "task_key": M412B1_MANUAL_TASK_KEY,
            "artifact_sha256": barrier_selection["artifact_sha256"],
        }
        or value.get("candidate_count") != barrier_value["candidate_count"]
        or value.get("candidate_order_sha256") != barrier_value["candidate_order_sha256"]
        or not isinstance(value.get("timestamp_utc"), str)
        or not isinstance(value.get("sequence"), int)
        or isinstance(value.get("sequence"), bool)
        or value["sequence"] < 1
        or value.get("record_sha256") != hashlib.sha256(
            json.dumps(base, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    ):
        raise M2Error("M4.12b2 decline receipt binding is invalid")
    summary = value["declined_count"]
    if (
        not isinstance(summary, Mapping)
        or set(summary) != {"count", "sha256"}
        or not isinstance(summary["count"], int)
        or isinstance(summary["count"], bool)
        or summary["count"] < 1
        or not isinstance(summary["sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", summary["sha256"]) is None
    ):
        raise M2Error("M4.12b2 decline receipt summary is invalid")


def decline_manual_fulltext(
    workspace_root: Path,
    identifier: str,
    external_doc_id: str,
    reason_code: str,
    *,
    barrier_path: str | None = None,
    barrier_sha256: str | None = None,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
    known_paper_ids: Sequence[str] = (),
    known_dois: Sequence[str] = (),
) -> dict:
    if reason_code not in M412B2_DECLINE_REASONS:
        raise M2Error("M4.12b2 decline reason is not an allowed enum")
    route_snapshots = _execution_routes(execution_profile, routes)
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    with case_lock(case_workspace):
        barrier_selection, barrier_value, _candidate, _chain, _input_selection = (
            _m412b2_binding(
                database, case_workspace, case_id, external_doc_id,
                barrier_path, barrier_sha256, known_paper_ids, known_dois,
            )
        )
        base_coverage = _m412b2_base_coverage(
            database, case_workspace, case_id, known_paper_ids, known_dois,
        )
        normalized = _m48_external_doc_id(external_doc_id)
        existing = _selection_json(
            database, case_workspace, case_id, M412B2_TASK_KEY
        )
        existing_value = None
        validated_resolutions: dict[str, dict] = {}
        _m412b2_history(
            database, case_workspace, case_id,
            barrier_selection, barrier_value,
            known_paper_ids, known_dois, base_coverage, validated_resolutions,
        )
        if existing is not None:
            existing_value = existing[1]
            same = [
                item for item in existing_value["resolutions"]
                if item["external_doc_id"] == normalized
            ]
            if same:
                _m412b2_prior_coverage(
                    database, case_workspace, case_id, existing_value["resolutions"],
                    barrier_path, barrier_sha256, known_paper_ids, known_dois,
                    base_coverage, validated_resolutions,
                )
                if (
                    same[0]["action"] != "declined"
                    or same[0]["reason_code"] != reason_code
                ):
                    raise M2Error("M4.12b2 candidate is already resolved")
                _m412b2_update_case(database, case_id, existing_value)
                return {
                    "case_id": case_id,
                    "status": "m4_12b2_manual_declined",
                    "external_doc_id": normalized,
                    "reason_code": reason_code,
                    "barrier_path": existing[0]["artifact_path"],
                    "barrier_sha256": existing[0]["artifact_sha256"],
                    "barrier_status": existing_value["status"],
                }
        prior_resolutions = (
            [] if existing_value is None else list(existing_value["resolutions"])
        )
        declined_ids = [
            item["external_doc_id"] for item in prior_resolutions
            if item["action"] == "declined"
        ] + [normalized]
        receipt = _m412b2_decline_receipt(
            database, case_workspace, case_id, route_snapshots["coordinator"],
            barrier_selection, barrier_value, normalized,
            reason_code, len(prior_resolutions) + 1, declined_ids,
        )
        resolution = {
            "external_doc_id": normalized,
            "action": "declined",
            "reason_code": reason_code,
            "receipt": receipt,
        }
        feature_ids, prior_covered = _m412b2_prior_coverage(
            database, case_workspace, case_id, prior_resolutions,
            barrier_path, barrier_sha256, known_paper_ids, known_dois,
            base_coverage, validated_resolutions,
        )
        barrier_base = (
            existing_value
            if existing_value is not None
            else {
                "candidate_count": barrier_value["candidate_count"],
                "candidate_order_sha256": barrier_value["candidate_order_sha256"],
                "resolutions": [],
            }
        )
        barrier = _m412b2_barrier_snapshot(
            case_id, barrier_selection, barrier_base, resolution,
            feature_ids, prior_covered,
        )
        _m412b2_validate_snapshot(
            database, case_workspace, case_id, barrier,
            barrier_selection, barrier_value, known_paper_ids, known_dois,
            base_coverage,
        )
        barrier_selection2 = _persist_m4_1_snapshot(
            database, case_workspace, case_id, route_snapshots["coordinator"],
            barrier, [M412B1_MANUAL_TASK_KEY, receipt["task_key"]],
        )
        if barrier_selection2 is None:
            raise M2Error("M4.12b2 resolution barrier selection is missing")
        _m412b2_update_case(database, case_id, barrier)
        return {
            "case_id": case_id,
            "status": "m4_12b2_manual_declined",
            "external_doc_id": normalized,
            "reason_code": reason_code,
            "barrier_path": barrier_selection2["artifact_path"],
            "barrier_sha256": barrier_selection2["artifact_sha256"],
            "barrier_status": barrier["status"],
        }


def _run_m4_12b1(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    paper_agent: Callable[[dict], object] | None,
    pscreen_agent: Callable[[dict], object] | None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None,
    fetch_agent: Callable[[dict], object] | None,
    compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None,
    public_doi_tools: Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
) -> dict:
    if paper_round_id != "paper_round_001" or paper_search_goal != "novelty_search":
        raise M2Error("M4.12b1 requires paper_round_001 novelty_search input")
    if not callable(public_doi_tools.get("fetch_source")):
        raise M2Error("M4.12b1 requires the public_doi adapter")

    source = _m412b1_source(
        database, workspace, case_id, known_paper_ids, known_dois,
    )
    history = _m412b1_loop_selection_history(
        database, workspace, case_id,
        input_known_paper_ids=source["input_known_ids"],
        input_known_dois=source["input_known_dois"],
    )
    if history is None:
        rounds = list(source["rounds"])
        adopted = _m412b1_loop_snapshot(
            case_id, source["feature_ids"], rounds, source["source_pointer"],
            phase="adopted", status="open",
            termination_reason="automatic_rounds_pending",
            next_state=(
                f"paper_round_{len(rounds) + 1:03d}"
                if len(rounds) < 3 else "automatic_path_terminal"
            ),
        )
        required = [
            source["source_pointer"]["task_key"],
            *[
                pointer["task_key"]
                for round_state in rounds
                for pointer in (
                    [round_state["aggregate_pointer"]]
                    + list(round_state["selected_compare_evidence"])
                )
            ],
        ]
        _m412b1_persist_loop(
            database, workspace, case_id, routes["coordinator"], adopted, required,
            validated_rounds=rounds,
            input_known_paper_ids=source["input_known_ids"],
            input_known_dois=source["input_known_dois"],
        )
        history = _m412b1_loop_selection_history(
            database, workspace, case_id,
            input_known_paper_ids=source["input_known_ids"],
            input_known_dois=source["input_known_dois"],
        )
        if history is None:
            raise M2Error("M4.12b1 adoption selection is missing")

    current = history["value"]
    if current["adopted_source_terminal"] != source["source_pointer"]:
        raise M2Error("M4.12b1 adopted source terminal changed")
    source_known_ids = list(source["known_ids"])
    source_known_dois = list(source["known_dois"])
    rounds = _m412b1_load_rounds(
        database, workspace, case_id, current["rounds"],
        source["input_known_ids"], source["input_known_dois"],
    )
    expected = _m412b1_validate_loop_semantics(
        database, workspace, case_id, current, validated_rounds=rounds,
        input_known_paper_ids=source["input_known_ids"],
        input_known_dois=source["input_known_dois"],
    )
    recomputed = _m412b1_loop_snapshot(
        case_id, source["feature_ids"], rounds, source["source_pointer"],
        phase=expected["phase"], status=expected["status"],
        termination_reason=expected["termination_reason"],
        next_state=expected["next_state"],
    )
    if recomputed != current:
        raise M2Error("M4.12b1 paper-loop barrier changed")
    final_rounds = rounds
    if current["phase"] != "terminal":
        known_ids = list(source_known_ids)
        known_dois_value = list(source_known_dois)
        for round_state in rounds:
            known_ids, known_dois_value = _m412a_known_inputs(
                known_ids, known_dois_value, round_state["candidates"],
            )
        while True:
            covered = set().union(*(
                set(item["coverage"]["covered_feature_ids"])
                for item in final_rounds
            ))
            gap_ids = [
                feature_id for feature_id in source["feature_ids"]
                if feature_id not in covered
            ]
            last = final_rounds[-1]
            if not gap_ids:
                reason, next_state = "coverage_confirmed", None
                break
            if (
                len(final_rounds) >= 3
                or not last["selected_compare_evidence"]
                or not last["aggregate"]["documents"]
            ):
                reason, next_state = (
                    "max_rounds" if len(final_rounds) >= 3 else "no_relevant_candidates",
                    "manual_paper_fulltext",
                )
                break
            next_round_id = f"paper_round_{len(final_rounds) + 1:03d}"
            aggregate_key = f"paper-round:{M412B1_NAMESPACE}:{next_round_id}"
            aggregate_selected = _selection_json(
                database, workspace, case_id, aggregate_key,
            )
            if aggregate_selected is None:
                known_title_keys = sorted({
                    _paper_title_key(str(candidate["title"]))
                    for state in final_rounds
                    for candidate in state["candidates"]
                })
                loop_context = _m412a_paper_loop_context(
                    final_rounds, known_title_keys,
                    round_value_fn=_m412b1_round_value,
                    aggregate_namespace=M412B1_NAMESPACE,
                )
                paper_selection, paper_result, candidates = _paper_stage(
                    database, workspace, case_id, profile, routes, capacities,
                    paper_agent, paper_tools, runtime_candidates,
                    paper_round_id=next_round_id, paper_search_goal="novelty_search",
                    known_paper_ids=known_ids, known_dois=known_dois_value,
                    gap_context=None, paper_loop_context=loop_context,
                    known_title_keys=known_title_keys if next_round_id == "paper_round_003" else None,
                )
                paper_inputs = _paper_inputs(
                    database, workspace, case_id, next_round_id, "novelty_search",
                    known_ids, known_dois_value, None, loop_context,
                    known_title_keys=known_title_keys if next_round_id == "paper_round_003" else None,
                )
                _pscreen_stage(
                    database, workspace, case_id, profile, routes, capacities,
                    pscreen_agent, runtime_candidates,
                    paper_selection, paper_result, candidates,
                    source["feature_ids"], paper_inputs,
                    paper_round_id=next_round_id,
                )
                _run_m4_8(
                    database, workspace, case_id, profile, routes, capacities,
                    fetch_agent, compare_agent, anna_tools, pdf_tools, runtime_candidates,
                    paper_round_id=next_round_id, public_doi_tools=public_doi_tools,
                    defer_manual_barrier=True,
                )
            state = _m411_round_state(
                database, workspace, case_id, next_round_id,
                known_paper_ids=known_ids, known_dois=known_dois_value,
                aggregate_namespace=M412B1_NAMESPACE,
                defer_manual_barrier=True,
            )
            final_rounds.append(state)
            known_ids, known_dois_value = _m412a_known_inputs(
                known_ids, known_dois_value, state["candidates"],
            )

        terminal = _m412b1_loop_snapshot(
            case_id, source["feature_ids"], final_rounds, source["source_pointer"],
            phase="terminal", status="closed",
            termination_reason=reason, next_state=next_state,
        )
        required = [
            source["source_pointer"]["task_key"],
            *[
                pointer["task_key"]
                for state in final_rounds
                for pointer in (
                    [state["aggregate_pointer"]]
                    + list(state["selected_compare_evidence"])
                )
            ],
        ]
        _m412b1_persist_loop(
            database, workspace, case_id, routes["coordinator"], terminal, required,
            validated_rounds=final_rounds,
            input_known_paper_ids=source["input_known_ids"],
            input_known_dois=source["input_known_dois"],
        )
        current = terminal

    covered = set().union(*(
        set(item["coverage"]["covered_feature_ids"])
        for item in final_rounds
    ))
    covered_ids = [
        feature_id for feature_id in source["feature_ids"] if feature_id in covered
    ]
    gap_ids = [
        feature_id for feature_id in source["feature_ids"] if feature_id not in covered
    ]
    candidates = _m412b1_collect_manual_candidates(
        database, workspace, case_id, source["feature_ids"], gap_ids, final_rounds,
    )
    barrier = None if not candidates else _m412b1_barrier_snapshot(
        case_id, source["feature_ids"], gap_ids, candidates,
    )
    barrier_required = [M412B1_TASK_KEY]
    if barrier is not None:
        barrier_required.extend(
            pointer["task_key"]
            for item in barrier["selected"]
            for pointer in (
                [item["selected_h"]] + list(item["existing_compare"])
            )
        )
    barrier_selection = _m412b1_persist_barrier(
        database, workspace, case_id, routes["coordinator"], barrier,
        barrier_required,
    )
    if barrier_selection is not None:
        _update_case(database, case_id, "waiting_user", "manual_paper_pdf")
        status = "m4_12b1_manual_paper_fulltext"
    elif current["termination_reason"] == "coverage_confirmed":
        _update_case(database, case_id, "active", "m4_12b1_coverage_confirmed")
        status = "m4_12b1_coverage_confirmed"
    else:
        _update_case(database, case_id, "active", f"m4_12b1_{current['termination_reason']}")
        status = f"m4_12b1_{current['termination_reason']}"
    loop_selection = current_selection(database, case_id, M412B1_TASK_KEY)
    if loop_selection is None:
        raise M2Error("M4.12b1 selected paper loop is missing")
    return _m412a_return(
        case_id, loop_selection, current, status, barrier_selection,
    )


def _run_m4_5(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    m45_fetch_agent: Callable[[dict], object] | None,
    m45_compare_agent: Callable[[dict], object] | None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
) -> dict:
    chain = _m45_selected_chain(database, workspace, case_id, paper_round_id)
    snapshot = _m45_input_snapshot(chain, case_id)
    input_selection = _m45_freeze_input(
        database, workspace, case_id, routes["coordinator"], snapshot
    )
    input_selection = {**input_selection, "task_key": snapshot["task_key"]}
    fetch_value = _m45_fetch_stage(
        database, workspace, case_id, profile, routes, capacities,
        m45_fetch_agent, anna_tools, runtime_candidates,
        chain, input_selection,
    )
    if not isinstance(fetch_value, tuple):
        failure = fetch_value["result"]
        candidate_snapshot = _m45_candidate_snapshot(
            case_id, chain, input_selection, None, None,
            status=failure["status"], reason_code=failure["reason_code"],
        )
        candidate_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], candidate_snapshot,
            [input_selection["task_key"]],
        )
        barrier = _m45_barrier_snapshot(
            case_id, chain, input_selection, candidate_selection, candidate_snapshot,
            None, None, status="open", reason_code=failure["reason_code"],
        )
        barrier_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], barrier,
            [candidate_snapshot["task_key"]],
        )
        return {
            "case_id": case_id,
            "status": "m4_5_fetch_needs_normalization"
            if failure["status"] == "needs_normalization"
            else "m4_5_fetch_failed",
            "paper_round_id": paper_round_id,
            "doc_id": chain["doc_id"],
            "fetch_result_path": fetch_value["artifact"]["relative_path"],
            "fetch_result_sha256": fetch_value["artifact"]["sha256"],
            "barrier_path": barrier_selection["artifact_path"],
            "barrier_sha256": barrier_selection["artifact_sha256"],
            "deferred": barrier["deferred"],
        }
    fetch_selection, fetch_result = fetch_value
    compare_selection, compare_result = _m45_compare_stage(
        database, workspace, case_id, profile, routes, capacities,
        m45_compare_agent, runtime_candidates, chain, input_selection,
        fetch_selection, fetch_result,
    )
    candidate_snapshot = _m45_candidate_snapshot(
        case_id, chain, input_selection, fetch_selection, compare_selection,
        status="selected",
    )
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], candidate_snapshot,
        [input_selection["task_key"], fetch_selection["task_key"], compare_selection["task_key"]],
    )
    barrier = _m45_barrier_snapshot(
        case_id, chain, input_selection, candidate_selection, candidate_snapshot,
        fetch_selection, compare_selection, status="closed",
    )
    barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], barrier,
        [candidate_snapshot["task_key"]],
    )
    return {
        "case_id": case_id,
        "status": "m4_5_npl_fetch_compare_selected",
        "paper_round_id": paper_round_id,
        "doc_id": chain["doc_id"],
        "fetch_result_path": fetch_selection["artifact_path"],
        "fetch_result_sha256": fetch_selection["artifact_sha256"],
        "compare_result_path": compare_selection["artifact_path"],
        "compare_result_sha256": compare_selection["artifact_sha256"],
        "barrier_path": barrier_selection["artifact_path"],
        "barrier_sha256": barrier_selection["artifact_sha256"],
        "deferred": barrier["deferred"],
    }


def _run_m4_4(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    routes: Mapping[str, dict],
    capacities: Mapping[str, threading.BoundedSemaphore],
    paper_agent: Callable[[dict], object] | None,
    pscreen_agent: Callable[[dict], object] | None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    *,
    paper_round_id: str,
    paper_search_goal: str,
    known_paper_ids: Sequence[str],
    known_dois: Sequence[str],
    gap_context: Mapping[str, object] | None,
    paper_loop_context: Mapping[str, object] | None = None,
) -> dict:
    paper_selection, paper_result, candidates = _paper_stage(
        database, workspace, case_id, profile, routes, capacities,
        paper_agent, paper_tools, runtime_candidates,
        paper_round_id=paper_round_id, paper_search_goal=paper_search_goal,
        known_paper_ids=known_paper_ids, known_dois=known_dois,
        gap_context=gap_context,
        paper_loop_context=paper_loop_context,
    )
    paper_inputs = _paper_inputs(
        database, workspace, case_id, paper_round_id, paper_search_goal,
        known_paper_ids, known_dois, gap_context,
        paper_loop_context,
    )
    pscreen_selection, pscreen_result = _pscreen_stage(
        database, workspace, case_id, profile, routes, capacities,
        pscreen_agent, runtime_candidates,
        paper_selection, paper_result, candidates,
        [item["feature_id"] for item in paper_inputs["feature"]["features"]],
        paper_inputs,
        paper_round_id=paper_round_id,
    )
    paper_chain = _paper_selected(
        database, workspace, case_id, paper_round_id, paper_inputs,
    )
    if paper_chain is None:
        raise M2Error("selected Paper chain disappeared before M4.4 barrier")
    paper_selection, paper_result, candidates = paper_chain
    pscreen_chain = _pscreen_selected(
        database, workspace, case_id, paper_round_id,
        paper_selection, paper_result, candidates,
        [item["feature_id"] for item in paper_inputs["feature"]["features"]],
        paper_inputs,
    )
    if pscreen_chain is None:
        raise M2Error("selected PScreen chain disappeared before M4.4 barrier")
    pscreen_selection, pscreen_result = pscreen_chain
    candidate_snapshot = _m4_4_candidate_snapshot(
        case_id, paper_round_id, paper_selection, paper_result,
        pscreen_selection, pscreen_result, candidates,
    )
    candidate_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], candidate_snapshot,
        [f"paper:{paper_round_id}", f"pscreen:{paper_round_id}"],
    )
    round_snapshot = _m4_4_round_snapshot(
        case_id, paper_round_id, candidate_selection, candidate_snapshot,
        paper_selection, paper_result, pscreen_selection, pscreen_result,
    )
    round_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], round_snapshot,
        [candidate_snapshot["task_key"]],
    )
    barrier_snapshot = _m4_4_barrier_snapshot(
        case_id, paper_round_id, paper_selection, paper_result,
        pscreen_selection, pscreen_result, round_selection, round_snapshot,
    )
    barrier_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], barrier_snapshot,
        [round_snapshot["task_key"]],
    )
    return {
        "case_id": case_id,
        "status": "m4_4_paper_pscreen_barrier_closed",
        "paper_round_id": paper_round_id,
        "need_fulltext": barrier_snapshot["need_fulltext"],
        "blocked_fulltext": barrier_snapshot["blocked_fulltext"],
        "barrier_path": barrier_selection["artifact_path"],
        "barrier_sha256": barrier_selection["artifact_sha256"],
        "deferred": barrier_snapshot["deferred"],
    }


def _run_m4_1(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    agents: Mapping[str, Callable[[dict], object]],
    epo_search: Callable[[dict], object],
    fetch_source: Callable[[dict], object] | Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    prompts: Mapping[str, str],
    *,
    candidate_continuation: bool = False,
) -> dict:
    round_1_candidate_selection = round_1_candidate_snapshot = None
    if candidate_continuation:
        round_1, round_1_candidate_selection, round_1_candidate_snapshot = _run_m4_2_round(
            database, workspace, case_id, profile, routes, capacities, agents,
            epo_search, fetch_source, runtime_candidates, prompts,
            round_id="round_001", round_context=None,
        )
        round_1_snapshot = _m4_2_round_snapshot(
            case_id, round_1, round_1_candidate_selection, round_1_candidate_snapshot
        )
    else:
        round_1 = _m3_state(database, workspace, case_id)
        round_1_snapshot = _m4_1_round_snapshot(case_id, round_1)
    round_1_requirements = ["feature"]
    if round_1_candidate_snapshot is not None:
        round_1_requirements.append(round_1_candidate_snapshot["task_key"])
    if round_1["compare"] is not None:
        round_1_requirements.append(round_1["compare"][1]["task_key"])
    _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"],
        round_1_snapshot, round_1_requirements,
    )
    coverage = (
        _m4_2_coverage_snapshot(
            case_id, [round_1], round_1_candidate_selection, round_1_candidate_snapshot
        )
        if candidate_continuation
        else _m4_1_coverage_snapshot(case_id, [round_1])
    )
    if round_1["compare"] is None:
        coverage_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], coverage,
            ["round-state:round_001"],
        )
        return {
            "case_id": case_id,
            "status": (
                "m4_2_candidate_queue_exhausted"
                if candidate_continuation and round_1_candidate_snapshot["status"] == "exhausted"
                else "m4_2_round_barrier_open" if candidate_continuation
                else "m4_1_round_barrier_open"
            ),
            "barrier_path": coverage_selection["artifact_path"],
            "barrier_sha256": coverage_selection["artifact_sha256"],
        }
    if coverage["status"] == "closed":
        coverage_selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], coverage,
            ["round-state:round_001"],
        )
        return {
            "case_id": case_id,
            "status": "m4_2_coverage_closed" if candidate_continuation else "m4_1_coverage_closed",
            "rounds_completed": 1,
            "barrier_path": coverage_selection["artifact_path"],
            "barrier_sha256": coverage_selection["artifact_sha256"],
        }

    previous_selection = round_1["compare"][0]
    consumed_doc_ids = (
        [item["doc_id"] for item in round_1_candidate_snapshot["attempted"]]
        if candidate_continuation
        else [round_1["search"][1]["candidate"]["doc_id"]]
    )
    known_doc_ids = sorted({
        value for value in (
            *(_canonical_doc_id(doc_id) for doc_id in consumed_doc_ids),
            *(_canonical_doc_id(alias) for alias in _aliases(database, case_id)),
        ) if value is not None
    })
    round_context = {
        "round_id": "round_002",
        "search_goal": "gap_search",
        "source_round_id": "round_001",
        "target_feature_ids": coverage["gap_feature_ids"],
        "known_doc_ids": known_doc_ids,
        "previous_compare_path": previous_selection["artifact_path"],
        "previous_compare_sha256": previous_selection["artifact_sha256"],
    }
    existing_round_2 = _m3_state(database, workspace, case_id, "round_002", round_context)
    if existing_round_2["search"] is None:
        _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], coverage,
            ["round-state:round_001"],
        )
    round_2_candidate_selection = round_2_candidate_snapshot = None
    if candidate_continuation:
        round_2, round_2_candidate_selection, round_2_candidate_snapshot = _run_m4_2_round(
            database, workspace, case_id, profile, routes, capacities, agents,
            epo_search, fetch_source, runtime_candidates, prompts,
            round_id="round_002", round_context=round_context,
        )
        round_2_snapshot = _m4_2_round_snapshot(
            case_id, round_2, round_2_candidate_selection, round_2_candidate_snapshot
        )
    else:
        _run_m3(
            database, workspace, case_id, profile, routes, capacities, agents,
            epo_search, fetch_source, runtime_candidates, prompts,
            round_id="round_002", round_context=round_context,
        )
        round_2 = _m3_state(database, workspace, case_id, "round_002", round_context)
        round_2_snapshot = _m4_1_round_snapshot(case_id, round_2)
    round_2_requirements = ["feature"]
    if round_2_candidate_snapshot is not None:
        round_2_requirements.append(round_2_candidate_snapshot["task_key"])
    if round_2["compare"] is not None:
        round_2_requirements.append(round_2["compare"][1]["task_key"])
    _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"],
        round_2_snapshot, round_2_requirements,
    )
    coverage = (
        _m4_2_coverage_snapshot(
            case_id, [round_1, round_2],
            round_2_candidate_selection, round_2_candidate_snapshot,
        )
        if candidate_continuation
        else _m4_1_coverage_snapshot(case_id, [round_1, round_2])
    )
    coverage_selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], coverage,
        ["round-state:round_001", "round-state:round_002"],
    )
    return {
        "case_id": case_id,
        "status": (
            "m4_2_coverage_closed"
            if candidate_continuation and coverage["status"] == "closed"
            else "m4_2_candidate_queue_exhausted"
            if candidate_continuation and round_2_candidate_snapshot["status"] == "exhausted"
            else "m4_2_round_barrier_open"
            if candidate_continuation and round_2["compare"] is None
            else "m4_2_limit_reached" if candidate_continuation
            else "m4_1_coverage_closed" if coverage["status"] == "closed"
            else "m4_1_round_barrier_open" if round_2["compare"] is None
            else "m4_1_limit_reached"
        ),
        "rounds_completed": len(coverage["selected_compare_evidence"]),
        "barrier_path": coverage_selection["artifact_path"],
        "barrier_sha256": coverage_selection["artifact_sha256"],
    }


def _m51_pointer(selection: Mapping[str, object]) -> dict:
    return {
        "task_key": selection["task_key"],
        "attempt_id": selection["attempt_id"],
        "artifact_path": selection["artifact_path"],
        "artifact_sha256": selection["artifact_sha256"],
    }


def _m51_paper_search_completed_without_candidates(
    database: Path, workspace: Path, case_id: str, terminal: Mapping[str, object],
) -> bool:
    rounds = terminal.get("rounds")
    if not isinstance(rounds, list) or not rounds or not isinstance(rounds[-1], Mapping):
        raise M2Error("M5.1 Paper terminal rounds are invalid")
    last = rounds[-1]
    round_id = last.get("round_id")
    if not isinstance(round_id, str) or last.get("round_barrier") != "closed":
        raise M2Error("M5.1 Paper terminal round is invalid")
    pointer = _m411_pointer(
        database, workspace, case_id, last.get("selected_paper"),
        "M5.1 terminal Paper",
    )
    if pointer["task_key"] != f"paper:{round_id}":
        raise M2Error("M5.1 terminal Paper task is invalid")
    selected = _selection_json(database, workspace, case_id, pointer["task_key"])
    if selected is None or pointer != {
        "task_key": pointer["task_key"],
        **{key: selected[0][key] for key in (
            "attempt_id", "artifact_path", "artifact_sha256",
        )},
    }:
        raise M2Error("M5.1 terminal Paper selection changed")
    result = selected[1]
    chain = _paper_selected(database, workspace, case_id, round_id, {
        key: result.get(key)
        for key in ("paper_search_goal", "input_contract", "input_contract_sha256")
    })
    if chain is None:
        raise M2Error("M5.1 terminal Paper selection is missing")
    _selection, result, candidates = chain
    return (
        not candidates
        and result["candidate_count"] == 0
        and result["excluded_duplicate_count"] == 0
        and isinstance(result["successful_tool_call_count"], int)
        and not isinstance(result["successful_tool_call_count"], bool)
        and result["successful_tool_call_count"] > 0
    )


def _m51_gate(
    database: Path, workspace: Path, case_id: str,
) -> tuple[bool, str | None, str | None]:
    terminal_keys = (
        M412B2_TASK_KEY, M412B1_TASK_KEY, M412A_TASK_KEY,
        "barrier:paper-loop", "barrier:patent-coverage",
    )
    for task_key in (M412B2_TASK_KEY, M412B1_MANUAL_TASK_KEY):
        selected = _selection_json(database, workspace, case_id, task_key)
        if selected is None:
            continue
        value = selected[1]
        if task_key == M412B1_MANUAL_TASK_KEY:
            return False, "manual_paper_pdf", "incomplete"
        if value.get("status") != "closed" or value.get("coverage_status") != "complete":
            return False, value.get("termination_reason") or "incomplete", "incomplete"
        return True, None, "complete"
    for task_key in terminal_keys[1:]:
        selected = _selection_json(database, workspace, case_id, task_key)
        if selected is None:
            continue
        value = selected[1]
        if (
            task_key == M412B1_TASK_KEY
            and value.get("phase") == "terminal"
            and value.get("status") == "closed"
            and value.get("termination_reason") == "no_relevant_candidates"
            and _m51_paper_search_completed_without_candidates(
                database, workspace, case_id, value,
            )
        ):
            return True, None, "complete"
        if task_key == "barrier:paper-loop":
            complete = value.get("status") == "closed" and not value.get("gap_feature_ids")
        elif task_key == "barrier:patent-coverage":
            complete = value.get("status") == "closed" and not value.get("gap_feature_ids")
        else:
            complete = (
                value.get("phase") == "terminal"
                and value.get("status") == "closed"
                and value.get("coverage_status") == "complete"
                and not value.get("gap_feature_ids")
            )
        return (
            (True, None, "complete")
            if complete
            else (False, value.get("termination_reason") or "incomplete", "incomplete")
        )
    return False, "m4_terminal", None


def _m51_compare_entry(
    database: Path, workspace: Path, case_id: str,
    task_key: str, selection: Mapping[str, object], result: Mapping[str, object],
    feature_ids: Sequence[str],
) -> dict:
    if result.get("case_id") != case_id or result.get("task_key") != task_key:
        raise M2Error("M5.1 selected Compare identity is invalid")
    packet_path = result.get("packet_path")
    packet_sha256 = result.get("packet_sha256")
    if not isinstance(packet_path, str) or not isinstance(packet_sha256, str):
        raise M2Error("M5.1 selected Compare packet pointer is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, packet_path, packet_sha256,
    )
    if packet_artifact["task_key"] != task_key or packet_artifact["attempt_id"] != selection["attempt_id"]:
        raise M2Error("M5.1 Compare packet belongs to another attempt")
    packet = json.loads(
        (workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8")
    )
    packet_inputs = packet.get("inputs")
    if not isinstance(packet_inputs, Mapping):
        raise M2Error("M5.1 Compare packet inputs are invalid")
    fulltext_path = result.get("fulltext_path")
    fulltext_sha256 = result.get("fulltext_sha256")
    if not isinstance(fulltext_path, str) or not isinstance(fulltext_sha256, str):
        fulltext = packet_inputs.get("fulltext")
        if not isinstance(fulltext, (list, tuple)) or len(fulltext) != 2:
            raise M2Error("M5.1 Compare fulltext pointer is invalid")
        fulltext_path, fulltext_sha256 = fulltext
    _registered_artifact(database, workspace, case_id, fulltext_path, fulltext_sha256)
    document_id = next(
        (result.get(key) for key in ("external_doc_id", "source_doc_id", "doc_id")
         if isinstance(result.get(key), str) and result.get(key)),
        None,
    )
    if document_id is None:
        raise M2Error("M5.1 Compare document identity is missing")
    comparisons = result.get("feature_comparisons")
    if not isinstance(comparisons, list) or not comparisons:
        raise M2Error("M5.1 Compare feature comparisons are missing")
    seen = set()
    for item in comparisons:
        if not isinstance(item, Mapping):
            raise M2Error("M5.1 Compare feature comparison is invalid")
        feature_id = item.get("feature_id")
        if feature_id not in feature_ids or feature_id in seen:
            raise M2Error("M5.1 Compare feature order is invalid")
        if item.get("conclusion") not in {"disclosed", "not_disclosed", "uncertain"}:
            raise M2Error("M5.1 Compare conclusion is invalid")
        evidence = item.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise M2Error("M5.1 Compare evidence is missing")
        seen.add(feature_id)
    if task_key.startswith("compare:") and seen != set(feature_ids):
        raise M2Error("M5.1 patent Compare does not cover every Feature")
    return {
        "task_key": task_key,
        "attempt_id": selection["attempt_id"],
        "artifact_path": selection["artifact_path"],
        "artifact_sha256": selection["artifact_sha256"],
        "document_id": document_id,
        "fulltext": {"path": fulltext_path, "sha256": fulltext_sha256},
        "feature_ids": [item["feature_id"] for item in comparisons],
    }


def _m51_selected_compares(
    database: Path, workspace: Path, case_id: str,
    feature_ids: Sequence[str],
) -> list[dict]:
    with closing(sqlite3.connect(database)) as connection:
        task_keys = [row[0] for row in connection.execute(
            "SELECT task_key FROM tasks WHERE case_id = ? AND role = 'compare' ORDER BY task_key",
            (case_id,),
        )]
    entries = []
    for task_key in task_keys:
        selected = _selection_json(database, workspace, case_id, task_key)
        if selected is None:
            continue
        entries.append(_m51_compare_entry(
            database, workspace, case_id, task_key, selected[0], selected[1], feature_ids,
        ))
    if not entries:
        raise M2Error("M5.1 requires at least one selected completed Compare")
    return sorted(entries, key=lambda item: (item["document_id"].casefold(), item["task_key"]))


def _m51_build_packet(
    database: Path, workspace: Path, case_id: str,
) -> tuple[dict, list[str]]:
    _m3_inputs(database, workspace, case_id)
    task = _selection_json(database, workspace, case_id, "task-info")
    feature = _selection_json(database, workspace, case_id, "feature")
    if task is None or feature is None:
        raise M2Error("M5.1 selected inputs are incomplete")
    task_selection, task_value = task
    feature_selection, feature_value = feature
    feature_ids = [item["feature_id"] for item in feature_value["features"]]
    compares = _m51_selected_compares(database, workspace, case_id, feature_ids)
    packet_inputs = {
        "task_info": [task_selection["artifact_path"], task_selection["artifact_sha256"]],
        "feature": [feature_selection["artifact_path"], feature_selection["artifact_sha256"]],
    }
    for index, compare in enumerate(compares, 1):
        packet_inputs[f"compare_{index:03d}"] = [
            compare["artifact_path"], compare["artifact_sha256"],
        ]
        packet_inputs[f"fulltext_{index:03d}"] = [
            compare["fulltext"]["path"], compare["fulltext"]["sha256"],
        ]
    packet = {
        "schema_version": M51_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": M51_TASK_KEY,
        "feature_order": feature_ids,
        "claim_numbers": [item["claim_number"] for item in task_value["claims"]],
        "feature_claims": {
            item["feature_id"]: item["source_claim"]
            for item in feature_value["features"]
        },
        "selected_task_info": _m51_pointer({**task_selection, "task_key": "task-info"}),
        "selected_feature": _m51_pointer({**feature_selection, "task_key": "feature"}),
        "inputs": packet_inputs,
        "compares": compares,
    }
    return packet, ["task-info", "feature", *(item["task_key"] for item in compares)]


def _m51_validate_evidence_ref(
    reference: object, compares: Mapping[str, Mapping[str, object]],
) -> None:
    if not isinstance(reference, Mapping) or set(reference) != {
        "document_id", "compare_task_key", "fulltext_path",
    }:
        raise M2Error("Judge evidence reference is invalid")
    compare = compares.get(reference["compare_task_key"])
    if compare is None or reference["document_id"] != compare["document_id"]:
        raise M2Error("Judge evidence reference is not in the input packet")
    if reference["fulltext_path"] != compare["fulltext"]["path"]:
        raise M2Error("Judge evidence reference fulltext is not selected")


def _m51_document_ids(value: object) -> list[str]:
    if not isinstance(value, Mapping) or set(value) != {
        "document_ids", "feature_ids", "reasoning",
    }:
        raise M2Error("Judge combination schema is invalid")
    document_ids = value["document_ids"]
    if (
        not isinstance(document_ids, list)
        or not document_ids
        or any(not isinstance(item, str) or not item.strip() for item in document_ids)
        or len(set(document_ids)) != len(document_ids)
    ):
        raise M2Error("Judge combination document IDs are invalid")
    return list(document_ids)


def _m51_validate_combination(
    value: object,
    allowed_documents: set[str],
    allowed_features: Sequence[str],
) -> dict:
    document_ids = _m51_document_ids(value)
    if set(document_ids) - allowed_documents:
        raise M2Error("Judge combination references document outside input packet")
    feature_ids = value["feature_ids"]
    if (
        not isinstance(feature_ids, list)
        or not feature_ids
        or any(not isinstance(item, str) or not item.strip() for item in feature_ids)
        or len(set(feature_ids)) != len(feature_ids)
        or not set(feature_ids) <= set(allowed_features)
    ):
        raise M2Error("Judge combination Feature binding is invalid")
    reasoning = value["reasoning"]
    if not isinstance(reasoning, str) or not reasoning.strip():
        raise M2Error("Judge combination reasoning is required")
    return {
        "document_ids": document_ids,
        "feature_ids": list(feature_ids),
        "reasoning": reasoning,
    }


def _m51_validate_submission(value: object, packet: Mapping[str, object]) -> dict:
    if not isinstance(value, Mapping) or set(value) != {"claims", "needs_common_knowledge"}:
        raise M2Error("Judge result schema is invalid")
    claims = value["claims"]
    claim_numbers = packet["claim_numbers"]
    feature_ids = packet["feature_order"]
    request = value["needs_common_knowledge"]
    if request is not None:
        if not isinstance(request, Mapping) or set(request) != {"features", "reasoning"}:
            raise M2Error("Judge common-knowledge request schema is invalid")
        features = request["features"]
        if not isinstance(features, list) or not 1 <= len(features) <= 3:
            raise M2Error("Judge common-knowledge requests must contain one to three Features")
        seen_features = set()
        for item in features:
            if not isinstance(item, Mapping) or set(item) != {"feature_id", "request"}:
                raise M2Error("Judge common-knowledge request item is invalid")
            if item["feature_id"] not in feature_ids or item["feature_id"] in seen_features:
                raise M2Error("Judge common-knowledge request Feature is invalid")
            if not isinstance(item["request"], str) or not item["request"].strip():
                raise M2Error("Judge common-knowledge request text is required")
            seen_features.add(item["feature_id"])
        if not isinstance(request["reasoning"], str) or not request["reasoning"].strip():
            raise M2Error("Judge common-knowledge request reasoning is required")
        if not isinstance(claims, list):
            raise M2Error("Judge claims must be a list")
        return json.loads(json.dumps(value, ensure_ascii=False))
    if not isinstance(claims, list) or not claims:
        raise M2Error("Judge claims must be a non-empty list")
    compares = {item["task_key"]: item for item in packet["compares"]}
    allowed_documents = {item["document_id"] for item in packet["compares"]}
    normalized_claims = []
    seen_claims = set()
    for claim in claims:
        if not isinstance(claim, Mapping) or set(claim) != {
            "claim_number", "novelty", "inventive_step", "adopted_documents",
            "combinations", "reasoning", "feature_conclusions", "evidence_refs",
        }:
            raise M2Error("Judge claim schema is invalid")
        number = claim["claim_number"]
        if number not in claim_numbers or number in seen_claims:
            raise M2Error("Judge claim coverage is invalid")
        if claim["novelty"] not in {"novel", "not_novel", "uncertain"}:
            raise M2Error("Judge novelty conclusion is invalid")
        if claim["inventive_step"] not in {"inventive", "not_inventive", "uncertain"}:
            raise M2Error("Judge inventive-step conclusion is invalid")
        if not isinstance(claim["reasoning"], str) or not claim["reasoning"].strip():
            raise M2Error("Judge claim reasoning is required")
        if not isinstance(claim["adopted_documents"], list) or any(
            not isinstance(item, str) for item in claim["adopted_documents"]
        ):
            raise M2Error("Judge adopted documents are invalid")
        if not isinstance(claim["combinations"], list):
            raise M2Error("Judge combinations are invalid")
        if set(claim["adopted_documents"]) - allowed_documents:
            raise M2Error("Judge references document outside input packet")
        feature_conclusions = claim["feature_conclusions"]
        expected_feature_ids = [
            feature_id for feature_id in feature_ids
            if packet["feature_claims"].get(feature_id) == number
        ]
        if not expected_feature_ids:
            expected_feature_ids = list(feature_ids)
        combinations = [
            _m51_validate_combination(
                combination, allowed_documents, expected_feature_ids,
            )
            for combination in claim["combinations"]
        ]
        if not isinstance(feature_conclusions, list) or {
            item.get("feature_id") for item in feature_conclusions
            if isinstance(item, Mapping)
        } != set(expected_feature_ids) or [
            item.get("feature_id") for item in feature_conclusions
            if isinstance(item, Mapping)
        ] != expected_feature_ids:
            raise M2Error("Judge must conclude every selected Feature")
        feature_novelties = []
        feature_inventive_steps = []
        for conclusion in feature_conclusions:
            if not isinstance(conclusion, Mapping) or set(conclusion) != {
                "feature_id", "novelty", "inventive_step", "reasoning", "evidence_refs",
            }:
                raise M2Error("Judge feature conclusion is invalid")
            if conclusion["feature_id"] not in feature_ids:
                raise M2Error("Judge feature conclusion references an unknown Feature")
            if conclusion["novelty"] not in {"novel", "not_novel", "uncertain"}:
                raise M2Error("Judge feature novelty conclusion is invalid")
            if conclusion["inventive_step"] not in {"inventive", "not_inventive", "uncertain"}:
                raise M2Error("Judge feature inventive-step conclusion is invalid")
            if not isinstance(conclusion["reasoning"], str) or not conclusion["reasoning"].strip():
                raise M2Error("Judge feature reasoning is required")
            if not isinstance(conclusion["evidence_refs"], list) or not conclusion["evidence_refs"]:
                raise M2Error("Judge feature evidence is required")
            for reference in conclusion["evidence_refs"]:
                _m51_validate_evidence_ref(reference, compares)
            feature_novelties.append(conclusion["novelty"])
            feature_inventive_steps.append(conclusion["inventive_step"])
        expected_novelty = (
            "novel" if "novel" in feature_novelties
            else "not_novel" if all(item == "not_novel" for item in feature_novelties)
            else "uncertain"
        )
        if claim["novelty"] != expected_novelty:
            raise M2Error("Judge novelty conclusion is inconsistent with Feature conclusions")
        if claim["inventive_step"] == "not_inventive" and "inventive" in feature_inventive_steps:
            raise M2Error("Judge inventive-step conclusion is inconsistent with Feature conclusions")
        if claim["inventive_step"] == "inventive" and (
            "inventive" not in feature_inventive_steps and not combinations
        ):
            raise M2Error("Judge inventive-step conclusion lacks Feature or combination support")
        if claim["inventive_step"] == "not_inventive" and (
            "not_inventive" not in feature_inventive_steps and not combinations
        ):
            raise M2Error("Judge inventive-step conclusion lacks Feature or combination support")
        if not isinstance(claim["evidence_refs"], list) or not claim["evidence_refs"]:
            raise M2Error("Judge claim evidence is required")
        for reference in claim["evidence_refs"]:
            _m51_validate_evidence_ref(reference, compares)
        normalized_claims.append({**claim, "combinations": combinations})
        seen_claims.add(number)
    if set(claim_numbers) != seen_claims:
        raise M2Error("Judge must conclude every selected claim")
    return json.loads(json.dumps({**value, "claims": normalized_claims}, ensure_ascii=False))


def _run_m5_1(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    judge_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
) -> dict:
    ready, reason, coverage_status = _m51_gate(database, workspace, case_id)
    if not ready:
        return {
            "case_id": case_id,
            "status": "waiting_incomplete" if coverage_status == "incomplete" else "waiting_m4_terminal",
            "waiting_input_type": reason,
            "coverage_status": coverage_status or "incomplete",
            "judge_calls": 0,
        }
    if profile == "fixture" and not callable(judge_agent):
        raise M2Error("M5.1 fixture requires a Judge agent")
    if profile == "formal" and (
        runtime_candidates is None or "judge" not in runtime_candidates
    ):
        raise M2Error("M5.1 formal model candidates are not configured")
    packet, required_task_keys = _m51_build_packet(database, workspace, case_id)
    selected = _selection_json(database, workspace, case_id, M51_TASK_KEY)
    if selected is not None:
        _selection, value = selected
        packet_artifact = _registered_artifact(
            database, workspace, case_id, value["packet_path"], value["packet_sha256"],
        )
        existing_packet = json.loads(
            (workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8")
        )
        if existing_packet == packet:
            if value.get("status") == "deferred" and value.get("needs_common_knowledge") is not None:
                _update_case(database, case_id, "waiting_user", "m5_1_common_knowledge")
                return {
                    "case_id": case_id,
                    "status": "deferred_common_knowledge",
                    "waiting_input_type": "common_knowledge_evidence",
                    "judge_result_path": _selection["artifact_path"],
                    "judge_result_sha256": _selection["artifact_sha256"],
                    "judge_calls": 0,
                }
            if value.get("status") != "completed" or value.get("needs_common_knowledge") is not None:
                raise M2Error("selected Judge result is not complete")
            return {
                "case_id": case_id,
                "status": "m5_1_judge_reused",
                "task_key": M51_TASK_KEY,
                "judge_calls": 0,
            }

    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        packet_artifact = _register_json(
            database, workspace, case_id, M51_TASK_KEY, context["_attempt_id"],
            context["_attempt_dir"], "input_packet.json", "judge_input_packet", packet,
        )
        allowed = {
            packet_artifact["relative_path"]: packet_artifact["sha256"],
            **{path: sha256 for path, sha256 in packet["inputs"].values()},
        }
        calls = {"seq": 0}
        reads = set()
        submission = {}

        def read_file(relative_path: str) -> str:
            if relative_path not in allowed:
                raise _AgentReadPathError("Judge read_file path is not Runner-approved")
            _registered_artifact(
                database, workspace, case_id, relative_path, allowed[relative_path],
            )
            calls["seq"] += 1
            value = _read_agent_file(
                workspace, context, M51_TASK_KEY, calls["seq"], relative_path,
            )
            reads.add(relative_path)
            return value

        def submit_judge(value: dict) -> dict:
            if "value" in submission:
                raise M2Error("Judge submit_judge may be called only once")
            calls["seq"] += 1
            _record_tool_start(
                database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                "submit_judge", execution_profile=profile,
                args={"result_sha256": hashlib.sha256(
                    json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()},
            )
            try:
                normalized = _m51_validate_submission(value, packet)
            except Exception as error:
                _record_tool_end(
                    database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                    {"status": "failed", "error": "judge_result_invalid"},
                    error_class="judge_result_invalid",
                )
                rejections = int(submission.get("rejections", 0)) + 1
                submission["rejections"] = rejections
                if profile == "formal" and rejections <= 2:
                    return {
                        "status": "rejected",
                        "error": str(error) if isinstance(error, M2Error)
                        else "Judge result is invalid",
                    }
                raise error
            _record_tool_end(
                database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                {"status": "success"},
                result_summary={"status": "submitted"},
            )
            submission["value"] = normalized
            context["_judge_submission_value"] = normalized
            context["_judge_submission"] = normalized
            return {"status": "submitted"}

        value_context = {
            **context,
            "packet": packet,
            "packet_path": packet_artifact["relative_path"],
            "packet_sha256": packet_artifact["sha256"],
            "read_file": read_file,
            "submit_judge": submit_judge,
        }
        agent(value_context)
        if reads != set(allowed):
            raise _M3RequiredArtifactReadError("Judge required artifact reads were incomplete")
        if "value" not in submission:
            raise M2Error("Judge Agent returned without submit_judge")
        return submission["value"]

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, M51_TASK_KEY,
        _judge_route(routes), profile, capacities["judge"], invoke, judge_agent,
        None if runtime_candidates is None else runtime_candidates.get("judge"),
        _judge_prompt(),
        {"packet": packet},
        role="judge", agent_factory=create_langchain_judge_agent,
    )
    try:
        normalized = _m51_validate_submission(value, packet)
        result = {
            "schema_version": M51_SCHEMA_VERSION,
            "case_id": case_id,
            "task_key": M51_TASK_KEY,
            "status": (
                "deferred" if normalized["needs_common_knowledge"] is not None
                else "completed"
            ),
            "packet_path": f"{attempt_dir}/input_packet.json",
            "packet_sha256": sha256_file(workspace / f"{attempt_dir}/input_packet.json")[0],
            "claims": normalized["claims"],
            "needs_common_knowledge": normalized["needs_common_knowledge"],
        }
        artifact = _register_json(
            database, workspace, case_id, M51_TASK_KEY, attempt_id, attempt_dir,
            "result.json", "judge_result", result,
        )
    except Exception:
        terminate_attempt(
            database, case_id, M51_TASK_KEY, attempt_id, "failed",
            error_class="judge_validation_failed",
        )
        raise
    terminate_attempt(database, case_id, M51_TASK_KEY, attempt_id, "completed")
    if result["status"] == "deferred":
        select_attempt(
            database, workspace, case_id, M51_TASK_KEY, attempt_id,
            artifact["relative_path"], artifact["sha256"], actor="coordinator",
            expected_role="judge", required_task_keys=required_task_keys,
        )
        _update_case(database, case_id, "waiting_user", "m5_1_common_knowledge")
        return {
            "case_id": case_id,
            "status": "deferred_common_knowledge",
            "waiting_input_type": "common_knowledge_evidence",
            "judge_result_path": artifact["relative_path"],
            "judge_result_sha256": artifact["sha256"],
            "judge_calls": 1,
        }
    select_attempt(
        database, workspace, case_id, M51_TASK_KEY, attempt_id,
        artifact["relative_path"], artifact["sha256"], actor="coordinator",
        expected_role="judge", required_task_keys=required_task_keys,
    )
    _update_case(database, case_id, "active", "m5_1_judge_selected")
    return {
        "case_id": case_id,
        "status": "m5_1_judge_selected",
        "task_key": M51_TASK_KEY,
        "judge_calls": 1,
    }


def _m52_selected_input(
    database: Path, workspace: Path, case_id: str,
) -> tuple[dict, dict, dict, dict, list[str]] | None:
    selected = _selection_json(database, workspace, case_id, M51_TASK_KEY)
    if selected is None:
        return None
    selection, result = selected
    if result.get("status") != "deferred" or result.get("needs_common_knowledge") is None:
        return None
    packet_path = result.get("packet_path")
    packet_sha256 = result.get("packet_sha256")
    if not isinstance(packet_path, str) or not isinstance(packet_sha256, str):
        raise M2Error("M5.2 selected Judge packet pointer is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, packet_path, packet_sha256,
    )
    if (
        packet_artifact["task_key"] != M51_TASK_KEY
        or packet_artifact["attempt_id"] != selection["attempt_id"]
    ):
        raise M2Error("M5.2 selected Judge packet belongs to another attempt")
    try:
        packet = json.loads(
            (workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("M5.2 selected Judge packet is unreadable") from error
    value = {
        "claims": result.get("claims"),
        "needs_common_knowledge": result.get("needs_common_knowledge"),
    }
    normalized = _m51_validate_submission(value, packet)
    request = normalized["needs_common_knowledge"]
    if request is None:
        return None
    compares = packet.get("compares")
    if (
        not isinstance(compares, list) or not compares
        or any(not isinstance(item, Mapping) for item in compares)
    ):
        raise M2Error("M5.2 selected Judge packet has no Compare inputs")
    return selection, result, packet, normalized


def _m52_contract(
    case_id: str, selection: Mapping[str, object], result: Mapping[str, object],
    packet: Mapping[str, object], normalized: Mapping[str, object],
) -> tuple[dict, str]:
    compares = packet["compares"]
    request = normalized["needs_common_knowledge"]
    contract = {
        "schema_version": M52_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": M52_TASK_KEY,
        "selected_judge": _m51_pointer({**selection, "task_key": M51_TASK_KEY}),
        "judge_result": {
            "path": result["packet_path"],
            "sha256": result["packet_sha256"],
        },
        "requests": request["features"],
        "excluded_doc_ids": sorted(item["document_id"] for item in compares),
        "max_rounds": M52_MAX_ROUNDS,
        "max_evidence_per_request": M52_MAX_EVIDENCE_PER_REQUEST,
    }
    digest = hashlib.sha256(
        json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return contract, digest


def _m52_response(
    case_id: str, selection: Mapping[str, object], snapshot: Mapping[str, object],
) -> dict:
    status = snapshot["status"]
    if status == "judge_selected":
        public_status = "m5_2_judge_selected"
        judge_calls = 1
    elif status == "model_error":
        public_status = "m5_2_model_error"
        judge_calls = 0
    else:
        public_status = (
            "common_knowledge_exhausted"
            if snapshot.get("termination_reason") == "max_rounds"
            else "waiting_common_knowledge"
        )
        judge_calls = 0
    return {
        "case_id": case_id,
        "status": public_status,
        "task_key": M52_TASK_KEY,
        "packet_path": selection["artifact_path"],
        "packet_sha256": selection["artifact_sha256"],
        "evidence_count": len(snapshot.get("evidence", [])),
        "judge_calls": judge_calls,
        **(
            {"waiting_input_type": "common_knowledge_evidence"}
            if status == "waiting" else {}
        ),
        **(
            {"error_class": snapshot.get("error_class", "m52_model_error")}
            if status == "model_error" else {}
        ),
    }


def _m52_error(
    database: Path, workspace: Path, case_id: str, route: Mapping[str, object],
    plan: Mapping[str, object], cycles: Sequence[Mapping[str, object]],
    evidence: Sequence[Mapping[str, object]], error_class: str,
) -> None:
    snapshot = {
        **dict(plan),
        "status": "model_error",
        "cycles": list(cycles),
        "evidence": list(evidence),
        "error_class": error_class,
    }
    _persist_m4_1_snapshot(
        database, workspace, case_id, route, snapshot,
        [M51_TASK_KEY, *sorted({
            item["compare"]["task_key"] for item in cycles
            if isinstance(item.get("compare"), Mapping)
        })],
    )
    _update_case(database, case_id, "waiting_user", "m5_2_model_error")
    raise M2Error(error_class) from None


def _m52_judge(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    packet: Mapping[str, object], judge_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
) -> tuple[dict, str, str]:
    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        packet_artifact = _register_json(
            database, workspace, case_id, M51_TASK_KEY, context["_attempt_id"],
            context["_attempt_dir"], "input_packet.json", "judge_input_packet", packet,
        )
        allowed = {packet_artifact["relative_path"]: packet_artifact["sha256"]}
        for value in packet["inputs"].values():
            allowed[value[0]] = value[1]
        calls = {"seq": 0}
        reads = set()
        submission = {}

        def read_file(relative_path: str) -> str:
            if relative_path not in allowed:
                raise _AgentReadPathError("Judge read_file path is not Runner-approved")
            _registered_artifact(
                database, workspace, case_id, relative_path, allowed[relative_path],
            )
            calls["seq"] += 1
            value = _read_agent_file(
                workspace, context, M51_TASK_KEY, calls["seq"], relative_path,
            )
            reads.add(relative_path)
            return value

        def submit_judge(value: dict) -> dict:
            if "value" in submission:
                raise M2Error("Judge submit_judge may be called only once")
            calls["seq"] += 1
            _record_tool_start(
                database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                "submit_judge", execution_profile=profile,
                args={"result_sha256": hashlib.sha256(
                    json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
                ).hexdigest()},
            )
            try:
                normalized = _m51_validate_submission(value, packet)
            except Exception as error:
                _record_tool_end(
                    database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                    {"status": "failed", "error": "judge_result_invalid"},
                    error_class="judge_result_invalid",
                )
                raise error
            _record_tool_end(
                database, case_id, M51_TASK_KEY, context["_attempt_id"], calls["seq"],
                {"status": "success"}, result_summary={"status": "submitted"},
            )
            submission["value"] = normalized
            return {"status": "submitted"}

        value_context = {
            **context,
            "packet": packet,
            "packet_path": packet_artifact["relative_path"],
            "packet_sha256": packet_artifact["sha256"],
            "read_file": read_file,
            "submit_judge": submit_judge,
        }
        agent(value_context)
        if reads != set(allowed):
            raise _M3RequiredArtifactReadError("Judge required artifact reads were incomplete")
        if "value" not in submission:
            raise M2Error("Judge Agent returned without submit_judge")
        return submission["value"]

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, M51_TASK_KEY,
        _judge_route(routes), profile, capacities["judge"], invoke, judge_agent,
        None if runtime_candidates is None else runtime_candidates.get("judge"),
        _judge_prompt() + "\n\nM5.2 RUNTIME OVERLAY: use the new common-knowledge Compare/fulltext inputs as evidence; the original Judge Compare inputs remain context and may not be relabeled as common knowledge.",
        {"packet": packet}, role="judge", agent_factory=create_langchain_judge_agent,
    )
    try:
        normalized = _m51_validate_submission(value, packet)
    except Exception:
        terminate_attempt(
            database, case_id, M51_TASK_KEY, attempt_id, "failed",
            error_class="judge_validation_failed",
        )
        raise
    return normalized, attempt_id, attempt_dir


def _m52_judge_packet(
    packet: Mapping[str, object], evidence: Sequence[Mapping[str, object]],
) -> tuple[dict, list[str]]:
    updated = json.loads(json.dumps(packet, ensure_ascii=False))
    updated["common_knowledge"] = {
        "schema_version": M52_SCHEMA_VERSION,
        "cycle_limit": M52_MAX_ROUNDS,
        "evidence_limit_per_request": M52_MAX_EVIDENCE_PER_REQUEST,
        "evidence": [],
    }
    required = ["task-info", "feature"]
    for item in packet["compares"]:
        required.append(item["task_key"])
    for index, item in enumerate(evidence, 1):
        compare = dict(item["compare"])
        compare.update({
            "evidence_type": "common_knowledge",
            "request_feature_id": item["feature_id"],
            "cycle": item["cycle"],
        })
        updated["compares"].append(compare)
        compare_key = f"common_knowledge_compare_{index:03d}"
        fulltext_key = f"common_knowledge_fulltext_{index:03d}"
        updated["inputs"][compare_key] = [
            compare["artifact_path"], compare["artifact_sha256"],
        ]
        updated["inputs"][fulltext_key] = [
            compare["fulltext"]["path"], compare["fulltext"]["sha256"],
        ]
        updated["common_knowledge"]["evidence"].append({
            "feature_id": item["feature_id"],
            "cycle": item["cycle"],
            "compare_task_key": compare["task_key"],
            "document_id": compare["document_id"],
        })
        required.append(compare["task_key"])
    return updated, required


def _m52_resume_pending_judge(
    database: Path, workspace: Path, case_id: str,
    route: Mapping[str, object], current: tuple[dict, dict],
    current_m51: tuple[dict, dict] | None,
) -> dict:
    try:
        snapshot = current[1]
        if snapshot.get("status") != "judge_selection_pending":
            raise M2Error("M5.2 recovery snapshot is not pending Judge selection")

        def read_pointer(pointer: object, task_key: str, label: str) -> tuple[dict, dict]:
            if (
                not isinstance(pointer, Mapping)
                or pointer.get("task_key") != task_key
                or any(
                    not isinstance(pointer.get(field), str) or not pointer[field]
                    for field in ("attempt_id", "artifact_path", "artifact_sha256")
                )
            ):
                raise M2Error(f"M5.2 {label} pointer is invalid")
            artifact = _registered_artifact(
                database, workspace, case_id,
                pointer["artifact_path"], pointer["artifact_sha256"],
            )
            if (
                artifact["task_key"] != task_key
                or artifact["attempt_id"] != pointer["attempt_id"]
            ):
                raise M2Error(f"M5.2 {label} belongs to another attempt")
            try:
                value = json.loads(
                    (workspace / artifact["relative_path"]).read_text(encoding="utf-8")
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise M2Error(f"M5.2 {label} is unreadable") from error
            if not isinstance(value, dict):
                raise M2Error(f"M5.2 {label} must be an object")
            return artifact, value

        contract = snapshot.get("input_contract")
        if not isinstance(contract, Mapping):
            raise M2Error("M5.2 recovery contract is invalid")
        source_pointer = contract.get("selected_judge")
        _source_artifact, source_result = read_pointer(
            source_pointer, M51_TASK_KEY, "source Judge result",
        )
        if (
            source_result.get("case_id") != case_id
            or source_result.get("task_key") != M51_TASK_KEY
            or source_result.get("status") != "deferred"
            or source_result.get("needs_common_knowledge") is None
        ):
            raise M2Error("M5.2 source Judge result is not the deferred input")
        source_packet_pointer = {
            "task_key": M51_TASK_KEY,
            "attempt_id": source_pointer["attempt_id"],
            "artifact_path": source_result.get("packet_path"),
            "artifact_sha256": source_result.get("packet_sha256"),
        }
        _source_packet_artifact, source_packet = read_pointer(
            source_packet_pointer, M51_TASK_KEY, "source Judge packet",
        )
        source_normalized = _m51_validate_submission({
            "claims": source_result.get("claims"),
            "needs_common_knowledge": source_result.get("needs_common_knowledge"),
        }, source_packet)
        expected_contract, expected_input_sha256 = _m52_contract(
            case_id,
            {**dict(source_pointer), "task_key": M51_TASK_KEY},
            source_result,
            source_packet,
            source_normalized,
        )
        if (
            dict(contract) != expected_contract
            or snapshot.get("input_sha256") != expected_input_sha256
        ):
            raise M2Error("M5.2 recovery contract does not match its source Judge")

        requests = expected_contract["requests"]
        if not isinstance(requests, list) or not requests:
            raise M2Error("M5.2 recovery requests are invalid")
        request_order = {}
        for index, request in enumerate(requests, 1):
            if not isinstance(request, Mapping) or not isinstance(request.get("feature_id"), str):
                raise M2Error("M5.2 recovery request is invalid")
            feature_id = request["feature_id"]
            if feature_id in request_order:
                raise M2Error("M5.2 recovery requests contain duplicate Features")
            request_order[feature_id] = index

        evidence = snapshot.get("evidence")
        cycles = snapshot.get("cycles")
        if not isinstance(evidence, list) or len(evidence) != len(requests) or not isinstance(cycles, list):
            raise M2Error("M5.2 recovery evidence is incomplete")
        seen_documents = set(expected_contract["excluded_doc_ids"])
        seen_features = set()
        for item in evidence:
            if not isinstance(item, Mapping):
                raise M2Error("M5.2 recovery evidence item is invalid")
            feature_id = item.get("feature_id")
            request_index = item.get("request_index")
            cycle = item.get("cycle")
            if (
                feature_id not in request_order
                or feature_id in seen_features
                or request_index != request_order[feature_id]
                or not isinstance(cycle, int)
                or isinstance(cycle, bool)
                or not 1 <= cycle <= M52_MAX_ROUNDS
                or not isinstance(item.get("compare"), Mapping)
            ):
                raise M2Error("M5.2 recovery evidence binding is invalid")
            compare = dict(item["compare"])
            compare_task_key = compare.get("task_key")
            selected_compare = (
                _selection_json(database, workspace, case_id, compare_task_key)
                if isinstance(compare_task_key, str) else None
            )
            if selected_compare is None:
                raise M2Error("M5.2 recovery Compare selection is missing")
            normalized_compare = _m51_compare_entry(
                database, workspace, case_id,
                compare_task_key, selected_compare[0], selected_compare[1],
                source_packet["feature_order"],
            )
            if normalized_compare != compare:
                raise M2Error("M5.2 recovery Compare evidence changed")
            if normalized_compare["document_id"] in seen_documents:
                raise M2Error("M5.2 recovery evidence reuses a Judge document")
            comparison = next(
                (
                    value for value in selected_compare[1].get("feature_comparisons", [])
                    if isinstance(value, Mapping) and value.get("feature_id") == feature_id
                ),
            )
            if not isinstance(comparison, Mapping) or comparison.get("conclusion") != "disclosed":
                raise M2Error("M5.2 recovery evidence is not disclosed")
            if not any(
                isinstance(value, Mapping)
                and value.get("feature_id") == feature_id
                and value.get("request_index") == request_index
                and value.get("cycle") == cycle
                and value.get("status") == "disclosed"
                and value.get("compare") == compare
                for value in cycles
            ):
                raise M2Error("M5.2 recovery evidence is not present in its cycle")
            seen_documents.add(normalized_compare["document_id"])
            seen_features.add(feature_id)

        judge_packet, judge_required = _m52_judge_packet(source_packet, evidence)
        if snapshot.get("judge_required_task_keys") != judge_required:
            raise M2Error("M5.2 recovery Judge prerequisites are invalid")

        judge_pointer = snapshot.get("judge_result")
        judge_artifact, judge_result = read_pointer(
            judge_pointer, M51_TASK_KEY, "new Judge result",
        )
        if (
            judge_artifact["kind"] != "judge_result"
            or judge_result.get("case_id") != case_id
            or judge_result.get("task_key") != M51_TASK_KEY
            or judge_result.get("status") != "completed"
            or judge_result.get("needs_common_knowledge") is not None
        ):
            raise M2Error("M5.2 new Judge result is not completed")
        with closing(sqlite3.connect(database)) as connection:
            attempt = connection.execute(
                "SELECT status FROM attempts WHERE case_id = ? AND task_key = ? AND attempt_id = ?",
                (case_id, M51_TASK_KEY, judge_pointer["attempt_id"]),
            ).fetchone()
        if attempt != ("completed",):
            raise M2Error("M5.2 new Judge attempt is not completed")
        judge_packet_pointer = {
            "task_key": M51_TASK_KEY,
            "attempt_id": judge_pointer["attempt_id"],
            "artifact_path": judge_result.get("packet_path"),
            "artifact_sha256": judge_result.get("packet_sha256"),
        }
        _judge_packet_artifact, selected_judge_packet = read_pointer(
            judge_packet_pointer, M51_TASK_KEY, "new Judge packet",
        )
        if selected_judge_packet != judge_packet:
            raise M2Error("M5.2 new Judge packet does not match its evidence")
        if _m51_validate_submission({
            "claims": judge_result.get("claims"),
            "needs_common_knowledge": judge_result.get("needs_common_knowledge"),
        }, selected_judge_packet)["needs_common_knowledge"] is not None:
            raise M2Error("M5.2 new Judge still requests common knowledge")

        if current_m51 is None:
            raise M2Error("M5.2 current M5.1 selection is missing")
        current_pointer = current_m51[0]
        same_source = all(
            current_pointer.get(field) == source_pointer.get(field)
            for field in ("attempt_id", "artifact_path", "artifact_sha256")
        )
        same_new = all(
            current_pointer.get(field) == judge_pointer.get(field)
            for field in ("attempt_id", "artifact_path", "artifact_sha256")
        )
        if not same_source and not same_new:
            raise M2Error("M5.2 current M5.1 selection does not match recovery state")
    except M2Error:
        raise
    except Exception as error:
        raise M2Error("m52_recovery_state_invalid") from error

    if same_source:
        try:
            select_attempt(
                database, workspace, case_id, M51_TASK_KEY,
                judge_pointer["attempt_id"], judge_pointer["artifact_path"],
                judge_pointer["artifact_sha256"], actor="coordinator",
                expected_role="judge", required_task_keys=judge_required,
            )
        except BusinessRuleError as error:
            raise M2Error("m52_recovery_selection_failed") from error
    _update_case(database, case_id, "active", "m5_2_judge_selected")
    completed = {**snapshot, "status": "judge_selected"}
    selection = _persist_m4_1_snapshot(
        database, workspace, case_id, route, completed,
        [M51_TASK_KEY, *judge_required[2:]],
    )
    return _m52_response(case_id, selection, completed)


def _run_m5_2(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    judge_agent: Callable[[dict], object] | None,
    m3_agents: Mapping[str, Callable[[dict], object]],
    epo_search: Callable[[dict], object],
    compare_fetch_source: Callable[[dict], object] | Mapping[str, Callable[[dict], object]],
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    prompts: Mapping[str, str],
) -> dict:
    if profile == "formal" and (
        runtime_candidates is None or "judge" not in runtime_candidates
    ):
        raise M2Error("M5.2 formal model candidates are not configured")
    current = _selection_json(database, workspace, case_id, M52_TASK_KEY)
    current_m51 = _selection_json(database, workspace, case_id, M51_TASK_KEY)
    if current is not None and current[1].get("status") == "judge_selection_pending":
        return _m52_resume_pending_judge(
            database, workspace, case_id, routes["coordinator"], current, current_m51,
        )
    if current is not None and current_m51 is not None and current[1].get("status") in {
        "judge_selected", "waiting", "model_error",
    }:
        snapshot = current[1]
        expected_attempt = snapshot.get("input_contract", {}).get(
            "selected_judge", {}
        ).get("attempt_id")
        if snapshot.get("status") == "judge_selected":
            expected_attempt = snapshot.get("judge_result", {}).get("attempt_id")
        if current_m51[0].get("attempt_id") == expected_attempt:
            return _m52_response(case_id, current[0], snapshot)
    selected_input = _m52_selected_input(database, workspace, case_id)
    if selected_input is None:
        return {
            "case_id": case_id,
            "status": "waiting_m5_1_common_knowledge",
            "waiting_input_type": "selected_m5_1_needs_common_knowledge",
            "judge_calls": 0,
        }
    m51_selection, m51_result, packet, normalized = selected_input
    contract, input_sha256 = _m52_contract(
        case_id, m51_selection, m51_result, packet, normalized,
    )
    if current is not None and (
        current[1].get("input_sha256") == input_sha256
        and current[1].get("input_contract") == contract
        and current[1].get("status") in {"judge_selected", "waiting", "model_error"}
    ):
        return _m52_response(case_id, current[0], current[1])

    plan = {
        "schema_version": M52_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": M52_TASK_KEY,
        "status": "planned",
        "input_contract": contract,
        "input_sha256": input_sha256,
        "requests": contract["requests"],
        "excluded_doc_ids": contract["excluded_doc_ids"],
        "limits": {
            "max_rounds": M52_MAX_ROUNDS,
            "max_evidence_per_request": M52_MAX_EVIDENCE_PER_REQUEST,
        },
        "cycles": [],
        "evidence": [],
    }
    if current is not None and current[1].get("input_sha256") == input_sha256:
        plan.update({
            "cycles": current[1].get("cycles", []),
            "evidence": current[1].get("evidence", []),
        })
    _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], plan,
        [M51_TASK_KEY],
    )
    cycles = list(plan["cycles"])
    evidence = list(plan["evidence"])
    used_doc_ids = set(plan["excluded_doc_ids"])
    for item in evidence:
        compare = item.get("compare")
        if isinstance(compare, Mapping):
            used_doc_ids.add(compare["document_id"])
    original_compare = packet["compares"][0]
    round_prompts = {
        role: prompts[role] + "\n\n" + M52_RUNTIME_OVERLAY[role]
        for role in M3_MODELS
    }
    request_features = plan["requests"]
    try:
        for request_index, request in enumerate(request_features, 1):
            feature_id = request["feature_id"]
            if any(item["feature_id"] == feature_id for item in evidence):
                continue
            for cycle in range(1, M52_MAX_ROUNDS + 1):
                round_id = f"m52_{input_sha256[:16]}_q{request_index:03d}_r{cycle:03d}"
                round_context = {
                    "round_id": round_id,
                    "search_goal": "common_knowledge_evidence",
                    "source_round_id": M51_TASK_KEY,
                    "target_feature_ids": [feature_id],
                    "known_doc_ids": sorted(used_doc_ids),
                    "previous_compare_path": original_compare["artifact_path"],
                    "previous_compare_sha256": original_compare["artifact_sha256"],
                }

                def bounded_search(query: dict, known=set(used_doc_ids)):
                    raw = epo_search(query)
                    if not isinstance(raw, dict) or raw.get("status") != "success":
                        return raw
                    results = raw.get("results")
                    if not isinstance(results, list):
                        return raw
                    safe, seen = [], set()
                    for item in results:
                        doc_id = _canonical_doc_id(
                            item.get("doc_id") if isinstance(item, Mapping) else None
                        )
                        if doc_id is None or doc_id in known or doc_id in seen:
                            continue
                        seen.add(doc_id)
                        safe.append(item)
                        if len(safe) == M52_MAX_EVIDENCE_PER_REQUEST:
                            break
                    return {**raw, "results": safe}

                state, _candidate_selection, candidate_snapshot = _run_m4_2_round(
                    database, workspace, case_id, profile, routes, capacities,
                    m3_agents, bounded_search, compare_fetch_source, runtime_candidates,
                    round_prompts, round_id=round_id, round_context=round_context,
                )
                for attempted in candidate_snapshot.get("attempted", []):
                    used_doc_ids.add(attempted["doc_id"])
                compare_entry = None
                conclusion = "not_disclosed"
                if state["compare"] is not None:
                    compare_entry = _m51_compare_entry(
                        database, workspace, case_id,
                        state["compare"][1]["task_key"], state["compare"][0],
                        state["compare"][1], packet["feature_order"],
                    )
                    used_doc_ids.add(compare_entry["document_id"])
                    conclusion = next(
                        item["conclusion"]
                        for item in state["compare"][1]["feature_comparisons"]
                        if item["feature_id"] == feature_id
                    )
                cycle_record = {
                    "request_index": request_index,
                    "feature_id": feature_id,
                    "cycle": cycle,
                    "round_id": round_id,
                    "status": conclusion if compare_entry is not None else "screen_rejected",
                    **({"compare": compare_entry} if compare_entry is not None else {}),
                }
                cycles = [
                    item for item in cycles
                    if not (
                        item.get("request_index") == request_index
                        and item.get("cycle") == cycle
                    )
                ]
                cycles.append(cycle_record)
                if conclusion == "disclosed" and compare_entry is not None:
                    evidence.append({
                        "request_index": request_index,
                        "feature_id": feature_id,
                        "cycle": cycle,
                        "round_id": round_id,
                        "compare": compare_entry,
                    })
                    progress = {**plan, "cycles": cycles, "evidence": evidence}
                    _persist_m4_1_snapshot(
                        database, workspace, case_id, routes["coordinator"], progress,
                        [
                            M51_TASK_KEY,
                            *sorted({
                                item["compare"]["task_key"] for item in cycles
                                if isinstance(item.get("compare"), Mapping)
                            }),
                        ],
                    )
                    break
                progress = {**plan, "cycles": cycles, "evidence": evidence}
                _persist_m4_1_snapshot(
                    database, workspace, case_id, routes["coordinator"], progress,
                    [
                        M51_TASK_KEY,
                        *sorted({
                            item["compare"]["task_key"] for item in cycles
                            if isinstance(item.get("compare"), Mapping)
                        }),
                    ],
                )
    except Exception:
        _m52_error(
            database, workspace, case_id, routes["coordinator"],
            plan, cycles, evidence, "m52_model_output_or_run_failed",
        )

    if len(evidence) != len(request_features):
        exhausted = {
            **plan,
            "status": "waiting",
            "termination_reason": "max_rounds",
            "cycles": cycles,
            "evidence": evidence,
        }
        selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], exhausted,
            [
                M51_TASK_KEY,
                *sorted({
                    item["compare"]["task_key"] for item in cycles
                    if isinstance(item.get("compare"), Mapping)
                }),
            ],
        )
        _update_case(database, case_id, "waiting_user", "m5_2_common_knowledge")
        return _m52_response(case_id, selection, exhausted)

    judge_packet, judge_required = _m52_judge_packet(packet, evidence)
    try:
        normalized_judge, attempt_id, attempt_dir = _m52_judge(
            database, workspace, case_id, profile, routes, capacities,
            judge_packet, judge_agent, runtime_candidates,
        )
    except Exception:
        _m52_error(
            database, workspace, case_id, routes["coordinator"],
            {**plan, "cycles": cycles, "evidence": evidence}, cycles, evidence,
            "m52_judge_failed",
        )
    result = {
        "schema_version": M51_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": M51_TASK_KEY,
        "status": (
            "deferred" if normalized_judge["needs_common_knowledge"] is not None
            else "completed"
        ),
        "packet_path": f"{attempt_dir}/input_packet.json",
        "packet_sha256": sha256_file(workspace / f"{attempt_dir}/input_packet.json")[0],
        "claims": normalized_judge["claims"],
        "needs_common_knowledge": normalized_judge["needs_common_knowledge"],
    }
    try:
        result_artifact = _register_json(
            database, workspace, case_id, M51_TASK_KEY, attempt_id, attempt_dir,
            "result.json", "judge_result", result,
        )
    except Exception:
        terminate_attempt(
            database, case_id, M51_TASK_KEY, attempt_id, "failed",
            error_class="judge_result_persist_failed",
        )
        _m52_error(
            database, workspace, case_id, routes["coordinator"],
            {**plan, "cycles": cycles, "evidence": evidence}, cycles, evidence,
            "m52_judge_result_persist_failed",
        )
    terminate_attempt(database, case_id, M51_TASK_KEY, attempt_id, "completed")
    if result["status"] == "deferred":
        waiting = {
            **plan,
            "status": "waiting",
            "termination_reason": "judge_requested_more_common_knowledge",
            "cycles": cycles,
            "evidence": evidence,
            "judge_result": {
                "task_key": M51_TASK_KEY,
                "attempt_id": attempt_id,
                "artifact_path": result_artifact["relative_path"],
                "artifact_sha256": result_artifact["sha256"],
            },
        }
        selection = _persist_m4_1_snapshot(
            database, workspace, case_id, routes["coordinator"], waiting,
            [M51_TASK_KEY, *judge_required[2:]],
        )
        _update_case(database, case_id, "waiting_user", "m5_2_common_knowledge")
        return _m52_response(case_id, selection, waiting)
    pending = {
        **plan,
        "status": "judge_selection_pending",
        "cycles": cycles,
        "evidence": evidence,
        "judge_required_task_keys": judge_required,
        "judge_result": {
            "task_key": M51_TASK_KEY,
            "attempt_id": attempt_id,
            "artifact_path": result_artifact["relative_path"],
            "artifact_sha256": result_artifact["sha256"],
        },
    }
    _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], pending,
        [M51_TASK_KEY, *judge_required[2:]],
    )
    select_attempt(
        database, workspace, case_id, M51_TASK_KEY, attempt_id,
        result_artifact["relative_path"], result_artifact["sha256"], actor="coordinator",
        expected_role="judge", required_task_keys=judge_required,
    )
    _update_case(database, case_id, "active", "m5_2_judge_selected")
    completed = {
        **plan,
        "status": "judge_selected",
        "cycles": cycles,
        "evidence": evidence,
        "judge_required_task_keys": judge_required,
        "judge_result": {
            "task_key": M51_TASK_KEY,
            "attempt_id": attempt_id,
            "artifact_path": result_artifact["relative_path"],
            "artifact_sha256": result_artifact["sha256"],
        },
    }
    selection = _persist_m4_1_snapshot(
        database, workspace, case_id, routes["coordinator"], completed,
        [M51_TASK_KEY, *judge_required[2:]],
    )
    return _m52_response(case_id, selection, completed)


def _m53_validate_markdown(value: object) -> str:
    if not isinstance(value, str):
        raise M2Error("report markdown must be a string")
    if not value.strip():
        raise M2Error("report markdown must not be blank")
    stripped = value.lstrip()
    if stripped.startswith(("```json", "```JSON")):
        raise M2Error("report output must be Markdown, not JSON")
    try:
        parsed = json.loads(stripped)
    except (TypeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        raise M2Error("report output must be Markdown, not JSON")
    lines = {line.strip() for line in value.splitlines()}
    missing = [heading for heading in REPORT_REQUIRED_HEADINGS if heading not in lines]
    if missing:
        raise M2Error("report Markdown is missing required sections")
    if re.search(r"(?m)^#(?!#)\s+\S", value) is None:
        raise M2Error("report Markdown title is missing")
    return value


def _m53_selected_judge(
    database: Path, workspace: Path, case_id: str,
) -> tuple[dict, dict, dict] | None:
    selected = _selection_json(database, workspace, case_id, M51_TASK_KEY)
    if selected is None:
        return None
    selection, result = selected
    if (
        result.get("case_id") != case_id
        or result.get("task_key") != M51_TASK_KEY
        or result.get("status") != "completed"
        or result.get("needs_common_knowledge") is not None
    ):
        return None
    with closing(sqlite3.connect(database)) as connection:
        attempt = connection.execute(
            "SELECT status FROM attempts WHERE case_id = ? AND task_key = ? AND attempt_id = ?",
            (case_id, M51_TASK_KEY, selection["attempt_id"]),
        ).fetchone()
    if attempt != ("completed",):
        return None
    packet_path = result.get("packet_path")
    packet_sha256 = result.get("packet_sha256")
    if not isinstance(packet_path, str) or not isinstance(packet_sha256, str):
        raise M2Error("selected Judge packet pointer is invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, packet_path, packet_sha256,
    )
    if (
        packet_artifact["task_key"] != M51_TASK_KEY
        or packet_artifact["attempt_id"] != selection["attempt_id"]
    ):
        raise M2Error("selected Judge packet belongs to another attempt")
    try:
        packet = json.loads(
            (workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("selected Judge packet is unreadable") from error
    _m51_validate_submission({
        "claims": result.get("claims"),
        "needs_common_knowledge": result.get("needs_common_knowledge"),
    }, packet)
    return selection, result, packet


def _m53_retrieval_snapshots(
    database: Path, workspace: Path, case_id: str,
) -> tuple[list[dict], dict[str, list[str]], dict[str, dict], list[str]]:
    prefixes = (
        "round-state:", "candidate-state:", "paper-round:",
        "paper-candidates:", "barrier:",
    )
    with closing(sqlite3.connect(database)) as connection:
        task_keys = [row[0] for row in connection.execute(
            "SELECT task_key FROM tasks WHERE case_id = ? ORDER BY task_key",
            (case_id,),
        ) if row[0].startswith(prefixes)]
    rounds = []
    inputs: dict[str, list[str]] = {}
    bindings: dict[str, dict] = {}
    required: list[str] = []
    for index, task_key in enumerate(task_keys, 1):
        selected = _selection_json(database, workspace, case_id, task_key)
        if selected is None:
            continue
        selection, value = selected
        pointer = _m51_pointer({**selection, "task_key": task_key})
        rounds.append({"task_key": task_key, "selection": pointer, "snapshot": value})
        inputs[f"retrieval_{index:03d}"] = [
            selection["artifact_path"], selection["artifact_sha256"],
        ]
        bindings[task_key] = pointer
        required.append(task_key)
    return rounds, inputs, bindings, required


def _m53_failed_fetches(database: Path, case_id: str) -> list[dict]:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.task_key, a.attempt_id, a.status, a.error_class
            FROM attempts AS a
            JOIN tasks AS t USING(case_id, task_key)
            WHERE a.case_id = ? AND t.role = 'fetch'
              AND a.status IN ('failed', 'partial', 'cancelled')
            ORDER BY a.task_key, a.attempt_id
            """,
            (case_id,),
        ).fetchall()
    return [
        {
            "task_key": task_key,
            "attempt_id": attempt_id,
            "status": status,
            "error_class": error_class,
        }
        for task_key, attempt_id, status, error_class in rows
    ]


def _m53_build_packet(
    database: Path, workspace: Path, case_id: str,
) -> tuple[dict, list[str], dict[str, dict]]:
    m3 = _m3_inputs(database, workspace, case_id)
    task = _selection_json(database, workspace, case_id, "task-info")
    feature = _selection_json(database, workspace, case_id, "feature")
    judge = _m53_selected_judge(database, workspace, case_id)
    if task is None or feature is None or judge is None:
        raise M2Error("M5.3 selected Report inputs are incomplete")
    task_selection, task_value = task
    feature_selection, feature_value = feature
    judge_selection, judge_value, judge_packet = judge
    compares = _m51_selected_compares(
        database, workspace, case_id,
        [item["feature_id"] for item in feature_value["features"]],
    )
    retrieval_rounds, retrieval_inputs, retrieval_bindings, retrieval_required = (
        _m53_retrieval_snapshots(database, workspace, case_id)
    )
    inputs: dict[str, list[str]] = {
        "task_info": [task_selection["artifact_path"], task_selection["artifact_sha256"]],
        "feature": [feature_selection["artifact_path"], feature_selection["artifact_sha256"]],
        "judge": [judge_selection["artifact_path"], judge_selection["artifact_sha256"]],
    }
    for index, compare in enumerate(compares, 1):
        inputs[f"compare_{index:03d}"] = [
            compare["artifact_path"], compare["artifact_sha256"],
        ]
        inputs[f"fulltext_{index:03d}"] = [
            compare["fulltext"]["path"], compare["fulltext"]["sha256"],
        ]
    inputs.update(retrieval_inputs)
    bindings = {
        "task-info": _m51_pointer({**task_selection, "task_key": "task-info"}),
        "feature": _m51_pointer({**feature_selection, "task_key": "feature"}),
        M51_TASK_KEY: _m51_pointer({**judge_selection, "task_key": M51_TASK_KEY}),
        **{
            compare["task_key"]: _m51_pointer({
                "task_key": compare["task_key"],
                "attempt_id": compare["attempt_id"],
                "artifact_path": compare["artifact_path"],
                "artifact_sha256": compare["artifact_sha256"],
            })
            for compare in compares
        },
        **retrieval_bindings,
    }
    required = ["task-info", "feature", M51_TASK_KEY]
    required.extend(compare["task_key"] for compare in compares)
    required.extend(retrieval_required)
    packet = {
        "schema_version": M53_SCHEMA_VERSION,
        "case_id": case_id,
        "task_key": M53_TASK_KEY,
        "selected_task_info": _m51_pointer({**task_selection, "task_key": "task-info"}),
        "selected_feature": _m51_pointer({**feature_selection, "task_key": "feature"}),
        "selected_judge": _m51_pointer({**judge_selection, "task_key": M51_TASK_KEY}),
        "judge": {
            "status": judge_value["status"],
            "claims": judge_value["claims"],
            "needs_common_knowledge": judge_value["needs_common_knowledge"],
            "packet_path": judge_value["packet_path"],
            "packet_sha256": judge_value["packet_sha256"],
        },
        "feature_order": [item["feature_id"] for item in feature_value["features"]],
        "claim_numbers": [item["claim_number"] for item in task_value["claims"]],
        "compares": compares,
        "retrieval_rounds": retrieval_rounds,
        "failed_fetches": _m53_failed_fetches(database, case_id),
        "inputs": inputs,
        "selection_bindings": {key: bindings[key] for key in sorted(bindings)},
        "judge_packet_sha256": judge_value["packet_sha256"],
        "m3_input_hashes": {
            "task_info": m3["task_info_sha256"],
            "feature": m3["feature_sha256"],
        },
    }
    return packet, required, bindings


def _m53_next_report_filename(database: Path, workspace: Path) -> str:
    with closing(sqlite3.connect(database)) as connection:
        paths = [row[0] for row in connection.execute(
            "SELECT relative_path FROM artifacts WHERE kind = 'report_markdown'"
        )]
    numbers = [
        int(match.group(1))
        for path in paths
        if (match := re.fullmatch(r"report_attempt_(\d+)\.md", path))
    ]
    number = max(numbers, default=0) + 1
    while (workspace / f"report_attempt_{number:03d}.md").exists():
        number += 1
    return f"report_attempt_{number:03d}.md"


def _m53_register_report(
    database: Path, workspace: Path, case_id: str, attempt_id: str,
    attempt_dir: str, markdown: str, filename: str,
) -> dict:
    temporary = f"{attempt_dir}/.report_output.md.tmp"
    temporary_path = workspace / temporary
    temporary_path.write_bytes(markdown.encode("utf-8"))
    artifact = register_root_artifact(
        database, workspace, case_id, REPORT_TASK_KEY, attempt_id,
        temporary, filename, "report_markdown", hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
    )
    os.chmod(workspace / artifact["relative_path"], 0o444)
    return artifact


def _m53_read_report_result(
    database: Path, workspace: Path, case_id: str,
    selection: Mapping[str, object],
) -> tuple[dict, dict]:
    report_artifact = _registered_artifact(
        database, workspace, case_id,
        selection["artifact_path"], selection["artifact_sha256"],
    )
    if (
        report_artifact["kind"] != "report_markdown"
        or report_artifact["task_key"] != REPORT_TASK_KEY
        or report_artifact["attempt_id"] != selection["attempt_id"]
        or re.fullmatch(r"report_attempt_[0-9]{3,}\.md", selection["artifact_path"]) is None
    ):
        raise M2Error("selected Report file is invalid")
    with closing(sqlite3.connect(database)) as connection:
        result_row = connection.execute(
            """
            SELECT relative_path, sha256 FROM artifacts
            WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND kind = 'report_result'
            """,
            (case_id, REPORT_TASK_KEY, selection["attempt_id"]),
        ).fetchone()
    if result_row is None:
        raise M2Error("Report result metadata is missing")
    result_artifact = _registered_artifact(
        database, workspace, case_id, result_row[0], result_row[1],
    )
    try:
        result = json.loads(
            (workspace / result_artifact["relative_path"]).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("selected Report result is unreadable") from error
    if (
        not isinstance(result, dict)
        or result.get("case_id") != case_id
        or result.get("task_key") != REPORT_TASK_KEY
        or result.get("status") != "completed"
    ):
        raise M2Error("selected Report result is invalid")
    packet_path = result.get("packet_path")
    packet_sha256 = result.get("packet_sha256")
    report_path = result.get("report_path")
    report_sha256 = result.get("report_sha256")
    if not all(isinstance(value, str) and value for value in (
        packet_path, packet_sha256, report_path, report_sha256,
    )):
        raise M2Error("Report result pointers are invalid")
    packet_artifact = _registered_artifact(
        database, workspace, case_id, packet_path, packet_sha256,
    )
    report_artifact = _registered_artifact(
        database, workspace, case_id, report_path, report_sha256,
    )
    if (
        result_artifact["kind"] != "report_result"
        or result_artifact["task_key"] != REPORT_TASK_KEY
        or result_artifact["attempt_id"] != selection["attempt_id"]
        or result.get("report_path") != selection["artifact_path"]
        or result.get("report_sha256") != selection["artifact_sha256"]
        or packet_artifact["task_key"] != REPORT_TASK_KEY
        or packet_artifact["attempt_id"] != selection["attempt_id"]
    ):
        raise M2Error("Report result artifacts are not bound to its attempt")
    try:
        packet = json.loads(
            (workspace / packet_artifact["relative_path"]).read_text(encoding="utf-8")
        )
        _m53_validate_markdown(
            (workspace / report_artifact["relative_path"]).read_text(encoding="utf-8")
        )
    except M2Error:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise M2Error("Report result artifacts are unreadable") from error
    if not isinstance(packet, dict):
        raise M2Error("Report input packet is invalid")
    return result, packet


def _m53_recoverable_report(
    database: Path, workspace: Path, case_id: str, packet: Mapping[str, object],
) -> tuple[dict, dict, dict] | None:
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(
            """
            SELECT a.attempt_id, f.relative_path
            FROM attempts AS a
            JOIN artifacts AS f USING(case_id, task_key, attempt_id)
            WHERE a.case_id = ? AND a.task_key = ? AND a.status = 'completed'
              AND f.kind = 'report_result'
            ORDER BY a.attempt_id DESC
            """,
            (case_id, REPORT_TASK_KEY),
        ).fetchall()
    for attempt_id, result_path in rows:
        result_artifact = _registered_artifact(
            database, workspace, case_id, result_path,
        )
        try:
            result = json.loads(
                (workspace / result_artifact["relative_path"]).read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise M2Error("Report recovery metadata is unreadable") from error
        if not isinstance(result, dict):
            raise M2Error("Report recovery metadata is invalid")
        selection = {
            "task_key": REPORT_TASK_KEY,
            "attempt_id": attempt_id,
            "artifact_path": result.get("report_path"),
            "artifact_sha256": result.get("report_sha256"),
        }
        if not all(isinstance(value, str) and value for value in (
            selection["artifact_path"], selection["artifact_sha256"],
        )):
            raise M2Error("Report recovery file pointer is invalid")
        result, existing_packet = _m53_read_report_result(
            database, workspace, case_id, selection,
        )
        if existing_packet == packet:
            return selection, result, existing_packet
    return None


def _m53_complete(
    database: Path, workspace: Path, case_id: str,
    selection: Mapping[str, object], required: Sequence[str],
    bindings: Mapping[str, Mapping[str, object]],
) -> None:
    try:
        select_and_complete_case(
            database, workspace, case_id, REPORT_TASK_KEY,
            selection["attempt_id"], selection["artifact_path"], selection["artifact_sha256"],
            required_task_keys=required,
            expected_selections=bindings,
            phase="m5_3_report_selected",
        )
    except BusinessRuleError as error:
        raise M2Error("report_selection_failed") from error


def _m53_finalize_running_report(
    database: Path, workspace: Path, case_id: str,
) -> None:
    with closing(sqlite3.connect(database)) as connection:
        running = connection.execute(
            """
            SELECT attempt_id, attempt_dir FROM attempts
            WHERE case_id = ? AND task_key = ? AND status = 'running'
            ORDER BY attempt_id
            """,
            (case_id, REPORT_TASK_KEY),
        ).fetchall()
    if not running:
        return
    try:
        ready, _, _ = _m51_gate(database, workspace, case_id)
        if not ready or _m53_selected_judge(database, workspace, case_id) is None:
            return
        packet, required, bindings = _m53_build_packet(database, workspace, case_id)
    except (M2Error, OSError, sqlite3.Error):
        return
    expected_bindings = {key: bindings[key] for key in sorted(bindings)}
    if set(required) != set(expected_bindings):
        return
    for attempt_id, attempt_dir in running:
        packet_path = f"{attempt_dir}/input_packet.json"
        result_path = f"{attempt_dir}/result.json"
        try:
            input_artifact = _registered_artifact(
                database, workspace, case_id, packet_path,
            )
            result_artifact = _registered_artifact(
                database, workspace, case_id, result_path,
            )
            if (
                input_artifact["kind"] != "report_input_packet"
                or input_artifact["task_key"] != REPORT_TASK_KEY
                or input_artifact["attempt_id"] != attempt_id
                or result_artifact["kind"] != "report_result"
                or result_artifact["task_key"] != REPORT_TASK_KEY
                or result_artifact["attempt_id"] != attempt_id
            ):
                continue
            result = json.loads(
                (workspace / result_path).read_text(encoding="utf-8")
            )
            if (
                not isinstance(result, dict)
                or result.get("schema_version") != M53_SCHEMA_VERSION
                or result.get("packet_path") != packet_path
                or result.get("packet_sha256") != input_artifact["sha256"]
            ):
                continue
            selection = {
                "task_key": REPORT_TASK_KEY,
                "attempt_id": attempt_id,
                "artifact_path": result.get("report_path"),
                "artifact_sha256": result.get("report_sha256"),
            }
            _, existing_packet = _m53_read_report_result(
                database, workspace, case_id, selection,
            )
            if (
                existing_packet != packet
                or existing_packet.get("selection_bindings") != expected_bindings
            ):
                continue
            terminate_attempt(
                database, case_id, REPORT_TASK_KEY, attempt_id, "completed",
            )
        except Exception:
            continue


def _run_m5_3(
    database: Path, workspace: Path, case_id: str, profile: str,
    routes: Mapping[str, dict], capacities: Mapping[str, threading.BoundedSemaphore],
    report_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
) -> dict:
    ready, reason, coverage_status = _m51_gate(database, workspace, case_id)
    if not ready:
        return {
            "case_id": case_id,
            "status": "waiting_incomplete" if coverage_status == "incomplete" else "waiting_m4_terminal",
            "waiting_input_type": reason,
            "coverage_status": coverage_status or "incomplete",
            "report_calls": 0,
        }
    if _m53_selected_judge(database, workspace, case_id) is None:
        return {
            "case_id": case_id,
            "status": "waiting_selected_judge",
            "waiting_input_type": "selected_completed_judge",
            "report_calls": 0,
        }
    if profile == "fixture" and not callable(report_agent):
        raise M2Error("M5.3 fixture requires a Report agent")
    if profile == "formal" and (
        runtime_candidates is None or "report" not in runtime_candidates
    ):
        raise M2Error("M5.3 formal model candidates are not configured")
    packet, required, bindings = _m53_build_packet(database, workspace, case_id)
    selected = current_selection(database, case_id, REPORT_TASK_KEY)
    if selected is not None:
        selected_selection = selected
        result, existing_packet = _m53_read_report_result(
            database, workspace, case_id, selected_selection,
        )
        if existing_packet == packet:
            _m53_complete(database, workspace, case_id, selected_selection, required, bindings)
            return {
                "case_id": case_id,
                "status": "m5_3_report_reused",
                "task_key": REPORT_TASK_KEY,
                "report_path": result["report_path"],
                "report_sha256": result["report_sha256"],
                "report_calls": 0,
            }
    recovered = _m53_recoverable_report(database, workspace, case_id, packet)
    if recovered is not None:
        recovery_selection, result, _ = recovered
        _m53_complete(database, workspace, case_id, recovery_selection, required, bindings)
        return {
            "case_id": case_id,
            "status": "m5_3_report_recovered",
            "task_key": REPORT_TASK_KEY,
            "report_path": result["report_path"],
            "report_sha256": result["report_sha256"],
            "report_calls": 0,
        }

    _update_case(database, case_id, "active", "m5_3_report")

    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        packet_artifact = _register_json(
            database, workspace, case_id, REPORT_TASK_KEY, context["_attempt_id"],
            context["_attempt_dir"], "input_packet.json", "report_input_packet", packet,
        )
        allowed = {
            packet_artifact["relative_path"]: packet_artifact["sha256"],
            **{path: sha256 for path, sha256 in packet["inputs"].values()},
        }
        calls = {"seq": 0}
        reads = set()
        submission: dict[str, object] = {}

        def read_file(relative_path: str) -> str:
            if relative_path not in allowed:
                raise _AgentReadPathError("Report read_file path is not Runner-approved")
            _registered_artifact(
                database, workspace, case_id, relative_path, allowed[relative_path],
            )
            calls["seq"] += 1
            value = _read_agent_file(
                workspace, context, REPORT_TASK_KEY, calls["seq"], relative_path,
            )
            reads.add(relative_path)
            return value

        def submit_report(value: object) -> dict:
            if "value" in submission:
                raise M2Error("Report submit_report may be called only once")
            calls["seq"] += 1
            try:
                value_sha256 = hashlib.sha256(
                    json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr).encode()
                ).hexdigest()
            except Exception:
                value_sha256 = hashlib.sha256(repr(value).encode()).hexdigest()
            _record_tool_start(
                database, case_id, REPORT_TASK_KEY, context["_attempt_id"], calls["seq"],
                "submit_report", execution_profile=profile,
                args={"result_sha256": value_sha256},
            )
            missing = set(allowed) - reads
            if missing:
                _record_tool_end(
                    database, case_id, REPORT_TASK_KEY, context["_attempt_id"], calls["seq"],
                    {"status": "failed", "error": "report_required_read_incomplete"},
                    error_class="report_required_read_incomplete",
                )
                rejections = int(submission.get("rejections", 0)) + 1
                submission["rejections"] = rejections
                if profile == "formal" and rejections <= 2:
                    missing_keys = [
                        key for key, pointer in packet["inputs"].items()
                        if pointer[0] in missing
                    ]
                    if packet_artifact["relative_path"] in missing:
                        missing_keys.insert(0, "packet_path")
                    return {
                        "status": "rejected",
                        "error": "Report must read these inputs before submitting: "
                        + ", ".join(missing_keys),
                    }
                raise _M3RequiredArtifactReadError(
                    "Report required artifact reads were incomplete"
                )
            try:
                normalized = _m53_validate_markdown(value)
            except Exception as error:
                _record_tool_end(
                    database, case_id, REPORT_TASK_KEY, context["_attempt_id"], calls["seq"],
                    {"status": "failed", "error": "report_markdown_invalid"},
                    error_class="report_markdown_invalid",
                )
                rejections = int(submission.get("rejections", 0)) + 1
                submission["rejections"] = rejections
                if profile == "formal" and rejections <= 2:
                    return {
                        "status": "rejected",
                        "error": str(error) if isinstance(error, M2Error)
                        else "Report Markdown is invalid",
                    }
                raise error
            _record_tool_end(
                database, case_id, REPORT_TASK_KEY, context["_attempt_id"], calls["seq"],
                {"status": "success"}, result_summary={"status": "submitted"},
            )
            submission["value"] = normalized
            context["_report_submission_value"] = normalized
            context["_report_submission"] = normalized
            return {"status": "submitted"}

        value_context = {
            **context,
            "packet": packet,
            "packet_path": packet_artifact["relative_path"],
            "packet_sha256": packet_artifact["sha256"],
            "read_file": read_file,
            "submit_report": submit_report,
        }
        agent(value_context)
        if reads != set(allowed):
            raise _M3RequiredArtifactReadError("Report required artifact reads were incomplete")
        if "value" not in submission:
            raise M2Error("report_agent_failed")
        return submission["value"]

    value, attempt_id, attempt_dir = _m4_4_model(
        database, workspace, case_id, REPORT_TASK_KEY,
        _report_route(routes), profile, capacities["report"], invoke, report_agent,
        None if runtime_candidates is None else runtime_candidates.get("report"),
        _report_prompt(), {"packet": packet}, role="report",
        agent_factory=create_langchain_report_agent,
    )
    try:
        markdown = _m53_validate_markdown(value)
        filename = _m53_next_report_filename(database, workspace)
        report_artifact = _m53_register_report(
            database, workspace, case_id, attempt_id, attempt_dir, markdown, filename,
        )
        result = {
            "schema_version": M53_SCHEMA_VERSION,
            "case_id": case_id,
            "task_key": REPORT_TASK_KEY,
            "status": "completed",
            "packet_path": f"{attempt_dir}/input_packet.json",
            "packet_sha256": sha256_file(workspace / f"{attempt_dir}/input_packet.json")[0],
            "report_path": report_artifact["relative_path"],
            "report_sha256": report_artifact["sha256"],
        }
        result_artifact = _register_json(
            database, workspace, case_id, REPORT_TASK_KEY, attempt_id, attempt_dir,
            "result.json", "report_result", result,
        )
        terminate_attempt(database, case_id, REPORT_TASK_KEY, attempt_id, "completed")
    except Exception as error:
        terminate_attempt(
            database, case_id, REPORT_TASK_KEY, attempt_id, "failed",
            error_class="report_persist_failed",
        )
        if isinstance(error, M2Error):
            raise
        raise M2Error("report_persist_failed") from error
    selection = {
        "task_key": REPORT_TASK_KEY,
        "attempt_id": attempt_id,
        "artifact_path": report_artifact["relative_path"],
        "artifact_sha256": report_artifact["sha256"],
    }
    _m53_complete(database, workspace, case_id, selection, required, bindings)
    return {
        "case_id": case_id,
        "status": "m5_3_report_selected",
        "task_key": REPORT_TASK_KEY,
        "report_path": result["report_path"],
        "report_sha256": result["report_sha256"],
        "report_calls": 1,
    }


def _interrupt_running(
    database: Path, case_id: str, task_key: str | None = None,
) -> None:
    query = "SELECT task_key, attempt_id FROM attempts WHERE case_id = ? AND status = 'running'"
    parameters: list[object] = [case_id]
    if task_key is not None:
        query += " AND task_key = ?"
        parameters.append(task_key)
    with closing(sqlite3.connect(database)) as connection:
        rows = connection.execute(query, parameters).fetchall()
    for task_key, attempt_id in rows:
        with transaction(database) as connection:
            connection.execute(
                """
                UPDATE tool_calls
                SET status = 'interrupted', finished_at = ?, error_class = 'runner_interrupted'
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
                """,
                (_now(), case_id, task_key, attempt_id),
            )
            connection.execute(
                """
                UPDATE model_calls
                SET status = 'failed', finished_at = ?, error_class = 'runner_interrupted',
                    error_code = 'runner_interrupted'
                WHERE case_id = ? AND task_key = ? AND attempt_id = ? AND status = 'running'
                """,
                (_now(), case_id, task_key, attempt_id),
            )
        terminate_attempt(
            database, case_id, task_key, attempt_id, "failed", error_class="runner_interrupted"
        )


def _technical_state(
    database: Path,
    case_id: str,
    node_position: str,
    *,
    task_key: str = "",
    waiting_input_type: str = "",
) -> TechnicalState:
    selection = current_selection(database, case_id, task_key) if task_key else None
    with closing(sqlite3.connect(database)) as connection:
        latest = (
            connection.execute(
                """
                SELECT attempt_id FROM attempts
                WHERE case_id = ? AND task_key = ?
                ORDER BY started_at DESC, attempt_id DESC LIMIT 1
                """,
                (case_id, task_key),
            ).fetchone()
            if task_key
            else None
        )
    return {
        "case_id": case_id,
        "task_id": task_key,
        "attempt_id": selection["attempt_id"] if selection else (latest[0] if latest else ""),
        "artifact_path": selection["artifact_path"] if selection else "",
        "waiting_input_type": waiting_input_type,
        "node_position": node_position,
    }


def _m54_waiting_type(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise M2Error("coordinator_waiting_type_invalid")
    if value not in M54_WAITING_TYPES and not value.startswith("fetch_adapter:"):
        raise M2Error("coordinator_waiting_type_unknown")
    return value


def _m54_case_values(database: Path, case_id: str) -> tuple[str, str]:
    with closing(sqlite3.connect(database)) as connection:
        row = connection.execute(
            "SELECT status, phase FROM cases WHERE case_id = ?", (case_id,)
        ).fetchone()
    if row is None:
        raise M2Error("coordinator_case_missing")
    return row[0], row[1]


def _m54_task_exists(database: Path, case_id: str, task_key: str) -> bool:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT 1 FROM tasks WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchone() is not None


def _m54_ensure_task(database: Path, case_id: str, task_key: str) -> None:
    role = {
        "target-fetch": "fetch",
        "task-info": "coordinator",
        "feature": "feature",
        M51_TASK_KEY: "judge",
        M52_TASK_KEY: "judge",
        "barrier:paper-loop": "coordinator",
    }.get(task_key, "coordinator")
    with transaction(database) as connection:
        row = connection.execute(
            "SELECT role FROM tasks WHERE case_id = ? AND task_key = ?",
            (case_id, task_key),
        ).fetchone()
        if row is None:
            connection.execute(
                "INSERT INTO tasks(case_id, task_key, role, created_at) VALUES (?, ?, ?, ?)",
                (case_id, task_key, role, _now()),
            )
        elif row[0] != role:
            raise M2Error("coordinator_waiting_task_role_mismatch")


def _m54_doc_ids(database: Path, workspace: Path, case_id: str) -> set[str]:
    with closing(sqlite3.connect(database)) as connection:
        task_keys = [row[0] for row in connection.execute(
            "SELECT task_key FROM tasks WHERE case_id = ?", (case_id,)
        )]
        selections = [
            (row[0], row[1], row[2])
            for row in connection.execute(
                "SELECT task_key, artifact_path, artifact_sha256 "
                "FROM task_selections WHERE case_id = ? AND action = 'select' "
                "ORDER BY selection_seq",
                (case_id,),
            )
        ]
    ids = set()
    for task_key in task_keys:
        for token in task_key.split(":"):
            if _canonical_doc_id(token) is not None:
                ids.add(token)
    for task_key, path, sha256 in selections:
        try:
            _registered_artifact(database, workspace, case_id, path, sha256)
            value = json.loads((workspace / path).read_text(encoding="utf-8"))
        except (M2Error, OSError, UnicodeError, json.JSONDecodeError):
            continue

        def collect(item: object, key: str | None = None) -> None:
            if isinstance(item, Mapping):
                for child_key, child in item.items():
                    collect(child, str(child_key))
            elif isinstance(item, list):
                for child in item:
                    collect(child, key)
            elif key in {"doc_id", "document_id", "external_doc_id", "npl_id"}:
                if isinstance(item, str) and item:
                    ids.add(item)

        collect(value)
    return ids


def _m54_task_key(
    database: Path, workspace: Path, case_id: str, result: Mapping[str, object],
    waiting_input_type: str,
) -> str:
    candidates = [result.get("task_key")]
    for field in (
        "barrier_path", "manual_barrier_path", "judge_result_path", "packet_path",
    ):
        path = result.get(field)
        if not isinstance(path, str):
            continue
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute(
                "SELECT task_key FROM artifacts WHERE case_id = ? AND relative_path = ?",
                (case_id, path),
            ).fetchone()
        if row is not None:
            candidates.append(row[0])
    if waiting_input_type == "user_pdf" or waiting_input_type.startswith("fetch_adapter:"):
        candidates.append("target-fetch")
    elif waiting_input_type in {
        "common_knowledge_evidence", "selected_m5_1_needs_common_knowledge",
    }:
        candidates.extend((M52_TASK_KEY, M51_TASK_KEY))
    elif waiting_input_type == "manual_paper_pdf":
        with closing(sqlite3.connect(database)) as connection:
            candidates.extend(row[0] for row in connection.execute(
                "SELECT task_key FROM tasks WHERE case_id = ? "
                "AND task_key LIKE 'barrier:manual-paper%' ORDER BY task_key",
                (case_id,),
            ))
    elif waiting_input_type == "task_info_model":
        candidates.append("task-info")
    elif waiting_input_type == "feature_model":
        candidates.append("feature")
    elif waiting_input_type == "selected_completed_judge":
        candidates.append(M51_TASK_KEY)
    elif waiting_input_type in {"m4_terminal", "manual_exhausted"}:
        candidates.append(M51_TASK_KEY)
    elif waiting_input_type in {
        "manual_scheduling_deferred_m4_12", "paper_round_003_deferred_m4_12",
    }:
        candidates.append("barrier:paper-loop")
    for candidate in candidates:
        if isinstance(candidate, str) and candidate and _m54_task_exists(
            database, case_id, candidate
        ):
            return candidate
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        if candidate in {
            "target-fetch", "task-info", "feature", M51_TASK_KEY, M52_TASK_KEY,
            "barrier:paper-loop",
        }:
            _m54_ensure_task(database, case_id, candidate)
            return candidate
    raise M2Error("coordinator_waiting_task_missing")


def _m54_state_for_result(
    database: Path, workspace: Path, case_id: str, result: Mapping[str, object],
) -> TechnicalState:
    waiting_input_type = _m54_waiting_type(result.get("waiting_input_type"))
    task_key = _m54_task_key(database, workspace, case_id, result, waiting_input_type)
    return _technical_state(
        database,
        case_id,
        "waiting",
        task_key=task_key,
        waiting_input_type=waiting_input_type,
    )


def _m54_state_from_case(
    database: Path, workspace: Path, case_id: str,
) -> TechnicalState | None:
    status, phase = _m54_case_values(database, case_id)
    if status != "waiting_user":
        return None
    phase_types = {
        "awaiting_target_pdf": "user_pdf",
        "manual_paper_pdf": "manual_paper_pdf",
        "m5_1_common_knowledge": "common_knowledge_evidence",
        "m5_2_common_knowledge": "common_knowledge_evidence",
        "m5_2_model_error": "common_knowledge_evidence",
    }
    waiting_input_type = phase_types.get(phase)
    if waiting_input_type is None:
        return None
    return _m54_state_for_result(
        database, workspace, case_id,
        {"waiting_input_type": waiting_input_type},
    )


def _m54_read_state(
    database: Path, workspace: Path, case_id: str,
) -> TechnicalState | None:
    try:
        state = asyncio.run(read_checkpoint_state(database, case_id))
    except (ValueError, OSError, sqlite3.Error) as error:
        raise M2Error("coordinator_checkpoint_invalid") from error
    if state is not None and state["node_position"] == "waiting":
        return state
    return _m54_state_from_case(database, workspace, case_id)


def _m54_write_state(database: Path, state: TechnicalState) -> None:
    def same_state(_state: TechnicalState) -> TechnicalState:
        return state

    try:
        asyncio.run(run_m2_graph(
            database,
            state["case_id"],
            state,
            coordinator=same_state,
            target_fetch=same_state,
            task_info=same_state,
            feature=same_state,
            resume=False,
        ))
    except (ValueError, OSError, sqlite3.Error) as error:
        raise M2Error("coordinator_checkpoint_write_failed") from error


def _m54_input_satisfied(
    database: Path, workspace: Path, case_id: str, state: TechnicalState,
) -> bool:
    waiting_input_type = state["waiting_input_type"]
    if waiting_input_type == "user_pdf":
        return _selected_target(database, workspace, case_id) is not None
    if waiting_input_type == "task_info_model":
        return _selection_json(database, workspace, case_id, "task-info") is not None
    if waiting_input_type == "feature_model":
        return _selection_json(database, workspace, case_id, "feature") is not None
    if waiting_input_type == "selected_completed_judge":
        return _m53_selected_judge(database, workspace, case_id) is not None
    if waiting_input_type in {
        "common_knowledge_evidence", "selected_m5_1_needs_common_knowledge",
    }:
        m52 = _selection_json(database, workspace, case_id, M52_TASK_KEY)
        if m52 is not None and m52[1].get("status") == "judge_selected":
            return True
        m51 = _selection_json(database, workspace, case_id, M51_TASK_KEY)
        return m51 is not None and m51[1].get("status") == "completed" \
            and m51[1].get("needs_common_knowledge") is None
    if waiting_input_type == "m4_terminal":
        return _m51_gate(database, workspace, case_id)[0]
    if waiting_input_type == "manual_paper_pdf":
        task_keys = [state["task_id"]]
        with closing(sqlite3.connect(database)) as connection:
            task_keys.extend(row[0] for row in connection.execute(
                "SELECT task_key FROM tasks WHERE case_id = ? "
                "AND task_key LIKE 'barrier:manual-paper%'",
                (case_id,),
            ))
        for task_key in dict.fromkeys(task_keys):
            if not isinstance(task_key, str) or not task_key:
                continue
            selected = _selection_json(database, workspace, case_id, task_key)
            if selected is not None and selected[1].get("status") == "closed":
                return True
    return False


def _m54_validate_output(
    value: object,
    database: Path,
    state: TechnicalState,
    known_doc_ids: set[str],
    input_satisfied: bool,
) -> dict:
    if isinstance(value, Mapping) and set(value) == {"structured_response"}:
        value = value["structured_response"]
    if not isinstance(value, Mapping):
        raise M2Error("coordinator_output_invalid")
    required = {
        "status", "waiting_input_type", "task_id", "doc_id", "node_position", "message",
    }
    if set(value) != required:
        raise M2Error("coordinator_output_fields_invalid")
    if value["status"] not in {"waiting", "ready", "complete"}:
        raise M2Error("coordinator_output_status_invalid")
    if value["waiting_input_type"] != state["waiting_input_type"]:
        raise M2Error("coordinator_output_waiting_type_mismatch")
    if not isinstance(value["task_id"], str) or value["task_id"] != state["task_id"]:
        raise M2Error("coordinator_output_task_invalid")
    if not _m54_task_exists(database, state["case_id"], state["task_id"]):
        raise M2Error("coordinator_output_task_missing")
    if value["doc_id"] is not None and (
        not isinstance(value["doc_id"], str) or value["doc_id"] not in known_doc_ids
    ):
        raise M2Error("coordinator_output_doc_invalid")
    if value["node_position"] != "waiting":
        raise M2Error("coordinator_output_node_invalid")
    if not isinstance(value["message"], str) or not value["message"].strip():
        raise M2Error("coordinator_output_message_invalid")
    if value["status"] == "complete":
        raise M2Error("coordinator_cannot_complete_case")
    if value["status"] == "ready" and not input_satisfied:
        raise M2Error("coordinator_ready_before_input")
    return dict(value)


def _m54_call(
    database: Path,
    workspace: Path,
    case_id: str,
    profile: str,
    route: Mapping[str, object],
    coordinator_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    state: TechnicalState,
    user_input: str | None,
    *,
    doc_id: str | None = None,
) -> dict:
    route = _coordinator_route({"coordinator": dict(route)})
    if profile == "fixture" and not callable(coordinator_agent):
        raise M2Error("M5.4 fixture requires a Coordinator agent")
    if profile == "formal" and coordinator_agent is not None:
        raise M2Error("formal M5.4 Coordinator is fixed by the runtime")
    if profile == "formal" and (
        runtime_candidates is None or "coordinator" not in runtime_candidates
    ):
        raise M2Error("M5.4 formal model candidates are not configured")
    known_doc_ids = _m54_doc_ids(database, workspace, case_id)
    input_satisfied = _m54_input_satisfied(database, workspace, case_id, state)

    def invoke(context: dict, agent: Callable[[dict], object]) -> object:
        return _m54_validate_output(
            agent(context), database, state, known_doc_ids, input_satisfied,
        )

    context = {
        **state,
        "doc_id": doc_id,
        "user_input": user_input,
        "execution_profile": profile,
    }
    value, attempt_id, _attempt_dir = _m4_4_model(
        database,
        workspace,
        case_id,
        M54_TASK_KEY,
        route,
        profile,
        threading.BoundedSemaphore(1),
        invoke,
        coordinator_agent,
        None if runtime_candidates is None else runtime_candidates.get("coordinator"),
        M54_COORDINATOR_PROMPT,
        context,
        "coordinator",
        create_langchain_coordinator_agent,
    )
    terminate_attempt(database, case_id, M54_TASK_KEY, attempt_id, "completed")
    return {
        "case_id": case_id,
        "status": value["status"],
        "waiting_input_type": value["waiting_input_type"],
        "task_id": value["task_id"],
        "doc_id": value["doc_id"],
        "node_position": value["node_position"],
        "message": value["message"],
        "coordinator_attempt_id": attempt_id,
    }


def _m54_is_waiting_result(
    database: Path, case_id: str, result: object,
) -> bool:
    if not isinstance(result, Mapping) or not isinstance(result.get("waiting_input_type"), str):
        return False
    status, _phase = _m54_case_values(database, case_id)
    result_status = result.get("status")
    if status == "waiting_user" and not (
        isinstance(result_status, str) and result_status.startswith("blocked")
    ):
        return True
    return (
        isinstance(result_status, str)
        and (
            result_status.startswith(("waiting", "deferred"))
            or result_status.endswith("manual_scheduling_deferred")
        )
    )


def _m54_prepare_wait(
    database: Path,
    workspace: Path,
    case_id: str,
    result: Mapping[str, object],
    profile: str,
    route: Mapping[str, object],
    coordinator_agent: Callable[[dict], object] | None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None,
    user_input: str | None,
) -> tuple[dict | None, bool]:
    state = _m54_state_for_result(database, workspace, case_id, result)
    _m54_write_state(database, state)
    current_status, current_phase = _m54_case_values(database, case_id)
    if current_status != "waiting_user":
        _update_case(
            database,
            case_id,
            "waiting_user",
            current_phase or state["waiting_input_type"],
        )
    satisfied = _m54_input_satisfied(database, workspace, case_id, state)
    if satisfied and user_input is None:
        return None, True
    response = _m54_call(
        database,
        workspace,
        case_id,
        profile,
        route,
        coordinator_agent,
        runtime_candidates,
        state,
        user_input,
        doc_id=result.get("doc_id") if isinstance(result.get("doc_id"), str) else None,
    )
    if response["status"] == "waiting":
        return response, False
    return None, True


def _coordinate_m2(
    database: Path,
    case_workspace: Path,
    case_id: str,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    task_info_available: bool,
    feature_available: bool,
    execution_profile: str,
) -> TechnicalState:
    if _selection_json(database, case_workspace, case_id, "feature") is not None:
        return _technical_state(database, case_id, "complete", task_key="feature")

    target = _selected_target(database, case_workspace, case_id)
    if target is None:
        called, _, exhausted = _online_fetch_history(database, case_id)
        if exhausted:
            return _technical_state(
                database,
                case_id,
                "waiting",
                task_key="target-fetch",
                waiting_input_type="user_pdf",
            )
        if execution_profile == "formal":
            pending = next(
                (
                    source
                    for source in TARGET_FETCH_SOURCES
                    if source not in called
                    and not (source == "epo_fulltext" and case_id.startswith("CN"))
                ),
                None,
            )
            if pending is not None and pending not in fetch_sources:
                return _technical_state(
                    database,
                    case_id,
                    "blocked",
                    task_key="target-fetch",
                    waiting_input_type=f"fetch_adapter:{pending}",
                )
        return _technical_state(database, case_id, "target_fetch", task_key="target-fetch")

    if target[0].get("execution_profile") != execution_profile:
        raise M2Error("selected target Fetch belongs to a different execution profile")
    if _selection_json(database, case_workspace, case_id, "task-info") is None:
        if not task_info_available:
            return _technical_state(
                database,
                case_id,
                "blocked",
                task_key="task-info",
                waiting_input_type="task_info_model",
            )
        return _technical_state(database, case_id, "task_info", task_key="task-info")
    if not feature_available:
        return _technical_state(
            database,
            case_id,
            "blocked",
            task_key="feature",
            waiting_input_type="feature_model",
        )
    return _technical_state(database, case_id, "feature", task_key="feature")


def _run_case_impl(
    workspace_root: Path,
    identifier: str,
    *,
    fetch_sources: Mapping[str, Callable[[dict], object]],
    task_info_builder: Callable[[dict], object] | None = None,
    feature_agent: Callable[[dict], object] | None = None,
    paper_agent: Callable[[dict], object] | None = None,
    pscreen_agent: Callable[[dict], object] | None = None,
    paper_tools: Mapping[str, Callable[[dict], object]] | None = None,
    anna_tools: Mapping[str, Callable[[dict], object]] | None = None,
    m45_fetch_agent: Callable[[dict], object] | None = None,
    m45_compare_agent: Callable[[dict], object] | None = None,
    m46_fetch_agent: Callable[[dict], object] | None = None,
    m46_compare_agent: Callable[[dict], object] | None = None,
    judge_agent: Callable[[dict], object] | None = None,
    report_agent: Callable[[dict], object] | None = None,
    pdf_tools: Mapping[str, Callable[[dict], object]] | None = None,
    public_doi_tools: Mapping[str, Callable[[dict], object]] | None = None,
    m3_agents: Mapping[str, Callable[[dict], object]] | None = None,
    epo_search: Callable[[dict], object] | None = None,
    compare_fetch_source: Callable[[dict], object]
    | Mapping[str, Callable[[dict], object]] | None = None,
    m3_prompts: Mapping[str, str] | None = None,
    m4_1: bool = False,
    m4_2: bool = False,
    m4_3: bool = False,
    m4_4: bool = False,
    m4_5: bool = False,
    m4_6: bool = False,
    m4_8: bool = False,
    m4_10: bool = False,
    m4_11: bool = False,
    m4_12a: bool = False,
    m4_12b1: bool = False,
    m5_1: bool = False,
    m5_2: bool = False,
    m5_3: bool = False,
    paper_round_id: str = "paper_round_001",
    paper_search_goal: str = "novelty_search",
    known_paper_ids: Sequence[str] = (),
    known_dois: Sequence[str] = (),
    paper_gap_context: Mapping[str, object] | None = None,
    resume: bool = False,
    feature_only: bool = False,
    execution_profile: str = "fixture",
    routes: Mapping[str, dict] | None = None,
    runtime_candidates: Mapping[str, Sequence[RuntimeCandidate]] | None = None,
) -> dict:
    route_snapshots = _execution_routes(execution_profile, routes)
    if m4_6 or m4_8 or m4_10 or m4_11 or m4_12a or m4_12b1:
        m46_fetch_agent = m46_fetch_agent or m45_fetch_agent
        m46_compare_agent = m46_compare_agent or m45_compare_agent
    if execution_profile == "fixture" and runtime_candidates is not None:
        raise M2Error("fixture execution cannot use private runtime candidates")
    if m5_1 or m5_2:
        if execution_profile == "fixture" and not callable(judge_agent):
            raise M2Error("M5.1/M5.2 fixture requires a Judge agent")
        if execution_profile == "formal" and judge_agent is not None:
            raise M2Error("formal M5.1/M5.2 Judge is fixed by the runtime")
    if m5_3:
        if execution_profile == "fixture" and not callable(report_agent):
            raise M2Error("M5.3 fixture requires a Report agent")
        if execution_profile == "formal" and report_agent is not None:
            raise M2Error("formal M5.3 Report is fixed by the runtime")
        if execution_profile == "formal" and (
            runtime_candidates is None or "report" not in runtime_candidates
        ):
            raise M2Error("M5.3 formal model candidates are not configured")
    task_info_runtime = (
        runtime_candidates.get("coordinator") if runtime_candidates is not None else None
    ) or None
    feature_runtime = (
        runtime_candidates.get("feature") if runtime_candidates is not None else None
    ) or None
    m3_requested = any(value is not None for value in (
        m3_agents, epo_search, compare_fetch_source, m3_prompts
    ))
    if (m4_4 or m4_5 or m4_6 or m4_8 or m4_10 or m4_11 or m4_12a or m4_12b1) and m3_requested:
        raise M2Error("M4.4/M4.5/M4.6/M4.8/M4.10/M4.11/M4.12a/M4.12b1 consume selected M2 artifacts and do not run M3")
    if m3_requested:
        if epo_search is None or compare_fetch_source is None:
            raise M2Error("M3 requires both EPO search and fulltext sources")
        if execution_profile == "fixture" and (
            not isinstance(m3_agents, Mapping) or set(m3_agents) != set(M3_MODELS)
        ):
            raise M2Error("M3 fixture requires exactly Search, Screen, Fetch, Compare agents")
        if execution_profile == "formal" and m3_agents is not None:
            raise M2Error("formal M3 agents are fixed by the runtime")
        if execution_profile == "formal" and (
            runtime_candidates is None or not set(M3_MODELS) <= set(runtime_candidates)
        ):
            raise M2Error("formal M3 model candidates are not configured")
        if execution_profile == "formal" and (
            not isinstance(m3_prompts, Mapping)
            or not {"search", "screen", "compare"} <= set(m3_prompts)
            or any(
                not isinstance(m3_prompts[role], str) or not m3_prompts[role].strip()
                for role in ("search", "screen", "compare")
            )
        ):
            raise M2Error("formal M3 source contracts are not configured")
    if sum((m4_1, m4_2, m4_3, m4_4, m4_5, m4_6, m4_8, m4_10, m4_11, m4_12a, m4_12b1, m5_1, m5_2, m5_3)) > 1:
        raise M2Error("M4/M5 milestones are mutually exclusive")
    if (m4_1 or m4_2 or m4_3) and not m3_requested:
        raise M2Error("M4 requires the M3 Search, Screen, Fetch, Compare runtime")
    if m4_4 or m4_11 or m4_12a or m4_12b1:
        if execution_profile == "fixture" and (
            not callable(paper_agent) or not callable(pscreen_agent)
        ):
            raise M2Error("M4.4/M4.11/M4.12a fixture requires Paper and PScreen agents")
        if execution_profile == "formal" and (paper_agent is not None or pscreen_agent is not None):
            raise M2Error("formal M4.4/M4.11/M4.12a agents are fixed by the runtime")
        if execution_profile == "formal" and (
            runtime_candidates is None or not set(PAPER_MODELS) <= set(runtime_candidates)
        ):
            raise M2Error("formal M4.4/M4.11/M4.12a model candidates are not configured")
    if m4_5:
        if execution_profile == "fixture" and (
            not callable(m45_fetch_agent) or not callable(m45_compare_agent)
        ):
            raise M2Error("M4.5 fixture requires Fetch and Compare agents")
        if execution_profile == "formal" and (
            m45_fetch_agent is not None or m45_compare_agent is not None
        ):
            raise M2Error("formal M4.5 agents are fixed by the runtime")
        if execution_profile == "formal" and (
            runtime_candidates is None or not {"fetch", "compare"} <= set(runtime_candidates)
        ):
            raise M2Error("formal M4.5 model candidates are not configured")
    if m4_6 or m4_8 or m4_10 or m4_11 or m4_12a or m4_12b1:
        if execution_profile == "fixture" and (
            not callable(m46_fetch_agent) or not callable(m46_compare_agent)
        ):
            raise M2Error("M4.6/M4.8/M4.10/M4.11/M4.12a fixture requires Fetch and Compare agents")
        if execution_profile == "formal" and (
            m46_fetch_agent is not None or m46_compare_agent is not None
        ):
            raise M2Error("formal M4.6/M4.8/M4.10/M4.11/M4.12a agents are fixed by the runtime")
        if execution_profile == "formal" and (
            runtime_candidates is None or not {"fetch", "compare"} <= set(runtime_candidates)
        ):
            raise M2Error("M4.6/M4.8/M4.10/M4.11/M4.12a formal model candidates are not configured")
    if m4_11 or m4_12a or m4_12b1:
        if (
            not isinstance(public_doi_tools, Mapping)
            or not callable(public_doi_tools.get("fetch_source"))
        ):
            raise M2Error("M4.11/M4.12a requires the public_doi adapter")
    if m4_10 and (
        not isinstance(public_doi_tools, Mapping)
        or not callable(public_doi_tools.get("fetch_source"))
    ):
        raise M2Error("M4.10 requires the public_doi adapter")
    prompts = {
        role: (
            _m3_prompt(role, m3_prompts[role])
            if m3_prompts and role != "fetch"
            else M3_PROMPTS[role]
        )
        for role in M3_MODELS
    }
    capacities = _m3_capacities() if (
        m3_requested or m4_4 or m4_5 or m4_6 or m4_8 or m4_10 or m4_11 or m4_12a or m4_12b1 or m5_1 or m5_2 or m5_3
    ) else None
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    with case_lock(case_workspace):
        if resume:
            if m5_3:
                _m53_finalize_running_report(database, case_workspace, case_id)
            _interrupt_running(database, case_id)
        if feature_only:
            result = _run_feature(
                database,
                case_workspace,
                case_id,
                feature_agent,
                route_snapshots["feature"],
                execution_profile,
                feature_runtime,
            )
            return {"case_id": case_id, "status": "feature_selected", "feature": result}
        if m4_3 and resume:
            m4_3_resume = _m4_3_resume_context(database, case_workspace, case_id)
            if m4_3_resume is not None:
                if "result" in m4_3_resume:
                    return m4_3_resume["result"]
                return _run_m4_3(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m3_agents or {},
                    epo_search, compare_fetch_source, runtime_candidates, prompts,
                    round_id=m4_3_resume["round_id"],
                    round_context=m4_3_resume["round_context"],
                    prior_coverage=m4_3_resume["prior_coverage"],
                )
        initial = _technical_state(database, case_id, "coordinator")

        def target_fetch_node(_state: TechnicalState) -> TechnicalState:
            _run_online_fetch(
                database,
                case_workspace,
                case_id,
                fetch_sources,
                route_snapshots["fetch"],
                execution_profile,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="target-fetch"
            )

        def task_info_node(_state: TechnicalState) -> TechnicalState:
            _materialize_task_info(
                database,
                case_workspace,
                case_id,
                task_info_builder,
                route_snapshots["coordinator"],
                execution_profile,
                task_info_runtime,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="task-info"
            )

        def feature_node(_state: TechnicalState) -> TechnicalState:
            _run_feature(
                database,
                case_workspace,
                case_id,
                feature_agent,
                route_snapshots["feature"],
                execution_profile,
                feature_runtime,
            )
            return _technical_state(
                database, case_id, "coordinator", task_key="feature"
            )

        final = asyncio.run(
            run_m2_graph(
                database,
                case_id,
                initial,
                coordinator=lambda _state: _coordinate_m2(
                    database,
                    case_workspace,
                    case_id,
                    fetch_sources,
                    task_info_builder is not None or task_info_runtime is not None,
                    feature_agent is not None or feature_runtime is not None,
                    execution_profile,
                ),
                target_fetch=target_fetch_node,
                task_info=task_info_node,
                feature=feature_node,
                resume=resume,
            )
        )
        waiting = final["waiting_input_type"]
        if final["node_position"] == "complete":
            if m5_3:
                return _run_m5_3(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, report_agent, runtime_candidates,
                )
            if m5_2:
                if not m3_requested:
                    raise M2Error("M5.2 requires the M3 Search, Screen, Fetch, Compare runtime")
                return _run_m5_2(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, judge_agent, m3_agents or {},
                    epo_search, compare_fetch_source, runtime_candidates, prompts,
                )
            if m5_1:
                return _run_m5_1(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, judge_agent, runtime_candidates,
                )
            if m4_12b1:
                return _run_m4_12b1(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, paper_agent, pscreen_agent,
                    paper_tools, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, public_doi_tools or {}, runtime_candidates,
                    paper_round_id=paper_round_id,
                    paper_search_goal=paper_search_goal,
                    known_paper_ids=known_paper_ids,
                    known_dois=known_dois,
                )
            if m4_11:
                return _run_m4_11(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, paper_agent, pscreen_agent,
                    paper_tools, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, public_doi_tools or {}, runtime_candidates,
                    paper_round_id=paper_round_id,
                    paper_search_goal=paper_search_goal,
                    known_paper_ids=known_paper_ids,
                    known_dois=known_dois,
                )
            if m4_12a:
                return _run_m4_12a(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, paper_agent, pscreen_agent,
                    paper_tools, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, public_doi_tools or {}, runtime_candidates,
                    paper_round_id=paper_round_id,
                    paper_search_goal=paper_search_goal,
                    known_paper_ids=known_paper_ids,
                    known_dois=known_dois,
                )
            if m4_10:
                return _run_m4_8(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, runtime_candidates,
                    paper_round_id=paper_round_id,
                    public_doi_tools=public_doi_tools or {},
                )
            if m4_8:
                return _run_m4_8(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, runtime_candidates,
                    paper_round_id=paper_round_id,
                )
            if m4_6:
                return _run_m4_6(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m46_fetch_agent, m46_compare_agent,
                    anna_tools, pdf_tools, runtime_candidates,
                    paper_round_id=paper_round_id,
                )
            if m4_5:
                return _run_m4_5(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m45_fetch_agent, m45_compare_agent,
                    anna_tools, runtime_candidates, paper_round_id=paper_round_id,
                )
            if m4_4:
                return _run_m4_4(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, paper_agent, pscreen_agent,
                    paper_tools, runtime_candidates,
                    paper_round_id=paper_round_id,
                    paper_search_goal=paper_search_goal,
                    known_paper_ids=known_paper_ids,
                    known_dois=known_dois,
                    gap_context=paper_gap_context,
                )
            if m3_requested:
                if m4_3:
                    return _run_m4_3(
                        database, case_workspace, case_id, execution_profile,
                        route_snapshots, capacities, m3_agents or {},
                        epo_search, compare_fetch_source, runtime_candidates, prompts,
                    )
                if m4_2:
                    return _run_m4_1(
                        database, case_workspace, case_id, execution_profile,
                        route_snapshots, capacities, m3_agents or {},
                        epo_search, compare_fetch_source, runtime_candidates,
                        prompts, candidate_continuation=True,
                    )
                result = _run_m3(
                    database, case_workspace, case_id, execution_profile,
                    route_snapshots, capacities, m3_agents or {},
                    epo_search, compare_fetch_source, runtime_candidates,
                    prompts,
                )
                if m4_1:
                    return _run_m4_1(
                        database, case_workspace, case_id, execution_profile,
                        route_snapshots, capacities, m3_agents or {},
                        epo_search, compare_fetch_source, runtime_candidates,
                        prompts,
                    )
                return result
            return {"case_id": case_id, "status": "feature_selected"}
        if waiting == "user_pdf":
            return {
                "case_id": case_id,
                "status": "waiting_user_pdf",
                "waiting_input_type": "user_pdf",
                "task_key": "target-fetch",
            }
        if waiting == "task_info_model":
            return {
                "case_id": case_id,
                "status": "blocked_task_info_builder",
                "waiting_input_type": "task_info_model",
                "task_key": "task-info",
            }
        if waiting == "feature_model":
            return {
                "case_id": case_id,
                "status": "blocked_feature_agent",
                "waiting_input_type": "feature_model",
                "task_key": "feature",
            }
    return {
        "case_id": case_id,
        "status": "blocked_configuration",
        "barrier": waiting,
        "waiting_input_type": waiting,
        "task_key": "target-fetch" if isinstance(waiting, str) and waiting.startswith("fetch_adapter:") else "",
    }


def run_case(
    workspace_root: Path,
    identifier: str,
    *args,
    coordinator_agent: Callable[[dict], object] | None = None,
    user_input: str | None = None,
    m5_4: bool = False,
    capture_model_io: bool = False,
    **kwargs,
) -> dict:
    if not isinstance(capture_model_io, bool):
        raise M2Error("capture_model_io must be a boolean")
    with _model_io_capture_scope(capture_model_io):
        return _run_case_entry(
            workspace_root,
            identifier,
            *args,
            coordinator_agent=coordinator_agent,
            user_input=user_input,
            m5_4=m5_4,
            **kwargs,
        )


def _run_case_entry(
    workspace_root: Path,
    identifier: str,
    *args,
    coordinator_agent: Callable[[dict], object] | None = None,
    user_input: str | None = None,
    m5_4: bool = False,
    **kwargs,
) -> dict:
    """Run the legacy stages and add the M5.4 technical waiting boundary."""
    if user_input is not None and not isinstance(user_input, str):
        raise M2Error("coordinator user_input must be a string")
    profile = kwargs.get("execution_profile", "fixture")
    enabled = (
        m5_4
        or coordinator_agent is not None
        or user_input is not None
    )
    if not enabled:
        return _run_case_impl(workspace_root, identifier, *args, **kwargs)

    route_snapshots = _execution_routes(profile, kwargs.get("routes"))
    _coordinator_route(route_snapshots)
    runtime_candidates = kwargs.get("runtime_candidates")
    case_id, case_workspace, database = _case_paths(workspace_root, identifier)
    pending_input = user_input

    if kwargs.get("resume"):
        with case_lock(case_workspace):
            status, _phase = _m54_case_values(database, case_id)
            state = None if status == "completed" else _m54_read_state(
                database, case_workspace, case_id
            )
            if state is not None:
                pending = {
                    "case_id": case_id,
                    "status": "waiting",
                    "waiting_input_type": state["waiting_input_type"],
                    "task_key": state["task_id"],
                }
                response, ready = _m54_prepare_wait(
                    database,
                    case_workspace,
                    case_id,
                    pending,
                    profile,
                    route_snapshots["coordinator"],
                    coordinator_agent,
                    runtime_candidates,
                    user_input,
                )
                if response is not None:
                    return response
                if not ready:
                    return pending
                pending_input = None
        kwargs = dict(kwargs)

    for round_number in range(2):
        result = _run_case_impl(workspace_root, identifier, *args, **kwargs)
        if not _m54_is_waiting_result(database, case_id, result):
            return result
        with case_lock(case_workspace):
            response, ready = _m54_prepare_wait(
                database,
                case_workspace,
                case_id,
                result,
                profile,
                route_snapshots["coordinator"],
                coordinator_agent,
                runtime_candidates,
                pending_input,
            )
        if response is not None:
            return response
        if not ready or round_number:
            return result
        kwargs = dict(kwargs)
        kwargs["resume"] = True
        pending_input = None
    return result
