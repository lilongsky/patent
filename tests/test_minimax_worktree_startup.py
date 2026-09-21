from __future__ import annotations

import os
import json
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "scripts" / "start_patent_codex.sh"
ORIGINAL_ROOT = ROOT.parent / "patent"


class MiniMaxWorktreeStartupTest(unittest.TestCase):
    """Exercise the launcher boundary with a fake Codex executable.

    The test deliberately observes the child process rather than grepping the
    launcher.  A stale profile can still contain valid TOML while loading the
    original checkout at runtime, which would make this integration silently
    ignore the MiniMax/service changes in the new worktree.
    """

    def test_launcher_executes_codex_from_this_checkout_with_role_overrides(self) -> None:
        with tempfile.TemporaryDirectory(prefix="minimax-startup-") as raw:
            sandbox = Path(raw)
            checkout = sandbox / "checkout"
            fake_home = sandbox / "home"
            fake_codex_home = fake_home / ".codex-patent-cli"
            fake_bin = sandbox / "bin"
            capture = sandbox / "capture"
            events = sandbox / "events"
            gateway_env = fake_home / ".config" / "patent-ccload" / "patent.env"
            fake_codex = fake_bin / "codex"
            fake_go = fake_bin / "go"
            fake_start = checkout / "scripts" / "start_patent_codex.sh"
            fake_build = checkout / "scripts" / "build_epo_mcp.sh"
            fake_local_env = checkout / ".codex" / "mcp.local.env"
            fake_agents = checkout / ".codex" / "agents"
            fake_epo_root = checkout / "mcp_servers_mac" / "epo-ops-mcp"
            roles = {
                "amendment-review",
                "compare",
                "feature",
                "fetch",
                "judge",
                "paper",
                "pscreen",
                "reply",
                "reply-review",
                "report",
                "screen",
                "search",
            }
            gateway_env.parent.mkdir(parents=True)
            fake_bin.mkdir()
            fake_start.parent.mkdir(parents=True)
            fake_agents.mkdir(parents=True)
            fake_epo_root.mkdir(parents=True)
            # A linked checkout has a .git file; this selects the isolated
            # CODEX_HOME path while preserving the main-checkout behavior.
            (checkout / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")
            shutil.copy2(START, fake_start)
            shutil.copy2(ROOT / "scripts" / "build_epo_mcp.sh", fake_build)
            shutil.copy2(
                ROOT / "scripts" / "apply_codex_model_tool_policy.py",
                checkout / "scripts" / "apply_codex_model_tool_policy.py",
            )
            shutil.copy2(
                ROOT / ".codex" / "model-tool-policy.json",
                checkout / ".codex" / "model-tool-policy.json",
            )
            policy = json.loads(
                (ROOT / ".codex" / "model-tool-policy.json").read_text(encoding="utf-8")
            )
            catalog_models = []
            for slug, settings in policy["models"].items():
                model = {"slug": slug, "supports_search_tool": True}
                if "multi_agent_version" in settings:
                    model["multi_agent_version"] = "v1"
                for field in settings["remove_fields"]:
                    model[field] = "legacy"
                catalog_models.append(model)
            fake_codex_home.mkdir(parents=True)
            (fake_codex_home / "patent.config.toml").write_text(
                f'[agents]\nenabled = true\n\n[projects."{checkout}"]\ntrust_level = "trusted"\n',
                encoding="utf-8",
            )
            (fake_codex_home / "config.toml").write_text(
                'model_catalog_json = "patent-ccload-model-catalog.json"\n',
                encoding="utf-8",
            )
            (fake_codex_home / "patent-ccload-model-catalog.json").write_text(
                json.dumps({"models": catalog_models}, indent=2) + "\n",
                encoding="utf-8",
            )
            (fake_epo_root / "go.mod").write_text(
                "module test-epo-mcp\n\ngo 1.25\n", encoding="utf-8"
            )
            for role in roles:
                (fake_agents / f"{role}.toml").write_text(
                    f"# dummy role config for {role}\n", encoding="utf-8"
                )
            (fake_agents / "coordinator.toml").write_text(
                'developer_instructions = """isolated coordinator contract"""\n',
                encoding="utf-8",
            )
            fake_local_env.write_text(
                "MINIMAX_API_KEY=unit-test-placeholder\n", encoding="utf-8"
            )
            gateway_env.write_text("CCLOAD_API_KEY=unit-test-placeholder\n", encoding="utf-8")
            gateway_env.chmod(stat.S_IRUSR | stat.S_IWUSR)
            fake_go.write_text(
                "#!/usr/bin/env python3\n"
                "import os\n"
                "import sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "build_root = Path(args[args.index('-C') + 1]).resolve()\n"
                "output = Path(args[args.index('-o') + 1]).resolve()\n"
                "capture = Path(os.environ['CAPTURE_FILE'])\n"
                "(Path(str(capture) + '.build-cwd')).write_text(\n"
                "    str(Path.cwd().resolve()) + '\\n', encoding='utf-8'\n"
                ")\n"
                "(Path(str(capture) + '.build-argv')).write_text(\n"
                "    '\\n'.join(args) + '\\n', encoding='utf-8'\n"
                ")\n"
                "with Path(os.environ['EVENT_FILE']).open('a', encoding='utf-8') as stream:\n"
                "    stream.write('build\\n')\n"
                "if build_root != output.parent.resolve():\n"
                "    raise SystemExit('fake go received an unexpected output directory')\n"
                "output.write_text('#!/bin/sh\\nexit 0\\n', encoding='utf-8')\n"
                "output.chmod(0o755)\n",
                encoding="utf-8",
            )
            fake_go.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            fake_codex.write_text(
                "#!/bin/sh\n"
                "printf 'codex\\n' >> \"$EVENT_FILE\"\n"
                "printf '%s\\n' \"$PWD\" > \"$CAPTURE_FILE.cwd\"\n"
                ": > \"$CAPTURE_FILE.argv\"\n"
                "for arg in \"$@\"; do printf '%s\\n' \"$arg\" >> \"$CAPTURE_FILE.argv\"; done\n"
                "printf '%s\\n' \"$CODEX_HOME\" > \"$CAPTURE_FILE.codex_home\"\n",
                encoding="utf-8",
            )
            fake_codex.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(fake_home),
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "CAPTURE_FILE": str(capture),
                    "EVENT_FILE": str(events),
                }
            )
            completed = subprocess.run(
                [str(fake_start), "--acceptance-sentinel", "value"],
                cwd=sandbox,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(completed.stdout, "")
            child_cwd = (sandbox / "capture.cwd").read_text(encoding="utf-8").strip()
            argv = (sandbox / "capture.argv").read_text(encoding="utf-8").splitlines()
            codex_home = (sandbox / "capture.codex_home").read_text(encoding="utf-8").strip()
            build_cwd = (sandbox / "capture.build-cwd").read_text(encoding="utf-8").strip()
            build_argv = (sandbox / "capture.build-argv").read_text(encoding="utf-8").splitlines()
            event_log = events.read_text(encoding="utf-8").splitlines()

            self.assertEqual(Path(child_cwd).resolve(), checkout.resolve())
            self.assertEqual(Path(build_cwd).resolve(), checkout.resolve())
            self.assertEqual(event_log, ["build", "codex"])
            self.assertEqual(
                Path(build_argv[build_argv.index("-C") + 1]).resolve(),
                fake_epo_root.resolve(),
            )
            self.assertEqual(
                Path(build_argv[build_argv.index("-o") + 1]).resolve(),
                (fake_epo_root / "epo-ops-mcp").resolve(),
            )
            self.assertTrue((fake_epo_root / "epo-ops-mcp").is_file())
            self.assertTrue(os.access(fake_epo_root / "epo-ops-mcp", os.X_OK))
            expected_codex_home = checkout / ".local" / "runtime" / "codex-home"
            self.assertEqual(Path(codex_home).resolve(), expected_codex_home.resolve())
            self.assertEqual(
                stat.S_IMODE(expected_codex_home.stat().st_mode),
                stat.S_IRWXU,
            )
            isolated_profile = tomllib.loads(
                (expected_codex_home / "patent.config.toml").read_text(encoding="utf-8")
            )
            self.assertEqual(
                isolated_profile["developer_instructions"],
                "isolated coordinator contract",
            )
            trusted_projects = isolated_profile["projects"]
            self.assertEqual(len(trusted_projects), 1)
            project_path, project_settings = next(iter(trusted_projects.items()))
            self.assertEqual(Path(project_path).resolve(), checkout.resolve())
            self.assertEqual(project_settings["trust_level"], "trusted")
            self.assertIn("--profile", argv)
            self.assertIn("patent", argv)
            self.assertEqual(argv[-2:], ["--acceptance-sentinel", "value"])

            joined = "\n".join(argv)
            self.assertIn(str(checkout), joined)
            self.assertIn(str(checkout / ".codex" / "agents"), joined)
            self.assertNotIn(str(ORIGINAL_ROOT) + "/", joined)
            self.assertNotIn("unit-test-placeholder", joined)

            catalog_paths = {
                Path(value.split("=", 1)[1]).resolve()
                for index, value in enumerate(argv)
                if index
                and argv[index - 1] == "-c"
                and value.startswith("model_catalog_json=")
            }
            self.assertEqual(
                catalog_paths,
                {(checkout / ".local" / "runtime" / "patent-ccload-model-catalog.json").resolve()},
            )
            self.assertTrue(
                (checkout / ".local" / "runtime" / "patent-ccload-model-catalog.json").is_file()
            )

            role_paths = {
                Path(value.split("=", 1)[1]).resolve()
                for index, value in enumerate(argv)
                if index
                and argv[index - 1] == "-c"
                and "config_file=" in value
                and "=" in value
            }
            self.assertEqual(
                role_paths,
                {
                    (checkout / ".codex" / "agents" / f"{role}.toml").resolve()
                    for role in roles
                },
            )

    def test_repo_config_registers_local_minimax_adapter_and_keeps_patsnap_disabled(self) -> None:
        config = tomllib.loads((ROOT / ".codex" / "config.toml").read_text(encoding="utf-8"))
        servers = config.get("mcp_servers", {})
        patsnap = servers.get("patsnap-search-mcp")
        self.assertIsInstance(patsnap, dict)
        self.assertIs(patsnap.get("enabled"), False)

        minimax = next(
            value
            for name, value in servers.items()
            if str(name).casefold() in {"minimax", "minimax-websearch"}
        )
        self.assertEqual(minimax.get("command"), "/opt/homebrew/bin/python3")
        args = minimax.get("args")
        self.assertIsInstance(args, list)
        self.assertIn("minimax", args)
        joined_args = " ".join(str(item) for item in args)
        self.assertIn("mcp_servers_mac/minimax_websearch/main.py", joined_args)
        self.assertIn("scripts/mcp_launcher.py", joined_args)
        self.assertNotIn(str(ORIGINAL_ROOT), joined_args)
        self.assertEqual(minimax.get("enabled_tools"), ["web_search"])
        self.assertIn("MINIMAX_API_KEY", minimax.get("env_vars", []))


if __name__ == "__main__":
    unittest.main()
