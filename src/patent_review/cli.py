import argparse
import json
from pathlib import Path

import langsmith as ls

from .config import ConfigError, validate_config
from .db import BusinessRuleError, case_status
from .runner import create_case_from_identifier, create_case_from_pdf, provide_pdf, run_case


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="patent")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    commands = parser.add_subparsers(dest="command")
    config = commands.add_parser("config", help="configuration checks")
    config_commands = config.add_subparsers(dest="config_command")
    validate = config_commands.add_parser("validate", help="validate local TOML configuration")
    validate.add_argument("--agents-config", type=Path, default=Path("agents/agents.toml"))
    validate.add_argument("--routing-config", type=Path, default=Path("config/model-routing.toml"))
    case = commands.add_parser("case", help="case operations")
    case_commands = case.add_subparsers(dest="case_command")
    create = case_commands.add_parser("create", help="confirm an identifier and create a case")
    create.add_argument("case_id")
    create.add_argument("--pdf", type=Path, help="bootstrap identity from one user PDF")
    create.add_argument("--fixture", type=Path, help="offline fake source/model fixture")
    create.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    for command in ("run", "resume"):
        action = case_commands.add_parser(command, help=f"{command} the M2 case workflow")
        action.add_argument("case_id")
        action.add_argument("--fixture", type=Path, help="offline fake source/model fixture")
        action.add_argument("--workspace-root", type=Path, default=Path("workspace"))
    provide = case_commands.add_parser("provide-pdf", help="submit one local target PDF")
    provide.add_argument("case_id")
    provide.add_argument("file", type=Path)
    provide.add_argument("--fixture", type=Path, help="offline fake PDF extraction/OCR fixture")
    provide.add_argument("--workspace-root", type=Path, default=Path("workspace"))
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
        ("case", "status"),
    }:
        parser.print_help()
        return 0
    try:
        with ls.tracing_context(enabled=False):
            if action == ("config", "validate"):
                validate_config(args.agents_config, args.routing_config)
                print("configuration valid")
            elif action == ("case", "create"):
                document = _fixture(args.fixture)
                pdf_processor = _fixture_pdf(document)
                if args.pdf is not None:
                    if pdf_processor is None:
                        raise BusinessRuleError("PDF bootstrap requires an offline fixture PDF processor")
                    result = create_case_from_pdf(
                        args.workspace_root, args.case_id, args.pdf, pdf_processor
                    )
                else:
                    result = create_case_from_identifier(
                        args.workspace_root,
                        args.case_id,
                        _constant_calls(document.get("identity")),
                    )
                print(json.dumps(result, ensure_ascii=False))
            elif action in {("case", "run"), ("case", "resume")}:
                document = _fixture(args.fixture)
                task_value = document.get("task_info")
                result = run_case(
                    args.workspace_root,
                    args.case_id,
                    fetch_sources=_constant_calls(document.get("fetch")),
                    task_info_builder=(
                        None if not isinstance(task_value, dict) else lambda _context: task_value
                    ),
                    feature_agent=_fixture_feature(document),
                    resume=action == ("case", "resume"),
                )
                print(json.dumps(result, ensure_ascii=False))
            elif action == ("case", "provide-pdf"):
                processor = _fixture_pdf(_fixture(args.fixture))
                if processor is None:
                    raise BusinessRuleError("provide-pdf requires an offline fixture PDF processor")
                print(json.dumps(
                    provide_pdf(args.workspace_root, args.case_id, args.file, processor),
                    ensure_ascii=False,
                ))
            else:
                print(json.dumps(case_status(args.workspace_root, args.case_id), ensure_ascii=False))
    except (ConfigError, BusinessRuleError) as error:
        parser.error(str(error))
    return 0
