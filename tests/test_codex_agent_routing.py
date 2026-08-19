import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex-cli" / "agents"

LUNA_ROLES = {"fetch", "reply", "report"}
K3_ROLES = {"amendment-review", "compare", "feature", "judge", "paper", "pscreen", "reply-review", "screen", "search"}


class CodexAgentRoutingTests(unittest.TestCase):
    def test_two_fixed_models_without_agent_fallback(self):
        profile = tomllib.loads((ROOT / ".codex-cli" / "patent.config.toml").read_text())
        self.assertEqual(profile["model"], "gpt-5.6-luna")

        expected = {**dict.fromkeys(LUNA_ROLES, "gpt-5.6-luna"), **dict.fromkeys(K3_ROLES, "grok-4.6")}
        for role, model in expected.items():
            config = tomllib.loads((AGENTS / f"{role}.toml").read_text())
            self.assertEqual(config["model"], model, role)
            self.assertIn(role, profile["agents"])

        registered = {name for name, value in profile["agents"].items() if isinstance(value, dict)}
        self.assertEqual(registered, LUNA_ROLES | K3_ROLES)
        self.assertEqual(list(AGENTS.glob("fallback-*.toml")), [])

        coordinator = tomllib.loads((AGENTS / "coordinator.toml").read_text())["developer_instructions"]
        self.assertIn("CC Switch is the only provider failover layer", coordinator)
        self.assertIn("Never substitute another model ID", coordinator)


if __name__ == "__main__":
    unittest.main()
