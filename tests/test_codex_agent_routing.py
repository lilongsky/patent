import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex" / "agents"

LUNA_ROLES = {"fetch", "reply", "report"}
K3_ROLES = {"amendment-review", "compare", "feature", "judge", "paper", "pscreen", "reply-review", "screen", "search"}


class CodexAgentRoutingTests(unittest.TestCase):
    def test_role_scoped_ccload_routes_without_agent_fallback(self):
        profile = tomllib.loads((ROOT / ".codex-cli" / "patent.config.toml").read_text())
        self.assertEqual(profile["model"], "patent.coordinator")
        self.assertEqual(profile["model_provider"], "ccload")
        self.assertEqual(profile["model_reasoning_effort"], "max")

        expected = {
            **{role: (f"patent.{role}", "max") for role in LUNA_ROLES},
            **{role: (f"patent.{role}", "xhigh") for role in K3_ROLES},
        }
        for role, (model, reasoning_effort) in expected.items():
            config = tomllib.loads((AGENTS / f"{role}.toml").read_text())
            self.assertEqual(config["model"], model, role)
            self.assertEqual(config["model_reasoning_effort"], reasoning_effort, role)
            self.assertIn(role, profile["agents"])

        registered = {name for name, value in profile["agents"].items() if isinstance(value, dict)}
        self.assertEqual(registered, LUNA_ROLES | K3_ROLES)
        self.assertEqual(list(AGENTS.glob("fallback-*.toml")), [])

        coordinator = tomllib.loads((AGENTS / "coordinator.toml").read_text())["developer_instructions"]
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text()
        self.assertIn("`patent.coordinator` 运行身份", coordinator)
        self.assertIn("must not impersonate the specialist alias", shared)
        self.assertIn("`patent.<role>` fixed", shared)

    def test_coordinator_routes_pdf_through_fetch_markdown_before_reading(self):
        coordinator = tomllib.loads((AGENTS / "coordinator.toml").read_text())["developer_instructions"]
        skill = (ROOT / ".agents/skills/fetch-document/SKILL.md").read_text()
        patent = (ROOT / ".agents/skills/fetch-document/references/patent-fulltext.md").read_text()
        material = (ROOT / ".agents/skills/patent-workflow/references/material-intake-v7.md").read_text()

        self.assertIn("direct-fetch-bootstrap.md", coordinator)
        self.assertIn('mode: "candidate_document"', skill)
        self.assertIn("User-provided local patent PDF", patent)
        self.assertIn("identity", patent)
        self.assertIn("PDF imports retain exact source bytes", material)
        self.assertIn("one hash-bound registered material", skill)

    def test_review_support_documents_are_used_without_becoming_npl(self):
        project = (ROOT / "AGENTS.md").read_text()
        shared = (ROOT / ".agents/skills/patent-workflow/references/agent-contract-v7.md").read_text()
        intake = (ROOT / ".agents/skills/patent-workflow/references/material-intake-v7.md").read_text()
        fetch = (ROOT / ".agents/skills/fetch-document/references/review-support-document.md").read_text()
        report = (ROOT / ".agents/skills/patent-evidence-output/references/report-output.md").read_text()

        self.assertIn("does not automatically become prior art", project)
        self.assertIn("does not become prior art, NPL, common-knowledge evidence", shared)
        self.assertIn("`purposes` may contain several uses", intake)
        self.assertIn("review_support_document` and legacy review-support records", intake)
        self.assertIn("purpose does not establish publication identity", fetch)
        self.assertIn("声明用途和实际辅助作用", report)
        self.assertIn("不得据此声称特征已公开", report)


if __name__ == "__main__":
    unittest.main()
