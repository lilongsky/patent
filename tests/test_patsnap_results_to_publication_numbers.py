import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "scripts" / "patsnap_results_to_publication_numbers.py"
SPEC = importlib.util.spec_from_file_location("patsnap_handoff", SCRIPT)
HANDOFF = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(HANDOFF)


def write_evidence(path, results, *, call_role="materialize"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "provider": "patsnap",
        "tool": "search_patents",
        "call_role": call_role,
        "response": {
            "http_status": 200,
            "body": json.dumps({"status": True, "error_code": 0, "data": {"results": results}}),
        },
    }) + "\n", encoding="utf-8")


class PublicationNumberHandoffTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.attempt = self.root / "attempts" / "round_001" / "attempt_001"
        self.attempt.mkdir(parents=True)

    def tearDown(self):
        self.tempdir.cleanup()

    def call(self, name, language, query_id, results):
        path = self.attempt / "evidence" / name
        write_evidence(path, results)
        return {
            "language": language,
            "query_id": query_id,
            "evidence_file": str(path.relative_to(self.root)),
        }

    def test_chinese_primary_and_english_supplemental_keep_p002_order(self):
        calls = [
            self.call("zh.json", "zh", "q_zh", [
                {"patent_id": "ID-1", "pn": "CN 1 A1"},
                {"pn": "CN-2-A1"},
            ]),
            self.call("en.json", "en", "q_en", [
                {"pn": "CN.1.A1"},
                {"pn": "CN3A1"},
            ]),
        ]
        output = self.attempt / "publication_number_handoff.json"
        handoff = HANDOFF.convert(self.root, self.attempt, calls, output)
        self.assertEqual([item["candidate_key"] for item in handoff["candidates"]], [
            "pn:cn1a1", "pn:cn2a1", "pn:cn3a1",
        ])
        self.assertEqual(handoff["candidates"][0]["primary_provenance"]["language"], "zh")
        self.assertEqual(handoff["candidates"][0]["supplemental_provenance"][0]["language"], "en")
        self.assertEqual(
            [item["publication_number"] for item in handoff["candidates"]],
            ["CN1A1", "CN2A1", "CN3A1"],
        )

    def test_alias_conflicts_are_rejected(self):
        calls = [self.call("zh.json", "zh", "q_zh", [{"patent_id": "ID-1", "pn": "CN1A1"}])]
        evidence = self.root / calls[0]["evidence_file"]
        evidence.write_text(json.dumps({
            "provider": "patsnap",
            "tool": "search_patents",
            "call_role": "materialize",
            "response": {"http_status": 200, "body": json.dumps({
                "status": True,
                "error_code": 0,
                "data": {"results": [{"patent_id": "ID-1", "pn": "CN1A1", "patent_number": "CN2A1"}]},
            })},
        }) + "\n", encoding="utf-8")
        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.convert(self.root, self.attempt, calls, self.attempt / "handoff.json")

    def test_jpwo_republication_aliases_normalize_to_wo_a1(self):
        self.assertEqual(HANDOFF.normalize_publication_number("JPWO20211234A1"), "WO20211234A1")
        self.assertEqual(HANDOFF.normalize_publication_number("JPWO2021161386A1"), "WO2021161386A1")
        for value in ("JPWO2021161386A2", "JPWO2021161386B1", "JPWO202116138A1", "JPWO20211613860A1"):
            with self.subTest(value=value), self.assertRaises(HANDOFF.ConversionError):
                HANDOFF.normalize_publication_number(value)

    def test_jpwo_and_exact_wo_aliases_with_different_ids_merge_by_publication(self):
        occurrences = [
            {
                "item": {"patent_id": "jp-id", "pn": "JPWO2021161386A1"},
                "language": "en", "query_id": "q_jp", "evidence_file": "evidence/jp.json", "result_index": 0,
            },
            {
                "item": {"patent_id": "wo-id", "pn": "WO2021161386A1"},
                "language": "en", "query_id": "q_wo", "evidence_file": "evidence/wo.json", "result_index": 1,
            },
        ]
        handoff = HANDOFF.expected_candidates(occurrences)
        self.assertEqual(len(handoff), 1)
        self.assertEqual(handoff[0]["candidate_key"], "pn:wo2021161386a1")
        self.assertEqual(handoff[0]["publication_number"], "WO2021161386A1")
        self.assertEqual(
            [handoff[0]["primary_provenance"], *handoff[0]["supplemental_provenance"]],
            [
                {"language": "en", "query_id": "q_jp", "evidence_file": "evidence/jp.json", "result_index": 0},
                {"language": "en", "query_id": "q_wo", "evidence_file": "evidence/wo.json", "result_index": 1},
            ],
        )

    def test_jpwo_alias_does_not_mask_multiple_exact_wo_ids(self):
        def occurrence(patent_id, pn, index):
            return {
                "item": {"patent_id": patent_id, "pn": pn},
                "language": "en", "query_id": f"q_{index}", "evidence_file": f"evidence/{index}.json", "result_index": index,
            }

        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.expected_candidates([
                occurrence("jp-id", "JPWO2021161386A1", 0),
                occurrence("wo-id-1", "WO2021161386A1", 1),
                occurrence("wo-id-2", "WO2021161386A1", 2),
            ])

    def test_probe_and_existing_output_are_rejected_without_overwrite(self):
        calls = [self.call("probe.json", "zh", "q_zh", [{"pn": "CN1A1"}])]
        probe = self.root / calls[0]["evidence_file"]
        value = json.loads(probe.read_text(encoding="utf-8"))
        value["call_role"] = "probe"
        probe.write_text(json.dumps(value) + "\n", encoding="utf-8")
        output = self.attempt / "handoff.json"
        output.write_text("keep\n", encoding="utf-8")
        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.convert(self.root, self.attempt, calls, output)
        self.assertEqual(output.read_text(encoding="utf-8"), "keep\n")

    def test_path_escape_and_symlinked_output_parent_fail_closed(self):
        calls = [self.call("zh.json", "zh", "q_zh", [{"pn": "CN1A1"}])]
        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.convert(self.root, self.attempt, calls, self.root / "outside.json")
        outside = self.root / "outside"
        outside.mkdir()
        link = self.attempt / "link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.convert(self.root, self.attempt, calls, link / "handoff.json")

    def test_parent_swap_between_safe_check_and_write_fails_closed(self):
        calls = [self.call("zh.json", "zh", "q_zh", [{"pn": "CN1A1"}])]
        moved = self.root / "attempt-moved"
        outside = self.root / "outside"
        outside.mkdir()
        output = self.attempt / "handoff.json"
        real_write = HANDOFF._write_new

        def swap_parent(path, payload, **kwargs):
            self.attempt.rename(moved)
            self.attempt.symlink_to(outside, target_is_directory=True)
            return real_write(path, payload, **kwargs)

        try:
            with patch.object(HANDOFF, "_write_new", side_effect=swap_parent):
                with self.assertRaises(HANDOFF.ConversionError):
                    HANDOFF.convert(self.root, self.attempt, calls, output)
            self.assertFalse((outside / output.name).exists())
        finally:
            if self.attempt.is_symlink():
                self.attempt.unlink()
            if moved.exists():
                moved.rename(self.attempt)

    def test_final_identity_mismatch_after_write_fails_and_preserves_competitor(self):
        output = self.attempt / "handoff.json"
        real_verify = HANDOFF._verify_directory
        verify_calls = [0]

        def replace_after_write(path, parent_fd):
            verify_calls[0] += 1
            result = real_verify(path, parent_fd)
            if verify_calls[0] == 2:
                output.unlink()
                output.write_text("competitor\n", encoding="utf-8")
            return result

        with patch.object(HANDOFF, "_verify_directory", side_effect=replace_after_write):
            with self.assertRaises(HANDOFF.ConversionError):
                HANDOFF._write_new(output, b"ours\n")
        self.assertEqual(output.read_text(encoding="utf-8"), "competitor\n")

    def test_ancestor_swap_with_prebuilt_outside_child_fails_closed(self):
        workspace_parent = self.root / "workspace-parent"
        workspace = workspace_parent / "task"
        workspace_parent.mkdir()
        workspace.mkdir()
        attempt = workspace / "attempt"
        attempt.mkdir()
        evidence = attempt / "evidence" / "zh.json"
        write_evidence(evidence, [{"pn": "CN1A1"}])
        outside = self.root / "outside"
        (outside / "task" / "attempt").mkdir(parents=True)
        moved = self.root / "workspace-parent-moved"
        output = attempt / "handoff.json"
        calls = [{"language": "zh", "query_id": "q_zh", "evidence_file": str(evidence.relative_to(workspace))}]
        real_open_directory = HANDOFF._open_directory
        canonical_workspace = HANDOFF._canonical_root_path(workspace)

        def swap_ancestor(path):
            if Path(path) == canonical_workspace:
                workspace_parent.rename(moved)
                workspace_parent.symlink_to(outside, target_is_directory=True)
            return real_open_directory(path)

        try:
            with patch.object(HANDOFF, "_open_directory", side_effect=swap_ancestor):
                with self.assertRaises(HANDOFF.ConversionError):
                    HANDOFF.convert(workspace, attempt, calls, output)
            self.assertFalse((outside / "task" / "attempt" / output.name).exists())
        finally:
            if workspace_parent.is_symlink():
                workspace_parent.unlink()
            if moved.exists():
                moved.rename(workspace_parent)

    def test_exact_publication_number_dedup_uses_primary_identity(self):
        occurrence_pn_only = {
            "item": {"pn": "CN 1 A1"},
            "language": "zh",
            "query_id": "q_1",
            "evidence_file": "attempts/round_001/attempt_001/evidence/a.json",
            "result_index": 0,
        }
        occurrence_with_id = {
            "item": {"patent_id": "ID-1", "pn": "CN-1-A1"},
            "language": "en",
            "query_id": "q_2",
            "evidence_file": "attempts/round_001/attempt_001/evidence/b.json",
            "result_index": 0,
        }
        first = HANDOFF.expected_candidates([occurrence_pn_only, occurrence_with_id])
        second = HANDOFF.expected_candidates([occurrence_with_id, occurrence_pn_only])
        self.assertEqual(first, second)
        self.assertEqual(first[0]["candidate_key"], "pn:cn1a1")
        self.assertEqual(first[0]["primary_provenance"]["language"], "zh")

    def test_alias_conflicts_remain_fail_closed(self):
        def occurrence(item, index):
            return {
                "item": item,
                "language": "zh",
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.expected_candidates([occurrence({"pn": "CN1A1", "patent_number": "CN2A1"}, 1)])
        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.expected_candidates([occurrence({"pn": "CN1"}, 1)])

    def test_b_then_a_keeps_a_and_root_order(self):
        def occurrence(pn, patent_id, language, index):
            return {
                "item": {"patent_id": patent_id, "pn": pn},
                "language": language,
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        handoff = HANDOFF.expected_candidates([
            occurrence("CN101605048B", "b-id", "zh", 0),
            occurrence("CN200000001A", "other-id", "zh", 1),
            occurrence("CN101605048A", "a-id", "en", 2),
        ])
        self.assertEqual([item["publication_number"] for item in handoff], ["CN101605048A", "CN200000001A"])
        self.assertEqual(handoff[0]["primary_provenance"]["query_id"], "q_2")
        self.assertEqual(handoff[0]["supplemental_provenance"], [])

    def test_b_only_is_retained_without_synthesizing_a(self):
        occurrence = {
            "item": {"patent_id": "b-id", "pn": "CN101605048B"},
            "language": "zh",
            "query_id": "q_zh",
            "evidence_file": "attempts/round_001/attempt_001/evidence/b.json",
            "result_index": 0,
        }
        handoff = HANDOFF.expected_candidates([occurrence])
        self.assertEqual([item["publication_number"] for item in handoff], ["CN101605048B"])

    def test_same_publication_with_different_patent_ids_is_rejected(self):
        def occurrence(patent_id, language, index):
            return {
                "item": {"patent_id": patent_id, "pn": "CN101605048A"},
                "language": language,
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        with self.assertRaises(HANDOFF.ConversionError):
            HANDOFF.expected_candidates([occurrence("a-id-1", "zh", 0), occurrence("a-id-2", "en", 1)])

    def test_same_patent_id_a_kinds_collapse_to_first_a_and_keep_all_provenance(self):
        def occurrence(pn, index):
            return {
                "item": {"patent_id": "same-id", "pn": pn},
                "language": "zh",
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        handoff = HANDOFF.expected_candidates([
            occurrence("CN101605048B", 0),
            occurrence("CN101605048A2", 1),
            occurrence("CN101605048A1", 2),
        ])
        self.assertEqual([item["publication_number"] for item in handoff], ["CN101605048A2"])
        self.assertEqual(handoff[0]["candidate_key"], "patent_id:same-id")
        self.assertEqual(handoff[0]["primary_provenance"]["query_id"], "q_1")
        self.assertEqual([ref["query_id"] for ref in handoff[0]["supplemental_provenance"]], ["q_0", "q_2"])

    def test_same_patent_id_b_only_keeps_first_real_publication(self):
        def occurrence(pn, index):
            return {
                "item": {"patent_id": "same-id", "pn": pn},
                "language": "zh",
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        handoff = HANDOFF.expected_candidates([occurrence("CN101605048B1", 0), occurrence("CN101605048B2", 1)])
        self.assertEqual([item["publication_number"] for item in handoff], ["CN101605048B1"])
        self.assertEqual([ref["query_id"] for ref in handoff[0]["supplemental_provenance"]], ["q_1"])

    def test_same_patent_id_across_roots_is_still_one_candidate(self):
        def occurrence(pn, index):
            return {
                "item": {"patent_id": "same-id", "pn": pn},
                "language": "zh",
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        handoff = HANDOFF.expected_candidates([occurrence("CN101605048B", 0), occurrence("US200000001A", 1)])
        self.assertEqual([item["publication_number"] for item in handoff], ["US200000001A"])

    def test_multiple_a_kinds_are_all_retained_and_b_is_omitted(self):
        def occurrence(pn, index):
            return {
                "item": {"patent_id": f"id-{index}", "pn": pn},
                "language": "zh",
                "query_id": f"q_{index}",
                "evidence_file": f"attempts/round_001/attempt_001/evidence/{index}.json",
                "result_index": 0,
            }

        handoff = HANDOFF.expected_candidates([
            occurrence("CN101605048B", 0),
            occurrence("CN101605048A1", 1),
            occurrence("CN101605048A2", 2),
        ])
        self.assertEqual([item["publication_number"] for item in handoff], ["CN101605048A1", "CN101605048A2"])
        self.assertEqual([item["candidate_key"] for item in handoff], ["patent_id:id-1", "patent_id:id-2"])

    def test_convert_uses_canonical_call_order_not_query_or_file_sorting(self):
        first_attempt = self.attempt
        second_attempt = self.root / "attempts" / "round_002" / "attempt_001"
        second_attempt.mkdir(parents=True)

        def make_call(attempt, name, language, query_id, pn):
            path = attempt / "evidence" / name
            write_evidence(path, [{"pn": pn}])
            return {
                "language": language,
                "query_id": query_id,
                "evidence_file": str(path.relative_to(self.root)),
            }

        first_en = make_call(first_attempt, "0-en.json", "en", "aa-en", "CN1A1")
        first_zh_second = make_call(first_attempt, "a-zh.json", "zh", "aa-zh", "CN3A1")
        first_zh_first = make_call(first_attempt, "z-zh.json", "zh", "zz-zh", "CN2A1")
        first_calls = [first_zh_first, first_zh_second, first_en]

        # Create the second fixture in the opposite filesystem order.  The
        # caller-provided canonical list remains the only ordering authority.
        second_zh_first = make_call(second_attempt, "z-zh.json", "zh", "zz-zh", "CN2A1")
        second_en = make_call(second_attempt, "0-en.json", "en", "aa-en", "CN1A1")
        second_zh_second = make_call(second_attempt, "a-zh.json", "zh", "aa-zh", "CN3A1")
        second_calls = [
            second_zh_first,
            second_zh_second,
            second_en,
        ]
        with patch("socket.socket", side_effect=AssertionError("network access")):
            first = HANDOFF.convert(self.root, first_attempt, first_calls, first_attempt / "handoff.json")
            second = HANDOFF.convert(self.root, second_attempt, second_calls, second_attempt / "handoff.json")
            with self.assertRaises(HANDOFF.ConversionError):
                HANDOFF.convert(self.root, second_attempt, [second_en, second_zh_first], second_attempt / "bad.json")
        def canonical(value):
            return [
                {
                    "candidate_key": item["candidate_key"],
                    "publication_number": item["publication_number"],
                    "primary_language": item["primary_provenance"]["language"],
                    "supplemental_languages": [ref["language"] for ref in item["supplemental_provenance"]],
                }
                for item in value["candidates"]
            ]
        self.assertEqual(canonical(first), canonical(second))
        self.assertEqual([item["publication_number"] for item in first["candidates"]], ["CN2A1", "CN3A1", "CN1A1"])


if __name__ == "__main__":
    unittest.main()
