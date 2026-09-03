import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIGS = {
    "feature": ROOT / ".codex/agents/feature.toml",
    "screen": ROOT / ".codex/agents/screen.toml",
    "compare": ROOT / ".codex/agents/compare.toml",
    "judge": ROOT / ".codex/agents/judge.toml",
    "coordinator": ROOT / ".codex/agents/coordinator.toml",
}
REFERENCES = (
    ROOT / ".agents/skills/patent-workflow/references/attempt-recovery.md",
    ROOT / ".agents/skills/patent-workflow/references/workflow-state.md",
)
INIT = 'python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --init'
PUBLISH = 'python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --publish'


def compact(value: str) -> str:
    return re.sub(r"\s+", " ", value)


class AgentPreflightContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = {name: path.read_text(encoding="utf-8") for name, path in CONFIGS.items()}
        cls.reference_text = [path.read_text(encoding="utf-8") for path in REFERENCES]

    def test_every_target_agent_has_one_same_attempt_template_lifecycle(self):
        for name, source in self.text.items():
            normalized = compact(source)
            init_at = normalized.find(INIT)
            publish_at = normalized.find(PUBLISH)
            self.assertEqual(normalized.count(INIT), 1, name)
            self.assertEqual(normalized.count(PUBLISH), 1, name)
            self.assertGreaterEqual(init_at, 0, name)
            self.assertGreaterEqual(publish_at, 0, name)
            self.assertLess(init_at, publish_at, name)

            lifecycle = normalized[init_at:]
            self.assertIn(".codex/result-templates/catalog.json", normalized, name)
            self.assertIn("attempt-local `result.preflight.json`", lifecycle, name)
            self.assertIn("result.preflight.state.json", lifecycle, name)
            self.assertIn("__REQUIRED__", lifecycle, name)
            self.assertIn("status=published", lifecycle, name)
            self.assertIn("不得直接写", lifecycle, name)
            self.assertRegex(lifecycle, r"同一 (?:task/session|task key).{0,80}同一 attempt", name)
            self.assertRegex(lifecycle, r"(?:正式|official).*output_file", name)

            if name != "coordinator":
                for line in source.splitlines():
                    if re.search(r"(?:写入|write|mv|cp|覆盖).*(?:output_file|result\.json)", line, re.IGNORECASE):
                        self.assertRegex(line, r"(?:不得|不能|禁止|只能|仅由|not)", f"{name}: {line}")

    def test_preflight_files_cannot_enter_state_evidence_or_selection(self):
        for name, source in self.text.items():
            normalized = compact(source)
            self.assertIn("result.preflight.json", normalized, name)
            self.assertIn("result.preflight.state.json", normalized, name)
            self.assertRegex(normalized, r"(?:不得|永远不得|不能).{0,100}input_files.{0,100}artifact_files", name)
            self.assertRegex(normalized, r"(?:selected result|selected_attempt)", name)
            self.assertIn("evidence_manifest", normalized, name)
            self.assertIn("snapshot", normalized, name)
            self.assertRegex(normalized, r"(?:下游选择|下游选择|downstream)", name)
            self.assertRegex(normalized, r"(?:扫描|scan).{0,30}(?:选结果|选择结果|select)", name)

        for source in self.reference_text:
            normalized = compact(source)
            self.assertIn(INIT, normalized)
            self.assertIn(PUBLISH, normalized)
            self.assertIn("result.preflight.json", normalized)
            self.assertIn("result.preflight.state.json", normalized)
            self.assertIn("input_files", normalized)
            self.assertIn("artifact_files", normalized)
            self.assertIn("selected result", normalized)
            self.assertIn("evidence_manifest", normalized)
            self.assertIn("snapshot", normalized)
            self.assertRegex(normalized, r"(?:下游选择|downstream)")
            self.assertRegex(normalized, r"(?:扫描|scan).{0,30}(?:选结果|选择结果|select)")

    def test_coordinator_keeps_registration_hash_and_reply_selection_outside_prepare(self):
        source = compact(self.text["coordinator"])
        init_at = source.find(INIT)
        publish_at = source.find(PUBLISH)
        self.assertGreaterEqual(init_at, 0)
        self.assertGreaterEqual(publish_at, 0)

        registration = source[:init_at]
        self.assertIn("running_tasks", registration)
        self.assertIn("input_files", registration)
        self.assertIn("runtime pair", registration)
        self.assertIn("不得替代 task/attempt 登记", registration)

        post_publish = source[publish_at:]
        self.assertIn("root", post_publish)
        self.assertIn("正式 `output_file` 计算并首次登记真实 SHA", post_publish)
        self.assertIn("selected", post_publish)
        self.assertIn("validate_reply_candidate.py --apply", post_publish)
        self.assertIn("selected reply pointer", post_publish)
        self.assertIn("round status", post_publish)
        self.assertIn("helper 不写它们", post_publish)

    def test_root_init_owns_root_dir_and_reply_verify_stays_scoped(self):
        for name in ("feature", "screen", "compare", "judge", "coordinator"):
            source = self.text[name]
            section_start = source.index("## 统一 Agent JSON 模板与同 Attempt 预检发布")
            section_end = source.find("\n## ", section_start + 1)
            section = source[section_start:] if section_end < 0 else source[section_start:section_end]
            reply_marker = section.find("### Reply recheck")
            root_section = section if reply_marker < 0 else section[:reply_marker]

            self.assertIn("精确的 `running` task", root_section, name)
            self.assertIn("`running_tasks` marker", root_section, name)
            self.assertIn("`input_files`", root_section, name)
            self.assertIn("runtime pair", root_section, name)
            self.assertIn("prepare_agent_result.py", root_section, name)
            self.assertIn("--init", root_section, name)
            self.assertIn("等价精确验证", root_section, name)
            self.assertIn("安全创建", root_section, name)
            self.assertIn("workspace_root/{attempt_dir}", root_section, name)
            self.assertRegex(root_section, r"只允许创建(?:该登记路径|登记的 `attempt_dir`)", name)
            self.assertIn("不手工 `mkdir`", root_section, name)
            self.assertNotIn("start_reply_stage_attempt.py", root_section, name)
            self.assertNotIn("verify_attempt", root_section, name)
            self.assertNotIn("mkdir -p", root_section, name)

        for name, token in (
            ("feature", "reply-feature"),
            ("compare", "reply-compare"),
            ("judge", "reply-judge"),
        ):
            source = self.text[name]
            section_start = source.index("## 统一 Agent JSON 模板与同 Attempt 预检发布")
            section_end = source.find("\n## ", section_start + 1)
            section = source[section_start:] if section_end < 0 else source[section_start:section_end]
            reply_section = section[section.index("### Reply recheck"):]
            self.assertIn(token, reply_section)
            self.assertIn("start_reply_stage_attempt.py", reply_section)
            self.assertIn("--verify", reply_section)
            self.assertIn("verify_attempt", reply_section)
            self.assertIn("prepare_agent_result.py --init", reply_section)
            self.assertIn("同一 task/session", reply_section)
            self.assertIn("同一 attempt", reply_section)

        attempt_recovery, workflow_state = self.reference_text
        root_marker = "root `feature`、`screen`、`compare`、`judge`"
        reply_marker = "回案重审的 `reply-feature`、`reply-compare`、`reply-judge`"
        root_recovery = attempt_recovery[attempt_recovery.index(root_marker):attempt_recovery.index(reply_marker)]
        reply_recovery = attempt_recovery[attempt_recovery.index(reply_marker):]
        self.assertIn("等价精确验证", root_recovery)
        self.assertIn("安全创建", root_recovery)
        self.assertIn("workspace_root/{attempt_dir}", root_recovery)
        self.assertNotIn("start_reply_stage_attempt.py", root_recovery)
        self.assertIn("start_reply_stage_attempt.py", reply_recovery)
        self.assertIn("verify_attempt", reply_recovery)

        root_state = workflow_state[workflow_state.index(root_marker):workflow_state.index(reply_marker)]
        reply_state = workflow_state[workflow_state.index(reply_marker):]
        self.assertIn("等价精确验证", root_state)
        self.assertIn("安全创建", root_state)
        self.assertIn("workspace_root/{attempt_dir}", root_state)
        self.assertNotIn("start_reply_stage_attempt.py", root_state)
        self.assertIn("start_reply_stage_attempt.py", reply_state)
        self.assertIn("verify_attempt", reply_state)

        mkdir_line = next(line for line in attempt_recovery.splitlines() if "mkdir -p" in line)
        self.assertIn("root `feature` / `screen` / `compare` / `judge`", mkdir_line)
        self.assertIn("reply-feature", mkdir_line)
        self.assertIn("prepare_agent_result.py --init", mkdir_line)
        self.assertIn("start_reply_stage_attempt.py", mkdir_line)
        self.assertIn("不得手工 `mkdir`", mkdir_line)

    def test_compare_legacy_cli_is_present_only_as_compatibility(self):
        source = self.text["compare"]
        legacy = "python3 scripts/validate_workflow_contract.py --publish-compare-attempt-draft"
        self.assertIn(legacy, source)
        compatibility_at = source.index("### Compare 旧预检 CLI 兼容说明")
        self.assertGreaterEqual(source.find(legacy), compatibility_at)
        self.assertIn("正常流程不得使用", source[compatibility_at:])
        self.assertIn("prepare_agent_result.py --init", source[compatibility_at:])
        self.assertNotIn(legacy, source[:compatibility_at])
        self.assertIn("state 锁内", source[compatibility_at:])
        self.assertIn("no-replace", source[compatibility_at:])
        self.assertIn(INIT, source)
        self.assertIn(PUBLISH, source)

    def test_repair_is_same_attempt_and_has_sha_based_terminal_rule(self):
        for name, source in self.text.items():
            normalized = compact(source)
            self.assertIn("repair_required", normalized, name)
            self.assertIn("code", normalized, name)
            self.assertIn("pointer", normalized, name)
            self.assertIn("相同 SHA", normalized, name)
            self.assertIn("repair_exhausted", normalized, name)
            self.assertIn("fatal", normalized, name)
            self.assertRegex(normalized, r"(?:不得|不).*新建 attempt", name)

        for source in self.reference_text:
            normalized = compact(source)
            self.assertIn("首次无效发布只记 baseline SHA、不计修复", normalized)
            self.assertIn("最多 3 个内容变化且此前未见 SHA", normalized)
            self.assertIn("重复 SHA 不计", normalized)
            self.assertIn("第 3 个新 SHA 仍无效即 `repair_exhausted`", normalized)

    def test_reply_rechecks_use_the_same_preflight_gate(self):
        for name, token in (
            ("feature", "reply-feature"),
            ("compare", "reply-compare"),
            ("judge", "reply-judge"),
        ):
            normalized = compact(self.text[name])
            init_at = normalized.find(INIT)
            publish_at = normalized.find(PUBLISH)
            self.assertIn(token, normalized)
            self.assertLess(init_at, publish_at)
            self.assertIn("回案", normalized[:init_at])
            self.assertIn("回案", normalized[publish_at:])


if __name__ == "__main__":
    unittest.main()
