import hashlib
import json
import os
import queue
import re
import runpy
import stat
import subprocess
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Mapping

from .config import ConfigError, load_mcp_environment


PATSNAP_TOOL_SCHEMAS = {
    "search_patents": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query_text", "output_file", "workspace_root"],
        "properties": {
            "query_text": {
                "type": "string",
                "minLength": 1,
                "maxLength": 3000,
                "description": "PatSnap P002 检索式，必须包含 TACD 字段；位置符使用 $SEN/$Wn。",
            },
            "probe": {
                "type": "boolean",
                "default": False,
                "description": "仅获取总数，服务端 limit 固定为 1。",
            },
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 150,
                "default": 100,
                "description": "非 probe 请求的返回上限，1–150；证据资格由 M3 validator 决定。",
            },
            "pub_date_before": {
                "type": "string",
                "pattern": "^[0-9]{8}$",
                "description": "可选，公开日截止条件，格式 YYYYMMDD。",
            },
            "output_file": {
                "type": "string",
                "description": "workspace_root 下、父目录已存在的绝对证据文件路径。",
            },
            "workspace_root": {
                "type": "string",
                "description": "绝对案件根；解析后必须位于 MCP_CALLER_WORKSPACE_ROOT 下，且相对路径的末尾前组件中包含 workspace（支持 workspace/<run>/<case> 和 caller/patent/workspace/<case>），并含普通非符号链接文件 workflow_state.json 或 workflow.sqlite。",
            },
        },
    },
}
PATSNAP_TOOLS = frozenset(PATSNAP_TOOL_SCHEMAS)
PATSNAP_TOOL_SCHEMA_SHA256 = hashlib.sha256(
    json.dumps(PATSNAP_TOOL_SCHEMAS, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
PATSNAP_BINARY_RELATIVE = "mcp_servers_mac/patsnap-search-mcp/patsnap-search-mcp"
PATSNAP_CONVERTER_RELATIVE = "scripts/patsnap_results_to_publication_numbers.py"
PATSNAP_CONVERTER_SHA256 = "b2a1a07b76c551e2fd65a8fa3c6d581eb13c8b3a17f4054199c8b7b345727703"
PATSNAP_API_KEY = "PATSNAP_API_KEY"
PATSNAP_WORKSPACE_ERROR = "patsnap_workspace_contract_unsupported"


class PatsnapMcpError(ConfigError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


_PATSNAP_PUBLICATION_FIELDS = (
    "pn",
    "patent_number",
    "patentNumber",
    "publication_number",
    "publicationNumber",
)
_PATSNAP_PUBLICATION_RE = re.compile(r"^[A-Z]{2}[0-9]{1,15}[A-Z][0-9]?$")
PATSNAP_PROBE_ACCEPTED_MAX_RESULTS = 100
PATSNAP_PUBLICATION_HANDOFF_SCHEMA_VERSION = "patsnap-publication-number-handoff-v1"
_PATSNAP_HANDOFF_PROVENANCE_FIELDS = frozenset(
    {"language", "query_id", "evidence_file", "result_index"}
)


def project_patsnap_probe_receipt(
    path: Path,
    *,
    query_text: str,
    pub_date_before: str,
    output_file: str,
) -> dict:
    """Project one immutable Go P002 probe bound to this provider call."""
    try:
        if (
            not isinstance(query_text, str)
            or not isinstance(pub_date_before, str)
            or not isinstance(output_file, str)
            or re.fullmatch(r"\d{8}", pub_date_before) is None
        ):
            raise ValueError
        query_text = query_text.strip()
        cutoff = datetime.strptime(pub_date_before, "%Y%m%d").date()
        upper_bound = cutoff - timedelta(days=1)
        if upper_bound.strftime("%Y%m%d") < "19000101":
            raise ValueError
        normalized_query = f"{query_text} AND PBDT:[* TO {upper_bound:%Y%m%d}]"
        expected_query_sha256 = hashlib.sha256(normalized_query.encode()).hexdigest()
        with path.open("r", encoding="utf-8") as handle:
            evidence = json.load(handle)
        if (
            not isinstance(evidence, dict)
            or evidence.get("schema_version") != "patsnap-mcp-evidence-v1"
            or evidence.get("evidence_schema_version") != 3
            or evidence.get("provider") != "patsnap"
            or evidence.get("tool") != "search_patents"
            or evidence.get("call_role") != "probe"
            or not isinstance(evidence.get("query_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", evidence["query_sha256"]) is None
            or evidence.get("query_sha256") != expected_query_sha256
            or evidence.get("pub_date_before") != pub_date_before
        ):
            raise ValueError
        request = evidence.get("request")
        response = evidence.get("response")
        validation = evidence.get("query_validation")
        if (
            not isinstance(request, dict)
            or request.get("probe") is not True
            or request.get("call_role") != "probe"
            or request.get("output_file") != output_file
            or not isinstance(request.get("body"), str)
            or not isinstance(response, dict)
            or type(response.get("http_status")) is not int
            or not 200 <= response["http_status"] < 300
            or response.get("error") not in (None, "")
            or not isinstance(response.get("body"), str)
            or not isinstance(validation, dict)
            or validation.get("has_tacd") is not True
            or validation.get("normalized_query") != normalized_query
        ):
            raise ValueError
        request_body = json.loads(request["body"])
        if (
            not isinstance(request_body, dict)
            or request_body.get("query_text") != normalized_query
            or type(request_body.get("limit")) is not int
            or request_body["limit"] != 1
            or type(request_body.get("offset")) is not int
            or request_body["offset"] != 0
        ):
            raise ValueError
        envelope = json.loads(response["body"])
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if (
            not isinstance(envelope, dict)
            or envelope.get("status") is not True
            or type(envelope.get("error_code")) is not int
            or envelope["error_code"] != 0
            or not isinstance(data, dict)
            or not isinstance(data.get("results"), list)
            or type(data.get("result_count")) is not int
            or data["result_count"] < 0
            or type(data.get("total_search_result_count")) is not int
            or data["total_search_result_count"] < 0
        ):
            raise ValueError
        total_results = data["total_search_result_count"]
        return {
            "accepted": 1 <= total_results <= PATSNAP_PROBE_ACCEPTED_MAX_RESULTS,
            "total_results": total_results,
            "query_sha256": evidence["query_sha256"],
            "normalized_query": normalized_query,
            "pub_date_before": pub_date_before,
            "saved_to": output_file,
            "role": "probe",
            "limit": 1,
            "returned_results": data["result_count"],
        }
    except (OSError, TypeError, UnicodeError, ValueError, json.JSONDecodeError):
        raise PatsnapMcpError("patsnap_evidence_invalid") from None


def project_patsnap_materialize_publication_numbers(path: Path) -> list[str]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            evidence = json.load(handle)
        if (
            not isinstance(evidence, dict)
            or evidence.get("provider") != "patsnap"
            or evidence.get("tool") != "search_patents"
            or evidence.get("call_role") != "materialize"
        ):
            raise ValueError
        response = evidence.get("response")
        if (
            not isinstance(response, dict)
            or response.get("error") is not None
            or type(response.get("http_status")) is not int
            or not 200 <= response["http_status"] < 300
            or not isinstance(response.get("body"), str)
        ):
            raise ValueError
        envelope = json.loads(response["body"])
        if (
            not isinstance(envelope, dict)
            or envelope.get("status") is not True
            or type(envelope.get("error_code")) is not int
            or envelope["error_code"] != 0
            or not isinstance(envelope.get("data"), dict)
            or not isinstance(envelope["data"].get("results"), list)
        ):
            raise ValueError
        numbers, seen = [], set()
        for result in envelope["data"]["results"]:
            if not isinstance(result, dict):
                raise ValueError
            aliases = []
            for field in _PATSNAP_PUBLICATION_FIELDS:
                value = result.get(field)
                if not isinstance(value, str) or not value.strip():
                    continue
                normalized = unicodedata.normalize("NFKC", value).strip()
                normalized = re.sub(r"[\s.-]+", "", normalized).upper()
                if _PATSNAP_PUBLICATION_RE.fullmatch(normalized) is None:
                    raise ValueError
                aliases.append(normalized)
            if not aliases or len(set(aliases)) != 1:
                raise ValueError
            number = aliases[0]
            if number not in seen:
                seen.add(number)
                numbers.append(number)
        if not numbers:
            raise ValueError
        return numbers
    except (OSError, TypeError, UnicodeError, ValueError):
        raise PatsnapMcpError("patsnap_evidence_invalid") from None


def validate_patsnap_publication_handoff(value: object) -> list[dict]:
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "candidates"}
        or value.get("schema_version") != PATSNAP_PUBLICATION_HANDOFF_SCHEMA_VERSION
        or not isinstance(value.get("candidates"), list)
    ):
        raise ValueError("invalid PatSnap publication handoff schema")
    candidates = value["candidates"]
    seen_keys, seen_numbers = set(), set()
    for candidate in candidates:
        if (
            not isinstance(candidate, dict)
            or set(candidate) != {
                "candidate_key", "publication_number",
                "primary_provenance", "supplemental_provenance",
            }
            or not isinstance(candidate.get("candidate_key"), str)
            or not candidate["candidate_key"]
            or not isinstance(candidate.get("publication_number"), str)
            or _PATSNAP_PUBLICATION_RE.fullmatch(candidate["publication_number"]) is None
            or not isinstance(candidate.get("supplemental_provenance"), list)
        ):
            raise ValueError("invalid PatSnap publication handoff candidate")
        candidate_key = candidate["candidate_key"]
        publication_number = candidate["publication_number"]
        if candidate_key.startswith("pn:"):
            if candidate_key != f"pn:{publication_number.casefold()}":
                raise ValueError("PatSnap publication handoff candidate key mismatch")
        elif candidate_key.startswith("patent_id:"):
            if not candidate_key.removeprefix("patent_id:"):
                raise ValueError("PatSnap publication handoff patent id is empty")
        else:
            raise ValueError("invalid PatSnap publication handoff candidate key")
        if candidate_key in seen_keys or publication_number in seen_numbers:
            raise ValueError("duplicate PatSnap publication handoff candidate")
        seen_keys.add(candidate_key)
        seen_numbers.add(publication_number)

        provenance_values = [candidate["primary_provenance"], *candidate["supplemental_provenance"]]
        seen_provenance = set()
        for provenance in provenance_values:
            if (
                not isinstance(provenance, dict)
                or set(provenance) != _PATSNAP_HANDOFF_PROVENANCE_FIELDS
                or provenance.get("language") not in {"zh", "en"}
                or not isinstance(provenance.get("query_id"), str)
                or not provenance["query_id"]
                or not isinstance(provenance.get("evidence_file"), str)
                or not provenance["evidence_file"]
                or Path(provenance["evidence_file"]).is_absolute()
                or ".." in Path(provenance["evidence_file"]).parts
                or type(provenance.get("result_index")) is not int
                or provenance["result_index"] < 0
            ):
                raise ValueError("invalid PatSnap publication handoff provenance")
            provenance_key = tuple(provenance[field] for field in (
                "language", "query_id", "evidence_file", "result_index",
            ))
            if provenance_key in seen_provenance:
                raise ValueError("duplicate PatSnap publication handoff provenance")
            seen_provenance.add(provenance_key)
    return candidates


@dataclass(frozen=True, repr=False)
class PatsnapSource:
    command: tuple[str, ...]
    environment: dict[str, str]

    def __repr__(self) -> str:
        return "PatsnapSource(command=<source-managed>, environment=<redacted>)"


def load_patsnap_source(
    root: Path | None = None,
    *,
    secrets_file: Path = Path("config/secrets.local.toml"),
    environ: Mapping[str, str] | None = None,
    environment: Mapping[str, str] | None = None,
) -> PatsnapSource:
    root = Path(__file__).resolve().parents[2] if root is None else root
    try:
        root = root.resolve(strict=True)
        binary_path = root / PATSNAP_BINARY_RELATIVE
        binary = binary_path.resolve(strict=True)
    except OSError:
        raise PatsnapMcpError("patsnap_mcp_unavailable") from None
    if (
        not root.is_dir()
        or binary_path.is_symlink()
        or not binary.is_file()
        or not binary.is_relative_to(root)
        or not stat.S_ISREG(binary.stat().st_mode)
        or not binary.stat().st_mode & stat.S_IXUSR
    ):
        raise PatsnapMcpError("patsnap_mcp_unavailable")
    child_environment = (
        dict(environment)
        if environment is not None
        else load_mcp_environment("patsnap", secrets_file, environ=environ)
    )
    key = child_environment.get(PATSNAP_API_KEY)
    if not isinstance(key, str) or not key or key != key.strip() or any(c.isspace() for c in key):
        raise PatsnapMcpError("patsnap_api_key_missing")
    return PatsnapSource((str(binary),), child_environment)


def load_patsnap_converter(root: Path | None = None) -> Callable:
    root = Path(__file__).resolve().parents[2] if root is None else root
    try:
        root = root.resolve(strict=True)
        converter_path = root / PATSNAP_CONVERTER_RELATIVE
        converter = converter_path.resolve(strict=True)
        if (
            not root.is_dir()
            or converter_path.is_symlink()
            or not converter.is_file()
            or not converter.is_relative_to(root)
            or not stat.S_ISREG(converter.stat().st_mode)
            or hashlib.sha256(converter.read_bytes()).hexdigest() != PATSNAP_CONVERTER_SHA256
        ):
            raise OSError
        namespace = runpy.run_path(str(converter), run_name="_patsnap_publication_converter")
        convert = namespace.get("convert")
        if not callable(convert):
            raise TypeError
        return convert
    except Exception:
        raise PatsnapMcpError("patsnap_converter_unavailable") from None


class PatsnapMcpClient:
    def __init__(self, source: PatsnapSource, timeout_seconds: int = 90):
        self.source = source
        self.timeout_seconds = timeout_seconds
        self.process: subprocess.Popen | None = None
        self.process_caller_root: Path | None = None
        self.request_id = 0

    def close(self) -> None:
        process, self.process = self.process, None
        self.process_caller_root = None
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
            raise PatsnapMcpError("patsnap_mcp_unavailable")
        output: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(
            target=lambda: output.put(self.process.stdout.readline()), daemon=True
        ).start()
        try:
            line = output.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self.close()
            raise PatsnapMcpError("mcp_timeout") from None
        if not line:
            self.close()
            raise PatsnapMcpError("patsnap_mcp_unavailable")
        return line

    def _exchange(self, method: str, params: dict) -> object:
        if self.process is None or self.process.stdin is None:
            raise PatsnapMcpError("patsnap_mcp_unavailable")
        self.request_id += 1
        request_id = self.request_id
        try:
            self.process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }) + "\n")
            self.process.stdin.flush()
            response = json.loads(self._line())
        except PatsnapMcpError:
            raise
        except (BrokenPipeError, OSError):
            self.close()
            raise PatsnapMcpError("patsnap_mcp_unavailable") from None
        except (UnicodeError, json.JSONDecodeError):
            self.close()
            raise PatsnapMcpError("mcp_protocol_error") from None
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != request_id
        ):
            self.close()
            raise PatsnapMcpError("mcp_protocol_error")
        if response.get("error") is not None:
            raise PatsnapMcpError("mcp_rpc_error")
        if "result" not in response:
            self.close()
            raise PatsnapMcpError("mcp_protocol_error")
        return response["result"]

    def _start(self, caller_root: Path | None = None) -> None:
        if self.process is not None and self.process_caller_root == caller_root:
            return
        if self.process is not None:
            self.close()
        child_environment = os.environ.copy()
        child_environment.update(self.source.environment)
        if caller_root is not None:
            child_environment["MCP_CALLER_WORKSPACE_ROOT"] = str(caller_root)
        try:
            self.process = subprocess.Popen(
                self.source.command,
                env=child_environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
            self.process_caller_root = caller_root
        except (FileNotFoundError, OSError):
            raise PatsnapMcpError("patsnap_mcp_unavailable") from None
        try:
            self._exchange("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "patent-review", "version": "0.1.0"},
            })
            result = self._exchange("tools/list", {})
            self._validate_tools(result)
        except Exception:
            self.close()
            raise

    @staticmethod
    def _validate_tools(result: object) -> None:
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise PatsnapMcpError("mcp_protocol_error")
        tools = result["tools"]
        if len(tools) != len(PATSNAP_TOOLS) or any(
            not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
            for tool in tools
        ):
            raise PatsnapMcpError("mcp_tool_contract_mismatch")
        names = [tool["name"] for tool in tools]
        if len(set(names)) != len(names):
            raise PatsnapMcpError("mcp_tool_contract_mismatch")
        definitions = {tool["name"]: tool.get("inputSchema") for tool in tools}
        if set(definitions) != PATSNAP_TOOLS:
            raise PatsnapMcpError("mcp_tool_contract_mismatch")
        schema = hashlib.sha256(
            json.dumps(
                {name: definitions[name] for name in sorted(PATSNAP_TOOLS)},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if schema != PATSNAP_TOOL_SCHEMA_SHA256:
            raise PatsnapMcpError("mcp_tool_contract_mismatch")

    def validate(self) -> None:
        self._start()

    @staticmethod
    def _workspace_caller_root(request: dict) -> Path:
        value = request.get("workspace_root")
        if not isinstance(value, str) or not value or not Path(value).is_absolute():
            raise PatsnapMcpError(PATSNAP_WORKSPACE_ERROR)
        try:
            workspace = Path(value).resolve(strict=True)
            if not workspace.is_dir():
                raise PatsnapMcpError(PATSNAP_WORKSPACE_ERROR)
            workspace_ancestor = next(
                (ancestor for ancestor in workspace.parents if ancestor.name == "workspace"),
                None,
            )
            if workspace_ancestor is None:
                raise PatsnapMcpError(PATSNAP_WORKSPACE_ERROR)
            if not any(
                not (sentinel := workspace / name).is_symlink() and sentinel.is_file()
                for name in ("workflow_state.json", "workflow.sqlite")
            ):
                raise PatsnapMcpError(PATSNAP_WORKSPACE_ERROR)
        except PatsnapMcpError:
            raise
        except (OSError, ValueError):
            raise PatsnapMcpError(PATSNAP_WORKSPACE_ERROR) from None
        return workspace_ancestor.parent

    @staticmethod
    def _validate_request(request: object) -> dict:
        if not isinstance(request, dict):
            raise PatsnapMcpError("invalid_tool_args")
        if not set(request) <= set(PATSNAP_TOOL_SCHEMAS["search_patents"]["properties"]):
            raise PatsnapMcpError("invalid_tool_args")
        for name in PATSNAP_TOOL_SCHEMAS["search_patents"]["required"]:
            if name not in request:
                raise PatsnapMcpError("invalid_tool_args")
            if not isinstance(request[name], str) or not request[name].strip():
                raise PatsnapMcpError("invalid_tool_args")
        if not Path(request["output_file"]).is_absolute():
            raise PatsnapMcpError("invalid_tool_args")
        if "probe" in request and not isinstance(request["probe"], bool):
            raise PatsnapMcpError("invalid_tool_args")
        if "max_results" in request and (
            not isinstance(request["max_results"], int)
            or isinstance(request["max_results"], bool)
            or not 1 <= request["max_results"] <= 150
        ):
            raise PatsnapMcpError("invalid_tool_args")
        if "pub_date_before" in request and not isinstance(request["pub_date_before"], str):
            raise PatsnapMcpError("invalid_tool_args")
        return dict(request)

    def _call(self, name: str, arguments: dict, caller_root: Path) -> dict:
        if name not in PATSNAP_TOOLS or not isinstance(arguments, dict):
            raise PatsnapMcpError("invalid_tool_args")
        self._start(caller_root)
        result = self._exchange("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise PatsnapMcpError("mcp_protocol_error")
        if result.get("isError") is True:
            raise PatsnapMcpError("patsnap_tool_failed")
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise PatsnapMcpError("mcp_protocol_error")
        try:
            value = json.loads(content[0]["text"])
        except (UnicodeError, json.JSONDecodeError):
            raise PatsnapMcpError("mcp_protocol_error") from None
        if not isinstance(value, dict):
            raise PatsnapMcpError("mcp_protocol_error")
        return value

    @staticmethod
    def _validate_summary(value: dict) -> dict:
        required = {"provider", "tool", "probe", "total_results", "limit", "query_sha256", "saved_to"}
        if not required <= set(value):
            raise PatsnapMcpError("mcp_protocol_error")
        if value.get("provider") != "patsnap" or value.get("tool") != "search_patents":
            raise PatsnapMcpError("mcp_protocol_error")
        if not isinstance(value.get("probe"), bool):
            raise PatsnapMcpError("mcp_protocol_error")
        for name in ("total_results", "limit"):
            if not isinstance(value.get(name), int) or isinstance(value[name], bool) or value[name] < 0:
                raise PatsnapMcpError("mcp_protocol_error")
        if value["limit"] < 1 or value["limit"] > 150:
            raise PatsnapMcpError("mcp_protocol_error")
        if (
            not isinstance(value.get("query_sha256"), str)
            or len(value["query_sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in value["query_sha256"])
            or not isinstance(value.get("saved_to"), str)
        ):
            raise PatsnapMcpError("mcp_protocol_error")
        expected = required
        if value["probe"]:
            if set(value) != expected:
                raise PatsnapMcpError("mcp_protocol_error")
        elif (
            not isinstance(value.get("returned_results"), int)
            or isinstance(value["returned_results"], bool)
            or value["returned_results"] < 0
            or set(value) != expected | {"returned_results"}
        ):
            raise PatsnapMcpError("mcp_protocol_error")
        return value

    def search(self, request: dict) -> dict:
        try:
            request = self._validate_request(request)
            caller_root = self._workspace_caller_root(request)
            value = self._call("search_patents", request, caller_root)
            return {"status": "success", **self._validate_summary(value)}
        except PatsnapMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    def search_patents(self, request: dict) -> dict:
        return self.search(request)

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {"search_patents": self.search_patents}
