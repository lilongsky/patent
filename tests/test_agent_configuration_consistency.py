import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex" / "agents"
WORKFLOW_STATE = ROOT / ".agents" / "skills" / "patent-workflow" / "references" / "workflow-state.md"
COORDINATOR = AGENTS / "coordinator.toml"
FETCH = AGENTS / "fetch.toml"
FETCH_PATENT_FULLTEXT = ROOT / ".agents" / "skills" / "fetch-document" / "references" / "patent-fulltext.md"
FEATURE = AGENTS / "feature.toml"


class AgentConfigurationConsistencyTests(unittest.TestCase):
    def test_agent_toml_files_parse_and_do_not_bind_to_production_checkout(self):
        """Role MCP declarations must resolve from the active checkout."""
        production_root = "/Users/longskyli/Desktop/Codex/patent/"
        for path in sorted(AGENTS.glob("*.toml")):
            config = tomllib.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(config["name"], path.stem, path.name)
            for server_name, server in config.get("mcp_servers", {}).items():
                for value in (*server.get("args", []), server.get("command", "")):
                    self.assertNotIn(
                        production_root,
                        str(value),
                        f"{path.name}: {server_name} points at the production checkout",
                    )

    def test_coordinator_state_update_contract_is_not_duplicated(self):
        instructions = tomllib.loads(COORDINATOR.read_text(encoding="utf-8"))["developer_instructions"]
        marker = "已有 `workflow_state.json` 的每次状态转换必须一次调用"
        self.assertEqual(instructions.count(marker), 1)
        self.assertIn("中断恢复另用专用 `--resume-interrupted`", instructions)
        self.assertIn("Bootstrap the coordinator contract once at session start", instructions)
        self.assertIn("never justifies duplicate bootstrap reads", instructions)

    def test_recovery_reference_has_one_non_destructive_restart_policy(self):
        text = WORKFLOW_STATE.read_text(encoding="utf-8")
        start = text.index("## 中断恢复入口")
        section = text[start:]

        self.assertIn("恢复入口不得调用 `scripts/restart_task.py`", section)
        self.assertIn("整案重开只能由用户在本项目外完成归档和初始化", section)
        self.assertNotIn("询问是否重新开始", section)
        self.assertNotIn("只有用户明确确认完整重新开始", section)
        self.assertNotIn("重建空 workspace", section)

    def test_report_recovery_row_matches_manifest_and_publish_contract(self):
        text = WORKFLOW_STATE.read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if "selected `judge` 完成但缺报告" in line)

        expected = (
            "report",
            "attempt-local",
            "report.json",
            "evidence manifest",
            "prepare_report_manifest.py --follow-up-context",
            "通常 manifest 准备命令",
            "attempt-local `report.md`",
            "严格草稿校验",
            "整体合同校验",
            "原子发布根报告",
        )
        for token in expected:
            self.assertIn(token, row)

        self.assertNotIn("直接写 `report.md`", row)
        self.assertNotIn("两个报告均存在", text)

    def test_fetch_public_source_fallback_is_a_gated_handoff(self):
        reference = FETCH_PATENT_FULLTEXT.read_text(encoding="utf-8")
        fetch_contract = tomllib.loads(FETCH.read_text(encoding="utf-8"))["developer_instructions"]

        handoff = reference[reference.index("### Unavailable public-source handoff"):]
        for token in (
            "WebSearch",
            "WIPO",
            "Espacenet",
            "file_path: null",
            "new immutable attempt",
            "fabricate a provider failure",
        ):
            self.assertIn(token, handoff)
        self.assertNotIn("mcp__minimax__web_search", fetch_contract)
        self.assertIn("mcp__web_history__check_web_history", fetch_contract)

        google_step = reference.index("First run the Skill's deterministic standard-library helper once")
        web_step = reference.index("The source order still places WebSearch")
        epo_step = reference.index("Only after public sources fail, call EPO")
        self.assertLess(google_step, web_step)
        self.assertLess(web_step, epo_step)
        self.assertIn("Never call EPO fulltext for a CN publication number", reference)

    def test_feature_hash_anchor_and_diagnostic_first_contract_is_explicit(self):
        instructions = tomllib.loads(FEATURE.read_text(encoding="utf-8"))["developer_instructions"]
        for token in (
            "task_info.json` 原始文件字节的 SHA-256",
            "hashlib.sha256(json.dumps(claims, ensure_ascii=False, sort_keys=True, separators=(\",\", \":\")).encode(\"utf-8\")).hexdigest()",
            "Python `str` 字符偏移的半开区间 `[start, end)`",
            "不按 UTF-8 字节或 UTF-16 code unit 计数",
            "模板和 publish diagnostics 是 Feature 的第一检查路径",
            "validator/preflight source 做定向只读检查",
            "prepare_agent_result.py --init",
            "scripts/prepare_agent_result.py",
            "--publish",
            "repair_required",
        ):
            self.assertIn(token, instructions)


if __name__ == "__main__":
    unittest.main()
