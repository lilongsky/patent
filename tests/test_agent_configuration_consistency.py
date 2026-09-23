"""Offline checks for checked-in role prompts and local documentation links."""

import re
import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex" / "agents"
EXPECTED_ALIASES = {
    "amendment-review": "patent.amendment-review",
    "compare": "patent.compare",
    "feature": "patent.feature",
    "fetch": "patent.fetch",
    "judge": "patent.judge",
    "paper": "patent.paper",
    "pscreen": "patent.pscreen",
    "reply-review": "patent.reply-review",
    "reply": "patent.reply",
    "report": "patent.report",
    "screen": "patent.screen",
    "search": "patent.search",
}


def read_agent(name: str) -> dict:
    return tomllib.loads((AGENTS / f"{name}.toml").read_text(encoding="utf-8"))


class AgentConfigurationConsistencyTests(unittest.TestCase):
    def test_agent_tomls_parse_with_fixed_local_aliases(self):
        for name, alias in EXPECTED_ALIASES.items():
            config = read_agent(name)
            self.assertEqual(config["name"], name)
            self.assertEqual(config["model"], alias)

        production_root = "/Users/longskyli/Desktop/Codex/patent/"
        for path in sorted(AGENTS.glob("*.toml")):
            config = tomllib.loads(path.read_text(encoding="utf-8"))
            for server_name, server in config.get("mcp_servers", {}).items():
                for value in (*server.get("args", []), server.get("command", "")):
                    self.assertNotIn(production_root, str(value), f"{path.name}: {server_name}")

    def test_common_boundaries_and_coordinator_action_route_are_present(self):
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        coordinator = read_agent("coordinator")["developer_instructions"]
        action_ref = ROOT / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md"
        action_text = action_ref.read_text(encoding="utf-8")
        for token in ("PatSnap", "HTTP API", "CC Switch", "contract_version: 7", "all"):
            self.assertIn(token, agents)
        for action in ("inspect", "record-intent", "register-material", "register-candidate", "start", "accept", "settle", "intervene"):
            self.assertIn(f"`{action}`", action_text)
        self.assertIn("coordinator-actions-v7.md", coordinator)
        self.assertIn("不得声称盲审", coordinator)
        self.assertIn("`patent.coordinator`", coordinator)

    def test_shared_contract_and_role_specific_v7_routes_exist(self):
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text(encoding="utf-8")
        for token in (
            "`task.agent` continues to identify the business role",
            "`executor.mode: coordinator`",
            "must not impersonate the specialist alias or native session",
            "raw receipt",
            "Feature analysis remains claim-only",
            "Compare ties each finding to an exact full-text quotation",
            "Disposition is necessary but does not replace a specifically requested action",
        ):
            self.assertIn(token, shared)

        fetch_skill = (ROOT / ".agents/skills/fetch-document/SKILL.md").read_text(encoding="utf-8")
        fetch_role = read_agent("fetch")["developer_instructions"]
        self.assertIn("candidate_document", fetch_skill)
        self.assertIn("material_normalization", fetch_skill)
        self.assertIn("candidate_document", fetch_role)
        self.assertIn("material_normalization", fetch_role)
        self.assertIn("fetch_contract_version: 7", fetch_skill)

        paper = (ROOT / ".agents/skills/fetch-document/references/paper-doi.md").read_text(encoding="utf-8")
        self.assertIn("a DOI is not required", paper)
        self.assertIn("Legacy `paper_doi` mode", paper)

    def test_report_prompt_matches_current_start_and_accept_boundary(self):
        report = read_agent("report")["developer_instructions"]
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text(encoding="utf-8")
        actions = (ROOT / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md").read_text(encoding="utf-8")
        self.assertIn("mutable attempt-local Markdown draft", shared)
        self.assertIn("draft_file", report)
        self.assertIn("manifest", report)
        self.assertIn("不要读取 `workflow_state.json`", report)
        self.assertIn("role_io.report_context.summary", report)
        self.assertIn("dispatch.role_io.selected_inputs", actions)
        self.assertIn("dispatch.role_io.report_context", actions)
        self.assertIn("accept", actions)
        report_ref = (ROOT / ".agents/skills/patent-evidence-output/references/report-output.md").read_text(encoding="utf-8")
        self.assertIn("selected_judge", report_ref)
        self.assertIn("REPORT_END", report_ref)
        self.assertIn("report_context", report_ref)

    def test_legacy_state_and_screen_procedures_are_explicitly_scoped(self):
        workflow_state = (ROOT / ".agents/skills/patent-workflow/references/workflow-state.md").read_text(encoding="utf-8")
        self.assertIn("detailed `workflow_state.json` fields", workflow_state)
        self.assertIn("read-only compatibility", workflow_state)
        screen = read_agent("screen")["developer_instructions"]
        self.assertIn("v7 `start` action supplies", screen)
        self.assertIn("retrieval marker 4", screen)
        self.assertNotIn("`prepare_agent_result.py --init`", screen)
        self.assertNotIn("unified root preflight/publish", screen)

    def test_changed_contract_markdown_local_links_resolve(self):
        files = [
            ROOT / "AGENTS.md", ROOT / "README.md", ROOT / "CONTEXT.md",
            ROOT / ".agents/skills/patent-workflow/SKILL.md",
            ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/material-intake-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/direct-fetch-bootstrap.md",
            ROOT / ".agents/skills/fetch-document/SKILL.md",
            ROOT / ".agents/skills/fetch-document/references/paper-doi.md",
            ROOT / ".agents/skills/fetch-document/references/patent-fulltext.md",
            ROOT / ".agents/skills/fetch-document/references/external-document.md",
            ROOT / ".agents/skills/patent-evidence-output/SKILL.md",
            ROOT / "docs/design/coordinator-v7.md",
            ROOT / "docs/adr/0001-coordinator-and-executor-separation.md",
        ]
        pattern = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
        for source_path in files:
            for target in pattern.findall(source_path.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://", "mailto:")) or target.startswith("#"):
                    continue
                local_path = target.split("#", 1)[0]
                if local_path:
                    self.assertTrue((source_path.parent / local_path).resolve().exists(), f"{source_path.relative_to(ROOT)} -> {target}")


if __name__ == "__main__":
    unittest.main()
