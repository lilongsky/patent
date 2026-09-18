import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import tomllib
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mcp_launcher", ROOT / "scripts/mcp_launcher.py")
LAUNCHER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(LAUNCHER)

AMINER_CONFIGS = (
    ROOT / ".codex" / "config.toml",
    ROOT / ".codex" / "agents" / "paper.toml",
)


def _configured_aminer(path: Path) -> dict:
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    server = config.get("mcp_servers", {}).get("aminer_mcp")
    assert isinstance(server, dict), path
    return server


def test_active_aminer_configs_use_root_bound_launcher_and_uv_directory():
    """Both actual AMiner registrations must cross the caller-root boundary."""

    expected_launcher = str(ROOT / "scripts" / "mcp_launcher.py")
    expected_directory = str(ROOT / "mcp_servers_mac")
    for path in AMINER_CONFIGS:
        server = _configured_aminer(path)
        command = str(server["command"])
        args = list(server["args"])
        assert Path(command).name != "uv", path
        assert len(args) >= 9, path
        assert Path(args[0]) == Path(expected_launcher), path
        assert args[1:3] == ["aminer", "--"], path
        assert Path(args[3]).name == "uv", path
        assert args[4:7] == ["run", "--directory", expected_directory], path
        assert args[7:] == ["python", "aminer_mcp/main.py"], path


def test_same_static_launcher_binds_two_callers_without_mutating_parent(tmp_path):
    caller_a = tmp_path / "caller-a"
    caller_b = tmp_path / "caller-b"
    caller_a.mkdir()
    caller_b.mkdir()
    old = os.environ.get("MCP_CALLER_WORKSPACE_ROOT")
    env_a = LAUNCHER.child_environment("paddleocr", caller_a, pid=11)
    env_b = LAUNCHER.child_environment("paddleocr", caller_b, pid=12)
    assert env_a["MCP_CALLER_WORKSPACE_ROOT"] == str(caller_a)
    assert env_b["MCP_CALLER_WORKSPACE_ROOT"] == str(caller_b)
    assert env_a.get("PATENT_WORKSPACE_ROOT") is None
    assert env_a.get("ANNAS_DOWNLOAD_PATH") is None
    assert os.environ.get("MCP_CALLER_WORKSPACE_ROOT") == old


def test_ocr_children_use_caller_local_uv_paths(tmp_path):
    caller = tmp_path / "ocr-workspace"
    caller.mkdir()
    with patch.dict(
        os.environ,
        {"UV_CACHE_DIR": "/old/uv-cache", "UV_TOOL_DIR": "/old/uv-tools"},
        clear=False,
    ):
        for server in ("paddleocr", "deepseek"):
            environment = LAUNCHER.child_environment(server, caller)
            assert environment["UV_CACHE_DIR"] == str(caller / ".tmp/uv-cache")
            assert environment["UV_TOOL_DIR"] == str(caller / ".tmp/uv-tools")


def test_claude_project_dir_wins_and_anna_path_is_lazy(tmp_path):
    cwd = tmp_path / "opencode-caller"
    project = tmp_path / "claude-project"
    cwd.mkdir()
    project.mkdir()
    root = LAUNCHER.resolve_caller_root(str(cwd), str(project))
    env = LAUNCHER.child_environment("anna", root, pid=1234)
    assert root == project
    assert env["MCP_CALLER_WORKSPACE_ROOT"] == str(project)
    assert env["ANNAS_DOWNLOAD_PATH"] == str(project / ".tmp/annas-mcp/1234")
    assert not (project / ".tmp").exists()


def test_nonpatent_caller_initializes_child_without_workspace_creation(tmp_path):
    caller = tmp_path / "ordinary-workspace"
    caller.mkdir()
    command = [
        sys.executable,
        str(ROOT / "scripts/mcp_launcher.py"),
        "epo",
        "--",
        sys.executable,
        "-c",
        "import json, os; print(json.dumps({'cwd': os.getcwd(), 'root': os.environ['MCP_CALLER_WORKSPACE_ROOT']}))",
    ]
    completed = subprocess.run(command, cwd=caller, text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"cwd": str(caller), "root": str(caller)}
    assert not (caller / "workspace").exists()


def test_launcher_rejects_root_home_and_missing_directory(tmp_path):
    for candidate in ("/", str(Path.home()), str(tmp_path / "missing")):
        try:
            LAUNCHER.resolve_caller_root(candidate)
        except ValueError:
            continue
        raise AssertionError(f"unsafe caller root accepted: {candidate}")


class McpLauncherContractTest(unittest.TestCase):
    def test_retired_patsnap_never_starts_child(self):
        with patch.object(LAUNCHER.subprocess, "run") as run:
            with patch("sys.stderr"):
                self.assertEqual(LAUNCHER.main(["patsnap", "--", "unused-provider-binary"]), 2)
            run.assert_not_called()

    def test_all_patsnap_registrations_remain_disabled(self):
        configs = [ROOT / ".codex/config.toml", *sorted((ROOT / ".codex/agents").glob("*.toml"))]
        for path in configs:
            config = tomllib.loads(path.read_text())
            server = config.get("mcp_servers", {}).get("patsnap-search-mcp")
            if server is not None:
                self.assertIs(server.get("enabled"), False, str(path))

    def test_explicit_root_wins_over_cwd_but_not_claude_project(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cwd = base / "cwd"
            explicit = base / "codex-project"
            project = base / "claude-project"
            for path in (cwd, explicit, project):
                path.mkdir()
            self.assertEqual(
                LAUNCHER.resolve_caller_root(str(cwd), explicit_root=str(explicit)),
                explicit.resolve(),
            )
            self.assertEqual(
                LAUNCHER.resolve_caller_root(str(cwd), str(project), str(explicit)),
                project.resolve(),
            )

    def test_two_callers_and_lazy_anna_path(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            caller_a = base / "a"
            caller_b = base / "b"
            caller_a.mkdir()
            caller_b.mkdir()
            env_a = LAUNCHER.child_environment("paddleocr", caller_a, pid=11)
            env_b = LAUNCHER.child_environment("anna", caller_b, pid=12)
            self.assertEqual(env_a["MCP_CALLER_WORKSPACE_ROOT"], str(caller_a))
            self.assertEqual(env_b["MCP_CALLER_WORKSPACE_ROOT"], str(caller_b))
            self.assertNotIn("PATENT_WORKSPACE_ROOT", env_a)
            self.assertEqual(env_b["ANNAS_DOWNLOAD_PATH"], str(caller_b / ".tmp/annas-mcp/12"))
            self.assertFalse((caller_b / ".tmp").exists())

    def test_nonpatent_caller_is_passed_without_workspace_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory)
            command = [
                sys.executable,
                str(ROOT / "scripts/mcp_launcher.py"),
                "epo",
                "--",
                sys.executable,
                "-c",
                "import json, os; print(json.dumps({'cwd': os.getcwd(), 'root': os.environ['MCP_CALLER_WORKSPACE_ROOT']}))",
            ]
            completed = subprocess.run(command, cwd=caller, text=True, capture_output=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout), {"cwd": str(caller.resolve()), "root": str(caller.resolve())})
            self.assertFalse((caller / "workspace").exists())

    def test_unsafe_caller_roots_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for candidate in ("/", str(Path.home()), str(Path(directory) / "missing")):
                with self.assertRaises(ValueError):
                    LAUNCHER.resolve_caller_root(candidate)
