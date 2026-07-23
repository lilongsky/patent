import importlib.util
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "report_json_to_md.py"
SPEC = importlib.util.spec_from_file_location("report_json_to_md", SCRIPT)
CONVERTER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(CONVERTER)


class FailedPaperRenderingTest(unittest.TestCase):
    def test_failed_paper_is_rendered_in_main_report(self):
        data = {
            "publication_number": "{publication_number}",
            "patent_title": "测试专利",
            "failed_paper_fulltexts": [{
                "external_doc_id": "paper_001",
                "doc_id": "NPL:paper_001",
                "title": "Unavailable Paper",
                "doi": "{doi}",
                "source_round_id": "paper_round_001",
                "status": "failed",
                "error_code": "anna_identity_mismatch",
                "failure_reason": "返回文件与目标论文不匹配",
                "identity_check_status": "failed",
                "affected_feature_ids": ["F2", "F4"],
                "manual_fulltext_status": "user_declined",
                "h_result_file": "attempts/pscreen_001/attempt_001/result.json",
                "f_result_file": "attempts/fetch_paper_001/attempt_001/result.json",
            }],
        }

        markdown = "\n".join(CONVERTER.render_law_report(data))

        self.assertIn("### 4.3 论文全文获取失败清单", markdown)
        self.assertIn("Unavailable Paper", markdown)
        self.assertIn("{doi}", markdown)
        self.assertIn("anna_identity_mismatch: 返回文件与目标论文不匹配", markdown)
        self.assertIn("F2、F4", markdown)
        self.assertIn("user_declined", markdown)

    def test_empty_failed_paper_list_is_explicit(self):
        markdown = "\n".join(CONVERTER.render_law_report({"failed_paper_fulltexts": []}))

        self.assertIn("### 4.3 论文全文获取失败清单\n\n无。", markdown)

    def test_invalid_failed_paper_list_is_reported(self):
        markdown = "\n".join(CONVERTER.render_law_report({"failed_paper_fulltexts": {}}))

        self.assertIn("`failed_paper_fulltexts` 格式无效。", markdown)


if __name__ == "__main__":
    unittest.main()
