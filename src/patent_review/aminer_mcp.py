import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from .config import ConfigError, load_mcp_environment


AMINER_TOOL_SCHEMAS = {
    "search_papers": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "topic_high": {"type": "array", "items": {"type": "string"}},
            "topic_middle": {"type": "array", "items": {"type": "string"}},
            "topic_low": {"type": "array", "items": {"type": "string"}},
            "title": {"type": "array", "items": {"type": "string"}},
            "year": {"type": "array", "items": {"type": "number"}},
            "sci_flag": {"type": "boolean"},
            "size": {"type": "integer"},
            "offset": {"type": "integer"},
            "author_terms": {"type": "array", "items": {"type": "string"}},
            "org_terms": {"type": "array", "items": {"type": "string"}},
            "force_citation_sort": {"type": "boolean"},
            "force_year_sort": {"type": "boolean"},
        },
    },
    "search_papers_pro": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "keyword": {"type": "string"},
            "abstract": {"type": "string"},
            "author": {"type": "string"},
            "org": {"type": "string"},
            "venue": {"type": "string"},
            "order": {"type": "string"},
            "page": {"type": "integer"},
            "size": {"type": "integer"},
        },
    },
    "search_papers_by_title": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "page": {"type": "integer"},
            "size": {"type": "integer"},
        },
        "required": ["title"],
    },
    "get_paper_info": {
        "type": "object",
        "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
        "required": ["ids"],
    },
}
AMINER_TOOLS = frozenset(AMINER_TOOL_SCHEMAS)
AMINER_TOOL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(AMINER_TOOL_SCHEMAS, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


class AminerMcpError(ConfigError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


@dataclass(frozen=True, repr=False)
class AminerSource:
    command: tuple[str, ...]
    environment: dict[str, str]

    def __repr__(self) -> str:
        return "AminerSource(command=<source-managed>, environment=<redacted>)"


def load_aminer_source(
    root: Path | None = None,
    *,
    secrets_file: Path = Path("config/secrets.local.toml"),
    environ: Mapping[str, str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> AminerSource:
    root = Path(__file__).resolve().parents[2] if root is None else root
    try:
        root = root.resolve(strict=True)
        script = (root / "mcp_servers_mac/aminer_mcp/main.py").resolve(strict=True)
    except OSError:
        raise AminerMcpError("paper_mcp_unavailable") from None
    if (
        not root.is_dir()
        or (root / "mcp_servers_mac/aminer_mcp/main.py").is_symlink()
        or not script.is_file()
        or not script.is_relative_to(root)
    ):
        raise AminerMcpError("paper_mcp_unavailable")
    return AminerSource(
        (sys.executable, str(script)),
        dict(environment) if environment is not None else load_mcp_environment(
            "aminer", secrets_file, environ=environ
        ),
    )


class AminerMcpClient:
    def __init__(self, source: AminerSource, timeout_seconds: int = 90):
        self.source = source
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
            raise AminerMcpError("paper_mcp_unavailable")
        output: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(
            target=lambda: output.put(self.process.stdout.readline()), daemon=True
        ).start()
        try:
            line = output.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self.close()
            raise AminerMcpError("mcp_timeout") from None
        if not line:
            self.close()
            raise AminerMcpError("paper_mcp_unavailable")
        return line

    def _exchange(self, method: str, params: dict) -> object:
        if self.process is None or self.process.stdin is None:
            raise AminerMcpError("paper_mcp_unavailable")
        self.request_id += 1
        request_id = self.request_id
        try:
            self.process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }) + "\n")
            self.process.stdin.flush()
            response = json.loads(self._line())
        except AminerMcpError:
            raise
        except (BrokenPipeError, OSError):
            self.close()
            raise AminerMcpError("paper_mcp_unavailable") from None
        except (UnicodeError, json.JSONDecodeError):
            self.close()
            raise AminerMcpError("mcp_protocol_error") from None
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != request_id
        ):
            self.close()
            raise AminerMcpError("mcp_protocol_error")
        if response.get("error") is not None:
            raise AminerMcpError("mcp_rpc_error")
        if "result" not in response:
            raise AminerMcpError("mcp_protocol_error")
        return response["result"]

    @staticmethod
    def _schema_shape(value: object) -> object:
        if isinstance(value, dict):
            shape = {
                key: AminerMcpClient._schema_shape(value[key])
                for key in ("type", "properties", "items", "required", "enum")
                if key in value
            }
            if isinstance(value.get("properties"), dict):
                shape["properties"] = {
                    key: AminerMcpClient._schema_shape(schema)
                    for key, schema in value["properties"].items()
                }
            return shape
        if isinstance(value, list):
            return [AminerMcpClient._schema_shape(item) for item in value]
        return value

    def validate(self) -> None:
        self._start()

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
            raise AminerMcpError("paper_mcp_unavailable") from None
        try:
            self._exchange("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "patent-review", "version": "0.1.0"},
            })
            result = self._exchange("tools/list", {})
            tools = {
                tool.get("name"): self._schema_shape(tool.get("inputSchema"))
                for tool in result.get("tools", [])
                if isinstance(tool, dict) and tool.get("name") in AMINER_TOOLS
            } if isinstance(result, dict) else {}
            schema = hashlib.sha256(
                json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if set(tools) != AMINER_TOOLS or schema != AMINER_TOOL_SCHEMA_SHA256:
                raise AminerMcpError("mcp_tool_contract_mismatch")
        except Exception:
            self.close()
            raise

    def _call(self, name: str, arguments: dict) -> dict:
        if name not in AMINER_TOOLS or not isinstance(arguments, dict):
            raise AminerMcpError("invalid_tool_args")
        self._start()
        result = self._exchange("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise AminerMcpError("mcp_protocol_error")
        if result.get("isError") is True:
            raise AminerMcpError("aminer_tool_failed")
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise AminerMcpError("mcp_protocol_error")
        try:
            value = json.loads(content[0]["text"])
        except (UnicodeError, json.JSONDecodeError):
            raise AminerMcpError("mcp_protocol_error") from None
        if not isinstance(value, dict):
            raise AminerMcpError("mcp_protocol_error")
        return value

    def _safe_call(self, name: str, request: dict) -> dict:
        try:
            value = self._call(name, request)
            return (
                {"status": "failed", "error_class": "aminer_tool_failed"}
                if value.get("error") else value
            )
        except AminerMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    def search_papers(self, request: dict) -> dict:
        return self._safe_call("search_papers", request)

    def search_papers_pro(self, request: dict) -> dict:
        return self._safe_call("search_papers_pro", request)

    def search_papers_by_title(self, request: dict) -> dict:
        return self._safe_call("search_papers_by_title", request)

    def get_paper_info(self, request: dict) -> dict:
        return self._safe_call("get_paper_info", request)

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {
            "search_papers": self.search_papers,
            "search_papers_pro": self.search_papers_pro,
            "search_papers_by_title": self.search_papers_by_title,
            "get_paper_info": self.get_paper_info,
        }
