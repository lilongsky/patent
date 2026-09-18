#!/usr/bin/env python3
"""Start a local MCP with the caller root bound only to that child process."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


SERVERS = {"deepseek", "paddleocr", "epo", "patsnap", "anna", "minimax", "web_history", "aminer"}


def resolve_caller_root(
    startup_cwd: str,
    project_dir: str | None = None,
    explicit_root: str | None = None,
) -> Path:
    """Return a safe, existing caller root; never infer a case workspace."""
    raw = (project_dir or explicit_root or startup_cwd).strip()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path(startup_cwd) / candidate
    try:
        root = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ValueError("MCP caller root must be an existing directory") from exc
    if not root.is_dir():
        raise ValueError("MCP caller root must be a directory")
    if root == Path(root.anchor) or root == Path.home().resolve():
        raise ValueError("MCP caller root must not be / or the user home")
    return root


def child_environment(server: str, caller_root: Path, *, pid: int | None = None) -> dict[str, str]:
    """Build child-only environment without mutating the launcher process."""
    environment = dict(os.environ)
    environment.pop("PATENT_WORKSPACE_ROOT", None)
    environment.pop("ANNAS_DOWNLOAD_PATH", None)
    environment["MCP_CALLER_WORKSPACE_ROOT"] = str(caller_root)
    if server in {"deepseek", "paddleocr"}:
        uv_root = caller_root / ".tmp"
        environment["UV_CACHE_DIR"] = str(uv_root / "uv-cache")
        environment["UV_TOOL_DIR"] = str(uv_root / "uv-tools")
    if server == "anna":
        environment["ANNAS_DOWNLOAD_PATH"] = str(
            caller_root / ".tmp" / "annas-mcp" / str(pid or os.getpid())
        )
    return environment


def main(argv: list[str] | None = None) -> int:
    # Capture cwd before parsing or launching a command such as `uv --directory`.
    startup_cwd = os.getcwd()
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3 or args[0] not in SERVERS or args[1] != "--":
        print(
            "usage: mcp_launcher.py {deepseek|paddleocr|epo|patsnap|anna|minimax|web_history|aminer} -- command [args...]",
            file=sys.stderr,
        )
        return 2
    server, command = args[0], args[2:]
    if server == "patsnap":
        print("PATSNAP_RETIRED: live PatSnap calls are disabled by project policy", file=sys.stderr)
        return 2
    try:
        caller_root = resolve_caller_root(
            startup_cwd,
            os.environ.get("CLAUDE_PROJECT_DIR"),
            os.environ.get("MCP_CALLER_WORKSPACE_ROOT"),
        )
    except ValueError as exc:
        print(f"mcp launcher: {exc}", file=sys.stderr)
        return 2
    completed = subprocess.run(
        command,
        cwd=startup_cwd,
        env=child_environment(server, caller_root),
        check=False,
    )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
