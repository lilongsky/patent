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
        self.assertIn("ccLoad may deliberately degrade across models and providers", coordinator)
        self.assertIn("never substitute a different role alias", coordinator)

    def test_coordinator_routes_pdf_through_fetch_markdown_before_reading(self):
        coordinator = tomllib.loads((AGENTS / "coordinator.toml").read_text())["developer_instructions"]

        self.assertIn("PDF 输入门", coordinator)
        self.assertIn("在任何实质阅读前必须先登记并调用单文献 `fetch` attempt", coordinator)
        self.assertIn("不得用 `Read`、截图、页面渲染或图像阅读直接理解 PDF 正文", coordinator)
        self.assertIn("`fulltext_output_file` 指向完整 Markdown artifact", coordinator)
        self.assertIn("不得改为直接阅读 PDF 页面图片来绕过 Fetch 门", coordinator)

    def test_review_support_documents_are_used_without_becoming_npl(self):
        project = (ROOT / "AGENTS.md").read_text()
        coordinator = tomllib.loads((AGENTS / "coordinator.toml").read_text())["developer_instructions"]
        fetch = tomllib.loads((AGENTS / "fetch.toml").read_text())["developer_instructions"]
        search = tomllib.loads((AGENTS / "search.toml").read_text())["developer_instructions"]
        judge = tomllib.loads((AGENTS / "judge.toml").read_text())["developer_instructions"]
        report = tomllib.loads((AGENTS / "report.toml").read_text())["developer_instructions"]

        self.assertIn("审查辅助材料分类", coordinator)
        self.assertIn("review_support_documents", coordinator)
        self.assertIn("不得因为它是 PDF、论文格式、标准、产品资料或技术说明就自动添加 `NPL:`", coordinator)
        self.assertIn("消费者集合不是固定角色列表", coordinator)
        self.assertIn("不限于 `search` / `judge` / `report`", coordinator)
        self.assertNotIn("`search`、`judge` 和 `report` attempt 必须收到", coordinator)
        self.assertIn("any specialist whose current task can materially use them", project)
        self.assertIn("never a fixed role list", project)
        self.assertIn("review_support_document", fetch)
        self.assertIn("DOCUMENT_CLASSIFICATION_MISMATCH", fetch)
        self.assertIn("review_support_files", search)
        self.assertIn("review_support_files", judge)
        self.assertIn("用户审查辅助材料", report)
        self.assertIn("不能称为对比文件、NPL、公知常识或证据", report)
        self.assertIn('scripts/check_report_draft.py --task "{workspace_root}" --report-file "{output_file}"', report)
        self.assertIn("包括缺少“最终结论”章节", report)
        self.assertIn("state=state, task_dir=workspace, strict=True", coordinator)


if __name__ == "__main__":
    unittest.main()
