import hashlib
import json
import os
import queue
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from .config import ConfigError


PDF_TOOL_SCHEMAS = {
    "extract_pdf_text": {
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
    },
}
OCR_TOOL_SCHEMAS = {
    "paddleocr_vl": {
        "type": "object",
        "properties": {
            "input_data": {"type": "string"},
            "output_file": {"type": "string"},
            "file_type": {"type": "string", "enum": ["pdf", "image"]},
            "workspace_root": {"type": "string"},
        },
        "required": ["input_data", "workspace_root"],
    },
}
PDF_TOOLS = frozenset(PDF_TOOL_SCHEMAS)
OCR_TOOLS = frozenset(OCR_TOOL_SCHEMAS)
PDF_TOOL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(PDF_TOOL_SCHEMAS, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
OCR_TOOL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(OCR_TOOL_SCHEMAS, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
PDF_SERVER_SHA256 = "e9ec582c7d2fb70a41a6c0fd56d8a71724594b87b2e3bb8f0e2895be82f07536"
PADDLE_SERVER_SHA256 = "23b1f96d8293cd72ee7123ea04aed6c38ea2b24b7487b673c6058a02190ec59c"
DEEPSEEK_SERVER_SHA256 = "62d64a40603bf22bd3d232e76725cf714f5d9de51da3bb942ceb75ef19724339"


class PdfMcpError(ConfigError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


@dataclass(frozen=True, repr=False)
class PdfSource:
    command: tuple[str, ...]
    environment: dict[str, str]
    tool_name: str
    server_sha256: str

    def __repr__(self) -> str:
        return "PdfSource(command=<source-managed>, environment=<redacted>)"


def _source_script(root: Path, relative: str, expected_sha256: str) -> Path:
    try:
        root = root.resolve(strict=True)
        script = (root / relative).resolve(strict=True)
    except OSError:
        raise PdfMcpError("pdf_mcp_unavailable") from None
    raw = root / relative
    if (
        not root.is_dir()
        or raw.is_symlink()
        or not script.is_file()
        or script.is_symlink()
        or not script.is_relative_to(root)
        or not stat.S_ISREG(script.stat().st_mode)
    ):
        raise PdfMcpError("pdf_mcp_unavailable")
    try:
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError:
        raise PdfMcpError("pdf_mcp_unavailable") from None
    if digest != expected_sha256:
        raise PdfMcpError("pdf_mcp_unavailable")
    return script


def _source_python(script: Path) -> Path:
    environment = script.parent / ".venv"
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if (
        environment.is_symlink()
        or not environment.is_dir()
        or not python.is_file()
        or not os.access(python, os.X_OK)
    ):
        raise PdfMcpError("pdf_mcp_unavailable")
    return python


def load_pdf_source(root: Path | None = None) -> PdfSource:
    root = Path(__file__).resolve().parents[2] if root is None else root
    script = _source_script(root, "mcp_servers_mac/mcp_pdf/main.py", PDF_SERVER_SHA256)
    return PdfSource((sys.executable, str(script)), {}, "extract_pdf_text", PDF_SERVER_SHA256)


def load_ocr_source(
    root: Path | None,
    source: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> PdfSource:
    root = Path(__file__).resolve().parents[2] if root is None else root
    if source == "paddleocr_vl":
        relative, digest = "mcp_servers_mac/paddleocr_direct/main.py", PADDLE_SERVER_SHA256
    elif source == "deepseek_ocr_2":
        relative, digest = (
            "mcp_servers_mac/deepseek_ocr_lmstudio/main.py", DEEPSEEK_SERVER_SHA256
        )
    else:
        raise PdfMcpError("pdf_mcp_source_invalid")
    script = _source_script(root, relative, digest)
    child_environment = {"PATENT_WORKSPACE_ROOT": str(Path(root).resolve(strict=True))}
    if environment is not None:
        child_environment.update(environment)
    return PdfSource(
        (str(_source_python(script)), str(script)),
        child_environment,
        "paddleocr_vl",
        digest,
    )


class _StdioMcp:
    def __init__(self, source: PdfSource, schemas: dict[str, dict], timeout_seconds: int = 90):
        self.source = source
        self.schemas = schemas
        self.tools = frozenset(schemas)
        self.schema_sha256 = hashlib.sha256(
            json.dumps(schemas, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self.timeout_seconds = timeout_seconds
        self.process: subprocess.Popen | None = None
        self.request_id = 0

    def close(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()

    def _line(self) -> str:
        if self.process is None or self.process.stdout is None:
            raise PdfMcpError("pdf_mcp_unavailable")
        output: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(
            target=lambda: output.put(self.process.stdout.readline()), daemon=True
        ).start()
        try:
            line = output.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self.close()
            raise PdfMcpError("mcp_timeout") from None
        if not line:
            self.close()
            raise PdfMcpError("pdf_mcp_unavailable")
        return line

    def _exchange(self, method: str, params: dict) -> object:
        if self.process is None or self.process.stdin is None:
            raise PdfMcpError("pdf_mcp_unavailable")
        self.request_id += 1
        request_id = self.request_id
        try:
            self.process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }) + "\n")
            self.process.stdin.flush()
            response = json.loads(self._line())
        except PdfMcpError:
            raise
        except (BrokenPipeError, OSError):
            self.close()
            raise PdfMcpError("pdf_mcp_unavailable") from None
        except (UnicodeError, json.JSONDecodeError):
            self.close()
            raise PdfMcpError("mcp_protocol_error") from None
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != request_id
        ):
            self.close()
            raise PdfMcpError("mcp_protocol_error")
        if response.get("error") is not None:
            self.close()
            raise PdfMcpError("mcp_rpc_error")
        if "result" not in response or not isinstance(response["result"], dict):
            self.close()
            raise PdfMcpError("mcp_protocol_error")
        return response["result"]

    @staticmethod
    def _schema_shape(value: object) -> object:
        if isinstance(value, dict):
            shape = {
                key: _StdioMcp._schema_shape(value[key])
                for key in ("type", "properties", "items", "required", "enum")
                if key in value
            }
            if isinstance(value.get("properties"), dict):
                shape["properties"] = {
                    key: _StdioMcp._schema_shape(schema)
                    for key, schema in value["properties"].items()
                }
            return shape
        if isinstance(value, list):
            return [_StdioMcp._schema_shape(item) for item in value]
        return value

    def _start(self) -> None:
        if self.process is not None:
            return
        environment = os.environ.copy()
        environment.update(self.source.environment)
        try:
            self.process = subprocess.Popen(
                self.source.command,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
        except (FileNotFoundError, OSError):
            raise PdfMcpError("pdf_mcp_unavailable") from None
        try:
            self._exchange("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "patent-review", "version": "0.1.0"},
            })
            result = self._exchange("tools/list", {})
            tools = result.get("tools")
            if not isinstance(tools, list):
                raise PdfMcpError("mcp_protocol_error")
            shapes = {
                tool.get("name"): self._schema_shape(tool.get("inputSchema"))
                for tool in tools if isinstance(tool, dict)
            }
            schema = hashlib.sha256(
                json.dumps(
                    {name: shapes[name] for name in sorted(self.tools) if name in shapes},
                    sort_keys=True, separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if set(shapes) != self.tools or schema != self.schema_sha256:
                raise PdfMcpError("mcp_tool_contract_mismatch")
        except Exception:
            self.close()
            raise

    def _content(self, arguments: dict) -> str:
        self._start()
        result = self._exchange(
            "tools/call", {"name": self.source.tool_name, "arguments": arguments}
        )
        if result.get("isError") is True:
            self.close()
            raise PdfMcpError("pdf_mcp_tool_failed")
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            self.close()
            raise PdfMcpError("mcp_protocol_error")
        return content[0]["text"]

    def validate(self) -> None:
        self._start()


def _safe_path(value: object, *, root: Path | None = None) -> Path:
    if not isinstance(value, str):
        raise PdfMcpError("pdf_mcp_path_invalid")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise PdfMcpError("pdf_mcp_path_invalid")
    if path.is_symlink():
        raise PdfMcpError("pdf_mcp_path_invalid")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise PdfMcpError("pdf_mcp_path_invalid") from None
    if root is not None and not resolved.is_relative_to(root):
        raise PdfMcpError("pdf_mcp_path_invalid")
    return resolved


class PdfMcpClient(_StdioMcp):
    def __init__(self, source: PdfSource, timeout_seconds: int = 90):
        super().__init__(source, PDF_TOOL_SCHEMAS, timeout_seconds)

    def extract_pdf_text(self, request: dict) -> dict:
        if not isinstance(request, dict) or set(request) != {"file_path"}:
            return {"status": "failed", "error_class": "invalid_tool_args"}
        try:
            path = _safe_path(request["file_path"])
            text = self._content({"file_path": str(path)})
        except PdfMcpError as error:
            return {"status": "failed", "error_class": error.error_class}
        if text.startswith("Error:"):
            return {"status": "failed", "error_class": "pdf_mcp_tool_failed"}
        if not text.strip():
            return {"status": "no_text", "char_count": 0}
        return {"status": "success", "text": text, "char_count": len(text)}

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {"mcp_pdf": self.extract_pdf_text}


class OcrMcpClient(_StdioMcp):
    def __init__(self, source: PdfSource, timeout_seconds: int = 180):
        super().__init__(source, OCR_TOOL_SCHEMAS, timeout_seconds)
        self.workspace_root = Path(source.environment["PATENT_WORKSPACE_ROOT"]).resolve()

    def ocr(self, request: dict) -> dict:
        required = {"input_data", "output_file", "file_type", "workspace_root"}
        if not isinstance(request, dict) or set(request) != required:
            return {"status": "failed", "error_class": "invalid_tool_args"}
        try:
            if not isinstance(request["workspace_root"], str):
                raise PdfMcpError("pdf_mcp_path_invalid")
            try:
                case_root = Path(request["workspace_root"]).resolve(strict=True)
            except OSError:
                raise PdfMcpError("pdf_mcp_path_invalid") from None
            if not case_root.is_dir() or not case_root.is_relative_to(self.workspace_root):
                raise PdfMcpError("pdf_mcp_path_invalid")
            input_data = _safe_path(request["input_data"], root=case_root)
            output_file = Path(request["output_file"])
            if not output_file.is_absolute() or ".." in output_file.parts:
                raise PdfMcpError("pdf_mcp_path_invalid")
            output_file = output_file.resolve()
            if not output_file.parent.is_relative_to(case_root):
                raise PdfMcpError("pdf_mcp_path_invalid")
            if request["file_type"] != "pdf":
                raise PdfMcpError("pdf_mcp_file_type_invalid")
            raw = self._content({
                "input_data": str(input_data),
                "output_file": str(output_file),
                "file_type": "pdf",
                "workspace_root": str(case_root),
            })
            try:
                value = json.loads(raw)
            except (UnicodeError, json.JSONDecodeError):
                raise PdfMcpError("mcp_protocol_error") from None
            if not isinstance(value, dict):
                raise PdfMcpError("mcp_protocol_error")
        except PdfMcpError as error:
            return {"status": "failed", "error_class": error.error_class}
        if value.get("status") != "success" or value.get("output_file") != str(output_file):
            return {"status": "failed", "error_class": "ocr_tool_failed"}
        if not isinstance(value.get("char_count"), int) or value["char_count"] < 1:
            return {"status": "failed", "error_class": "ocr_empty_output"}
        return {
            "status": "success",
            "output_file": str(output_file),
            "char_count": value["char_count"],
        }

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {"ocr": self.ocr}
