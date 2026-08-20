import argparse
import json
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

import langsmith as ls

from .config import (
    ConfigError,
    load_mcp_environment,
    load_mcp_source_root,
    load_runtime_config,
    validate_config,
)
from .db import BusinessRuleError, case_status
from .aminer_mcp import AminerMcpClient, load_aminer_source
from .anna_mcp import AnnaMcpClient, load_anna_source
from .epo_mcp import EpoMcpClient, load_patent_contracts, load_patent_source
from .pdf_mcp import OcrMcpClient, PdfMcpClient, load_ocr_source, load_pdf_source
from .patsnap_mcp import PatsnapMcpClient, load_patsnap_converter, load_patsnap_source
from .public_doi import PublicDoiClient
from .google_patents import (
    formal_compare_fetch_sources,
    formal_fetch_sources,
    formal_identity_sources,
    process_local_pdf,
)
from .runner import (
    REPLY_INPUT_ROLES,
    REPORT_REQUIRED_HEADINGS,
    create_case_from_identifier,
    create_case_from_pdf,
    decline_manual_fulltext,
    prepare_reply_inputs,
    provide_paper_pdf,
    provide_pdf,
    run_amendment_review,
    run_reply,
    run_reply_review_handoff,
    run_reply_review_final,
    run_reply_review_precheck,
    run_case,
    submit_manual_fulltext,
)


def _fixture(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise BusinessRuleError(f"cannot load fixture {path}: {error}") from error
    if not isinstance(value, dict):
        raise BusinessRuleError("fixture must be one JSON object")
    return value


def _constant_calls(values: object) -> dict:
    if not isinstance(values, dict):
        return {}
    return {name: (lambda _context, result=result: result) for name, result in values.items()}


def _serialized_adapter(adapter, lock):

    def invoke(request):
        with lock:
            return adapter(request)

    return invoke


def _mcp_source_root(args) -> Path:
    return args.patent_source_root or load_mcp_source_root(args.secrets_file)


def _mcp_caller_root(workspace_root: Path) -> Path:
    resolved = workspace_root.resolve()
    workspace = next(
        (candidate for candidate in (resolved, *resolved.parents) if candidate.name == "workspace"),
        None,
    )
    if workspace is None:
        raise ConfigError("formal MCP workspace root must be inside a workspace directory")
    return workspace.parent


def _lazy_patsnap_tools(source_root: Path, secrets_file: Path):
    client = None

    def search(request):
        nonlocal client
        if client is None:
            client = PatsnapMcpClient(
                load_patsnap_source(source_root, secrets_file=secrets_file)
            )
            client.validate()
        return client.search(request)

    def close():
        nonlocal client
        if client is not None:
            client.close()
            client = None

    return search, close


@contextmanager
def _formal_pdf_tools(args, *, serialized: bool):
    pdf_mcp = paddle_ocr = deepseek_ocr = None
    try:
        source_root = _mcp_source_root(args)
        paddle_environment = load_mcp_environment("paddleocr", args.secrets_file)
        pdf_mcp = PdfMcpClient(load_pdf_source(source_root))
        pdf_mcp.validate()
        paddle_ocr = OcrMcpClient(
            load_ocr_source(
                source_root, "paddleocr_vl",
                environment=paddle_environment,
            )
        )
        deepseek_ocr = OcrMcpClient(
            load_ocr_source(source_root, "deepseek_ocr_2")
        )
        ocr_root = args.workspace_root.resolve()
        caller_root = _mcp_caller_root(args.workspace_root)
        for client in (paddle_ocr, deepseek_ocr):
            client.source.environment["PATENT_WORKSPACE_ROOT"] = str(ocr_root)
            client.source.environment["MCP_CALLER_WORKSPACE_ROOT"] = str(caller_root)
            client.workspace_root = ocr_root
        paddle_ocr.validate()
        deepseek_ocr.validate()
        adapters = {
            "mcp_pdf": pdf_mcp.extract_pdf_text,
            "paddleocr_vl": paddle_ocr.ocr,
            "deepseek_ocr_2": deepseek_ocr.ocr,
        }
        if serialized:
            adapters = {
                name: _serialized_adapter(adapter, threading.Lock())
                for name, adapter in adapters.items()
            }
        yield adapters
    finally:
        for client in (deepseek_ocr, paddle_ocr, pdf_mcp):
            if client is not None:
                client.close()


def _fixture_feature(document: dict):
    value = document.get("feature")
    if not isinstance(value, dict):
        return None

    def invoke(context):
        result = dict(value)
        result.setdefault("schema_version", 1)
        result.setdefault("case_id", context["case_id"])
        result.setdefault("task_key", "feature")
        result.setdefault("selected_target_fulltext", context["target_fulltext_path"])
        result.setdefault("selected_task_info_file", "task_info.json")
        result.setdefault("task_info_sha256", context["task_info_sha256"])
        result.setdefault("claim_relations", [])
        return result

    return invoke


def _fixture_pdf(document: dict):
    value = document.get("pdf")
    return None if not isinstance(value, dict) else lambda _path: value


def _fixture_m3(document: dict) -> dict:
    value = document.get("m3")
    if not isinstance(value, dict):
        return {}
    required = {"query", "search_response", "fetch_response", "comparisons"}
    if set(value) != required:
        raise BusinessRuleError("M3 fixture fields are invalid")

    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        if "previous_compare_path" in context:
            context["read_file"](context["previous_compare_path"])
        receipt = context["epo_search"](value["query"])
        candidates = receipt.get("candidates", [])
        return {"selected_doc_id": candidates[0]["doc_id"] if candidates else None}

    def screen(context):
        context["read_file"](context["search_path"])
        return {"decision": "selected"}

    def fetch(context):
        context["read_file"](context["screen_path"])
        result = context["fetch_source"](
            context["source_priority"][0], context["doc_id"]
        )
        if result.get("status") == "success":
            return context["submit_fetch"](result["receipt_id"])
        return context["finish_fetch"]("needs_input", "sources_exhausted")

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": value["comparisons"]}

    return {
        "m3_agents": {
            "search": search, "screen": screen, "fetch": fetch, "compare": compare,
        },
        "epo_search": lambda _query: value["search_response"],
        "compare_fetch_source": lambda _context: value["fetch_response"],
    }


def _fixture_paper(document: dict) -> dict:
    value = document.get("paper")
    if not isinstance(value, dict):
        return {}
    candidates = value.get("candidates", [])
    pscreen = value.get("pscreen")
    if not isinstance(candidates, list) or not isinstance(pscreen, dict):
        raise BusinessRuleError("Paper fixture fields are invalid")
    tool_values = value.get("tools")
    if not isinstance(tool_values, dict):
        tool_values = {
            "search_papers": {"status": "success", "results": candidates},
        }

    def paper(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        context["search_papers"](value.get("query", "fixture paper search"))
        result = value.get("result", {
            "schema_version": 1, "status": "completed", "candidates": candidates,
        })
        return result

    def screen(context):
        for key in (
            "task_info_path", "feature_path", "paper_result_path",
            "enriched_candidates_path",
        ):
            context["read_file"](context[key])
        return pscreen

    return {
        "paper_agent": paper,
        "pscreen_agent": screen,
        "paper_tools": _constant_calls(tool_values),
    }


def _fixture_m45(document: dict) -> dict:
    value = document.get("m4_5")
    if not isinstance(value, dict):
        return {}
    anna_values = value.get("anna")
    if not isinstance(anna_values, dict):
        anna_values = {}

    def fetch(context):
        context["read_file"](context["pscreen_path"])
        context["read_file"](context["input_packet_path"])
        fetched = context["fetch_source"]("anna", context["doc_id"])
        if fetched.get("status") == "success":
            return context["submit_fetch"](fetched["receipt_id"])
        return context["finish_fetch"](
            "needs_input", fetched.get("error_class", "needs_normalization")
        )

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": value.get("comparisons", [])}

    return {
        "m45_fetch_agent": fetch,
        "m45_compare_agent": compare,
        "anna_tools": _constant_calls(anna_values),
    }


def _fixture_m46(document: dict) -> dict:
    value = document.get("m4_6")
    if not isinstance(value, dict):
        return {}
    anna_value = value.get("anna", {})
    pdf_value = value.get("pdf", {})
    ocr_value = value.get("ocr", {})
    if not isinstance(anna_value, dict) or not isinstance(pdf_value, dict) or not isinstance(ocr_value, dict):
        raise BusinessRuleError("M4.6 fixture fields are invalid")

    def anna(request):
        result = dict(anna_value)
        if isinstance(result.get("pdf_bytes"), str):
            path = Path(request["download_root"]) / "fixture.pdf"
            path.write_bytes(result.pop("pdf_bytes").encode())
            result["file_path"] = str(path)
        return result

    def pdf_adapter(request):
        result = pdf_value.get("mcp_pdf", {})
        return dict(result) if isinstance(result, dict) else {"status": "failed", "error_class": "fixture_invalid"}

    def ocr_adapter(request, source):
        result = ocr_value.get(source, {})
        if not isinstance(result, dict):
            return {"status": "failed", "error_class": "fixture_invalid"}
        result = dict(result)
        if isinstance(result.get("text"), str):
            Path(request["output_file"]).write_text(result.pop("text"), encoding="utf-8")
            result.setdefault("status", "success")
            result.setdefault("output_file", request["output_file"])
            result.setdefault("char_count", len(Path(request["output_file"]).read_text(encoding="utf-8")))
        return result

    def fetch(context):
        context["read_file"](context["pscreen_path"])
        context["read_file"](context["input_packet_path"])
        allowed = context.get("allowed_sources", [])
        source = value.get("ocr_source") if "ocr_source" in allowed else allowed[0] if allowed else None
        if source is None:
            return context["finish_fetch"]("needs_input", "sources_exhausted")
        result = context["fetch_source"](source, context["doc_id"])
        if result.get("status") == "success":
            return context["submit_fetch"](result["receipt_id"])
        if result.get("status") in {"needs_normalization", "no_text"}:
            next_source = context.get("allowed_sources", [])
            if next_source:
                return fetch(context)
            return context["finish_fetch"]("needs_input", "needs_normalization")
        return context["finish_fetch"]("needs_input", result.get("reason_code", "sources_exhausted"))

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": value.get("comparisons", [])}

    return {
        "m46_fetch_agent": fetch,
        "m46_compare_agent": compare,
        "anna_tools": {"fetch_source": anna},
        "pdf_tools": {
            "mcp_pdf": pdf_adapter,
            **{
                source: (lambda request, source=source: ocr_adapter(request, source))
                for source in ("paddleocr_vl", "deepseek_ocr_2")
            },
        },
    }


def _fixture_m48(document: dict) -> dict:
    value = document.get("m4_8")
    if not isinstance(value, dict):
        return {}
    return _fixture_m46({**document, "m4_6": value})


def _fixture_m410(document: dict) -> dict:
    value = document.get("m4_10")
    if not isinstance(value, dict):
        return {}
    result = _fixture_m46({**document, "m4_6": value})
    public_value = value.get("public_doi", {})
    if not isinstance(public_value, dict):
        raise BusinessRuleError("M4.10 public_doi fixture fields are invalid")

    def public(request):
        response = dict(public_value)
        if isinstance(response.get("pdf_bytes"), str):
            path = Path(request["download_root"]) / "fixture.pdf"
            path.write_bytes(response.pop("pdf_bytes").encode())
            response["file_path"] = str(path)
        return response

    result["public_doi_tools"] = {"fetch_source": public}
    return result


def _fixture_m411(document: dict) -> dict:
    if "m4_10" not in document and isinstance(document.get("m4_11"), dict):
        document = {**document, "m4_10": document["m4_11"]}
    return {**_fixture_paper(document), **_fixture_m410(document)}


def _fixture_m51(document: dict) -> dict:
    value = document.get("m5_1", document.get("judge", {}))
    if not isinstance(value, dict):
        return {}

    def judge(context):
        packet = json.loads(context["read_file"](context["packet_path"]))
        for path, _sha256 in packet["inputs"].values():
            context["read_file"](path)
        compare = packet["compares"][0]
        configured = value.get("result", value)
        request = configured.get("needs_common_knowledge")
        if request is not None:
            result = {
                "claims": configured.get("claims", []),
                "needs_common_knowledge": request,
            }
        else:
            claims = []
            for claim_number in packet["claim_numbers"]:
                claims.append({
                    "claim_number": claim_number,
                    "novelty": configured.get("novelty", "uncertain"),
                    "inventive_step": configured.get("inventive_step", "uncertain"),
                    "adopted_documents": [compare["document_id"]],
                    "combinations": [],
                    "reasoning": configured.get("reasoning", "Fixture Judge conclusion."),
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": configured.get("novelty", "uncertain"),
                        "inventive_step": configured.get("inventive_step", "uncertain"),
                        "reasoning": configured.get("reasoning", "Fixture Feature conclusion."),
                        "evidence_refs": [{
                            "document_id": compare["document_id"],
                            "compare_task_key": compare["task_key"],
                            "fulltext_path": compare["fulltext"]["path"],
                        }],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [{
                        "document_id": compare["document_id"],
                        "compare_task_key": compare["task_key"],
                        "fulltext_path": compare["fulltext"]["path"],
                    }],
                })
            result = {"claims": claims, "needs_common_knowledge": None}
        return context["submit_judge"](result)

    return {"judge_agent": judge}


def _fixture_m52(document: dict) -> dict:
    value = document.get("m5_2")
    if not isinstance(value, dict):
        value = document.get("m5_1", document.get("judge", {}))
    return _fixture_m51({"m5_1": value})


def _fixture_m53(document: dict) -> dict:
    value = document.get("m5_3", document.get("report", {}))
    if not isinstance(value, dict):
        return {}
    markdown = value.get("markdown")
    if "markdown" not in value:
        markdown = "# Fixture Report\n\n" + "\n\n".join(
            f"{heading}\n\nFixture report content." for heading in REPORT_REQUIRED_HEADINGS
        )

    def report(context):
        packet = json.loads(context["read_file"](context["packet_path"]))
        for path, _sha256 in packet["inputs"].values():
            context["read_file"](path)
        return context["submit_report"](markdown)

    return {"report_agent": report}


def _fixture_m54(document: dict) -> dict:
    value = document.get("m5_4", document.get("coordinator"))
    if not isinstance(value, dict):
        return {}

    def coordinator(context):
        response = value.get("response", value.get("output", value))
        if not isinstance(response, dict):
            return response
        return {
            "status": response.get("status", "waiting"),
            "waiting_input_type": response.get(
                "waiting_input_type", context["waiting_input_type"]
            ),
            "task_id": response.get("task_id", context["task_id"]),
            "doc_id": response.get("doc_id"),
            "node_position": response.get("node_position", "waiting"),
            "message": response.get("message", "请提供所需输入。"),
        }

    return {"coordinator_agent": coordinator}


def _fixture_m71(document: dict):
    value = document.get("m7_1", document.get("amendment_review", {}))
    if not isinstance(value, dict):
        return None
    configured = value.get("result", value.get("output", value))

    def amendment_review(context):
        context["read_file"](context["input_manifest_file"])
        for path in context["allowed_inputs"]:
            context["read_file"](path)
        if not isinstance(configured, dict):
            return configured
        result = dict(configured)
        result.setdefault("schema_version", 1)
        result.setdefault("case_id", context["case_id"])
        result.setdefault("task_key", context["task_key"])
        result.setdefault("attempt_id", context["_attempt_id"])
        result.setdefault("reply_round_id", context["reply_round_id"])
        result.setdefault("notice_round", context["notice_round"])
        result.setdefault("input_manifest_file", context["input_manifest_file"])
        result.setdefault("input_manifest_sha256", context["input_manifest_sha256"])
        result.setdefault("input_hashes", context["input_hashes"])
        result.setdefault("unchanged_declaration", "unchanged")
        result.setdefault("input_complete", True)
        result.setdefault("requires_full_review", False)
        result.setdefault("new_evidence_required", False)
        result.setdefault("reason", "fixture unchanged declaration")
        return result

    return amendment_review


def _fixture_m72(document: dict, *, final: bool = False):
    value = (
        document.get("m7_2_final", document.get("reply_review_final", {}))
        if final else document.get("m7_2_precheck", document.get("reply_review_precheck", {}))
    )
    if not isinstance(value, dict):
        return None
    configured = value.get("result", value.get("output", value))

    def reply_review(context):
        context["read_file"](context["packet_path"])
        contents = {}
        for path in context["allowed_inputs"]:
            contents[path] = context["read_file"](path)
        if not isinstance(configured, dict):
            return configured
        precheck = (
            json.loads(contents[context["precheck_file"]]) if final else None
        )
        result = dict(configured)
        result.setdefault("schema_version", 2)
        result.setdefault("phase", "final" if final else "precheck")
        result.setdefault("case_id", context["case_id"])
        result.setdefault("task_key", context["task_key"])
        result.setdefault("attempt_id", context["_attempt_id"])
        result.setdefault("reply_round_id", context["reply_round_id"])
        result.setdefault("notice_round", context["notice_round"])
        result.setdefault("input_manifest_file", context["input_manifest_file"])
        result.setdefault("input_manifest_sha256", context["input_manifest_sha256"])
        result.setdefault("input_hashes", context["input_hashes"])
        result.setdefault("amendment_review_file", context["amendment_review_file"])
        result.setdefault("amendment_review_sha256", context["amendment_review_sha256"])
        result.setdefault("basis_ids", precheck["basis_ids"] if final else ["ck-1"])
        result.setdefault("points", precheck["points"] if final else [{
            "point_id": 1,
            "basis_id": "ck-1",
            "challenge_status": "none",
            "used_in_prior_office_action": True,
            "argument_summary": "fixture point",
            "claim_basis": "explicit",
            "argument_merit": "unsupported",
            "outcome_impact": "none",
            "chain_coverage": "covered",
        }])
        if final:
            result.setdefault("route", "reuse_existing_chain")
            result.setdefault("precheck_file", context["precheck_file"])
            result.setdefault("precheck_sha256", context["precheck_sha256"])
            result.setdefault("amendment_review_file", context["amendment_review_file"])
            result.setdefault("amendment_review_sha256", context["amendment_review_sha256"])
            compares = context["packet"].get("selected_evidence", {}).get("compares", [])
            result.setdefault(
                "prior_art_fulltext_files",
                [item["fulltext"]["path"] for item in compares],
            )
            result.setdefault("outcome", "negative")
            judge_path = context["packet"]["selected_evidence"]["selected_judge"][
                "artifact_path"
            ]
            result.setdefault("reply_plan", [{
                "point_id": point["point_id"],
                "basis_id": point["basis_id"],
                "disposition": "negative",
                "assessment": {"kind": "negative_reason", "text": "fixture"},
                "evidence_files": [judge_path],
            } for point in result["points"]])
            basis_statuses = [
                "presumed_established"
                if point["challenge_status"] == "none" else "sufficient"
                for point in result["points"]
            ]
            result.setdefault(
                "common_knowledge",
                {
                    "used_in_prior_office_action": True,
                    "evidence_status": basis_statuses[0]
                    if len(set(basis_statuses)) == 1 else "per_basis",
                },
            )
            result.setdefault("common_knowledge_basis_results", [{
                "basis_id": point["basis_id"],
                "used_in_prior_office_action": True,
                "challenge_status": point["challenge_status"],
                "evidence_status": status,
                "evidence_files": [] if status == "presumed_established" else [judge_path],
            } for point, status in zip(result["points"], basis_statuses, strict=True)])
            result.setdefault("uses_new_prior_art", False)
            result.setdefault("automatic_search", False)
            result.setdefault("existing_evidence_rechecked", False)
            result.setdefault("full_review_handoff", False)
        return result

    return reply_review


def _fixture_m73(document: dict):
    value = document.get("m7_3", document.get("reply", {}))
    if not isinstance(value, dict):
        return None
    configured = value.get("markdown", value.get("output", value))

    def reply(context):
        context["read_file"](context["packet_path"])
        for path in context["allowed_inputs"]:
            if path != context["packet_path"]:
                context["read_file"](path)
        return configured

    return reply


def _runtime(args) -> tuple[str, dict | None, dict | None]:
    if args.fixture is not None:
        return "fixture", None, None
    routes, runtime = load_runtime_config(
        args.agents_config, args.routing_config, args.secrets_file
    )
    return "formal", routes, runtime


def _add_runtime_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--fixture", type=Path, help="explicit offline fake adapter/model fixture")
    parser.add_argument("--agents-config", type=Path, default=Path("agents/agents.toml"))
    parser.add_argument("--routing-config", type=Path, default=Path("config/model-routing.toml"))
    parser.add_argument("--secrets-file", type=Path, default=Path("config/secrets.local.toml"))


def _reply_input_argument(value: str) -> tuple[str, Path]:
    role, separator, raw_path = value.partition("=")
    path = Path(raw_path) if separator else Path()
    if (
        not separator
        or role not in REPLY_INPUT_ROLES
        or not raw_path
        or not path.is_absolute()
    ):
        raise argparse.ArgumentTypeError(
            "--input must be role=/absolute/path for one of the six reply-input roles"
        )
    return role, path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="patent")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    commands = parser.add_subparsers(dest="command")
    config = commands.add_parser("config", help="configuration checks")
    config_commands = config.add_subparsers(dest="config_command")
    validate = config_commands.add_parser("validate", help="validate local TOML configuration")
    validate.add_argument("--agents-config", type=Path, default=Path("agents/agents.toml"))
    validate.add_argument("--routing-config", type=Path, default=Path("config/model-routing.toml"))
    validate.add_argument("--secrets-file", type=Path, default=Path("config/secrets.local.toml"))
    case = commands.add_parser("case", help="case operations")
    case_commands = case.add_subparsers(dest="case_command")
    create = case_commands.add_parser("create", help="confirm an identifier and create a case")
    create.add_argument("case_id")
    create.add_argument("--pdf", type=Path, help="bootstrap identity from one user PDF")
    _add_runtime_options(create)
    create.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    for command in ("run", "resume"):
        action = case_commands.add_parser(command, help=f"{command} the case workflow")
        action.add_argument("case_id")
        milestone = action.add_mutually_exclusive_group()
        milestone.add_argument(
            "--m4-1", action="store_true", help="run the fixed patent-only M4.1 slice"
        )
        milestone.add_argument(
            "--m4-2", action="store_true", help="continue rejected patent candidates in-round"
        )
        milestone.add_argument(
            "--m4-3", action="store_true", help="screen the full receipt and pipeline selected patents"
        )
        milestone.add_argument(
            "--m4-4", action="store_true", help="run one Paper to PScreen vertical slice"
        )
        milestone.add_argument(
            "--m4-5", action="store_true", help="run one NPL DOI Fetch to Compare vertical slice"
        )
        milestone.add_argument(
            "--m4-6", action="store_true", help="run one NPL PDF normalization to Compare vertical slice"
        )
        milestone.add_argument(
            "--m4-8", action="store_true", help="fan out selected NPL documents and merge Compare results"
        )
        milestone.add_argument(
            "--m4-10", action="store_true",
            help="fan out NPL documents with exact-DOI public OA fallback",
        )
        milestone.add_argument(
            "--m4-11", action="store_true",
            help="run the automatic Paper round_002 coverage foundation",
        )
        milestone.add_argument(
            "--m4-12a", action="store_true",
            help="run the automatic Paper round_003 termination foundation",
        )
        milestone.add_argument(
            "--m4-12b1", action="store_true",
            help="defer manual Paper fulltext until the automatic path terminates",
        )
        milestone.add_argument(
            "--m5-1", action="store_true",
            help="run the Judge vertical slice from validated Compare inputs",
        )
        milestone.add_argument(
            "--m5-2", action="store_true",
            help="reinforce a selected Judge common-knowledge request and re-run Judge",
        )
        milestone.add_argument(
            "--m5-3", action="store_true",
            help="generate and select the immutable final Markdown Report",
        )
        milestone.add_argument(
            "--m7-1", action="store_true",
            help="run the unchanged-declaration amendment-review gate",
        )
        milestone.add_argument(
            "--m7-2-precheck", action="store_true",
            help="run the reply-review precheck without rerunning evidence or drafting",
        )
        milestone.add_argument(
            "--m7-2-final", action="store_true",
            help="run the final reply-review over the selected reusable evidence chain",
        )
        milestone.add_argument(
            "--m7-3", action="store_true",
            help="generate and select the Markdown reply from the selected final review",
        )
        milestone.add_argument(
            "--m7-4", action="store_true",
            help="persist a user handoff for a non-reusable reply-review route",
        )
        action.add_argument(
            "--notice-round", type=int,
            help="office-action round for M7.1/M7.2/M7.3/M7.4 (for example, 2)",
        )
        action.add_argument(
            "--m5-4", action="store_true",
            help="route user waits through the natural-language Coordinator",
        )
        action.add_argument(
            "--answer", dest="user_input",
            help="natural-language answer for the current Coordinator wait",
        )
        action.add_argument(
            "--capture-model-io", action="store_true",
            help="save redacted local request/response captures for new model calls",
        )
        _add_runtime_options(action)
        action.add_argument(
            "--patent-source-root", type=Path
        )
        action.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    provide = case_commands.add_parser("provide-pdf", help="submit one local target PDF")
    provide.add_argument("case_id")
    provide.add_argument("file", type=Path)
    _add_runtime_options(provide)
    provide.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    provide_paper = case_commands.add_parser(
        "provide-paper-pdf", help="submit one local PDF for the selected NPL manual barrier"
    )
    provide_paper.add_argument("case_id")
    provide_paper.add_argument("file", type=Path)
    provide_paper.add_argument("--paper-round-id", required=True)
    provide_paper.add_argument("--doc-id")
    provide_paper.add_argument(
        "--patent-source-root", type=Path
    )
    _add_runtime_options(provide_paper)
    provide_paper.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    reply_inputs = case_commands.add_parser(
        "prepare-reply-inputs", help="persist one office-action reply input manifest"
    )
    reply_inputs.add_argument("case_id")
    reply_inputs.add_argument("--notice-round", type=int, required=True)
    reply_inputs.add_argument(
        "--input", dest="reply_inputs", action="append", type=_reply_input_argument, required=True
    )
    _add_runtime_options(reply_inputs)
    reply_inputs.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    manual = case_commands.add_parser(
        "manual-fulltext", help="submit or explicitly decline one M4.12b2 candidate"
    )
    manual.add_argument("action", choices=("submit", "decline", "abandon"))
    manual.add_argument("case_id")
    manual.add_argument("external_doc_id")
    manual.add_argument("file", type=Path, nargs="?")
    manual.add_argument(
        "--reason", choices=("user_declined", "manual_abandoned")
    )
    manual.add_argument("--barrier-path")
    manual.add_argument("--barrier-sha256")
    manual.add_argument(
        "--patent-source-root", type=Path
    )
    _add_runtime_options(manual)
    manual.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    status = case_commands.add_parser("status", help="show local case status")
    status.add_argument("case_id")
    status.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    action = (
        args.command,
        getattr(args, "config_command", None) or getattr(args, "case_command", None),
    )
    if action not in {
        ("config", "validate"),
        ("case", "create"),
        ("case", "run"),
        ("case", "resume"),
        ("case", "provide-pdf"),
        ("case", "provide-paper-pdf"),
        ("case", "prepare-reply-inputs"),
        ("case", "manual-fulltext"),
        ("case", "status"),
    }:
        parser.print_help()
        return 0
    try:
        with ls.tracing_context(enabled=False):
            if action == ("config", "validate"):
                validate_config(args.agents_config, args.routing_config, args.secrets_file)
                print("configuration valid")
            elif action == ("case", "create"):
                document = _fixture(args.fixture)
                execution_profile, routes, _runtime_candidates = _runtime(args)
                pdf_processor = (
                    _fixture_pdf(document)
                    if execution_profile == "fixture"
                    else lambda path: process_local_pdf(path, args.case_id)
                )
                if args.pdf is not None:
                    if pdf_processor is None:
                        raise BusinessRuleError("PDF bootstrap adapter is not configured")
                    result = create_case_from_pdf(
                        args.workspace_root,
                        args.case_id,
                        args.pdf,
                        pdf_processor,
                        execution_profile=execution_profile,
                        routes=routes,
                    )
                else:
                    result = create_case_from_identifier(
                        args.workspace_root,
                        args.case_id,
                        _constant_calls(document.get("identity"))
                        if execution_profile == "fixture"
                        else formal_identity_sources(),
                        execution_profile=execution_profile,
                        routes=routes,
                    )
                print(json.dumps(result, ensure_ascii=False))
            elif action in {("case", "run"), ("case", "resume")}:
                document = _fixture(args.fixture)
                execution_profile, routes, runtime_candidates = _runtime(args)
                if args.m7_4:
                    handoff_contract_sha256 = None
                    if execution_profile == "formal":
                        handoff_contract_sha256 = load_patent_contracts(
                            _mcp_source_root(args)
                        ).contract_sha256
                    result = run_reply_review_handoff(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        execution_profile=execution_profile,
                        routes=routes,
                        source_contract_sha256=handoff_contract_sha256,
                        resume=action == ("case", "resume"),
                    )
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
                if args.m7_3:
                    reply_contract_sha256 = None
                    if execution_profile == "formal":
                        reply_contract_sha256 = load_patent_contracts(
                            _mcp_source_root(args)
                        ).contract_sha256
                    result = run_reply(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        reply_agent=(
                            _fixture_m73(document)
                            if execution_profile == "fixture" else None
                        ),
                        execution_profile=execution_profile,
                        routes=routes,
                        runtime_candidates=runtime_candidates,
                        source_contract_sha256=reply_contract_sha256,
                        resume=action == ("case", "resume"),
                    )
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
                if args.m7_2_final:
                    reply_review_contract_sha256 = None
                    if execution_profile == "formal":
                        reply_review_contract_sha256 = load_patent_contracts(
                            _mcp_source_root(args)
                        ).contract_sha256
                    result = run_reply_review_final(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        reply_review_agent=(
                            _fixture_m72(document, final=True)
                            if execution_profile == "fixture" else None
                        ),
                        execution_profile=execution_profile,
                        routes=routes,
                        runtime_candidates=runtime_candidates,
                        source_contract_sha256=reply_review_contract_sha256,
                        resume=action == ("case", "resume"),
                    )
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
                if args.m7_2_precheck:
                    reply_review_contract_sha256 = None
                    if execution_profile == "formal":
                        reply_review_contract_sha256 = load_patent_contracts(
                            _mcp_source_root(args)
                        ).contract_sha256
                    result = run_reply_review_precheck(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        reply_review_agent=(
                            _fixture_m72(document)
                            if execution_profile == "fixture" else None
                        ),
                        execution_profile=execution_profile,
                        routes=routes,
                        runtime_candidates=runtime_candidates,
                        source_contract_sha256=reply_review_contract_sha256,
                        resume=action == ("case", "resume"),
                    )
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
                if args.m7_1:
                    amendment_contract_sha256 = None
                    if execution_profile == "formal":
                        amendment_contract_sha256 = load_patent_contracts(
                            _mcp_source_root(args)
                        ).contract_sha256
                    result = run_amendment_review(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        amendment_agent=(
                            _fixture_m71(document)
                            if execution_profile == "fixture" else None
                        ),
                        execution_profile=execution_profile,
                        routes=routes,
                        runtime_candidates=runtime_candidates,
                        amendment_contract_sha256=amendment_contract_sha256,
                        resume=action == ("case", "resume"),
                    )
                    print(json.dumps(result, ensure_ascii=False))
                    return 0
                requires_aminer = args.m4_4 or args.m4_11 or args.m4_12a or args.m4_12b1
                requires_anna = args.m4_5 or args.m4_6 or args.m4_8 or args.m4_10 or args.m4_11 or args.m4_12a or args.m4_12b1
                requires_ocr = args.m4_6 or args.m4_8 or args.m4_10 or args.m4_11 or args.m4_12a or args.m4_12b1
                aminer_environment = (
                    load_mcp_environment("aminer", args.secrets_file)
                    if execution_profile == "formal" and requires_aminer else None
                )
                anna_environment = (
                    load_mcp_environment("anna", args.secrets_file)
                    if execution_profile == "formal" and requires_anna else None
                )
                paddle_environment = (
                    load_mcp_environment("paddleocr", args.secrets_file)
                    if execution_profile == "formal" and requires_ocr else None
                )
                task_value = document.get("task_info")
                epo = None
                aminer = None
                anna = None
                pdf_mcp = None
                paddle_ocr = None
                deepseek_ocr = None
                public_doi = None
                compare_sources = None
                locked_anna_tools = None
                locked_pdf_tools = None
                public_doi_tools = None
                patsnap_search = None
                patsnap_converter = None
                close_patsnap = None
                try:
                    base_m3 = (
                        not any((
                            args.m4_4, args.m4_5, args.m4_6, args.m4_8, args.m4_10,
                            args.m4_11, args.m4_12a, args.m4_12b1,
                            args.m5_1, args.m5_3,
                        ))
                        and runtime_candidates is not None
                        and {"search", "screen", "fetch", "compare"}
                        <= set(runtime_candidates)
                    )
                    source_root = (
                        _mcp_source_root(args)
                        if execution_profile == "formal"
                        and (requires_aminer or requires_anna or requires_ocr or base_m3 or args.m5_3)
                        else args.patent_source_root
                    )
                    report_contract_sha256 = None
                    if execution_profile == "formal" and args.m5_3:
                        contracts = load_patent_contracts(source_root)
                        report_contract_sha256 = contracts.contract_sha256
                    if execution_profile == "formal" and (args.m4_4 or args.m4_11 or args.m4_12a or args.m4_12b1):
                        aminer = AminerMcpClient(
                            load_aminer_source(source_root, environment=aminer_environment)
                        )
                        aminer.validate()
                    if execution_profile == "formal" and args.m4_5:
                        anna = AnnaMcpClient(
                            load_anna_source(source_root, environment=anna_environment)
                        )
                        anna.validate()
                    if execution_profile == "formal" and (args.m4_6 or args.m4_8 or args.m4_10 or args.m4_11 or args.m4_12a or args.m4_12b1):
                        anna = AnnaMcpClient(
                            load_anna_source(source_root, environment=anna_environment)
                        )
                        anna.validate()
                        if args.m4_10 or args.m4_11 or args.m4_12a or args.m4_12b1:
                            public_doi = PublicDoiClient()
                            public_doi.validate()
                        pdf_mcp = PdfMcpClient(load_pdf_source(source_root))
                        pdf_mcp.validate()
                        paddle_ocr = OcrMcpClient(
                            load_ocr_source(
                                source_root, "paddleocr_vl",
                                environment=paddle_environment,
                            )
                        )
                        deepseek_ocr = OcrMcpClient(
                            load_ocr_source(source_root, "deepseek_ocr_2")
                        )
                        ocr_root = args.workspace_root.resolve()
                        caller_root = _mcp_caller_root(args.workspace_root)
                        paddle_ocr.source.environment["PATENT_WORKSPACE_ROOT"] = str(ocr_root)
                        deepseek_ocr.source.environment["PATENT_WORKSPACE_ROOT"] = str(ocr_root)
                        paddle_ocr.source.environment["MCP_CALLER_WORKSPACE_ROOT"] = str(caller_root)
                        deepseek_ocr.source.environment["MCP_CALLER_WORKSPACE_ROOT"] = str(caller_root)
                        paddle_ocr.workspace_root = ocr_root
                        deepseek_ocr.workspace_root = ocr_root
                        if args.m4_8 or args.m4_10 or args.m4_11 or args.m4_12a or args.m4_12b1:
                            anna_lock = threading.Lock()
                            paddle_ocr.validate()
                            deepseek_ocr.validate()
                            locked_anna_tools = {
                                name: _serialized_adapter(adapter, anna_lock)
                                for name, adapter in anna.tool_adapters().items()
                            }
                            locked_pdf_tools = {
                                "mcp_pdf": _serialized_adapter(
                                    pdf_mcp.extract_pdf_text, threading.Lock()
                                ),
                                "paddleocr_vl": _serialized_adapter(
                                    paddle_ocr.ocr, threading.Lock()
                                ),
                                "deepseek_ocr_2": _serialized_adapter(
                                    deepseek_ocr.ocr, threading.Lock()
                                ),
                            }
                            public_doi_tools = (
                                public_doi.tool_adapters()
                                if public_doi is not None else None
                            )
                    if execution_profile == "formal" and base_m3:
                        source = load_patent_source(source_root)
                        epo = EpoMcpClient(source)
                        epo.validate()
                        patsnap_search, close_patsnap = _lazy_patsnap_tools(
                            source_root, args.secrets_file
                        )
                        patsnap_converter = load_patsnap_converter(source_root)
                        compare_sources = formal_compare_fetch_sources()
                        compare_sources["epo_fulltext"] = epo.fetch
                    result = run_case(
                        args.workspace_root,
                        args.case_id,
                        fetch_sources=(
                            _constant_calls(document.get("fetch"))
                            if execution_profile == "fixture"
                            else formal_fetch_sources()
                        ),
                        task_info_builder=(
                            None if not isinstance(task_value, dict) else lambda _context: task_value
                        ),
                        feature_agent=_fixture_feature(document),
                        m4_4=args.m4_4,
                        m4_1=args.m4_1,
                        m4_2=args.m4_2,
                        m4_3=args.m4_3,
                        m4_5=args.m4_5,
                        m4_6=args.m4_6,
                        m4_8=args.m4_8,
                        m4_10=args.m4_10,
                        m4_11=args.m4_11,
                        m4_12a=args.m4_12a,
                        m4_12b1=args.m4_12b1,
                        m5_1=args.m5_1,
                        m5_2=args.m5_2,
                        m5_3=args.m5_3,
                        m5_4=args.m5_4,
                        user_input=args.user_input,
                        capture_model_io=args.capture_model_io,
                        resume=action == ("case", "resume"),
                        execution_profile=execution_profile,
                        routes=routes,
                        runtime_candidates=runtime_candidates,
                        report_contract_sha256=report_contract_sha256,
                        **(
                            _fixture_m3(document)
                            if execution_profile == "fixture"
                            else (
                                {}
                                if epo is None
                                else {
                                    "epo_search": epo.search,
                                    "epo_abstracts": epo.abstracts,
                                    "epo_usage_stats": epo.usage_stats,
                                    "patsnap_search": patsnap_search,
                                    "patsnap_converter": patsnap_converter,
                                    "compare_fetch_source": compare_sources,
                                    "m3_prompts": source.prompts,
                                }
                            )
                        ),
                        **(
                            _fixture_m411(document)
                            if execution_profile == "fixture" and (args.m4_11 or args.m4_12a or args.m4_12b1)
                            else _fixture_paper(document)
                            if execution_profile == "fixture" and args.m4_4
                            else {}
                        ),
                        **(
                            _fixture_m51(document)
                            if execution_profile == "fixture" and args.m5_1
                            else {}
                        ),
                        **(
                            _fixture_m52(document)
                            if execution_profile == "fixture" and args.m5_2
                            else {}
                        ),
                        **(
                            _fixture_m53(document)
                            if execution_profile == "fixture" and args.m5_3
                            else {}
                        ),
                        **(
                            _fixture_m54(document)
                            if execution_profile == "fixture"
                            and (args.m5_4 or "m5_4" in document or "coordinator" in document)
                            else {}
                        ),
                        **(
                            _fixture_m45(document)
                            if execution_profile == "fixture" and args.m4_5
                            else {}
                        ),
                        **(
                            _fixture_m46(document)
                            if execution_profile == "fixture" and args.m4_6
                            else {}
                        ),
                        **(
                            _fixture_m48(document)
                            if execution_profile == "fixture" and args.m4_8
                            else {}
                        ),
                        **(
                            _fixture_m410(document)
                            if execution_profile == "fixture" and args.m4_10 and not args.m4_11
                            else {}
                        ),
                        **(
                            {"paper_tools": aminer.tool_adapters()}
                            if aminer is not None else {}
                        ),
                        **(
                            {"anna_tools": (
                                locked_anna_tools
                                if locked_anna_tools is not None
                                else anna.tool_adapters()
                            )}
                            if anna is not None else {}
                        ),
                        **(
                            {"pdf_tools": (
                                locked_pdf_tools
                                if locked_pdf_tools is not None
                                else {
                                    "mcp_pdf": pdf_mcp.extract_pdf_text,
                                    "paddleocr_vl": paddle_ocr.ocr,
                                    "deepseek_ocr_2": deepseek_ocr.ocr,
                                }
                            )}
                            if pdf_mcp is not None and paddle_ocr is not None and deepseek_ocr is not None
                            else {}
                        ),
                        **(
                            {"public_doi_tools": public_doi_tools}
                            if public_doi_tools is not None else {}
                        ),
                    )
                finally:
                    if aminer is not None:
                        aminer.close()
                    if epo is not None:
                        epo.close()
                    if close_patsnap is not None:
                        close_patsnap()
                    if anna is not None:
                        anna.close()
                    if pdf_mcp is not None:
                        pdf_mcp.close()
                    if paddle_ocr is not None:
                        paddle_ocr.close()
                    if deepseek_ocr is not None:
                        deepseek_ocr.close()
                    if public_doi is not None:
                        public_doi.close()
                print(json.dumps(result, ensure_ascii=False))
            elif action == ("case", "manual-fulltext"):
                execution_profile, routes, runtime_candidates = _runtime(args)
                if args.action in {"decline", "abandon"}:
                    reason = "manual_abandoned" if args.action == "abandon" else args.reason
                    if args.file is not None or reason is None:
                        raise BusinessRuleError(
                            "manual-fulltext decline requires --reason and no file"
                        )
                    print(json.dumps(
                        decline_manual_fulltext(
                            args.workspace_root,
                            args.case_id,
                            args.external_doc_id,
                            reason,
                            barrier_path=args.barrier_path,
                            barrier_sha256=args.barrier_sha256,
                            execution_profile=execution_profile,
                            routes=routes,
                        ),
                        ensure_ascii=False,
                    ))
                else:
                    if args.file is None or args.reason is not None:
                        raise BusinessRuleError(
                            "manual-fulltext submit requires a file and no --reason"
                        )
                    document = _fixture(args.fixture)
                    fetch_agent = compare_agent = None
                    if execution_profile == "fixture":
                        fixture = _fixture_m48(document) or _fixture_m46(document)
                        fetch_agent = fixture.get("m46_fetch_agent")
                        compare_agent = fixture.get("m46_compare_agent")
                        pdf_scope = nullcontext(fixture.get("pdf_tools"))
                        if not callable(fetch_agent) or not callable(compare_agent):
                            raise BusinessRuleError(
                                "manual-fulltext fixture requires Fetch and Compare Agents"
                            )
                    elif args.file.suffix.casefold() in {".md", ".markdown"}:
                        pdf_scope = nullcontext(None)
                    else:
                        pdf_scope = _formal_pdf_tools(args, serialized=True)
                    with pdf_scope as active_pdf_tools:
                        print(json.dumps(
                            submit_manual_fulltext(
                                args.workspace_root,
                                args.case_id,
                                args.external_doc_id,
                                args.file,
                                barrier_path=args.barrier_path,
                                barrier_sha256=args.barrier_sha256,
                                m46_fetch_agent=fetch_agent,
                                m46_compare_agent=compare_agent,
                                pdf_tools=active_pdf_tools,
                                runtime_candidates=runtime_candidates,
                                execution_profile=execution_profile,
                                routes=routes,
                            ),
                            ensure_ascii=False,
                        ))
            elif action == ("case", "provide-pdf"):
                document = _fixture(args.fixture)
                execution_profile, routes, _runtime_candidates = _runtime(args)
                processor = (
                    _fixture_pdf(document)
                    if execution_profile == "fixture"
                    else lambda path: process_local_pdf(path, args.case_id)
                )
                if processor is None:
                    raise BusinessRuleError("provide-pdf adapter is not configured")
                print(json.dumps(
                    provide_pdf(
                        args.workspace_root,
                        args.case_id,
                        args.file,
                        processor,
                        execution_profile=execution_profile,
                        routes=routes,
                    ),
                    ensure_ascii=False,
                ))
            elif action == ("case", "provide-paper-pdf"):
                document = _fixture(args.fixture)
                execution_profile, routes, runtime_candidates = _runtime(args)
                fetch_agent = compare_agent = None
                if execution_profile == "fixture":
                    fixture = _fixture_m48(document) or _fixture_m46(document)
                    fetch_agent = fixture.get("m46_fetch_agent")
                    compare_agent = fixture.get("m46_compare_agent")
                    pdf_scope = nullcontext(fixture.get("pdf_tools"))
                else:
                    pdf_scope = _formal_pdf_tools(args, serialized=False)
                with pdf_scope as active_pdf_tools:
                    if not callable(fetch_agent) and execution_profile == "fixture":
                        raise BusinessRuleError("M4.7 fixture requires a Fetch Agent")
                    print(json.dumps(
                        provide_paper_pdf(
                            args.workspace_root,
                            args.case_id,
                            args.file,
                            paper_round_id=args.paper_round_id,
                            doc_id=args.doc_id,
                            m46_fetch_agent=fetch_agent,
                            m46_compare_agent=compare_agent,
                            pdf_tools=active_pdf_tools,
                            execution_profile=execution_profile,
                            routes=routes,
                            runtime_candidates=runtime_candidates,
                        ),
                        ensure_ascii=False,
                    ))
            elif action == ("case", "prepare-reply-inputs"):
                inputs = {}
                for role, path in args.reply_inputs:
                    if role in inputs:
                        raise BusinessRuleError(f"duplicate --input role: {role}")
                    inputs[role] = path
                if set(inputs) != set(REPLY_INPUT_ROLES):
                    raise BusinessRuleError(
                        "--input must contain exactly: " + ", ".join(REPLY_INPUT_ROLES)
                    )
                execution_profile, routes, _runtime_candidates = _runtime(args)
                print(json.dumps(
                    prepare_reply_inputs(
                        args.workspace_root,
                        args.case_id,
                        args.notice_round,
                        inputs,
                        execution_profile=execution_profile,
                        routes=routes,
                    ),
                    ensure_ascii=False,
                ))
            else:
                print(json.dumps(case_status(args.workspace_root, args.case_id), ensure_ascii=False))
    except (ConfigError, BusinessRuleError) as error:
        parser.error(str(error))
    return 0
