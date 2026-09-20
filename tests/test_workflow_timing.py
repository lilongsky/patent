from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.analyze_workflow_timing import (
    TimingAnalysisError,
    analyze_case,
    analyze_jsonl,
    render_markdown,
)


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _native_rows() -> list[dict]:
    return [
        {
            "type": "session_meta",
            "payload": {"id": "s1", "agent_role": "specialist"},
            "timestamp": "2026-09-20T00:00:00Z",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call-1",
                "name": "search_patents",
                "arguments": '{"api_key":"must-not-appear"}',
            },
            "timestamp": "2026-09-20T00:00:01Z",
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "secret output must-not-appear",
            },
            "timestamp": "2026-09-20T00:00:03.250Z",
        },
        {
            "type": "event_msg",
            "payload": {"type": "task_complete"},
            "timestamp": "2026-09-20T00:00:04Z",
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {
                    "type": "CommandExecution",
                    "command": "placeholder command with api_key=must-not-appear",
                    "status": "completed",
                    "duration": {"secs": 0, "nanos": 25_000_000},
                },
            },
            "timestamp": "2026-09-20T00:00:31Z",
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "turn_aborted",
                "duration_ms": 31_000,
            },
            "timestamp": "2026-09-20T00:00:32Z",
        },
    ]


class WorkflowTimingTests(unittest.TestCase):
    def test_native_timing_pairs_calls_and_redacts_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            report = analyze_jsonl(_write_jsonl(tmp_path / "session.jsonl", _native_rows()))

        self.assertEqual(report["wall_ms"], 32_000.0)
        self.assertEqual(report["function_call_latencies_ms"]["search_patents"]["values_ms"], [2250.0])
        self.assertEqual(report["paired_function_call_ms"], 2250.0)
        self.assertEqual(report["command_counts"]["placeholder_or_probe"], 1)
        self.assertEqual(report["terminal_events"][0]["type"], "task_complete")
        encoded = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("must-not-appear", encoded)
        self.assertNotIn("secret output", encoded)


    def test_captured_events_support_top_level_items(self) -> None:
        rows = [
            {
                "type": "item.completed",
                "timestamp": "2026-09-20T00:00:00Z",
                "item": {
                    "type": "command_execution",
                    "command": ["true"],
                    "status": "completed",
                    "exit_code": 0,
                },
            },
            {
                "type": "item.completed",
                "timestamp": "2026-09-20T00:00:25Z",
                "item": {
                    "type": "command_execution",
                    "command": "validate_workflow_contract",
                    "status": "failed",
                    "exit_code": 1,
                },
            },
            {"type": "unknown", "timestamp": "not-a-timestamp"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            report = analyze_jsonl(_write_jsonl(Path(directory) / "events.jsonl", rows))

        self.assertEqual(report["format"], "captured_events_or_unknown")
        self.assertEqual(report["timestamped_rows"], 2)
        self.assertEqual(report["invalid_json_lines"], 0)
        self.assertEqual(report["command_counts"], {"noop_or_echo": 1, "validation": 1})
        self.assertEqual(report["command_failures"], 1)
        self.assertEqual(report["top_gaps"][0]["duration_ms"], 25_000.0)


    def test_case_aggregates_coordinator_by_label_and_preserves_overlap_note(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            coordinator = _write_jsonl(
                tmp_path / "coord.jsonl",
                [
                    {"type": "event_msg", "payload": {"type": "token_count"}, "timestamp": "2026-09-20T00:00:00Z"},
                    {"type": "event_msg", "payload": {"type": "task_complete"}, "timestamp": "2026-09-20T00:01:00Z"},
                ],
            )
            specialist = _write_jsonl(
                tmp_path / "specialist.jsonl",
                [
                    {"type": "event_msg", "payload": {"type": "task_complete"}, "timestamp": "2026-09-20T00:00:10Z"},
                    {"type": "event_msg", "payload": {"type": "task_complete"}, "timestamp": "2026-09-20T00:00:30Z"},
                ],
            )
            report = analyze_case(
                [("coord_1", coordinator), ("screen", specialist)],
                gap_threshold_ms=5_000,
                focus_intervals=[("coord_1", "screen")],
            )

        self.assertEqual(report["aggregate"]["coordinator_session_count"], 1)
        self.assertEqual(report["aggregate"]["coordinator_wall_ms_sum"], 60_000.0)
        self.assertEqual(report["aggregate"]["specialist_wall_ms_sum"], 20_000.0)
        self.assertIn("may overlap", report["aggregate"]["note"])
        self.assertEqual(report["focused_intervals"][0]["duration_ms"], -50_000.0)
        self.assertEqual(report["focused_intervals"][0]["status"], "overlap")
        self.assertIn("not an inferred root cause", render_markdown(report))

    def test_case_summarizes_paired_wait_agent_calls(self) -> None:
        rows = [
            {
                "type": "response_item",
                "payload": {"type": "function_call", "call_id": "wait-1", "name": "wait_agent"},
                "timestamp": "2026-09-20T00:00:00Z",
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "wait-1", "output": "opaque"},
                "timestamp": "2026-09-20T00:00:03Z",
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = _write_jsonl(Path(directory) / "coord.jsonl", rows)
            report = analyze_case([("coord", path)])

        self.assertEqual(report["aggregate"]["wait_agent_call_count"], 1)
        self.assertEqual(report["aggregate"]["wait_agent_latency_ms_sum"], 3_000.0)


    def test_missing_input_is_reported_as_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TimingAnalysisError):
                analyze_jsonl(Path(directory) / "missing.jsonl")
