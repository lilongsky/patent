from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "scripts" / "start_patent_codex.sh"
POLICY = ROOT / ".codex" / "model-tool-policy.json"

ROLE_NAMES = (
    "feature",
    "search",
    "screen",
    "fetch",
    "compare",
    "judge",
    "report",
    "paper",
    "pscreen",
    "amendment-review",
    "reply-review",
    "reply",
)


def _write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)


def _fixture_catalog() -> dict[str, object]:
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    models = []
    for slug, settings in policy["models"].items():
        model: dict[str, object] = {"slug": slug, "supports_search_tool": True}
        if "multi_agent_version" in settings:
            model["multi_agent_version"] = "v1"
        for field in settings["remove_fields"]:
            model[field] = "legacy"
        models.append(model)
    return {"models": models}


class PatentProfileStartupTests(unittest.TestCase):
    def _make_fixture(self, root: Path) -> tuple[Path, Path, Path, Path]:
        """Create a checkout and a symlinked source profile without providers."""
        checkout = root / "checkout"
        source_home = root / "source-home" / ".codex-patent-cli"
        fake_home = root / "home"
        fake_bin = root / "bin"
        capture = root / "codex-capture.json"

        (checkout / "scripts").mkdir(parents=True)
        (checkout / ".codex" / "agents").mkdir(parents=True)
        (checkout / ".codex-cli").mkdir(parents=True)
        (checkout / "mcp_servers_mac" / "epo-ops-mcp").mkdir(parents=True)
        source_home.mkdir(parents=True)
        fake_bin.mkdir(parents=True)

        shutil.copy2(START, checkout / "scripts" / START.name)
        shutil.copy2(
            ROOT / "scripts" / "apply_codex_model_tool_policy.py",
            checkout / "scripts" / "apply_codex_model_tool_policy.py",
        )
        shutil.copy2(POLICY, checkout / ".codex" / POLICY.name)
        (checkout / ".codex" / "mcp.local.env").write_text(
            "MINIMAX_API_KEY=unit-test-placeholder\n", encoding="utf-8"
        )
        for role in (*ROLE_NAMES, "coordinator"):
            shutil.copy2(
                ROOT / ".codex" / "agents" / f"{role}.toml",
                checkout / ".codex" / "agents" / f"{role}.toml",
            )

        # The real repository profile has checkout-specific project metadata,
        # but role paths are intentionally relative so this symlink reproduces
        # the startup failure seen in the user's source CODEX_HOME.
        profile_text = (ROOT / ".codex-cli" / "patent.config.toml").read_text(
            encoding="utf-8"
        )
        profile_text = profile_text.replace(str(ROOT), str(checkout))
        profile_path = checkout / ".codex-cli" / "patent.config.toml"
        profile_path.write_text(profile_text, encoding="utf-8")
        (source_home / "patent.config.toml").symlink_to(profile_path)

        (source_home / "config.toml").write_text(
            'model_catalog_json = "patent-ccload-model-catalog.json"\n',
            encoding="utf-8",
        )
        (source_home / "patent-ccload-model-catalog.json").write_text(
            json.dumps(_fixture_catalog(), indent=2) + "\n", encoding="utf-8"
        )
        (source_home / "history.marker").write_text(
            "history must remain in the source CODEX_HOME\n", encoding="utf-8"
        )

        # The launcher only needs the build boundary and must never start the
        # real Go binary or an MCP/provider process in this regression.
        _write_executable(
            checkout / "scripts" / "build_epo_mcp.sh",
            "#!/bin/zsh\n"
            "set -e\n"
            "print build >> \"$STARTUP_EVENTS\"\n",
        )
        gateway_env = fake_home / ".config" / "patent-ccload" / "patent.env"
        gateway_env.parent.mkdir(parents=True)
        gateway_env.write_text("CCLOAD_API_KEY=unit-test-placeholder\n", encoding="utf-8")
        gateway_env.chmod(stat.S_IRUSR | stat.S_IWUSR)

        # This shim models the config-read phase that emits the malformed-role
        # warnings. It deliberately reads the selected profile before looking
        # at -c role overrides, matching the CLI behavior under test.
        _write_executable(
            fake_bin / "codex",
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "import sys\n"
            "import tomllib\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "profile_name = args[args.index('--profile') + 1]\n"
            "profile_path = Path(os.environ['CODEX_HOME']) / (profile_name + '.config.toml')\n"
            "profile = tomllib.loads(profile_path.read_text(encoding='utf-8'))\n"
            "warnings = []\n"
            "loaded = {}\n"
            "for role, entry in profile.get('agents', {}).items():\n"
            "    if not isinstance(entry, dict) or 'config_file' not in entry:\n"
            "        continue\n"
            "    configured = Path(entry['config_file']).expanduser()\n"
            "    resolved = configured if configured.is_absolute() else profile_path.parent / configured\n"
            "    resolved = resolved.resolve()\n"
            "    if not resolved.is_file():\n"
            "        warnings.append(f'{role}:{resolved}')\n"
            "        continue\n"
            "    loaded[role] = {\n"
            "        'path': str(resolved),\n"
            "        'config': tomllib.loads(resolved.read_text(encoding='utf-8')),\n"
            "    }\n"
            "payload = {\n"
            "    'args': args,\n"
            "    'codex_home': os.environ['CODEX_HOME'],\n"
            "    'profile': profile_name,\n"
            "    'profile_path': str(profile_path),\n"
            "    'warnings': warnings,\n"
            "    'loaded': loaded,\n"
            "    'routing': {key: profile.get(key) for key in ('model', 'model_provider', 'model_reasoning_effort')},\n"
            "}\n"
            "Path(os.environ['STARTUP_CAPTURE']).write_text(json.dumps(payload), encoding='utf-8')\n"
            "if warnings:\n"
            "    for warning in warnings:\n"
            "        print('Ignoring malformed agent role definition: ' + warning, file=sys.stderr)\n"
            "sys.exit(0)\n",
        )

        return checkout, source_home, fake_home, capture

    def test_normal_checkout_reads_all_roles_from_selected_profile_without_mutating_source(self) -> None:
        with tempfile.TemporaryDirectory(prefix="patent-profile-startup-") as raw:
            root = Path(raw)
            checkout, source_home, fake_home, capture = self._make_fixture(root)
            fake_bin = root / "bin"
            events = root / "startup.events"
            source_profile = source_home / "patent.config.toml"
            source_target = source_profile.resolve()
            source_target_digest = hashlib.sha256(source_target.read_bytes()).hexdigest()
            source_link = os.readlink(source_profile)
            history = (source_home / "history.marker").read_bytes()

            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(fake_home),
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "PATENT_SOURCE_CODEX_HOME": str(source_home),
                    "PATENT_CODEX_BIN": str(fake_bin / "codex"),
                    "PATENT_GATEWAY_ENV": str(fake_home / ".config" / "patent-ccload" / "patent.env"),
                    "PATENT_RUNTIME_ROOT": str(checkout / ".local" / "runtime"),
                    "STARTUP_CAPTURE": str(capture),
                    "STARTUP_EVENTS": str(events),
                    # Exercise the launcher boundary with a stale caller value.
                    "CLAUDE_PROJECT_DIR": str(root / "wrong-project"),
                }
            )
            completed = subprocess.run(
                [str(checkout / "scripts" / "start_patent_codex.sh"), "--read-only-sentinel"],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            payload = json.loads(capture.read_text(encoding="utf-8"))
            profile_name = payload["profile"]
            profile_path = Path(payload["profile_path"])
            self.assertEqual(payload["codex_home"], str(source_home))
            self.assertEqual(profile_path, source_home / f"{profile_name}.config.toml")
            self.assertEqual(payload["warnings"], [])
            self.assertEqual(set(payload["loaded"]), set(ROLE_NAMES))

            for role in ROLE_NAMES:
                loaded = payload["loaded"][role]
                loaded_path = Path(loaded["path"])
                self.assertTrue(
                    loaded_path.is_relative_to((checkout / ".codex" / "agents").resolve())
                )
                self.assertEqual(loaded["config"]["name"], role)

            source_profile_data = tomllib.loads(source_target.read_text(encoding="utf-8"))
            selected_profile_data = tomllib.loads(profile_path.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["routing"],
                {
                    key: source_profile_data.get(key)
                    for key in ("model", "model_provider", "model_reasoning_effort")
                },
            )
            self.assertEqual(
                selected_profile_data["developer_instructions"],
                source_profile_data["developer_instructions"],
            )
            for role in ROLE_NAMES:
                selected_agent = dict(selected_profile_data["agents"][role])
                source_agent = dict(source_profile_data["agents"][role])
                selected_agent.pop("config_file")
                source_agent.pop("config_file")
                self.assertEqual(selected_agent, source_agent, role)
            for role in ROLE_NAMES:
                expected = tomllib.loads(
                    (checkout / ".codex" / "agents" / f"{role}.toml").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(payload["loaded"][role]["config"]["model"], expected["model"])
                self.assertEqual(
                    payload["loaded"][role]["config"]["model_reasoning_effort"],
                    expected["model_reasoning_effort"],
                )

            # The ordinary checkout continues to use the source CODEX_HOME and
            # its history, while profile repair may create a separate selected
            # profile alongside the preserved symlink.
            self.assertTrue(source_profile.is_symlink())
            self.assertEqual(os.readlink(source_profile), source_link)
            self.assertEqual(
                hashlib.sha256(source_target.read_bytes()).hexdigest(), source_target_digest
            )
            self.assertEqual((source_home / "history.marker").read_bytes(), history)
            self.assertEqual(events.read_text(encoding="utf-8").splitlines(), ["build"])
            self.assertNotIn("wrong-project", completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
