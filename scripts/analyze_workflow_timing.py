#!/usr/bin/env python3
"""Analyze recorded Codex workflow timelines without running the workflow.

The input is one or more native Codex session JSONL files and/or captured
event JSONL files.  The analyzer only reads the files and emits timing
metadata; it never imports or invokes a provider, agent, or workflow helper.
Arguments and command output are deliberately not copied to the report so a
timing report cannot become an accidental credential or evidence dump.

Examples::

    python3 scripts/analyze_workflow_timing.py \
      --session feature=/path/feature.jsonl \
      --session coordinator=/path/coordinator.jsonl \
      --output-json .local/latency-analysis.json \
      --output-md .local/latency-analysis.md

The ``LABEL=PATH`` label is also used to identify a phase in the generated
report.  Paths are retained as audit pointers, but no file contents are
included in the output.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable


SCHEMA = "workflow-timing-analysis-v1"
UTC = dt.timezone.utc


class TimingAnalysisError(ValueError):
    """Raised for invalid analyzer input."""


def _timestamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _duration_ms(value: Any) -> float | None:
    """Read the native ``duration: {secs,nanos}`` shape safely."""
    if isinstance(value, dict):
        secs = value.get("secs")
        nanos = value.get("nanos", 0)
        if isinstance(secs, (int, float)) and isinstance(nanos, (int, float)):
            return float(secs) * 1000.0 + float(nanos) / 1_000_000.0
    return None


def _payload(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("payload")
    return value if isinstance(value, dict) else {}


def _event_item(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("item")
    return value if isinstance(value, dict) else {}


def _function_call(row: dict[str, Any]) -> tuple[str, str | None] | None:
    """Return ``(call_id, name)`` for native response calls."""
    payload = _payload(row)
    if row.get("type") == "response_item" and payload.get("type") == "function_call":
        call_id = payload.get("call_id") or payload.get("id")
        name = payload.get("name")
        if isinstance(call_id, str) and isinstance(name, str):
            return call_id, name
    return None


def _function_output(row: dict[str, Any]) -> str | None:
    payload = _payload(row)
    if row.get("type") == "response_item" and payload.get("type") == "function_call_output":
        value = payload.get("call_id") or payload.get("id")
        return value if isinstance(value, str) else None
    return None


def _command(row: dict[str, Any]) -> tuple[str, str, bool] | None:
    """Return ``(kind, status, failed)`` without retaining command text."""
    payload = _payload(row)
    item = payload.get("item") if payload.get("type") == "item_completed" else None
    if not isinstance(item, dict):
        # Captured desktop events use the item at the top level.
        if row.get("type") in {"item.completed", "item_completed"}:
            item = _event_item(row)
    if not isinstance(item, dict):
        return None
    item_type = str(item.get("type", "")).lower()
    if item_type not in {"commandexecution", "command_execution"}:
        return None
    raw = item.get("command")
    if isinstance(raw, list):
        text = " ".join(str(part) for part in raw)
    else:
        text = str(raw or "")
    lower = text.lower()
    status = str(item.get("status") or "unknown")
    exit_code = item.get("exit_code")
    failed = status not in {"completed", "success"} or (
        isinstance(exit_code, int) and exit_code != 0
    )
    if re.search(
        r"placeholder|calling epo next|native\+functional|native_and_functional|"
        r"start_native_functional|invoke mcp next|native then functional|"
        r"about to call mcp|now mcp|issuing native and functional|"
        r"calling_epo_native|mcp next|invoke search_patents",
        lower,
    ):
        kind = "placeholder_or_probe"
    elif re.fullmatch(r"\s*(true|:|echo\s+[^\n]{0,80})\s*", lower):
        kind = "noop_or_echo"
    elif "validate_workflow_contract" in lower or "validate_" in lower:
        kind = "validation"
    elif "update_workflow_state" in lower or "recovery_checkpoint" in lower:
        kind = "state_or_recovery"
    elif "prepare_agent_dispatch" in lower or "prepare_screen_batch" in lower:
        kind = "dispatch_or_batch_setup"
    elif "spawn_agent" in lower or "wait_agent" in lower:
        kind = "coordination_shell"
    elif lower.strip().startswith(("cat ", "sed ", "jq ", "rg ", "ls ", "find ", "sha256sum ", "shasum ")):
        kind = "inspection"
    else:
        kind = "other_command"
    return kind, status, failed


def _safe_event_name(row: dict[str, Any]) -> str:
    payload = _payload(row)
    if row.get("type") == "response_item":
        ptype = payload.get("type")
        if ptype == "function_call":
            return "call:" + str(payload.get("name") or "unknown")
        if ptype == "function_call_output":
            return "function_call_output"
        return "response:" + str(ptype or "unknown")
    if row.get("type") == "event_msg":
        return "event:" + str(payload.get("type") or "unknown")
    item = _event_item(row)
    if item:
        return "item:" + str(item.get("type") or "unknown")
    return str(row.get("type") or "unknown")


def _terminal_events(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for row in rows:
        payload = _payload(row)
        if row.get("type") == "event_msg" and payload.get("type") in {
            "task_complete",
            "turn_aborted",
            "turn_completed",
        }:
            values.append(
                {
                    "type": payload.get("type"),
                    "duration_ms": payload.get("duration_ms"),
                    "timestamp": row.get("timestamp"),
                }
            )
    return values


def _load_rows(path: Path) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    invalid = 0
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    invalid += 1
                    continue
                if isinstance(value, dict):
                    rows.append(value)
                else:
                    invalid += 1
    except OSError as exc:
        raise TimingAnalysisError(f"cannot read {path}: {exc}") from exc
    return rows, invalid


def analyze_jsonl(path: str | Path, *, label: str | None = None, gap_threshold_ms: float = 20_000.0) -> dict[str, Any]:
    """Analyze one JSONL timeline.

    The function accepts both native session JSONL and desktop-captured event
    JSONL.  Missing timestamps are reported as a coverage limitation instead
    of being inferred from file order or filesystem mtime.
    """
    source = Path(path).expanduser().resolve()
    rows, invalid_rows = _load_rows(source)
    timestamps = [(_timestamp(row.get("timestamp")), index, row) for index, row in enumerate(rows)]
    stamped = [(stamp, index, row) for stamp, index, row in timestamps if stamp is not None]
    stamped.sort(key=lambda value: (value[0], value[1]))
    start = stamped[0][0] if stamped else None
    end = stamped[-1][0] if stamped else None

    meta = next(
        (
            _payload(row)
            for row in rows
            if row.get("type") == "session_meta" and isinstance(_payload(row), dict)
        ),
        {},
    )
    role = meta.get("agent_role") or meta.get("agent_nickname")
    session_id = meta.get("id") or meta.get("session_id")

    calls: dict[str, tuple[dt.datetime, str]] = {}
    outputs: dict[str, dt.datetime] = {}
    call_counts: Counter[str] = Counter()
    for row in rows:
        stamp = _timestamp(row.get("timestamp"))
        call = _function_call(row)
        if call:
            call_id, name = call
            call_counts[name] += 1
            if stamp is not None:
                calls[call_id] = (stamp, name)
        output = _function_output(row)
        if output and stamp is not None:
            outputs[output] = stamp

    call_latencies: dict[str, list[float]] = defaultdict(list)
    unmatched_calls = 0
    for call_id, (called_at, name) in calls.items():
        returned_at = outputs.get(call_id)
        if returned_at is None:
            unmatched_calls += 1
            continue
        delta = (returned_at - called_at).total_seconds() * 1000.0
        if delta >= 0:
            call_latencies[name].append(round(delta, 3))

    command_counts: Counter[str] = Counter()
    command_failures = 0
    command_duration_ms = 0.0
    for row in rows:
        command = _command(row)
        if command is None:
            continue
        kind, _status, failed = command
        command_counts[kind] += 1
        command_failures += int(failed)
        payload = _payload(row)
        item = payload.get("item") if payload.get("type") == "item_completed" else _event_item(row)
        if isinstance(item, dict):
            duration = _duration_ms(item.get("duration"))
            if duration is not None:
                command_duration_ms += duration

    terminal = _terminal_events(rows)
    gaps: list[dict[str, Any]] = []
    for previous, current in zip(stamped, stamped[1:]):
        delta_ms = (current[0] - previous[0]).total_seconds() * 1000.0
        if delta_ms >= gap_threshold_ms:
            gaps.append(
                {
                    "duration_ms": round(delta_ms, 3),
                    "from": _iso(previous[0]),
                    "from_event": _safe_event_name(previous[2]),
                    "to": _iso(current[0]),
                    "to_event": _safe_event_name(current[2]),
                }
            )
    gaps.sort(key=lambda value: value["duration_ms"], reverse=True)

    wall_ms = (end - start).total_seconds() * 1000.0 if start and end else None
    return {
        "label": label or source.name,
        "path": str(source),
        "format": "native_session" if meta else "captured_events_or_unknown",
        "session_id": session_id,
        "parent_thread_id": meta.get("parent_thread_id"),
        "agent_role": role,
        "row_count": len(rows),
        "invalid_json_lines": invalid_rows,
        "timestamped_rows": len(stamped),
        "timestamp_coverage": round(len(stamped) / len(rows), 4) if rows else 0.0,
        "start": _iso(start),
        "end": _iso(end),
        "wall_ms": round(wall_ms, 3) if wall_ms is not None else None,
        "terminal_events": terminal,
        "function_call_counts": dict(sorted(call_counts.items())),
        "function_call_latencies_ms": {
            name: {
                "count": len(values),
                "total_ms": round(sum(values), 3),
                "max_ms": round(max(values), 3),
                "values_ms": values,
            }
            for name, values in sorted(call_latencies.items())
        },
        "unmatched_timestamped_calls": unmatched_calls,
        "paired_function_call_ms": round(sum(sum(values) for values in call_latencies.values()), 3),
        "command_counts": dict(sorted(command_counts.items())),
        "command_failures": command_failures,
        "command_duration_ms": round(command_duration_ms, 3),
        "top_gaps": gaps[:20],
    }


def _parse_label_path(value: str) -> tuple[str, Path]:
    if "=" not in value:
        raise TimingAnalysisError("--session must use LABEL=PATH")
    label, raw_path = value.split("=", 1)
    if not label.strip() or not raw_path.strip():
        raise TimingAnalysisError("--session must use non-empty LABEL=PATH")
    return label.strip(), Path(raw_path).expanduser()


def _parse_label_pair(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise TimingAnalysisError("--focus-interval must use AFTER_LABEL=BEFORE_LABEL")
    after, before = value.split("=", 1)
    if not after.strip() or not before.strip():
        raise TimingAnalysisError("--focus-interval must use two non-empty labels")
    return after.strip(), before.strip()


def _sum(values: Iterable[float | int | None]) -> float:
    return float(sum(value for value in values if isinstance(value, (int, float))))


def analyze_case(
    sessions: Iterable[tuple[str, str | Path]],
    event_logs: Iterable[str | Path] = (),
    *,
    gap_threshold_ms: float = 20_000.0,
    focus_intervals: Iterable[tuple[str, str]] = (),
) -> dict[str, Any]:
    session_reports = [
        analyze_jsonl(path, label=label, gap_threshold_ms=gap_threshold_ms)
        for label, path in sessions
    ]
    event_reports = [
        analyze_jsonl(path, gap_threshold_ms=gap_threshold_ms) for path in event_logs
    ]
    stamped = [
        (report["start"], report["end"], report)
        for report in session_reports
        if report.get("start") and report.get("end")
    ]
    stamped.sort(key=lambda value: value[0])
    coordinator = [
        report
        for report in session_reports
        if str(report.get("agent_role") or "").lower() == "coordinator"
        or str(report.get("label") or "").lower().startswith(("coordinator", "coord"))
    ]
    specialists = [report for report in session_reports if report not in coordinator]

    coordinator_gaps: list[dict[str, Any]] = []
    for previous, current in zip(sorted(coordinator, key=lambda r: r["start"] or ""), sorted(coordinator, key=lambda r: r["start"] or "")[1:]):
        previous_end = _timestamp(previous.get("end"))
        current_start = _timestamp(current.get("start"))
        if previous_end and current_start:
            delta = (current_start - previous_end).total_seconds() * 1000.0
            coordinator_gaps.append(
                {
                    "after": previous.get("label"),
                    "before": current.get("label"),
                    "duration_ms": round(delta, 3),
                    "classification": "observed_between_sessions",
                }
            )

    by_label = {str(report.get("label")): report for report in session_reports}
    focused: list[dict[str, Any]] = []
    for after_label, before_label in focus_intervals:
        after = by_label.get(after_label)
        before = by_label.get(before_label)
        record: dict[str, Any] = {
            "after": after_label,
            "before": before_label,
            "classification": "observed_between_sessions",
        }
        if after is None or before is None:
            record["status"] = "missing_label"
        else:
            after_end = _timestamp(after.get("end"))
            before_start = _timestamp(before.get("start"))
            if after_end and before_start:
                duration_ms = round((before_start - after_end).total_seconds() * 1000.0, 3)
                record.update(
                    {
                        "status": "measured" if duration_ms >= 0 else "overlap",
                        "after_end": _iso(after_end),
                        "before_start": _iso(before_start),
                        "duration_ms": duration_ms,
                    }
                )
            else:
                record["status"] = "missing_timestamp"
        focused.append(record)

    all_starts = [_timestamp(report["start"]) for report in session_reports if report.get("start")]
    all_ends = [_timestamp(report["end"]) for report in session_reports if report.get("end")]
    first = min(all_starts) if all_starts else None
    last = max(all_ends) if all_ends else None
    native_search_count = 0
    native_search_paired_count = 0
    native_search_roundtrip_ms = 0.0
    native_search_roundtrip_values: list[float] = []
    wait_agent_values: list[float] = []
    placeholder_count = 0
    command_failures = 0
    for report in session_reports:
        native_search_count += int(report.get("function_call_counts", {}).get("search_patents", 0))
        native_search = report.get("function_call_latencies_ms", {}).get("search_patents", {})
        native_search_paired_count += int(native_search.get("count", 0))
        native_search_roundtrip_ms += float(native_search.get("total_ms", 0.0))
        native_search_roundtrip_values.extend(float(value) for value in native_search.get("values_ms", []))
        wait_agent = report.get("function_call_latencies_ms", {}).get("wait_agent", {})
        wait_agent_values.extend(float(value) for value in wait_agent.get("values_ms", []))
        placeholder_count += int(report.get("command_counts", {}).get("placeholder_or_probe", 0))
        command_failures += int(report.get("command_failures", 0))

    return {
        "schema": SCHEMA,
        "generated_at": dt.datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "read_only": True,
        "gap_threshold_ms": gap_threshold_ms,
        "case_span": {
            "start": _iso(first),
            "end": _iso(last),
            "wall_ms": round((last - first).total_seconds() * 1000.0, 3) if first and last else None,
        },
        "aggregate": {
            "session_count": len(session_reports),
            "event_log_count": len(event_reports),
            "coordinator_session_count": len(coordinator),
            "coordinator_wall_ms_sum": round(_sum(report.get("wall_ms") for report in coordinator), 3),
            "specialist_wall_ms_sum": round(_sum(report.get("wall_ms") for report in specialists), 3),
            "native_search_patents_call_count": native_search_count,
            "native_search_patents_paired_roundtrip_count": native_search_paired_count,
            "native_search_patents_roundtrip_ms_sum": round(native_search_roundtrip_ms, 3),
            "native_search_patents_roundtrip_ms_values": [
                round(value, 3) for value in native_search_roundtrip_values
            ],
            "wait_agent_call_count": len(wait_agent_values),
            "wait_agent_latency_ms_sum": round(sum(wait_agent_values), 3),
            "wait_agent_latency_ms_values": [round(value, 3) for value in wait_agent_values],
            "placeholder_or_probe_command_count": placeholder_count,
            "command_failure_count": command_failures,
            "note": "Specialist sessions may overlap; their wall-time sum is not an end-to-end duration.",
        },
        "coordinator_session_gaps": coordinator_gaps,
        "focused_intervals": focused,
        "sessions": session_reports,
        "event_logs": event_reports,
        "limitations": [
            "A missing timestamp is not inferred from file order or filesystem metadata.",
            "A long gap is reported as observed; causation is not assigned without a wait/tool event.",
            "Command failure counts include diagnostic commands and require stage context before being called workflow failures.",
            "Provider call latency is MCP-call round-trip time from the native session log, not a provider-server timing measurement.",
        ],
    }


def _format_seconds(milliseconds: float | int | None) -> str:
    if milliseconds is None:
        return "n/a"
    seconds = float(milliseconds) / 1000.0
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{minutes:.1f}m"
    return f"{minutes / 60.0:.2f}h"


def _format_precise_duration(milliseconds: float | int | None) -> str:
    if milliseconds is None:
        return "n/a"
    total_seconds = float(milliseconds) / 1000.0
    hours, remainder = divmod(total_seconds, 3600.0)
    minutes, seconds = divmod(remainder, 60.0)
    if hours >= 1:
        return f"{int(hours)}h{int(minutes):02d}m{seconds:06.3f}s"
    if minutes >= 1:
        return f"{int(minutes)}m{seconds:06.3f}s"
    return f"{seconds:.3f}s"


def render_markdown(report: dict[str, Any]) -> str:
    aggregate = report["aggregate"]
    lines = [
        "# Workflow latency analysis",
        "",
        "This report is generated from preserved JSONL timelines in read-only mode. It does not run a case or call a provider.",
        "",
        f"- Case span: `{report['case_span'].get('start')}` to `{report['case_span'].get('end')}` ({_format_seconds(report['case_span'].get('wall_ms'))})",
        f"- Recorded sessions: `{aggregate['session_count']}`; event logs without reliable timestamps: `{aggregate['event_log_count']}`",
        f"- Coordinator wall-time sum: `{_format_seconds(aggregate['coordinator_wall_ms_sum'])}`",
        f"- Specialist wall-time sum (overlap possible): `{_format_seconds(aggregate['specialist_wall_ms_sum'])}`",
        f"- Native `search_patents` function calls: `{aggregate['native_search_patents_call_count']}`; paired round-trips: `{aggregate['native_search_patents_paired_roundtrip_count']}` totaling `{_format_seconds(aggregate['native_search_patents_roundtrip_ms_sum'])}`",
        f"- Paired `wait_agent` calls: `{aggregate['wait_agent_call_count']}`; recorded synchronization wait sum: `{_format_seconds(aggregate['wait_agent_latency_ms_sum'])}`",
        f"- Placeholder/probe commands: `{aggregate['placeholder_or_probe_command_count']}`",
        "",
        "## Session timings",
        "",
        "| Label | Role | Start (UTC) | End (UTC) | Wall | Native search_patents pairs | Placeholder commands | Command failures | Terminal |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for session in report["sessions"]:
        terminal = ", ".join(
            f"{item.get('type')} ({_format_seconds(item.get('duration_ms'))})"
            for item in session.get("terminal_events", [])
        ) or "n/a"
        native_search_pairs = session.get("function_call_latencies_ms", {}).get("search_patents", {}).get("count", 0)
        placeholder = session.get("command_counts", {}).get("placeholder_or_probe", 0)
        lines.append(
            "| {label} | {role} | {start} | {end} | {wall} | {native_search_pairs} | {placeholder} | {failures} | {terminal} |".format(
                label=session.get("label", ""),
                role=session.get("agent_role") or "unknown",
                start=session.get("start") or "n/a",
                end=session.get("end") or "n/a",
                wall=_format_seconds(session.get("wall_ms")),
                native_search_pairs=native_search_pairs,
                placeholder=placeholder,
                failures=session.get("command_failures", 0),
                terminal=terminal,
            )
        )

    lines.extend(["", "## Observed findings", ""])
    for gap in sorted(
        (gap for session in report["sessions"] for gap in session.get("top_gaps", [])),
        key=lambda item: item.get("duration_ms", 0),
        reverse=True,
    )[:12]:
        lines.append(
            f"- `{_format_seconds(gap.get('duration_ms'))}` gap from `{gap.get('from_event')}` to `{gap.get('to_event')}` ({gap.get('from')} → {gap.get('to')}); this is an observed interval, not an inferred root cause."
        )
    for gap in report.get("coordinator_session_gaps", []):
        lines.append(
            f"- `{_format_seconds(gap.get('duration_ms'))}` between coordinator sessions `{gap.get('after')}` and `{gap.get('before')}`; no claim is made that this interval was removable."
        )
    if report.get("focused_intervals"):
        lines.extend(["", "## Focused intervals", ""])
        for interval in report["focused_intervals"]:
            if interval.get("status") == "measured":
                lines.append(
                    f"- `{interval.get('after')}` ended `{interval.get('after_end')}` and `{interval.get('before')}` started `{interval.get('before_start')}`: `{_format_precise_duration(interval.get('duration_ms'))}` observed between sessions. The records do not identify this as sleep, provider waiting, or removable work."
                )
            elif interval.get("status") == "overlap":
                lines.append(
                    f"- Focus interval `{interval.get('after')}` → `{interval.get('before')}` overlaps by `{_format_precise_duration(abs(interval.get('duration_ms', 0)))}`; it is not a serial waiting interval."
                )
            else:
                lines.append(
                    f"- Focus interval `{interval.get('after')}` → `{interval.get('before')}` could not be measured (`{interval.get('status')}`)."
                )
    lines.extend(
        [
            "",
            "## Interpretation boundaries",
            "",
            "- A specialist wall span includes model reasoning and local inspection as well as tool calls; the analyzer does not label that time as removable waiting.",
            "- A `wait_agent` call is synchronization evidence. Its duration may be necessary for the child runtime and is reported separately from the child wall span.",
            "- Native `search_patents` counts include calls rejected by argument validation; paired round-trip values are function-call to function-call-output intervals and do not prove an HTTP provider request occurred.",
            "- Native call round-trip values come from the session record. They do not replace provider-side relay/header/first-chunk measurements when those are available.",
            "- Parallel Screen, Fetch, and Compare sessions overlap. Their summed wall time must not be used as end-to-end time.",
            "",
            "## Sources",
            "",
        ]
    )
    for session in report["sessions"]:
        lines.append(f"- `{session.get('label')}`: `{session.get('path')}`")
    for event_log in report["event_logs"]:
        lines.append(f"- captured event log: `{event_log.get('path')}`")
    lines.append("")
    return "\n".join(lines)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(text)
        handle.flush()
        temporary = Path(handle.name)
    temporary.replace(path)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", action="append", default=[], metavar="LABEL=PATH")
    parser.add_argument("--event-log", action="append", default=[], metavar="PATH")
    parser.add_argument("--gap-threshold-seconds", type=float, default=20.0)
    parser.add_argument("--focus-interval", action="append", default=[], metavar="AFTER_LABEL=BEFORE_LABEL")
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--output-md", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not args.session and not args.event_log:
        raise SystemExit("at least one --session or --event-log is required")
    sessions = [_parse_label_path(value) for value in args.session]
    focus_intervals = [_parse_label_pair(value) for value in args.focus_interval]
    report = analyze_case(
        sessions,
        args.event_log,
        gap_threshold_ms=max(0.0, args.gap_threshold_seconds * 1000.0),
        focus_intervals=focus_intervals,
    )
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output_json:
        _write_atomic(args.output_json, encoded)
    if args.output_md:
        _write_atomic(args.output_md, render_markdown(report))
    if not args.output_json and not args.output_md:
        print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
