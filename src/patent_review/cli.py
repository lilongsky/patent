import argparse
from pathlib import Path

import langsmith as ls

from .config import ConfigError, validate_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="patent")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    commands = parser.add_subparsers(dest="command")
    config = commands.add_parser("config", help="configuration checks")
    config_commands = config.add_subparsers(dest="config_command")
    validate = config_commands.add_parser("validate", help="validate local TOML configuration")
    validate.add_argument("--agents-config", type=Path, default=Path("agents/agents.toml"))
    validate.add_argument("--routing-config", type=Path, default=Path("config/model-routing.toml"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if (args.command, getattr(args, "config_command", None)) != ("config", "validate"):
        parser.print_help()
        return 0
    try:
        with ls.tracing_context(enabled=False):
            validate_config(args.agents_config, args.routing_config)
    except ConfigError as error:
        parser.error(str(error))
    print("configuration valid")
    return 0
