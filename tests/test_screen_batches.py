from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BATCH = load_module("prepare_screen_batch_test", ROOT / "scripts/prepare_screen_batch.py")
VALIDATOR = load_module("screen_batch_validator_test", ROOT / "scripts/validate_workflow_contract.py")


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class ScreenBatchFixture:
    def __init__(self, count: int):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.count = count
        self.round_id = "round_001"
        self.search_key = "search:round_001"
        self.search_attempt_id = "attempt_search"
        self.screen_keys = [f"screen:round_001:{index}" for index in range((count + 79) // 80)]
        self.search_dir = self.root / "attempts/search_round_001/attempt_search"
        self.search_rel = str((self.search_dir / "result.json").relative_to(self.root))
        self.raw_rel = str((self.search_dir / "evidence/results.json").relative_to(self.root))
        ids = [f"EP{index:04d}A1" for index in range(count)]
        raw = {
            "results": [
                {"id": candidate_id, "title": f"Title {candidate_id}", "abstract": f"Abstract {candidate_id}", "rank": index + 1}
                for index, candidate_id in enumerate(ids)
            ]
        }
        write_json(self.root / self.raw_rel, raw)
        search = {
            "retrieval_contract_version": 4,
            "task_key": self.search_key,
            "attempt_id": self.search_attempt_id,
            "round_id": self.round_id,
            "search_goal": "gap_search",
            "orderedPN": ids,
            "search_queries": {"epo": [{"accepted": True, "query_id": "q1", "evidence_file": self.raw_rel}]},
            "query_diagnostics": {},
        }
        write_json(self.root / self.search_rel, search)
        tasks = {
            self.search_key: {
                "agent": "search",
                "selected_attempt": self.search_attempt_id,
                "attempts": [{
                    "attempt_id": self.search_attempt_id,
                    "attempt_dir": str(self.search_dir.relative_to(self.root)),
                    "output_file": self.search_rel,
                    "artifact_files": [self.raw_rel],
                    "status": "completed",
                }],
            }
        }
        for index, key in enumerate(self.screen_keys):
            screen_dir = self.root / f"attempts/{key.replace(':', '_')}/attempt_001"
            screen_rel = str((screen_dir / "result.json").relative_to(self.root))
            tasks[key] = {
                "agent": "screen",
                "selected_attempt": None,
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "attempt_dir": str(screen_dir.relative_to(self.root)),
                    "output_file": screen_rel,
                    "input_files": [],
                    "status": "running",
                }],
            }
        self.state = {
            "contract_version": 5,
            "prior_art_cutoff_date": "20240101",
            "rounds": {
                self.round_id: {
                    "source": "patent",
                    "search_goal": "gap_search",
                    "retrieval_contract_version": 4,
                    "gap_route_id": "gap_route_001",
                    "epo_candidate_policy": BATCH.POLICY,
                    "search_task_key": self.search_key,
                    "screen_task_keys": self.screen_keys,
                    "status": "running",
                }
            },
            "tasks": tasks,
            "current_patent_gap_round_id": self.round_id,
        }
        write_json(self.root / "workflow_state.json", self.state)

    def close(self):
        self.temp.cleanup()


class ScreenBatchTests(unittest.TestCase):
    def test_plan_and_materialize_all_supported_sizes(self):
        for count, expected in ((80, [80]), (81, [80, 1]), (130, [80, 50]), (160, [80, 80]), (241, [80, 80, 80, 1]), (320, [80, 80, 80, 80])):
            fixture = ScreenBatchFixture(count)
            try:
                state_bytes = (fixture.root / "workflow_state.json").read_bytes()
                plan = BATCH.prepare(fixture.root, "", "", plan=True)
                self.assertEqual(plan["candidate_count"], count)
                self.assertEqual(plan["batch_sizes"], expected)
                generated = []
                for index, key in enumerate(fixture.screen_keys):
                    attempt = fixture.state["tasks"][key]["attempts"][0]
                    self.assertFalse((fixture.root / attempt["attempt_dir"]).exists())
                    attempt["input_files"] = [str((fixture.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(fixture.root))]
                    output = BATCH.prepare(fixture.root, key, "attempt_001")
                    generated.append(json.loads((fixture.root / output["candidate_input_file"]).read_text(encoding="utf-8")))
                self.assertEqual([item["candidate_count"] for item in generated], expected)
                ids = [candidate["candidate_key"] for batch in generated for candidate in batch["candidates"]]
                self.assertEqual(len(ids), count)
                self.assertEqual(len(ids), len(set(ids)))
                self.assertEqual((fixture.root / "workflow_state.json").read_bytes(), state_bytes)
            finally:
                fixture.close()

    def test_materialization_is_idempotent_and_rejects_different_content(self):
        fixture = ScreenBatchFixture(80)
        try:
            key = fixture.screen_keys[0]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            input_rel = str((fixture.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(fixture.root))
            attempt["input_files"] = [input_rel]
            write_json(fixture.root / "workflow_state.json", fixture.state)
            first = BATCH.prepare(fixture.root, key, "attempt_001")
            candidate_path = fixture.root / first["candidate_input_file"]
            before_bytes = candidate_path.read_bytes()
            before_mtime = candidate_path.stat().st_mtime_ns

            second = BATCH.prepare(fixture.root, key, "attempt_001")
            self.assertEqual(second, first)
            self.assertEqual(candidate_path.read_bytes(), before_bytes)
            self.assertEqual(candidate_path.stat().st_mtime_ns, before_mtime)

            # Once selected/terminal, the exact same materialization remains
            # idempotent and keeps its original bytes and mtime.
            attempt["status"] = "completed"
            fixture.state["tasks"][key]["selected_attempt"] = "attempt_001"
            fixture.state["tasks"][key]["status"] = "completed"
            write_json(fixture.root / "workflow_state.json", fixture.state)
            terminal_repeat = BATCH.prepare(fixture.root, key, "attempt_001")
            self.assertEqual(terminal_repeat, first)
            self.assertEqual(candidate_path.read_bytes(), before_bytes)
            self.assertEqual(candidate_path.stat().st_mtime_ns, before_mtime)

            changed = json.loads(before_bytes)
            changed["candidates"][0]["abstract"] = "different content"
            candidate_path.write_text(json.dumps(changed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(BATCH.BatchError, "different content"):
                BATCH.prepare(fixture.root, key, "attempt_001")

            candidate_path.unlink()
            with self.assertRaisesRegex(BATCH.BatchError, "terminal/selected"):
                BATCH.prepare(fixture.root, key, "attempt_001")
        finally:
            fixture.close()

    def test_plan_rejects_truncated_ordered_pn_and_uses_raw_union_when_absent(self):
        fixture = ScreenBatchFixture(82)
        try:
            search_path = fixture.root / fixture.search_rel
            search = json.loads(search_path.read_text(encoding="utf-8"))
            ids = [f"EP{index:04d}A1" for index in range(82)]
            plan = BATCH.prepare(fixture.root, "", "", plan=True)
            self.assertEqual(plan["candidate_count"], 82)
            self.assertEqual(plan["batch_sizes"], [80, 2])

            search["orderedPN"] = ids[:-1]
            write_json(search_path, search)
            with self.assertRaisesRegex(BATCH.BatchError, "orderedPN must exactly match"):
                BATCH.prepare(fixture.root, "", "", plan=True)
        finally:
            fixture.close()

    def test_ordered_pn_metadata_cannot_override_authoritative_raw_candidate(self):
        fixture = ScreenBatchFixture(80)
        try:
            search_path = fixture.root / fixture.search_rel
            search = json.loads(search_path.read_text(encoding="utf-8"))
            raw = json.loads((fixture.root / fixture.raw_rel).read_text(encoding="utf-8"))
            search["orderedPN"] = [
                {
                    "id": item["id"],
                    "title": "spoofed title",
                    "abstract": "spoofed abstract",
                    "query_id": "spoofed-query",
                    "evidence_file": "spoofed-evidence.json",
                }
                for item in raw["results"]
            ]
            write_json(search_path, search)

            key = fixture.screen_keys[0]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            input_rel = str((fixture.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(fixture.root))
            attempt["input_files"] = [input_rel]
            output = BATCH.prepare(fixture.root, key, "attempt_001")
            payload = json.loads((fixture.root / output["candidate_input_file"]).read_text(encoding="utf-8"))
            self.assertEqual(payload["candidates"][0]["title"], raw["results"][0]["title"])
            self.assertEqual(payload["candidates"][0]["abstract"], raw["results"][0]["abstract"])
            self.assertEqual(payload["candidates"][0]["query_id"], "q1")
            self.assertEqual(payload["candidates"][0]["evidence_file"], fixture.raw_rel)
        finally:
            fixture.close()

    def test_invalid_batch_registration_does_not_create_attempt_directory(self):
        fixture = ScreenBatchFixture(81)
        try:
            key = fixture.screen_keys[0]
            attempt_dir = fixture.root / fixture.state["tasks"][key]["attempts"][0]["attempt_dir"]
            with self.assertRaisesRegex(BATCH.BatchError, "not registered"):
                BATCH.prepare(fixture.root, key, "unregistered_attempt")
            fixture.state["rounds"][fixture.round_id]["screen_task_keys"] = [key]
            write_json(fixture.root / "workflow_state.json", fixture.state)
            with self.assertRaisesRegex(BATCH.BatchError, "Search requires 2"):
                BATCH.prepare(fixture.root, key, "attempt_001")
            self.assertFalse(attempt_dir.exists())
        finally:
            fixture.close()

    def test_attempt_directory_must_be_task_relative(self):
        fixture = ScreenBatchFixture(80)
        try:
            key = fixture.screen_keys[0]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            registered_dir = fixture.root / attempt["attempt_dir"]
            for invalid in (str(registered_dir), "../outside_screen", "."):
                with self.subTest(path=invalid):
                    attempt["attempt_dir"] = invalid
                    write_json(fixture.root / "workflow_state.json", fixture.state)
                    with self.assertRaises(BATCH.BatchError):
                        BATCH.prepare(fixture.root, key, "attempt_001")
            self.assertFalse(registered_dir.exists())
        finally:
            fixture.close()

    def test_plan_rejects_more_than_320(self):
        fixture = ScreenBatchFixture(321)
        try:
            with self.assertRaises(BATCH.BatchError):
                BATCH.prepare(fixture.root, "", "", plan=True)
        finally:
            fixture.close()

    def test_materialized_candidates_preserve_raw_publication_date(self):
        fixture = ScreenBatchFixture(80)
        try:
            raw_path = fixture.root / fixture.raw_rel
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            raw["results"][0].update(
                publication_date="20210813",
                publication_date_unavailable=False,
                status="found",
            )
            write_json(raw_path, raw)

            key = fixture.screen_keys[0]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            input_rel = str((fixture.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(fixture.root))
            attempt["input_files"] = [input_rel]
            output = BATCH.prepare(fixture.root, key, "attempt_001")
            payload = json.loads((fixture.root / output["candidate_input_file"]).read_text(encoding="utf-8"))

            self.assertEqual(payload["candidates"][0]["publication_date"], "20210813")
            self.assertFalse(payload["candidates"][0]["publication_date_unavailable"])
            self.assertEqual(payload["candidates"][0]["status"], "found")
        finally:
            fixture.close()

    def test_handoff_inputs_include_selected_search_and_keep_registered_inputs(self):
        fixture = ScreenBatchFixture(81)
        try:
            key = fixture.screen_keys[1]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            attempt["input_files"] = ["task_info.json", "attempts/feature/result.json", fixture.search_rel]
            state_path = fixture.root / "workflow_state.json"
            write_json(state_path, fixture.state)
            before = state_path.read_bytes()

            handoff = BATCH.prepare(fixture.root, key, "attempt_001")

            self.assertEqual(handoff["search_result_file"], fixture.search_rel)
            self.assertEqual(handoff["input_files"], [
                "task_info.json", "attempts/feature/result.json", fixture.search_rel,
                handoff["candidate_input_file"],
            ])
            self.assertEqual(handoff["candidate_count"], 1)
            self.assertEqual(state_path.read_bytes(), before)
        finally:
            fixture.close()

    def test_plan_round_id_selects_current_round_when_history_exists(self):
        fixture = ScreenBatchFixture(81)
        try:
            old_round = dict(fixture.state["rounds"][fixture.round_id])
            old_round["search_task_key"] = fixture.search_key
            fixture.state["rounds"]["round_000"] = old_round
            write_json(fixture.root / "workflow_state.json", fixture.state)
            with self.assertRaises(BATCH.BatchError):
                BATCH.prepare(fixture.root, "", "", plan=True)
            plan = BATCH.prepare(fixture.root, "", "", plan=True, round_id=fixture.round_id)
            self.assertEqual(plan["batch_sizes"], [80, 1])
        finally:
            fixture.close()

    def test_batch_input_rejects_cross_batch_or_duplicate_slice(self):
        fixture = ScreenBatchFixture(130)
        try:
            key = fixture.screen_keys[1]
            attempt = fixture.state["tasks"][key]["attempts"][0]
            input_rel = str((fixture.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(fixture.root))
            attempt["input_files"] = [input_rel]
            BATCH.prepare(fixture.root, key, "attempt_001")
            candidate_path = fixture.root / input_rel
            candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
            candidate["candidate_rankings"][0]["candidate_key"] = "EP0000A1"
            candidate_path.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
            errors: list[str] = []
            ordered = [f"EP{index:04d}A1" for index in range(130)]
            batch_index = VALIDATOR._m4_validate_screen_batch_input(
                fixture.root,
                candidate_path,
                fixture.state,
                attempt,
                fixture.state["rounds"][fixture.round_id],
                fixture.round_id,
                key,
                expected_ids=ordered,
                attempt_dir=fixture.root / attempt["attempt_dir"],
                errors=errors,
            )
            self.assertEqual(batch_index, 1)
            self.assertTrue(errors)
            self.assertTrue(any("fixed Search slice" in error for error in errors), errors)
        finally:
            fixture.close()

    def test_current_gap_pointer_requires_every_screen_batch_selected(self):
        fixture = ScreenBatchFixture(241)
        try:
            state = fixture.state
            for key in fixture.screen_keys:
                task = state["tasks"][key]
                attempt = task["attempts"][0]
                output_rel = attempt["output_file"]
                write_json(fixture.root / output_rel, {
                    "retrieval_contract_version": 4,
                    "task_key": key,
                    "attempt_id": attempt["attempt_id"],
                    "round_id": fixture.round_id,
                    "search_goal": "gap_search",
                })
                attempt["status"] = "completed"
                task["selected_attempt"] = attempt["attempt_id"]
            errors: list[str] = []
            self.assertEqual(VALIDATOR._m4_current_gap_pointer(fixture.root, state, fixture.root / "workflow_state.json", True, errors)[0], fixture.round_id)
            self.assertEqual(errors, [])
            state["tasks"][fixture.screen_keys[-1]]["selected_attempt"] = None
            errors = []
            VALIDATOR._m4_current_gap_pointer(fixture.root, state, fixture.root / "workflow_state.json", True, errors)
            self.assertTrue(errors)
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
