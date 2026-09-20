import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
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

CHECKOUT_RELATIVE_MCP_SERVERS = {
    "DeepSeek-OCR-2": ("deepseek", "mcp_servers_mac/deepseek_ocr_lmstudio"),
    "PaddleOCR-VL": ("paddleocr", "mcp_servers_mac/paddleocr_direct"),
    "aminer_mcp": ("aminer", "mcp_servers_mac"),
}

EPO_CONFIGS = (
    ROOT / ".codex" / "config.toml",
    *sorted((ROOT / ".codex" / "agents").glob("*.toml")),
)


def _configured_aminer(path: Path) -> dict:
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    server = config.get("mcp_servers", {}).get("aminer_mcp")
    assert isinstance(server, dict), path
    return server


def _configured_servers(path: Path) -> dict[str, dict]:
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    servers = config.get("mcp_servers", {})
    assert isinstance(servers, dict), path
    return servers


def test_epo_configs_follow_the_active_checkout():
    """EPO registrations must launch the binary built by this checkout."""

    expected_launcher = "scripts/mcp_launcher.py"
    expected_binary = "mcp_servers_mac/epo-ops-mcp/epo-ops-mcp"
    for path in EPO_CONFIGS:
        server = _configured_servers(path).get("epo")
        if server is None:
            continue
        args = list(server["args"])
        assert args[:3] == [expected_launcher, "epo", "--"], path
        assert args[3] == expected_binary, path
        assert all(not Path(arg).is_absolute() for arg in args), path
        assert all("/Users/longskyli/Desktop/Codex/patent/" not in arg for arg in args), path


def test_patent_startup_rebuilds_epo_before_codex():
    """Startup must rebuild the checkout-local EPO binary before exec."""

    script = (ROOT / "scripts" / "start_patent_codex.sh").read_text(encoding="utf-8")
    build_call = '"$patent_root/scripts/build_epo_mcp.sh"'
    assert build_call in script
    assert script.index('cd "$patent_root"') < script.index(build_call)
    assert 'patent_codex_bin="${PATENT_CODEX_BIN:-codex}"' in script
    assert script.index(build_call) < script.index('exec "$patent_codex_bin" ')


def test_active_aminer_configs_use_root_bound_launcher_and_uv_directory():
    """Both actual AMiner registrations must cross the caller-root boundary."""

    expected_launcher = "scripts/mcp_launcher.py"
    expected_directory = "mcp_servers_mac"
    for path in AMINER_CONFIGS:
        server = _configured_aminer(path)
        command = str(server["command"])
        args = list(server["args"])
        assert Path(command).name != "uv", path
        assert len(args) >= 9, path
        assert args[0] == expected_launcher, path
        assert not Path(args[0]).is_absolute(), path
        assert args[1:3] == ["aminer", "--"], path
        assert Path(args[3]).name == "uv", path
        assert args[4:7] == ["run", "--directory", expected_directory], path
        assert not Path(args[6]).is_absolute(), path
        assert args[7:] == ["python", "aminer_mcp/main.py"], path


def test_ocr_and_aminer_configs_follow_the_active_checkout(tmp_path):
    """All checkout-owned MCP paths resolve from whichever checkout launches Codex."""

    config_paths = (
        (ROOT / ".codex" / "config.toml", tuple(CHECKOUT_RELATIVE_MCP_SERVERS)),
        (ROOT / ".codex" / "agents" / "paper.toml", ("aminer_mcp",)),
    )
    for config_path, names in config_paths:
        servers = _configured_servers(config_path)
        for name in names:
            _server, directory = CHECKOUT_RELATIVE_MCP_SERVERS[name]
            args = list(servers[name]["args"])
            launcher = Path(args[0])
            uv_directory = Path(args[args.index("--directory") + 1])
            assert not launcher.is_absolute(), (config_path, name)
            assert not uv_directory.is_absolute(), (config_path, name)
            assert all(str(ROOT) not in arg for arg in args), (config_path, name)

    # Exercise the real launcher/config argument shape from two independent
    # checkout names. The fake uv and service scripts are local fixtures; no
    # OCR, AMiner, or provider process is contacted.
    for checkout_name in ("patent-main-checkout", "another-checkout"):
        fixture = tmp_path / checkout_name
        scripts = fixture / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(ROOT / "scripts" / "mcp_launcher.py", scripts / "mcp_launcher.py")
        uv = fixture / "bin" / "fake-uv"
        uv.parent.mkdir(parents=True)
        uv.write_text(
            textwrap.dedent(
                """
                #!/usr/bin/env python3
                import json
                import os
                from pathlib import Path
                import subprocess
                import sys

                directory, interpreter, entry = sys.argv[3:6]
                root = Path.cwd()
                service = root / directory / entry
                if interpreter == "python":
                    interpreter = sys.executable
                record_path = Path(os.environ["MCP_TEST_RECORD"])
                payload = {
                    "uv_cwd": str(root),
                    "directory_arg": directory,
                    "entry_arg": entry,
                    "resolved_service": str(service.resolve()),
                    "caller_root": os.environ.get("MCP_CALLER_WORKSPACE_ROOT"),
                    "uv_cache": os.environ.get("UV_CACHE_DIR"),
                    "uv_tools": os.environ.get("UV_TOOL_DIR"),
                }
                completed = subprocess.run(
                    [interpreter, str(service)],
                    cwd=root,
                    env=os.environ.copy(),
                    check=False,
                )
                payload["service_returncode"] = completed.returncode
                payload["service"] = json.loads(
                    Path(os.environ["MCP_TEST_SERVICE_RECORD"]).read_text()
                )
                record_path.write_text(json.dumps(payload))
                raise SystemExit(completed.returncode)
                """
            ).lstrip(),
            encoding="utf-8",
        )
        uv.chmod(0o755)
        for name, (_server, directory) in CHECKOUT_RELATIVE_MCP_SERVERS.items():
            entry = "aminer_mcp/main.py" if name == "aminer_mcp" else "main.py"
            service = fixture / directory / entry
            service.parent.mkdir(parents=True, exist_ok=True)
            service.write_text(
                textwrap.dedent(
                    """
                    import json
                    import os
                    from pathlib import Path

                    Path(os.environ["MCP_TEST_SERVICE_RECORD"]).write_text(json.dumps({
                        "cwd": os.getcwd(),
                        "file": str(Path(__file__).resolve()),
                        "caller_root": os.environ.get("MCP_CALLER_WORKSPACE_ROOT"),
                    }))
                    """
                ).lstrip(),
                encoding="utf-8",
            )

        env = dict(os.environ)
        env.pop("MCP_CALLER_WORKSPACE_ROOT", None)
        env.pop("CLAUDE_PROJECT_DIR", None)
        for config_path, names in config_paths:
            servers = _configured_servers(config_path)
            for name in names:
                _server, directory = CHECKOUT_RELATIVE_MCP_SERVERS[name]
                args = list(servers[name]["args"])
                args[3] = str(uv)
                record = tmp_path / f"{checkout_name}-{name}-uv.json"
                service_record = tmp_path / f"{checkout_name}-{name}-service.json"
                env.update({
                    "MCP_TEST_RECORD": str(record),
                    "MCP_TEST_SERVICE_RECORD": str(service_record),
                })
                completed = subprocess.run(
                    [sys.executable, *args],
                    cwd=fixture,
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert completed.returncode == 0, (config_path, name, completed.stderr)
                payload = json.loads(record.read_text(encoding="utf-8"))
                resolved_fixture = str(fixture.resolve())
                assert payload["uv_cwd"] == resolved_fixture
                assert payload["directory_arg"] == directory
                expected_entry = "aminer_mcp/main.py" if name == "aminer_mcp" else "main.py"
                assert payload["entry_arg"] == expected_entry
                assert payload["resolved_service"].startswith(f"{resolved_fixture}/{directory}/")
                assert payload["caller_root"] == resolved_fixture
                assert payload["service_returncode"] == 0
                assert payload["service"]["cwd"] == resolved_fixture
                assert payload["service"]["caller_root"] == resolved_fixture
                assert payload["service"]["file"].startswith(f"{resolved_fixture}/{directory}/")
                if _server in {"deepseek", "paddleocr"}:
                    assert payload["uv_cache"] == f"{resolved_fixture}/.tmp/uv-cache"
                    assert payload["uv_tools"] == f"{resolved_fixture}/.tmp/uv-tools"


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
    resolved_project = project.resolve()
    assert root == resolved_project
    assert env["MCP_CALLER_WORKSPACE_ROOT"] == str(resolved_project)
    assert env["ANNAS_DOWNLOAD_PATH"] == str(resolved_project / ".tmp/annas-mcp/1234")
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
    resolved_caller = str(caller.resolve())
    assert json.loads(completed.stdout) == {"cwd": resolved_caller, "root": resolved_caller}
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
