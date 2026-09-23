"""Static prompt/interface checks; never loads provider or global config."""

import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = ROOT / ".codex" / "agents"
SHARED_REF = ".agents/skills/patent-workflow/references/agent-contract-v7.md"
MAIN_ROLES = ("feature", "search", "screen", "fetch", "compare", "judge", "report", "paper", "pscreen")
COORDINATOR_SECTIONS = (
    "## 使命",
    "## 最新用户意图与范围",
    "## 决策循环",
    "## 自治策略",
    "## 证据职责",
    "## 异常与交付",
)


def load_agent(name: str) -> dict:
    return tomllib.loads((AGENTS_DIR / f"{name}.toml").read_text(encoding="utf-8"))


class AgentPreflightContractTests(unittest.TestCase):
    def test_coordinator_has_six_sections_and_one_v7_action_route(self):
        instructions = load_agent("coordinator")["developer_instructions"]
        positions = [instructions.index(section) for section in COORDINATOR_SECTIONS]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual([line for line in instructions.splitlines() if line.startswith("## ")], list(COORDINATOR_SECTIONS))
        self.assertIn("coordinator-actions-v7.md", instructions)
        self.assertIn("委派不构成独立盲审", instructions)
        self.assertIn("不得声称盲审", instructions)

    def test_nine_main_roles_share_contract_without_losing_core_role_boundaries(self):
        role_instructions = {}
        for name in MAIN_ROLES:
            instructions = load_agent(name)["developer_instructions"]
            self.assertIn(SHARED_REF, instructions, name)
            role_instructions[name] = instructions

        self.assertIn("claim_only", role_instructions["feature"])
        self.assertRegex(role_instructions["search"].lower(), r"raw (?:evidence|receipt)|raw receipt")
        self.assertIn("公开日期", role_instructions["fetch"])
        self.assertIn("direct_quote", role_instructions["compare"])
        self.assertIn("法律判断", role_instructions["judge"])
        self.assertIn("忠实", role_instructions["report"])

    def test_executor_and_attempt_contract_stays_out_of_role_alias(self):
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text(encoding="utf-8")
        self.assertIn("`task.agent` continues to identify the business role", shared)
        self.assertIn("`executor.mode: coordinator`", shared)
        self.assertIn("must not impersonate the specialist alias or native session", shared)
        self.assertIn("PatSnap remains retired", shared)
        self.assertIn("CC Switch configuration", shared)
        self.assertIn("contract_version: 7", shared)
        self.assertIn("if a specialist runtime terminated before coordinator takeover, the takeover uses a new attempt", shared)

    def test_report_and_json_role_outputs_match_current_dispatch_interface(self):
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text(encoding="utf-8")
        report = load_agent("report")["developer_instructions"]
        self.assertIn("Feature, Screen, Compare, and Judge receive a `draft_file`", shared)
        self.assertIn("Report writes only its assigned mutable attempt-local Markdown draft", shared)
        self.assertIn("attempt-local immutable `output_file`", report)
        self.assertIn("role_io.selected_inputs", report)
        self.assertIn("role_io.report_context.summary", report)
        self.assertIn("只有选择成功后", report)

    def test_candidate_and_material_modes_keep_provenance_separate_from_purpose(self):
        fetch = load_agent("fetch")["developer_instructions"]
        self.assertIn('mode: "candidate_document"', fetch)
        self.assertIn("单一 `purpose`", fetch)
        self.assertIn("provenance", fetch)
        self.assertIn("material_normalization", fetch)
        self.assertIn("不得补造 Search", fetch)

    def test_local_markdown_links_in_v7_contract_files_resolve(self):
        import re

        paths = [
            ROOT / "AGENTS.md",
            ROOT / "README.md",
            ROOT / "CONTEXT.md",
            ROOT / ".agents/skills/patent-workflow/SKILL.md",
            ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/coordinator-actions-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/material-intake-v7.md",
            ROOT / ".agents/skills/patent-workflow/references/direct-fetch-bootstrap.md",
            ROOT / ".agents/skills/fetch-document/SKILL.md",
            ROOT / ".agents/skills/patent-evidence-output/SKILL.md",
            ROOT / "docs/design/coordinator-v7.md",
            ROOT / "docs/adr/0001-coordinator-and-executor-separation.md",
        ]
        pattern = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
        for source_path in paths:
            for target in pattern.findall(source_path.read_text(encoding="utf-8")):
                if target.startswith(("http://", "https://", "#", "mailto:")):
                    continue
                local = target.split("#", 1)[0]
                if not local:
                    continue
                self.assertTrue((source_path.parent / local).resolve().exists(), f"{source_path.relative_to(ROOT)} -> {target}")


if __name__ == "__main__":
    unittest.main()
