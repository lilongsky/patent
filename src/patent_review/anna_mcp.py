import hashlib
import json
import os
import queue
import re
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from .config import ConfigError, load_mcp_environment


ANNA_TOOL_SCHEMAS = {
    "article_search": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
    "article_download": {
        "type": "object",
        "properties": {"doi": {"type": "string"}},
        "required": ["doi"],
    },
}
ANNA_TOOLS = frozenset(ANNA_TOOL_SCHEMAS)
ANNA_TOOL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(ANNA_TOOL_SCHEMAS, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
ANNA_BINARY_SHA256 = "62b6c7cdb79fb02753509ed155cb7a75fc7254ac5c4b35f330c436e1846f7170"
ANNA_FETCH_SOURCE_SCHEMA_VERSION = 1


class AnnaMcpError(ConfigError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


@dataclass(frozen=True, repr=False)
class AnnaSource:
    command: tuple[str, ...]
    environment: dict[str, str]

    def __repr__(self) -> str:
        return "AnnaSource(command=<source-managed>, environment=<redacted>)"


def load_anna_source(
    root: Path | None = None,
    *,
    secrets_file: Path = Path("config/secrets.local.toml"),
    environ: Mapping[str, str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> AnnaSource:
    root = Path(__file__).resolve().parents[2] if root is None else root
    try:
        root = root.resolve(strict=True)
        binary = (root / "mcp_servers_mac/annas-mcp/annas-mcp").resolve(strict=True)
    except OSError:
        raise AnnaMcpError("anna_mcp_unavailable") from None
    if (
        not root.is_dir()
        or (root / "mcp_servers_mac/annas-mcp/annas-mcp").is_symlink()
        or not binary.is_file()
        or not binary.is_relative_to(root)
        or not (binary.stat().st_mode & stat.S_IXUSR)
    ):
        raise AnnaMcpError("anna_mcp_unavailable")
    try:
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    except OSError:
        raise AnnaMcpError("anna_mcp_unavailable") from None
    if digest != ANNA_BINARY_SHA256:
        raise AnnaMcpError("anna_mcp_unavailable")
    return AnnaSource(
        (str(binary), "mcp"),
        dict(environment) if environment is not None else load_mcp_environment(
            "anna", secrets_file, environ=environ
        ),
    )


class AnnaMcpClient:
    def __init__(self, source: AnnaSource, timeout_seconds: int = 90):
        self.source = source
        self.timeout_seconds = timeout_seconds
        self.process: subprocess.Popen | None = None
        self.process_cwd: Path | None = None
        self.request_id = 0

    def close(self) -> None:
        process, self.process = self.process, None
        self.process_cwd = None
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
            raise AnnaMcpError("anna_mcp_unavailable")
        output: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(
            target=lambda: output.put(self.process.stdout.readline()), daemon=True
        ).start()
        try:
            line = output.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self.close()
            raise AnnaMcpError("mcp_timeout") from None
        if not line:
            self.close()
            raise AnnaMcpError("anna_mcp_unavailable")
        return line

    def _exchange(self, method: str, params: dict) -> object:
        if self.process is None or self.process.stdin is None:
            raise AnnaMcpError("anna_mcp_unavailable")
        self.request_id += 1
        request_id = self.request_id
        try:
            self.process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }) + "\n")
            self.process.stdin.flush()
            response = json.loads(self._line())
        except AnnaMcpError:
            raise
        except (BrokenPipeError, OSError):
            self.close()
            raise AnnaMcpError("anna_mcp_unavailable") from None
        except (UnicodeError, json.JSONDecodeError):
            self.close()
            raise AnnaMcpError("mcp_protocol_error") from None
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != request_id
        ):
            self.close()
            raise AnnaMcpError("mcp_protocol_error")
        if response.get("error") is not None:
            raise AnnaMcpError("mcp_rpc_error")
        if "result" not in response:
            raise AnnaMcpError("mcp_protocol_error")
        return response["result"]

    @staticmethod
    def _schema_shape(value: object) -> object:
        if isinstance(value, dict):
            shape = {
                key: AnnaMcpClient._schema_shape(value[key])
                for key in ("type", "properties", "items", "required", "enum")
                if key in value
            }
            if isinstance(value.get("properties"), dict):
                shape["properties"] = {
                    key: AnnaMcpClient._schema_shape(schema)
                    for key, schema in value["properties"].items()
                }
            return shape
        if isinstance(value, list):
            return [AnnaMcpClient._schema_shape(item) for item in value]
        return value

    def validate(self) -> None:
        self._start()

    def _start(self, cwd: Path | None = None) -> None:
        if cwd is not None:
            try:
                cwd = cwd.resolve(strict=True)
            except OSError:
                raise AnnaMcpError("anna_download_root_invalid") from None
            if not cwd.is_dir():
                raise AnnaMcpError("anna_download_root_invalid")
        if self.process is not None:
            if cwd is None or self.process_cwd == cwd:
                return
            self.close()
        environment = os.environ.copy()
        environment.update(self.source.environment)
        if cwd is not None:
            environment["ANNAS_DOWNLOAD_PATH"] = str(cwd)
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
                cwd=None if cwd is None else str(cwd),
            )
            self.process_cwd = cwd
        except (FileNotFoundError, OSError):
            raise AnnaMcpError("anna_mcp_unavailable") from None
        try:
            self._exchange("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "patent-review", "version": "0.1.0"},
            })
            result = self._exchange("tools/list", {})
            if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
                raise AnnaMcpError("mcp_protocol_error")
            tools = {
                tool.get("name"): self._schema_shape(tool.get("inputSchema"))
                for tool in result["tools"] if isinstance(tool, dict)
            }
            schema = hashlib.sha256(
                json.dumps(
                    {name: tools[name] for name in sorted(ANNA_TOOLS) if name in tools},
                    sort_keys=True, separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if not ANNA_TOOLS.issubset(tools) or schema != ANNA_TOOL_SCHEMA_SHA256:
                raise AnnaMcpError("mcp_tool_contract_mismatch")
        except Exception:
            self.close()
            raise

    def _call(self, name: str, arguments: dict) -> dict:
        if name not in ANNA_TOOLS or not isinstance(arguments, dict):
            raise AnnaMcpError("invalid_tool_args")
        self._start()
        result = self._exchange("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise AnnaMcpError("mcp_protocol_error")
        if result.get("isError") is True:
            raise AnnaMcpError("anna_tool_failed")
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise AnnaMcpError("mcp_protocol_error")
        text = content[0]["text"].strip()
        no_match = re.fullmatch(r"No paper found for DOI:\s*(\S+)", text)
        if (
            name == "article_search"
            and no_match is not None
            and self._doi(no_match.group(1)) == self._doi(arguments.get("query"))
        ):
            return {"status": "failed", "error_class": "anna_no_exact_match"}
        try:
            value = json.loads(text)
        except (UnicodeError, json.JSONDecodeError):
            raise AnnaMcpError("mcp_protocol_error") from None
        if not isinstance(value, dict):
            raise AnnaMcpError("mcp_protocol_error")
        return value

    def _safe_call(self, name: str, request: dict) -> dict:
        try:
            value = self._call(name, request)
            return (
                {"status": "failed", "error_class": "anna_tool_failed"}
                if value.get("error") else value
            )
        except AnnaMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    @staticmethod
    def _doi(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        doi = value.strip().lower()
        doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
        doi = re.sub(r"^doi:", "", doi).strip()
        return doi if re.fullmatch(r"10\.\d{4,9}/[^\s\"<>]+", doi) else None

    @staticmethod
    def _download_root(value: object) -> Path:
        if not isinstance(value, str):
            raise AnnaMcpError("anna_download_root_invalid")
        root = Path(value)
        if not root.is_absolute() or root.is_symlink() or ".." in root.parts:
            raise AnnaMcpError("anna_download_root_invalid")
        try:
            root = root.resolve(strict=True)
        except OSError:
            raise AnnaMcpError("anna_download_root_invalid") from None
        if not root.is_dir():
            raise AnnaMcpError("anna_download_root_invalid")
        return root

    @classmethod
    def _search_identity(cls, response: object, doi: str) -> dict | None:
        if not isinstance(response, dict) or response.get("status") != "success":
            return None
        records = response.get("results")
        if not isinstance(records, list) or not records:
            return None
        matched = []
        for record in records:
            if not isinstance(record, dict):
                return None
            observed = cls._doi(record.get("doi"))
            if observed is None:
                continue
            if observed != doi:
                raise AnnaMcpError("anna_identity_mismatch")
            matched.append(record)
        if len(matched) != 1:
            return None
        record = matched[0]
        title = record.get("title")
        if title is not None and (not isinstance(title, str) or not title.strip()):
            raise AnnaMcpError("anna_response_invalid")
        year = record.get("year")
        if isinstance(year, str) and year.isdigit():
            year = int(year)
        if year is not None and (not isinstance(year, int) or isinstance(year, bool)):
            raise AnnaMcpError("anna_response_invalid")
        authors = record.get("authors")
        if authors is None:
            authors = []
        if not isinstance(authors, list) or any(
            not isinstance(item, str) or not item.strip() for item in authors
        ):
            raise AnnaMcpError("anna_response_invalid")
        return {"doi": doi, "title": title, "year": year, "authors": authors}

    @classmethod
    def _download_path(cls, response: object, doi: str, root: Path) -> str | None:
        if not isinstance(response, dict) or response.get("status") != "success":
            return None
        observed = response.get("doi")
        if observed is not None and cls._doi(observed) != doi:
            raise AnnaMcpError("anna_identity_mismatch")
        value = response.get("file_path")
        if not isinstance(value, str) or not value.strip():
            return None
        path = Path(value)
        if not path.is_absolute() or path.is_symlink() or ".." in path.parts:
            raise AnnaMcpError("anna_download_path_invalid")
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            raise AnnaMcpError("anna_download_path_invalid") from None
        try:
            relative = path.relative_to(root)
        except ValueError:
            relative = None
        if relative is not None:
            current = root
            for part in relative.parts:
                current /= part
                if current.is_symlink():
                    raise AnnaMcpError("anna_download_path_invalid")
        if (
            not resolved.is_file()
            or resolved.is_symlink()
            or not resolved.is_relative_to(root)
        ):
            raise AnnaMcpError("anna_download_path_invalid")
        return str(resolved)

    def fetch_source(self, request: dict) -> dict:
        """Run the exact DOI Anna acquisition contract inside one Runner-owned root."""
        if not isinstance(request, dict) or set(request) != {"doi", "download_root"}:
            return {"status": "failed", "error_class": "invalid_tool_args"}
        doi = self._doi(request.get("doi"))
        if doi is None:
            return {"status": "failed", "error_class": "invalid_tool_args"}
        try:
            root = self._download_root(request["download_root"])
            # The binary is restarted in the Runner-owned attempt root before its
            # download call; only a returned regular file contained by that root is accepted.
            self._start(root)
            search = self._safe_call("article_search", {"query": doi})
            if search.get("status") != "success":
                return search
            identity = self._search_identity(search, doi)
            if identity is None:
                return {"status": "failed", "error_class": "anna_no_exact_match"}
            download = self._safe_call("article_download", {"doi": doi})
            if download.get("status") != "success":
                return download
            path = self._download_path(download, doi, root)
            if path is None:
                return {"status": "failed", "error_class": "anna_download_protocol_error"}
        except AnnaMcpError as error:
            return {"status": "failed", "error_class": error.error_class}
        return {
            "schema_version": ANNA_FETCH_SOURCE_SCHEMA_VERSION,
            "status": "success",
            **identity,
            "file_path": path,
        }

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {"fetch_source": self.fetch_source}
