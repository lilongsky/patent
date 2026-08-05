import argparse
import json
from pathlib import Path

import langsmith as ls

from .config import ConfigError, validate_config
from .db import BusinessRuleError, case_status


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
    if action not in {("config", "validate"), ("case", "status")}:
        parser.print_help()
        return 0
    try:
        with ls.tracing_context(enabled=False):
            if action == ("config", "validate"):
                validate_config(args.agents_config, args.routing_config)
                print("configuration valid")
            else:
                print(json.dumps(case_status(args.workspace_root, args.case_id), ensure_ascii=False))
    except (ConfigError, BusinessRuleError) as error:
        parser.error(str(error))
    return 0
