import hashlib
import json
import os
import queue
import re
import stat
import subprocess
import threading
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .config import ConfigError


AGENT_ROLES = (
    "coordinator",
    "feature",
    "search",
    "screen",
    "fetch",
    "compare",
    "paper",
    "pscreen",
    "judge",
    "report",
    "amendment-review",
    "reply-review",
    "reply",
)
SKILL_CONTRACT_PATHS = (
    ".agents/skills/patent-workflow/SKILL.md",
    ".agents/skills/patent-workflow/references/attempt-recovery.md",
    ".agents/skills/patent-workflow/references/patent-rounds.md",
    ".agents/skills/patent-evidence-output/SKILL.md",
    ".agents/skills/patent-evidence-output/references/report-output.md",
)
CONTRACT_PATHS = SKILL_CONTRACT_PATHS + tuple(
    f".codex/agents/{role}.toml" for role in AGENT_ROLES
)
PATENT_CONTRACT_SHA256 = "250b5cf292cff1bd87ff45816dbd75f5f26d58462e0a0609370d92efc9d2fb23"
EPO_TOOL_SCHEMA_SHA256 = "ee55512b5c1251a04a2ec9a9b3ca70c2221c1757777d353eb169313f323a10d0"
EPO_TOOLS = {
    "search_patents",
    "get_patent_fulltext",
    "get_patent_abstracts",
    "get_usage_stats",
}
EPO_CREDENTIAL_KEYS = {"EPO_CLIENT_KEY", "EPO_CLIENT_SECRET"}
EPO_ENV_KEYS = {"EPO_CLIENT_KEY", "EPO_CLIENT_SECRET", "PATENT_WORKSPACE_ROOT"}
ROLE_CONTRACTS = {
    "search": (
        ".codex/agents/search.toml",
        ".agents/skills/patent-workflow/references/patent-rounds.md",
    ),
    "screen": (
        ".codex/agents/screen.toml",
        ".agents/skills/patent-workflow/references/patent-rounds.md",
    ),
    "compare": (
        ".agents/skills/patent-workflow/references/attempt-recovery.md",
        ".codex/agents/compare.toml",
    ),
}


class PatentSourceError(ConfigError):
    pass


class EpoMcpError(PatentSourceError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


_EPO_PUBLICATION_NUMBER = re.compile(r"^[A-Z]{2}\d{1,15}[A-Z]\d?$")


def _normalize_epo_publication_number(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = re.sub(r"[\s.-]+", "", unicodedata.normalize("NFKC", value).upper())
    return normalized if _EPO_PUBLICATION_NUMBER.fullmatch(normalized) else None


def _project_epo_abstracts(
    path: Path,
    expected_publication_numbers: list[str],
    prior_art_cutoff_date: str,
) -> tuple[list[dict], list[dict]]:
    try:
        if (
            not isinstance(expected_publication_numbers, list)
            or any(not isinstance(value, str) or not value for value in expected_publication_numbers)
            or not isinstance(prior_art_cutoff_date, str)
            or re.fullmatch(r"\d{8}", prior_art_cutoff_date) is None
        ):
            raise ValueError
        expected_normalized = [
            _normalize_epo_publication_number(value)
            for value in expected_publication_numbers
        ]
        if any(value is None for value in expected_normalized):
            raise ValueError

        with Path(path).open("r", encoding="utf-8") as handle:
            evidence = json.load(handle)
        if (
            not isinstance(evidence, dict)
            or evidence.get("provider") != "epo"
            or evidence.get("tool") != "get_patent_abstracts"
            or evidence.get("schema_version") != "epo-patent-abstracts-evidence-v1"
            or type(evidence.get("evidence_schema_version")) is not int
            or evidence["evidence_schema_version"] != 1
        ):
            raise ValueError
        request = evidence.get("request")
        results = evidence.get("results")
        if (
            not isinstance(request, dict)
            or request.get("publication_numbers") != expected_publication_numbers
            or not isinstance(results, list)
            or len(results) != len(expected_publication_numbers)
        ):
            raise ValueError

        candidates = []
        common_fields = {"requested_publication_number", "status"}
        found_fields = common_fields | {
            "publication_number", "title", "abstract", "publication_date", "abstract_language",
        }
        unavailable_fields = common_fields | {
            "publication_number", "title", "publication_date", "abstract_language",
        }
        for expected, expected_normalized_value, item in zip(
            expected_publication_numbers, expected_normalized, results
        ):
            if not isinstance(item, dict) or item.get("requested_publication_number") != expected:
                raise ValueError
            status = item.get("status")
            if status == "found":
                if not common_fields <= set(item) or not set(item) <= found_fields:
                    raise ValueError
                publication = _normalize_epo_publication_number(item.get("publication_number"))
                if publication != expected_normalized_value:
                    raise ValueError
                if any(
                    not isinstance(item.get(field), str) or not item[field].strip()
                    for field in ("title", "abstract")
                ):
                    raise ValueError
                publication_date = item.get("publication_date")
                if (
                    not isinstance(publication_date, str)
                    or re.fullmatch(r"\d{8}", publication_date) is None
                    or publication_date >= prior_art_cutoff_date
                ):
                    raise ValueError
                if "abstract_language" in item and (
                    not isinstance(item["abstract_language"], str)
                    or not item["abstract_language"].strip()
                ):
                    raise ValueError
                candidates.append({
                    "doc_id": publication,
                    "title": item["title"],
                    "abstract": item["abstract"],
                    "publication_date": publication_date,
                })
            elif status in {"publication_not_found", "abstract_unavailable"}:
                if not common_fields <= set(item) or not set(item) <= unavailable_fields:
                    raise ValueError
                if "publication_number" in item:
                    publication = _normalize_epo_publication_number(item["publication_number"])
                    if publication != expected_normalized_value:
                        raise ValueError
                for field in ("title", "abstract_language"):
                    if field in item and (
                        not isinstance(item[field], str) or not item[field].strip()
                    ):
                        raise ValueError
                if "publication_date" in item and (
                    not isinstance(item["publication_date"], str)
                    or re.fullmatch(r"\d{8}", item["publication_date"]) is None
                ):
                    raise ValueError
            else:
                raise ValueError
        return candidates, results
    except (OSError, TypeError, UnicodeError, ValueError) as error:
        raise EpoMcpError("epo_abstract_evidence_invalid") from error


def project_epo_abstract_candidates(
    path: Path,
    expected_publication_numbers: list[str],
    prior_art_cutoff_date: str,
) -> list[dict]:
    return _project_epo_abstracts(
        path, expected_publication_numbers, prior_art_cutoff_date,
    )[0]


def project_epo_abstract_enrichment(
    path: Path,
    expected_publication_numbers: list[str],
    prior_art_cutoff_date: str,
) -> tuple[list[dict], list[dict]]:
    return _project_epo_abstracts(
        path, expected_publication_numbers, prior_art_cutoff_date,
    )


@dataclass(frozen=True, repr=False)
class PatentSource:
    command: tuple[str, ...]
    environment: dict[str, str]
    prompts: dict[str, str]
    contract_sha256: str

    def __repr__(self) -> str:
        return "PatentSource(command=<source-managed>, environment=<redacted>)"


@dataclass(frozen=True, repr=False)
class PatentContracts:
    prompts: dict[str, str]
    contract_sha256: str

    def __repr__(self) -> str:
        return "PatentContracts(prompts=<source-managed>)"


def _source_file(root: Path, relative: str) -> Path:
    path = root / relative
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise PatentSourceError("patent_source_unavailable") from None
    if path.is_symlink() or not resolved.is_file() or not resolved.is_relative_to(root):
        raise PatentSourceError("patent_source_unavailable")
    return resolved


def contract_sha256(root: Path) -> str:
    try:
        root = root.resolve(strict=True)
    except OSError:
        raise PatentSourceError("patent_source_unavailable") from None
    digest = hashlib.sha256()
    try:
        for relative in CONTRACT_PATHS:
            digest.update(relative.encode())
            digest.update(b"\0")
            digest.update(_source_file(root, relative).read_bytes())
            digest.update(b"\0")
    except OSError:
        raise PatentSourceError("patent_source_unavailable") from None
    return digest.hexdigest()


def _contract_text(root: Path, relative: str) -> str:
    try:
        text = _source_file(root, relative).read_text(encoding="utf-8")
        if relative.endswith(".toml"):
            instructions = tomllib.loads(text).get("developer_instructions")
            if not isinstance(instructions, str) or not instructions.strip():
                raise ValueError
            return instructions
        return text
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, ValueError):
        raise PatentSourceError("patent_source_unavailable") from None


def load_patent_contracts(
    root: Path,
    *,
    expected_contract_sha256: str = PATENT_CONTRACT_SHA256,
) -> PatentContracts:
    try:
        root = root.resolve(strict=True)
    except OSError:
        raise PatentSourceError("patent_source_unavailable") from None
    if not root.is_dir():
        raise PatentSourceError("patent_source_unavailable")
    actual = contract_sha256(root)
    if actual != expected_contract_sha256:
        raise PatentSourceError("patent_source_contract_mismatch")
    texts = {relative: _contract_text(root, relative) for relative in CONTRACT_PATHS}
    prompts = {
        role: "\n\n".join(texts[relative] for relative in paths)
        for role, paths in ROLE_CONTRACTS.items()
    }
    return PatentContracts(prompts, actual)


def load_patent_source(
    root: Path,
    *,
    codex_config: Path | None = None,
    expected_contract_sha256: str = PATENT_CONTRACT_SHA256,
) -> PatentSource:
    contracts = load_patent_contracts(
        root, expected_contract_sha256=expected_contract_sha256,
    )
    root = root.resolve(strict=True)
    epo_configs = []
    if codex_config is not None:
        configs = [codex_config]
    else:
        configs = []
        codex_home = os.environ.get("CODEX_HOME")
        if codex_home and Path(codex_home).is_absolute():
            configs.append(Path(codex_home) / "config.toml")
        configs.append(Path.home() / ".codex-patent-cli/config.toml")
    for config in configs:
        try:
            settings = tomllib.loads(config.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            raise PatentSourceError("patent_source_mcp_unavailable") from None
        servers = settings.get("mcp_servers") if isinstance(settings, dict) else None
        if isinstance(servers, dict) and isinstance(servers.get("epo"), dict):
            epo_configs.append(servers["epo"])
    binary = _source_file(root, "mcp_servers_mac/epo-ops-mcp/epo-ops-mcp")
    try:
        launcher = _source_file(root, "scripts/mcp_launcher.py")
    except PatentSourceError:
        launcher = None
    epo = None
    for candidate in epo_configs:
        command, arguments, environment = (
            candidate.get("command"), candidate.get("args", []), candidate.get("env")
        )
        if (
            candidate.get("type") not in {None, "stdio"}
            or not isinstance(command, str)
            or not isinstance(arguments, list)
            or any(not isinstance(value, str) for value in arguments)
            or not isinstance(environment, dict)
            or not EPO_CREDENTIAL_KEYS <= set(environment)
            or any(
                not isinstance(environment[key], str) or not environment[key]
                for key in EPO_CREDENTIAL_KEYS
            )
        ):
            continue
        try:
            command_path = Path(command).resolve(strict=True)
            direct = command_path == binary and EPO_ENV_KEYS <= set(environment)
            launched = (
                launcher is not None
                and len(arguments) == 4
                and Path(arguments[0]).resolve(strict=True) == launcher
                and arguments[1:3] == ["epo", "--"]
                and Path(arguments[3]).resolve(strict=True) == binary
                and command_path.is_file()
                and os.access(command_path, os.X_OK)
            )
            if direct or launched:
                keys = EPO_ENV_KEYS if direct else EPO_CREDENTIAL_KEYS
                epo = ((str(command_path), *arguments), {
                    key: environment[key] for key in keys
                })
                break
        except OSError:
            continue
    if epo is None or not stat.S_ISREG(binary.stat().st_mode) or not os.access(binary, os.X_OK):
        raise PatentSourceError("patent_source_mcp_unavailable")
    command, environment = epo
    return PatentSource(
        command, environment, contracts.prompts, contracts.contract_sha256,
    )


class EpoMcpClient:
    def __init__(self, source: PatentSource, timeout_seconds: int = 90):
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
            raise EpoMcpError("epo_process_failed")
        stdout = self.process.stdout
        output: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(target=lambda: output.put(stdout.readline()), daemon=True).start()
        try:
            line = output.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self.close()
            raise EpoMcpError("mcp_timeout") from None
        if not line:
            self.close()
            raise EpoMcpError("epo_process_failed")
        return line

    def _exchange(self, method: str, params: dict) -> object:
        if self.process is None or self.process.stdin is None:
            raise EpoMcpError("epo_process_failed")
        self.request_id += 1
        request_id = self.request_id
        try:
            self.process.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
            }) + "\n")
            self.process.stdin.flush()
            response = json.loads(self._line())
        except EpoMcpError:
            raise
        except (BrokenPipeError, OSError):
            self.close()
            raise EpoMcpError("epo_process_failed") from None
        except (UnicodeError, json.JSONDecodeError):
            self.close()
            raise EpoMcpError("mcp_protocol_error") from None
        if (
            not isinstance(response, dict)
            or response.get("jsonrpc") != "2.0"
            or response.get("id") != request_id
        ):
            self.close()
            raise EpoMcpError("mcp_protocol_error")
        if response.get("error") is not None:
            raise EpoMcpError("mcp_rpc_error")
        if "result" not in response:
            raise EpoMcpError("mcp_protocol_error")
        return response["result"]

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
            raise EpoMcpError("patent_source_mcp_unavailable") from None
        try:
            self._exchange("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "patent-review", "version": "0.1.0"},
            })
            result = self._exchange("tools/list", {})
            tools = {
                tool.get("name"): tool.get("inputSchema")
                for tool in result.get("tools", [])
                if isinstance(tool, dict) and tool.get("name") in EPO_TOOLS
            } if isinstance(result, dict) else {}
            schema = hashlib.sha256(
                json.dumps(tools, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if set(tools) != EPO_TOOLS or schema != EPO_TOOL_SCHEMA_SHA256:
                raise EpoMcpError("mcp_tool_contract_mismatch")
        except Exception:
            self.close()
            raise

    def _call(self, name: str, arguments: dict) -> dict:
        self._start()
        result = self._exchange("tools/call", {"name": name, "arguments": arguments})
        if not isinstance(result, dict):
            raise EpoMcpError("mcp_protocol_error")
        if result.get("isError") is True:
            content = result.get("content")
            text = (
                content[0].get("text")
                if isinstance(content, list)
                and len(content) == 1
                and isinstance(content[0], dict)
                else None
            )
            raise EpoMcpError(
                "epo_cql_invalid"
                if name == "search_patents"
                and isinstance(text, str)
                and text.startswith("CQL ")
                else "epo_tool_failed"
            )
        content = result.get("content")
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "text"
            or not isinstance(content[0].get("text"), str)
        ):
            raise EpoMcpError("mcp_protocol_error")
        try:
            value = json.loads(content[0]["text"])
        except json.JSONDecodeError:
            raise EpoMcpError("mcp_protocol_error") from None
        if not isinstance(value, dict):
            raise EpoMcpError("mcp_protocol_error")
        return value

    def search(self, request: dict) -> dict:
        try:
            if set(request) != {"keywords", "max_results", "pub_date_before"}:
                raise EpoMcpError("invalid_tool_args")
            value = self._call("search_patents", request)
            results = value.get("results")
            if not isinstance(results, list) or not isinstance(value.get("total_results"), int):
                raise EpoMcpError("mcp_protocol_error")
            return {
                "status": "success",
                "total_results": value["total_results"],
                "results": [
                    {
                        "doc_id": item.get("id"),
                        "title": item.get("title"),
                        "abstract": item.get("abstract"),
                        "publication_date": item.get("publication_date"),
                    }
                    for item in results if isinstance(item, dict)
                ],
            }
        except EpoMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    def abstracts(self, request: dict) -> dict:
        try:
            required = {"publication_numbers", "output_file", "workspace_root"}
            if (
                not isinstance(request, dict)
                or set(request) != required
                or not isinstance(request["publication_numbers"], list)
                or not request["publication_numbers"]
                or any(not isinstance(value, str) for value in request["publication_numbers"])
                or any(
                    not isinstance(request[name], str) or not request[name]
                    for name in ("output_file", "workspace_root")
                )
            ):
                raise EpoMcpError("invalid_tool_args")
            value = self._call("get_patent_abstracts", request)
            response_fields = {"provider", "tool", "input_count", "batch_count", "saved_to"}
            if (
                not isinstance(value, dict)
                or set(value) != response_fields
                or value.get("provider") != "epo"
                or value.get("tool") != "get_patent_abstracts"
                or not isinstance(value.get("input_count"), int)
                or isinstance(value.get("input_count"), bool)
                or value["input_count"] != len(request["publication_numbers"])
                or not isinstance(value.get("batch_count"), int)
                or isinstance(value.get("batch_count"), bool)
                or value["batch_count"] != (len(request["publication_numbers"]) + 99) // 100
                or not isinstance(value.get("saved_to"), str)
                or value["saved_to"] != request["output_file"]
            ):
                raise EpoMcpError("mcp_protocol_error")
            return {"status": "success", **value}
        except EpoMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    def usage_stats(self, request: dict) -> dict:
        try:
            if (
                not isinstance(request, dict)
                or set(request) != {"time_range"}
                or not isinstance(request["time_range"], str)
                or not request["time_range"].strip()
            ):
                raise EpoMcpError("invalid_tool_args")
            value = self._call("get_usage_stats", request)
            required = {
                "time_range", "total_bytes", "total_mb", "total_messages",
                "entries_count", "entries",
            }
            entry_fields = {
                "Timestamp", "TotalResponseSize", "MessageCount", "Service",
            }
            if (
                set(value) != required
                or not isinstance(value["time_range"], str)
                or value["time_range"] != request["time_range"]
                or not isinstance(value["total_bytes"], int)
                or isinstance(value["total_bytes"], bool)
                or not isinstance(value["total_mb"], str)
                or not isinstance(value["total_messages"], int)
                or isinstance(value["total_messages"], bool)
                or not isinstance(value["entries_count"], int)
                or isinstance(value["entries_count"], bool)
                or not isinstance(value["entries"], list)
                or value["entries_count"] != len(value["entries"])
                or any(
                    not isinstance(entry, dict)
                    or set(entry) != entry_fields
                    or not isinstance(entry["Timestamp"], int)
                    or isinstance(entry["Timestamp"], bool)
                    or not isinstance(entry["TotalResponseSize"], int)
                    or isinstance(entry["TotalResponseSize"], bool)
                    or not isinstance(entry["MessageCount"], int)
                    or isinstance(entry["MessageCount"], bool)
                    or not isinstance(entry["Service"], str)
                    for entry in value["entries"]
                )
            ):
                raise EpoMcpError("mcp_protocol_error")
            return {"status": "success", **value}
        except EpoMcpError as error:
            return {"status": "failed", "error_class": error.error_class}

    @staticmethod
    def _sections(fulltext: str) -> dict[str, str]:
        sections: dict[str, list[str]] = {}
        current: str | None = None
        for line in fulltext.splitlines():
            heading = re.sub(r"[\s【】\[\]（）()：:]+", "", line).casefold()
            if heading in {"权利要求", "权利要求书", "claims", "claim"}:
                current = "claims"
            elif heading in {"说明书", "说明书正文", "description", "descriptions"}:
                current = "description"
            elif current is not None:
                sections.setdefault(current, []).append(line)
        return {
            name: "\n".join(lines).strip()
            for name, lines in sections.items()
            if "\n".join(lines).strip()
        }

    def fetch(self, request: dict) -> dict:
        try:
            if set(request) != {"doc_id"} or not isinstance(request["doc_id"], str):
                raise EpoMcpError("invalid_tool_args")
            value = self._call("get_patent_fulltext", request)
            fulltext = value.get("fulltext")
            if value.get("doc_id") != request["doc_id"] or not isinstance(fulltext, str):
                raise EpoMcpError("mcp_protocol_error")
            sections = self._sections(fulltext)
            return {
                "status": "success",
                "doc_id": request["doc_id"],
                "source_format": "epo",
                "complete": all(sections.get(name) for name in ("description", "claims")),
                "sections": sections,
                "evidence_ref": "https://ops.epo.org/3.2/rest-services/published-data",
                "raw_fulltext": fulltext,
                "fulltext": f"# {request['doc_id']}\n\n{fulltext}",
            }
        except EpoMcpError as error:
            return {"status": "failed", "error_class": error.error_class}
