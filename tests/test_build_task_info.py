import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_task_info.py"
SPEC = importlib.util.spec_from_file_location("build_task_info", SCRIPT)
BUILDER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(BUILDER)


class BuildTaskInfoTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)

    def tearDown(self):
        self.tempdir.cleanup()

    def make_target(self, text):
        attempt = self.root / "attempts" / "fetch_target" / "attempt_001"
        attempt.mkdir(parents=True)
        fulltext = attempt / "fulltext.md"
        fulltext.write_text(text, encoding="utf-8")
        result = {
            "task_key": "fetch:target",
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "mode": "target_patent",
            "status": "success",
            "file_path": "attempts/fetch_target/attempt_001/fulltext.md",
            "char_count": len(text),
            "doc_id": "CN123A",
            "patent_title": "Test patent",
            "filing_date": "20220102",
            "publication_date": "20230102",
            "priority_dates": ["20220101"],
            "claims_count": 3 if "技术领域" in text else 2,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 3 if "技术领域" in text else 2,
                "claim_numbers": list(range(1, 4 if "技术领域" in text else 3)),
                "section_boundary": "heading" if "技术领域" in text else "eof",
            },
        }
        (attempt / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (self.root / "workflow_state.json").write_text(json.dumps({
            "revision": 0,
            "target_patent": {
                "selected_f_attempt": "attempt_001",
                "selected_result_file": "attempts/fetch_target/attempt_001/result.json",
                "selected_fulltext_file": "attempts/fetch_target/attempt_001/fulltext.md",
            }
        }), encoding="utf-8")

    def test_builds_and_writes_claims_from_ocr_fulltext(self):
        self.make_target("""## (57) 摘要
这是摘要中的说明书解释。

1. 一种信息隐藏方法，其特征在于包括：步骤3、隐写编码分析；步骤4、编码优化。

2. 根据权利要求1所述的方法，其特征在于：Y = {S1, S2}。

3. 根据权利要求2所述的方法，其特征在于：执行第三步骤。

## 技术领域
说明书称编码优化通过同义词替换填补缺失编码状态。
""")
        payload = BUILDER.build_task_info(self.root)
        BUILDER.write_task_info(self.root, payload)

        saved = json.loads((self.root / "task_info.json").read_text(encoding="utf-8"))
        self.assertEqual([claim["depends_on"] for claim in saved["claims"]], [[], [1], [2]])
        self.assertEqual(saved["claims"][0]["text"], "一种信息隐藏方法，其特征在于包括：步骤3、隐写编码分析；步骤4、编码优化。")
        self.assertNotIn("同义词替换", json.dumps(saved["claims"], ensure_ascii=False))
        self.assertEqual(saved["target_fetch"]["task_key"], "fetch:target")
        self.assertEqual(saved["claims_source"]["claim_count"], 3)
        state = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["prior_art_cutoff_date"], "20220101")
        self.assertEqual(BUILDER.validate_task_info(saved), [])

    def test_accepts_canonical_bold_english_claims(self):
        self.make_target("""# Test patent

## Abstract
Short abstract.

## Description
Description text.

## Claims
**Claim 1:** A method comprising encoding a sentence.

**Claim 2:** The method of claim 1, wherein values 7 and 9 are measured.
""")
        claims = BUILDER.build_task_info(self.root)["claims"]

        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[1]["depends_on"], [1])
        self.assertEqual(claims[1]["type"], "dependent")

    def test_uses_declared_claim_count_before_numbered_description_text(self):
        self.make_target("""1. 一种信息处理系统，包括处理器。
2. 根据权利要求1所述的系统，其中所述处理器执行提取。
说明书段落 110)，用于说明页面取向。
""")

        claims = BUILDER.build_task_info(self.root)["claims"]

        self.assertEqual([claim["claim_number"] for claim in claims], [1, 2])

    def test_refuses_even_formatting_only_overwrite_after_downstream_started(self):
        self.make_target("## Claims\n1. 一种方法包括：步骤一。\n2. 根据权利要求1所述的方法。\n")
        payload = BUILDER.build_task_info(self.root)
        BUILDER.write_task_info(self.root, payload)
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"] = {"feature": {"agent": "feature", "attempts": [{"attempt_id": "attempt_001"}]}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        (self.root / "task_info.json").write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
            BUILDER.build_task_info(self.root)


if __name__ == "__main__":
    unittest.main()
