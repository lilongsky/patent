import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex" / "agents"

LUNA_ROLES = {"fetch", "reply", "report"}
K3_ROLES = {"amendment-review", "compare", "feature", "judge", "paper", "pscreen", "reply-review", "screen", "search"}


class CodexAgentRoutingTests(unittest.TestCase):
    def test_role_scoped_litellm_routes_without_agent_fallback(self):
        profile = tomllib.loads((ROOT / ".codex-cli" / "patent.config.toml").read_text())
        self.assertEqual(profile["model"], "patent.coordinator")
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
        self.assertIn("LiteLLM may deliberately degrade across models and providers", coordinator)
        self.assertIn("never substitute a different role alias", coordinator)


if __name__ == "__main__":
    unittest.main()
