#!/usr/bin/env python3
"""Fetch-only OCR bridge for the two configured OCR MCP servers.

The Fetch agent runs this small, standard-library-only client instead of
calling OCR MCP tools directly.  The bridge validates the case-relative
paths before starting a provider, speaks the newline-delimited JSON-RPC
protocol used by the repository's MCP servers, and publishes only the
provider-created candidate artifact.  It never writes Fetch result JSON,
formal full text, workflow state, or comparison artifacts.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT / "mcp_servers_mac"))
from mcp_ocr_lifecycle import terminate_process_tree
CONFIG_PATH = PROJECT_ROOT / ".codex" / "config.toml"
OCR_TOOL_NAME = "paddleocr_vl"
PADDLE_SERVER = "PaddleOCR-VL"
DEEPSEEK_SERVER = "DeepSeek-OCR-2"
PADDLE_PROVENANCE = "mcp__PaddleOCR-VL__paddleocr_vl"
DEEPSEEK_PROVENANCE = "mcp__DeepSeek-OCR-2__paddleocr_vl"
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 1200.0

EXIT_SUCCESS = 0
EXIT_USAGE = 2
EXIT_PROVIDER = 3
EXIT_PROTOCOL = 4
EXIT_OUTPUT = 5

IMAGE_SUFFIXES = frozenset(
    {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
)


class BridgeFailure(Exception):
    """A safe, user-facing bridge failure with no provider text attached."""

    def __init__(
        self,
        exit_code: int,
        error_code: str,
        message: str,
        *,
        attempts: Sequence[dict[str, Any]] = (),
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.error_code = error_code
        self.message = message
        self.attempts = list(attempts)

    def as_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "error",
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.attempts:
            result["attempts"] = self.attempts
        return result


class ProtocolFailure(Exception):
    """An invalid or ambiguous JSON-RPC exchange."""


class ProviderTimeout(Exception):
    """A provider did not return a complete response before its deadline."""


@dataclasses.dataclass(frozen=True)
class Preflight:
    workspace_root: Path
    input_file: str
    output_file: str
    input_path: Path
    output_path: Path
    file_type: str


@dataclasses.dataclass(frozen=True)
class ProviderConfig:
    server_name: str
    provenance: str
    command: tuple[str, ...]
    timeout_seconds: float


@dataclasses.dataclass(frozen=True)
class ProviderOutcome:
    provider: ProviderConfig
    kind: str
    error_code: str | None = None
    summary: dict[str, Any] | None = None
    rpc_code: int | str | None = None
    phase: str | None = None
    diagnostic: dict[str, Any] | None = None


def _require_absolute_root(value: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise BridgeFailure(EXIT_USAGE, "invalid_workspace", "workspace_root is required")
    path = Path(value)
    if not path.is_absolute():
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root must be an absolute path",
        )
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root must be an existing directory",
        ) from exc
    except OSError as exc:
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root could not be inspected",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root must be a non-symlink directory",
        )
    try:
        root = path.resolve(strict=True)
    except OSError as exc:
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root could not be resolved",
        ) from exc
    if root == Path(root.anchor) or root == Path.home().resolve():
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_workspace",
            "workspace_root is too broad",
        )

    workspace_container = PROJECT_ROOT.resolve() / "workspace"
    try:
        workspace_relative = root.relative_to(workspace_container)
    except ValueError as exc:
        raise BridgeFailure(
            EXIT_USAGE,
            "workspace_outside_repo",
            "workspace_root must be one case directory under PROJECT_ROOT/workspace",
        ) from exc
    if len(workspace_relative.parts) != 1:
        raise BridgeFailure(
            EXIT_USAGE,
            "workspace_outside_repo",
            "workspace_root must be one case directory under PROJECT_ROOT/workspace",
        )

    state_candidates = (root / "workflow_state.json", root / "workflow.sqlite")
    if not any(_is_regular_non_symlink(path) for path in state_candidates):
        raise BridgeFailure(
            EXIT_USAGE,
            "workflow_state_missing",
            "workspace_root must contain workflow_state.json or workflow.sqlite",
        )
    return root


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except (FileNotFoundError, OSError):
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _relative_parts(value: str, parameter: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value.strip():
        raise BridgeFailure(EXIT_USAGE, "invalid_path", f"{parameter} is required")
    if "\x00" in value:
        raise BridgeFailure(EXIT_USAGE, "invalid_path", f"{parameter} contains a NUL byte")
    path = Path(value)
    if path.is_absolute():
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_path",
            f"{parameter} must be task-relative",
        )
    parts = path.parts
    if not parts or parts == (".",) or any(part in {"", ".", ".."} for part in parts):
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_path",
            f"{parameter} must be a normalized task-relative path",
        )
    return parts


def _walk_relative_path(
    root: Path,
    parts: Sequence[str],
    parameter: str,
    *,
    must_exist: bool,
) -> Path:
    """Resolve one task-relative path while rejecting every symlink component."""
    current = root
    for index, part in enumerate(parts):
        current = current / part
        is_final = index == len(parts) - 1
        try:
            info = current.lstat()
        except FileNotFoundError as exc:
            if is_final and not must_exist:
                break
            raise BridgeFailure(
                EXIT_USAGE,
                "invalid_path",
                f"{parameter} does not have a stable existing parent",
            ) from exc
        except OSError as exc:
            raise BridgeFailure(
                EXIT_USAGE,
                "invalid_path",
                f"{parameter} could not be inspected",
            ) from exc

        if stat.S_ISLNK(info.st_mode):
            raise BridgeFailure(
                EXIT_USAGE,
                "symlink_path",
                f"{parameter} may not contain symlinks",
            )
        if not is_final and not stat.S_ISDIR(info.st_mode):
            raise BridgeFailure(
                EXIT_USAGE,
                "invalid_path",
                f"{parameter} parent must be a directory",
            )
        if is_final and must_exist and not stat.S_ISREG(info.st_mode):
            raise BridgeFailure(
                EXIT_USAGE,
                "invalid_path",
                f"{parameter} must be a regular file",
            )
        if is_final and not must_exist:
            raise BridgeFailure(
                EXIT_USAGE,
                "output_exists",
                f"{parameter} already exists",
            )

    parent = current.parent
    if not parent.is_dir():
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_path",
            f"{parameter} parent must be an existing directory",
        )
    try:
        resolved = current.resolve(strict=must_exist)
        resolved.relative_to(root)
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise BridgeFailure(
            EXIT_USAGE,
            "workspace_escape",
            f"{parameter} must stay inside workspace_root",
        ) from exc
    if must_exist and not _is_regular_non_symlink(current):
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_path",
            f"{parameter} must be a regular file",
        )
    if not must_exist and os.path.lexists(current):
        raise BridgeFailure(
            EXIT_USAGE,
            "output_exists",
            f"{parameter} already exists",
        )
    return resolved


def _validate_file_type(input_path: Path, file_type: str) -> None:
    if file_type not in {"pdf", "image"}:
        raise BridgeFailure(
            EXIT_USAGE,
            "invalid_file_type",
            "file_type must be pdf or image",
        )
    suffix = input_path.suffix.lower()
    if file_type == "pdf" and suffix != ".pdf":
        raise BridgeFailure(
            EXIT_USAGE,
            "file_type_mismatch",
            "file_type pdf requires a .pdf input",
        )
    if file_type == "image" and suffix not in IMAGE_SUFFIXES:
        raise BridgeFailure(
            EXIT_USAGE,
            "file_type_mismatch",
            "file_type image requires a supported image input",
        )


def validate_preflight(
    workspace_root: str,
    input_file: str,
    output_file: str,
    file_type: str,
) -> Preflight:
    """Validate all caller-controlled filesystem inputs before MCP launch."""
    root = _require_absolute_root(workspace_root)
    input_parts = _relative_parts(input_file, "input_file")
    output_parts = _relative_parts(output_file, "output_file")
    input_path = _walk_relative_path(root, input_parts, "input_file", must_exist=True)
    output_path = _walk_relative_path(root, output_parts, "output_file", must_exist=False)
    _validate_file_type(input_path, file_type)
    return Preflight(
        workspace_root=root,
        input_file=input_file,
        output_file=output_file,
        input_path=input_path,
        output_path=output_path,
        file_type=file_type,
    )


def _revalidate_output_absent(spec: Preflight) -> None:
    """Recheck the no-overwrite boundary between provider attempts."""
    try:
        info = spec.output_path.lstat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_path_unstable",
            "output path became unstable",
        ) from exc
    if info is not None:
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_created_on_error",
            "provider created the candidate while reporting an error",
        )
    _walk_relative_path(
        spec.workspace_root,
        Path(spec.output_file).parts,
        "output_file",
        must_exist=False,
    )


def _output_exists(spec: Preflight) -> bool:
    try:
        return os.path.lexists(spec.output_path)
    except OSError:
        return True


def _load_provider_configs() -> tuple[ProviderConfig, ProviderConfig]:
    try:
        with CONFIG_PATH.open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BridgeFailure(
            EXIT_PROVIDER,
            "config_error",
            "OCR MCP configuration could not be loaded",
        ) from exc

    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        raise BridgeFailure(
            EXIT_PROVIDER,
            "config_error",
            "OCR MCP configuration has no mcp_servers table",
        )

    def make(server_name: str, provenance: str) -> ProviderConfig:
        raw = servers.get(server_name)
        if not isinstance(raw, dict):
            raise BridgeFailure(
                EXIT_PROVIDER,
                "config_error",
                f"configured OCR server {server_name} is missing",
            )
        command = raw.get("command")
        args = raw.get("args", [])
        if not isinstance(command, str) or not command.strip() or not isinstance(args, list):
            raise BridgeFailure(
                EXIT_PROVIDER,
                "config_error",
                f"configured OCR server {server_name} has no valid command",
            )
        if not all(isinstance(value, str) for value in args):
            raise BridgeFailure(
                EXIT_PROVIDER,
                "config_error",
                f"configured OCR server {server_name} has invalid arguments",
            )
        timeout = raw.get("tool_timeout_sec", DEFAULT_PROVIDER_TIMEOUT_SECONDS)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise BridgeFailure(
                EXIT_PROVIDER,
                "config_error",
                f"configured OCR server {server_name} has invalid timeout",
            )
        return ProviderConfig(
            server_name=server_name,
            provenance=provenance,
            command=(command, *args),
            timeout_seconds=float(timeout),
        )

    return make(PADDLE_SERVER, PADDLE_PROVENANCE), make(DEEPSEEK_SERVER, DEEPSEEK_PROVENANCE)


def _provider_environment() -> dict[str, str]:
    """Use the existing process environment and bind the MCP caller to this repo."""
    environment = dict(os.environ)
    environment.pop("PATENT_WORKSPACE_ROOT", None)
    environment.pop("CLAUDE_PROJECT_DIR", None)
    environment["MCP_CALLER_WORKSPACE_ROOT"] = str(PROJECT_ROOT.resolve())
    return environment


def _write_rpc(stdin: Any, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    stdin.write(encoded)
    stdin.flush()


def _read_line(stream: Any, timeout_seconds: float, pending: bytearray) -> bytes:
    """Read one newline-delimited response without blocking on a partial line."""
    deadline = time.monotonic() + timeout_seconds
    selector = selectors.DefaultSelector()
    try:
        selector.register(stream, selectors.EVENT_READ)
        while True:
            newline = pending.find(b"\n")
            if newline >= 0:
                line = bytes(pending[:newline])
                del pending[: newline + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderTimeout
            events = selector.select(remaining)
            if not events:
                raise ProviderTimeout
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                raise ProtocolFailure("provider closed stdout before a complete response")
            pending.extend(chunk)
    finally:
        selector.close()


def _read_rpc(stream: Any, timeout_seconds: float, pending: bytearray) -> dict[str, Any]:
    line = _read_line(stream, timeout_seconds, pending)
    try:
        decoded = line.decode("utf-8")
        response = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolFailure("provider returned malformed JSON-RPC") from exc
    if not isinstance(response, dict):
        raise ProtocolFailure("provider returned a non-object JSON-RPC response")
    return response


def _validate_response(response: dict[str, Any], expected_id: int) -> None:
    if response.get("jsonrpc") != "2.0" or response.get("id") != expected_id:
        raise ProtocolFailure("provider returned an unexpected JSON-RPC response")


def _rpc_error_code(response: dict[str, Any]) -> int | str | None:
    error = response.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, (int, str)) and not isinstance(code, bool):
            return code
    return None


def _summary_from_result(result: dict[str, Any]) -> dict[str, Any] | None:
    candidates: list[Any] = []
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        candidates.append(structured)
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                try:
                    value = json.loads(block["text"])
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    candidates.append(value)
    for candidate in candidates:
        if candidate.get("status") in {"success", "error", "unavailable"}:
            return candidate
    return None


def _redact_provider_text(value: str) -> str:
    value = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", value)
    return re.sub(
        r"(?i)((?:\"(?:api[_-]?key|access[_-]?token|client[_-]?secret|authorization|token|secret|password)\"|(?:api[_-]?key|access[_-]?token|client[_-]?secret|authorization|token|secret|password))\s*[=:]\s*)(?:\"[^\"]*\"|[^\s,;}]+)",
        r"\1<redacted>",
        value,
    )


def _provider_stderr_diagnostic(stream: Any) -> dict[str, Any]:
    try:
        stream.seek(0)
        raw = stream.read(64 * 1024 + 1)
    except (OSError, ValueError):
        return {"readable": False}
    if not isinstance(raw, bytes):
        raw = bytes(raw)
    diagnostic: dict[str, Any] = {
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "truncated": len(raw) > 64 * 1024,
    }
    excerpt = _redact_provider_text(raw[: 64 * 1024].decode("utf-8", errors="replace")).strip()
    if excerpt:
        diagnostic["excerpt"] = excerpt[:2000]
    return diagnostic


def _finish_provider_outcome(
    outcome: ProviderOutcome, stderr_capture: Any, returncode: int | None = None
) -> None:
    if outcome.kind != "success":
        if isinstance(outcome.diagnostic, dict):
            outcome.diagnostic["stderr"] = _provider_stderr_diagnostic(stderr_capture)
            outcome.diagnostic["returncode"] = returncode
    try:
        stderr_capture.close()
    except OSError:
        pass


def _invoke_provider(provider: ProviderConfig, spec: Preflight) -> ProviderOutcome:
    """Run one configured MCP server and return protocol metadata plus diagnostics."""
    stderr_capture = tempfile.TemporaryFile(mode="w+b")
    phase = "launch"
    outcome: ProviderOutcome | None = None

    def make_outcome(
        kind: str,
        error_code: str | None = None,
        summary: dict[str, Any] | None = None,
        rpc_code: int | str | None = None,
        diagnostic: dict[str, Any] | None = None,
    ) -> ProviderOutcome:
        nonlocal outcome
        outcome = ProviderOutcome(
            provider,
            kind,
            error_code,
            summary,
            rpc_code,
            phase,
            diagnostic if diagnostic is not None else {},
        )
        return outcome

    try:
        process = subprocess.Popen(
            list(provider.command),
            cwd=str(PROJECT_ROOT),
            env=_provider_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_capture,
            bufsize=0,
            start_new_session=True,
        )
    except (OSError, ValueError):
        failed = make_outcome("unavailable", "provider_unavailable")
        _finish_provider_outcome(failed, stderr_capture)
        return failed

    pending = bytearray()
    try:
        if process.stdin is None or process.stdout is None:
            return make_outcome("unavailable", "provider_unavailable")
        phase = "initialize"
        _write_rpc(
            process.stdin,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "fetch-ocr-cli-bridge", "version": "1.0"},
                },
            },
        )
        initialize = _read_rpc(process.stdout, provider.timeout_seconds, pending)
        _validate_response(initialize, 1)
        if "error" in initialize:
            return make_outcome(
                "provider_error",
                "jsonrpc_initialize_error",
                rpc_code=_rpc_error_code(initialize),
            )
        if not isinstance(initialize.get("result"), dict):
            raise ProtocolFailure("provider returned an invalid initialize result")

        phase = "notifications/initialized"
        _write_rpc(
            process.stdin,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        phase = "tools/call"
        _write_rpc(
            process.stdin,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": OCR_TOOL_NAME,
                    "arguments": {
                        "input_data": str(spec.input_path),
                        "output_file": str(spec.output_path),
                        "file_type": spec.file_type,
                        "workspace_root": str(spec.workspace_root),
                    },
                },
            },
        )
        response = _read_rpc(process.stdout, provider.timeout_seconds, pending)
        _validate_response(response, 2)
        if "error" in response:
            return make_outcome(
                "provider_error",
                "jsonrpc_error",
                rpc_code=_rpc_error_code(response),
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise ProtocolFailure("provider returned an invalid tools/call result")
        summary = _summary_from_result(result)
        if result.get("isError") is True:
            return make_outcome(
                "provider_error",
                "provider_error",
                summary=summary,
            )
        if summary is None:
            raise ProtocolFailure("provider returned no OCR summary")
        if summary.get("status") == "success":
            return make_outcome("success", summary=summary)
        if summary.get("status") in {"error", "unavailable"}:
            return make_outcome(
                "provider_error",
                "provider_error",
                summary=summary,
            )
        raise ProtocolFailure("provider returned an invalid OCR summary status")
    except BridgeFailure as exc:
        if exc.error_code == "request_cancelled":
            cancelled = make_outcome("cancelled", "request_cancelled")
            exc.attempts = [_attempt_record(cancelled)]
        raise
    except ProviderTimeout:
        return make_outcome("timeout", "provider_timeout")
    except ProtocolFailure as exc:
        message = str(exc)[:2000]
        return make_outcome(
            "protocol",
            "jsonrpc_protocol_error",
            diagnostic={
                "protocol_error": message,
                "stdout_eof": message == "provider closed stdout before a complete response",
            },
        )
    except (BrokenPipeError, OSError, ValueError) as exc:
        return make_outcome(
            "unavailable",
            "provider_unavailable",
            diagnostic={"transport_error": type(exc).__name__},
        )
    finally:
        returncode = process.poll()
        try:
            _close_process(process)
        except BridgeFailure as exc:
            if outcome is not None:
                exc.attempts = [_attempt_record(outcome)]
                _finish_provider_outcome(outcome, stderr_capture, returncode)
            else:
                stderr_capture.close()
            raise
        if outcome is not None:
            _finish_provider_outcome(outcome, stderr_capture, returncode)
        else:
            try:
                stderr_capture.close()
            except OSError:
                pass


_provider_cleanup_depth = 0
_request_cancelled = False


def _close_process(process: Any) -> None:
    global _provider_cleanup_depth
    _provider_cleanup_depth += 1
    try:
        terminate_process_tree(process.pid)
        process.wait(timeout=2.0)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise BridgeFailure(EXIT_PROVIDER, "provider_cleanup_failed", "OCR process tree cleanup failed") from exc
    finally:
        for stream_name in ("stdin", "stdout"):
            stream = getattr(process, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        _provider_cleanup_depth -= 1
    # A signal received during cleanup must not interrupt the TERM grace,
    # force-kill, or wait. Propagate it only after the owned tree has exited.
    if _request_cancelled:
        raise BridgeFailure(EXIT_PROVIDER, "request_cancelled", "OCR bridge request cancelled")


def _attempt_record(outcome: ProviderOutcome) -> dict[str, Any]:
    record: dict[str, Any] = {
        "source": outcome.provider.provenance,
        "status": "success" if outcome.kind == "success" else "failed",
    }
    if outcome.error_code:
        record["error_code"] = outcome.error_code
    if outcome.rpc_code is not None:
        record["rpc_code"] = outcome.rpc_code
    if outcome.kind != "success" and outcome.phase:
        record["phase"] = outcome.phase
    if outcome.kind != "success":
        if outcome.diagnostic:
            record["diagnostic"] = outcome.diagnostic
    return record


def _validate_output(spec: Preflight, summary: dict[str, Any]) -> int:
    """Validate the new candidate without reading its body into the result."""
    expected_path = str(spec.output_path)
    if summary.get("output_file") != expected_path:
        raise BridgeFailure(
            EXIT_PROTOCOL,
            "summary_path_mismatch",
            "OCR summary output path does not match the requested candidate",
        )
    char_count = summary.get("char_count")
    if isinstance(char_count, bool) or not isinstance(char_count, int) or char_count < 1:
        raise BridgeFailure(
            EXIT_PROTOCOL,
            "summary_char_count_invalid",
            "OCR summary char_count is invalid",
        )
    # Re-walk every component after provider execution as well.  A provider
    # must not be able to publish through a parent symlink introduced after
    # preflight, even when that symlink still resolves inside the case root.
    _walk_relative_path(
        spec.workspace_root,
        Path(spec.output_file).parts,
        "output_file",
        must_exist=True,
    )
    try:
        info = spec.output_path.lstat()
    except (FileNotFoundError, OSError) as exc:
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_missing",
            "OCR reported success without creating the candidate",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_invalid",
            "OCR candidate is not a new regular file",
        )
    try:
        resolved = spec.output_path.resolve(strict=True)
        resolved.relative_to(spec.workspace_root)
        text = spec.output_path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError, UnicodeError, ValueError) as exc:
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_invalid",
            "OCR candidate is not readable inside workspace_root",
        ) from exc
    if not text.strip():
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_empty",
            "OCR candidate is empty",
        )
    actual_count = len(text)
    if actual_count != char_count:
        raise BridgeFailure(
            EXIT_PROTOCOL,
            "summary_char_count_mismatch",
            "OCR summary char_count does not match the candidate",
        )
    return actual_count


def run_bridge(
    workspace_root: str,
    input_file: str,
    output_file: str,
    file_type: str,
) -> dict[str, Any]:
    """Run Paddle first and, only when safe, one DeepSeek fallback."""
    spec = validate_preflight(workspace_root, input_file, output_file, file_type)
    paddle, deepseek = _load_provider_configs()
    attempts: list[dict[str, Any]] = []

    first = _invoke_provider(paddle, spec)
    attempts.append(_attempt_record(first))
    if first.kind == "success":
        try:
            char_count = _validate_output(spec, first.summary or {})
        except BridgeFailure as exc:
            exc.attempts = attempts
            raise
        return {
            "status": "success",
            "provider": paddle.provenance,
            "fallback_used": False,
            "input_file": input_file,
            "output_file": output_file,
            "file_type": file_type,
            "char_count": char_count,
            "attempts": attempts,
        }

    if _output_exists(spec):
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_created_on_error",
            "provider created the candidate while reporting an error",
            attempts=attempts,
        )
    try:
        _revalidate_output_absent(spec)
    except BridgeFailure as exc:
        exc.attempts = attempts
        raise
    second = _invoke_provider(deepseek, spec)
    attempts.append(_attempt_record(second))
    if second.kind == "success":
        try:
            char_count = _validate_output(spec, second.summary or {})
        except BridgeFailure as exc:
            exc.attempts = attempts
            raise
        return {
            "status": "success",
            "provider": deepseek.provenance,
            "fallback_used": True,
            "input_file": input_file,
            "output_file": output_file,
            "file_type": file_type,
            "char_count": char_count,
            "attempts": attempts,
        }
    if _output_exists(spec):
        raise BridgeFailure(
            EXIT_OUTPUT,
            "output_created_on_error",
            "fallback provider created the candidate while reporting an error",
            attempts=attempts,
        )
    code = (
        EXIT_PROVIDER
        if second.kind in {"provider_error", "unavailable", "timeout"}
        else EXIT_PROTOCOL
    )
    raise BridgeFailure(
        code,
        second.error_code or "ocr_failed",
        "OCR providers did not produce a candidate",
        attempts=attempts,
    )


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise BridgeFailure(EXIT_USAGE, "invalid_arguments", "invalid bridge arguments")


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _ArgumentParser(add_help=False)
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--input-file", required=True)
    parser.add_argument("--output-file", required=True)
    parser.add_argument("--file-type", choices=("pdf", "image"), required=True)
    return parser.parse_args(list(argv))


def _compact_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _main_with_output(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parse_args(sys.argv[1:] if argv is None else argv)
        result = run_bridge(
            args.workspace_root,
            args.input_file,
            args.output_file,
            args.file_type,
        )
        print(_compact_json(result))
        return EXIT_SUCCESS
    except BridgeFailure as exc:
        print(_compact_json(exc.as_json()))
        return exc.exit_code
    except Exception:
        # Keep stdout a single machine-readable line even for an unexpected
        # local failure.  Provider output is never included in this response.
        print(
            _compact_json(
                {
                    "status": "error",
                    "error_code": "bridge_internal_error",
                    "message": "OCR bridge failed before producing a verified candidate",
                }
            )
        )
        return EXIT_PROVIDER


def main(argv: Sequence[str] | None = None) -> int:
    global _request_cancelled
    previous = {}
    cancelled = False
    previous_cancelled = _request_cancelled
    _request_cancelled = False

    def cancel(*_):
        global _request_cancelled
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            _request_cancelled = True
            if not _provider_cleanup_depth:
                raise BridgeFailure(EXIT_PROVIDER, "request_cancelled", "OCR bridge request cancelled")

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, cancel)
    try:
        return _main_with_output(argv)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _request_cancelled = previous_cancelled


if __name__ == "__main__":
    raise SystemExit(main())
