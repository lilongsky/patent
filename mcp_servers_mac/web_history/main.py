#!/usr/bin/env python3
"""Historical web evidence MCP service.

The service deliberately keeps its public surface small.  ``check_web_history``
queries Wayback CDX, verifies an actual timestamped replay, and falls back to
Common Crawl's collection index plus an exact byte range from a WARC/ARC file.
The result is a compact receipt; page bodies are always written as immutable
artifacts below the explicit caller supplied artifact directory.

This module is synchronous so the stdio adapter remains usable by the small
MCP launchers in this repository.  Network access is through ``httpx`` and all
provider/network failures are recorded in the receipt instead of being
silently turned into an empty archive result.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email.utils
import gzip
import hashlib
import html
import io
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx


# Make direct ``python mcp_servers_mac/web_history/main.py`` work without an
# installed package.  The launcher binds the caller root in the environment;
# this import only resolves the shared path validator, never a global config.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from mcp_workspace import WorkspaceError, validate_workspace_root
except ModuleNotFoundError as exc:  # pragma: no cover - a broken local checkout
    raise RuntimeError("mcp_workspace.py is required for the web history service") from exc


TOOL_NAME = "check_web_history"
PUBLIC_TOOL_NAME = "mcp__web_history__check_web_history"
SERVER_NAME = "web_history"
SCHEMA_VERSION = 1
CONTRACT_VERSION = 1
DEFAULT_TIMEZONE = "Asia/Shanghai"
WAYBACK_CDX_URL = "https://web.archive.org/cdx/search/cdx"
WAYBACK_REPLAY_BASE = "https://web.archive.org/web"
CC_COLLECTIONS_URL = "https://index.commoncrawl.org/collinfo.json"
CC_DATA_BASE = "https://data.commoncrawl.org"
CC_BATCH_LIMIT = 12
CC_CAPTURE_LIMIT = 3
WAYBACK_CAPTURE_LIMIT = 3
DEFAULT_HTTP_TIMEOUT = 30.0
DEFAULT_TIME_SLICE_SECONDS = 30.0
DEFAULT_CC_MIN_INTERVAL_SECONDS = 1.0
MAX_INDEX_BYTES = 8 * 1024 * 1024
MAX_CAPTURE_BYTES = 64 * 1024 * 1024
MAX_ERROR_TEXT = 1200

_HTTP_HEADERS = {
    "User-Agent": "codex-web-history/1.0 (historical evidence; respectful client)",
    "Accept": "application/json, text/html, text/plain, application/pdf, */*;q=0.1",
}


class HistoryServiceError(RuntimeError):
    """A local input, path, artifact, or protocol error."""


class ProviderTransportError(RuntimeError):
    """A provider request could not be completed."""


class ProviderResponseError(RuntimeError):
    """A provider returned a response that cannot be used as an index/capture."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_error(value: Any, *, limit: int = MAX_ERROR_TEXT) -> str:
    text = str(value).replace("\x00", "")
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _write_immutable_bytes(path: Path, data: bytes) -> str:
    """Write ``data`` once, preserving an identical pre-existing artifact.

    A hard link from an O_EXCL temporary file publishes the artifact without a
    replace window.  If a continuation reaches an already published artifact,
    its exact hash is checked and the existing file is retained.
    """

    digest = _sha256_bytes(data)
    if os.path.lexists(path):
        if not _is_regular_file(path):
            raise HistoryServiceError(f"artifact path is not an immutable regular file: {path}")
        if _sha256_file(path) != digest:
            raise HistoryServiceError(f"artifact already exists with a different hash: {path.name}")
        return digest
    parent = path.parent
    if not parent.is_dir():
        raise HistoryServiceError(f"artifact parent does not exist: {parent}")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(parent, flags)
    except OSError as exc:
        raise HistoryServiceError("artifact parent is not a stable directory") from exc
    temporary_name = f".{path.name}.{secrets.token_hex(12)}.tmp"
    temporary_fd = -1
    try:
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_fd,
        )
        with os.fdopen(temporary_fd, "wb") as handle:
            temporary_fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(
                temporary_name,
                path.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            # A concurrent continuation may have won the publication race.
            if not _is_regular_file(path) or _sha256_file(path) != digest:
                raise HistoryServiceError(f"artifact already exists with a different hash: {path.name}")
        os.fsync(parent_fd)
    finally:
        if temporary_fd >= 0:
            os.close(temporary_fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary_name, dir_fd=parent_fd)
        os.close(parent_fd)
    return digest


def _write_immutable_json(path: Path, value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return _write_immutable_bytes(path, text.encode("utf-8"))


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve(strict=False).relative_to(root.resolve(strict=True)).as_posix()
    except ValueError as exc:
        raise HistoryServiceError(f"artifact path escaped workspace_root: {path}") from exc


def _parse_date(value: Any, parameter: str, *, compact_only: bool = False) -> date:
    if not isinstance(value, str):
        raise HistoryServiceError(f"{parameter} must be a date string")
    raw = value.strip()
    if compact_only and not re.fullmatch(r"\d{8}", raw):
        raise HistoryServiceError(f"{parameter} must use YYYYMMDD")
    normalized = raw.replace("-", "")
    if not re.fullmatch(r"\d{8}", normalized):
        raise HistoryServiceError(f"{parameter} must use YYYYMMDD or YYYY-MM-DD")
    try:
        return date(int(normalized[:4]), int(normalized[4:6]), int(normalized[6:8]))
    except ValueError as exc:
        raise HistoryServiceError(f"{parameter} is not a calendar date") from exc


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _timestamp_datetime(timestamp: str) -> datetime | None:
    if not isinstance(timestamp, str) or not re.fullmatch(r"\d{14}", timestamp):
        return None
    try:
        return datetime.strptime(timestamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _timestamp_from_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")


@dataclass(frozen=True)
class QueryBounds:
    start_utc: datetime | None
    end_utc: datetime
    timezone_name: str
    prior_cutoff_date: date
    claimed_date: date | None

    @property
    def valid(self) -> bool:
        return self.start_utc is None or self.start_utc < self.end_utc

    def includes(self, timestamp: str) -> bool:
        value = _timestamp_datetime(timestamp)
        if value is None or value >= self.end_utc:
            return False
        return self.start_utc is None or value >= self.start_utc

    def as_dict(self) -> dict[str, Any]:
        local_start = self.start_utc.astimezone(ZoneInfo(self.timezone_name)).isoformat() if self.start_utc else None
        end_local = self.end_utc.astimezone(ZoneInfo(self.timezone_name)).isoformat()
        return {
            "start_utc": _iso_utc(self.start_utc) if self.start_utc else None,
            "end_utc_exclusive": _iso_utc(self.end_utc),
            "start_local": local_start,
            "end_local_exclusive": end_local,
            "exclusive_end": True,
        }


def _build_bounds(
    prior_art_cutoff_date: str,
    mode: str,
    claimed_publication_date: str | None,
    timezone_name: str,
) -> QueryBounds:
    cutoff = _parse_date(prior_art_cutoff_date, "prior_art_cutoff_date", compact_only=True)
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HistoryServiceError(f"cutoff_timezone is not a valid IANA timezone: {timezone_name!r}") from exc
    end_local = datetime.combine(cutoff, datetime.min.time(), tzinfo=zone)
    claimed: date | None = None
    if mode == "corroborate_claimed_date":
        if claimed_publication_date is None or not str(claimed_publication_date).strip():
            raise HistoryServiceError("claimed_publication_date is required in corroboration mode")
        claimed = _parse_date(claimed_publication_date, "claimed_publication_date")
        start = datetime.combine(claimed, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    else:
        start = None
    return QueryBounds(start, end_local.astimezone(timezone.utc), timezone_name, cutoff, claimed)


def _validate_http_url(value: Any, parameter: str = "url") -> str:
    if not isinstance(value, str) or not value.strip():
        raise HistoryServiceError(f"{parameter} is required")
    original = value.strip()
    parsed = urllib.parse.urlsplit(original)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise HistoryServiceError(f"{parameter} must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password:
        raise HistoryServiceError(f"{parameter} must not contain user info")
    return original


def _archive_lookup_url(value: str) -> str:
    """Return the URL sent to archive indexes, retaining the caller URL elsewhere."""

    parsed = urllib.parse.urlsplit(value)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _normalize_host(host: str) -> str:
    value = host.lower().rstrip(".")
    if value.startswith("www."):
        value = value[4:]
    return value


def _canonical_url_parts(value: str) -> tuple[str, str, str, str]:
    parsed = urllib.parse.urlsplit(value)
    scheme = parsed.scheme.lower()
    host = _normalize_host(parsed.hostname or "")
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    # Treat http/https as equivalent for archive identity checks.  Archive
    # indexes commonly canonicalize one to the other.
    scheme = "httpish"
    authority = host if port is None else f"{host}:{port}"
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return scheme, authority, path, parsed.query


def urls_equivalent(first: str, second: str) -> bool:
    """Compare archive identities while allowing known index canonicalization."""

    try:
        return _canonical_url_parts(first) == _canonical_url_parts(second)
    except ValueError:
        return first == second


def _safe_header_map(headers: Any) -> dict[str, str]:
    result: dict[str, str] = {}
    if headers is None:
        return result
    try:
        iterator = headers.items()
    except AttributeError:
        return result
    for key, value in iterator:
        name = str(key).lower()
        text = _safe_error(value, limit=500)
        if name in {"authorization", "cookie", "set-cookie", "proxy-authorization"}:
            text = "<redacted>"
        result[name] = text
    return result


def _response_status(response: Any) -> int | None:
    value = getattr(response, "status_code", None)
    return int(value) if isinstance(value, int) else None


def _response_headers(response: Any) -> dict[str, str]:
    return _safe_header_map(getattr(response, "headers", None))


def _response_content(response: Any) -> bytes:
    value = getattr(response, "content", b"")
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value or b"")


def _response_url(response: Any) -> str | None:
    value = getattr(response, "url", None)
    if value is None:
        return None
    return str(value)


def _response_http_metadata(response: Any, requested_url: str, retrieved_at: str) -> dict[str, Any]:
    return {
        "requested_url": requested_url,
        "response_url": _response_url(response),
        "http_status": _response_status(response),
        "headers": _response_headers(response),
        "retrieved_at": retrieved_at,
    }


@dataclass
class Deadline:
    seconds: float
    clock: Callable[[], float] = time.monotonic
    started: float = field(default_factory=time.monotonic)

    def expired(self) -> bool:
        return self.seconds >= 0 and self.clock() - self.started >= self.seconds

    def remaining(self) -> float:
        return float("inf") if self.seconds < 0 else max(0.0, self.seconds - (self.clock() - self.started))


def _time_slice_seconds(value: Any = None) -> float:
    if value is not None:
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise HistoryServiceError("time_budget_seconds must be a positive number") from exc
    else:
        raw = os.environ.get("WEB_HISTORY_TIME_SLICE_SECONDS", str(DEFAULT_TIME_SLICE_SECONDS)).strip()
        try:
            result = float(raw)
        except ValueError as exc:
            raise HistoryServiceError("WEB_HISTORY_TIME_SLICE_SECONDS must be a positive number") from exc
    if result <= 0:
        raise HistoryServiceError("time budget must be a positive number")
    return result


def _configured_timeout() -> float:
    raw = os.environ.get("WEB_HISTORY_TIMEOUT_SECONDS", str(DEFAULT_HTTP_TIMEOUT)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise HistoryServiceError("WEB_HISTORY_TIMEOUT_SECONDS must be a positive number") from exc
    if value <= 0:
        raise HistoryServiceError("WEB_HISTORY_TIMEOUT_SECONDS must be a positive number")
    return value


def _artifact_name(prefix: str, value: str, suffix: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value)[:100].strip("._") or "item"
    return f"{prefix}-{safe}-{hashlib.sha256(value.encode('utf-8')).hexdigest()[:12]}{suffix}"


def _artifact_record(
    *,
    root: Path,
    path: Path,
    digest: str,
    kind: str,
    provider: str,
    source_url: str,
    accepted: bool | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": kind,
        "provider": provider,
        "file": _relative(path, root),
        "sha256": digest,
        "source_url": source_url,
    }
    if accepted is not None:
        item["accepted"] = accepted
    if reason:
        item["reason"] = reason
    return item


def _capture_headers(response_headers: Mapping[str, str]) -> dict[str, str]:
    return dict(response_headers)


def _charset(headers: Mapping[str, str]) -> str:
    match = re.search(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]+)", headers.get("content-type", ""), re.I)
    return match.group(1) if match else "utf-8"


def _decode_text(body: bytes, headers: Mapping[str, str]) -> tuple[str, str]:
    encoding = _charset(headers)
    try:
        return body.decode(encoding), encoding
    except (LookupError, UnicodeDecodeError):
        try:
            return body.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            return body.decode("utf-8", errors="replace"), "utf-8-replace"


def _strip_html_to_text(value: str) -> str:
    # Small dependency-free fallback for environments where markdownify is not
    # installed despite the isolated manifest.  This intentionally keeps
    # visible text only and does not claim to preserve page structure.
    value = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1\s*>", " ", value)
    value = re.sub(r"(?is)<br\s*/?>", "\n", value)
    value = re.sub(r"(?is)</(p|div|li|h[1-6]|tr|section|article)\s*>", "\n", value)
    value = re.sub(r"(?is)<[^>]+>", " ", value)
    return re.sub(r"[ \t]+", " ", html.unescape(value)).strip()


def html_to_markdown(value: str) -> str:
    try:
        from markdownify import markdownify  # type: ignore
    except ImportError as exc:
        raise HistoryServiceError("markdownify dependency is unavailable; HTML cannot be normalized") from exc
    try:
        result = markdownify(value, heading_style="ATX", strip=["script", "style", "noscript", "template"])
    except Exception as exc:
        raise HistoryServiceError(f"HTML to Markdown conversion failed: {_safe_error(exc)}") from exc
    return re.sub(r"\n{3,}", "\n\n", result).strip() + "\n" if result.strip() else ""


def _looks_like_pdf(body: bytes, headers: Mapping[str, str]) -> bool:
    return body.startswith(b"%PDF-") or "application/pdf" in headers.get("content-type", "").lower()


def _body_kind(body: bytes, headers: Mapping[str, str]) -> str:
    content_type = headers.get("content-type", "").lower()
    if _looks_like_pdf(body, headers):
        return "pdf"
    if "html" in content_type or re.search(br"<\s*(?:!doctype\s+html|html\b)", body[:1024], re.I):
        return "html"
    if "text/" in content_type or "json" in content_type or "xml" in content_type:
        return "text"
    # A textual body without a declared media type is common in old archives.
    sample = body[:4096]
    if sample and b"\x00" not in sample:
        try:
            sample.decode("utf-8")
            return "text"
        except UnicodeDecodeError:
            pass
    return "binary"


def _shell_or_error_reason(body: bytes, headers: Mapping[str, str], *, provider: str) -> str | None:
    if not body:
        return "empty_body"
    if len(body) >= MAX_CAPTURE_BYTES:
        return "capture_size_limit"
    kind = _body_kind(body, headers)
    if kind not in {"html", "text"}:
        return None if kind == "pdf" else "unreadable_binary"
    text, _ = _decode_text(body, headers)
    folded = text.lower()
    if provider == "wayback" and (
        re.search(r"(?:id|class)\s*=\s*[\"'][^\"']*(?:wm-ipp|wayback-toolbar)", folded)
        or "web.archive.org/_static/" in folded
        or "__wm.init" in folded
    ):
        return "archive_shell"
    title_match = re.search(r"<title[^>]*>(.*?)</title\s*>", text, re.I | re.S)
    title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip().lower() if title_match else ""
    marker = f" {title} {folded[:10000]} "
    if re.search(r"\b(?:404|403|500|502|503)\b", title) or re.search(
        r"\b(?:not found|page not found|access denied|forbidden|internal server error|bad gateway|captcha|robot check)\b",
        title,
    ):
        return "error_shell"
    if re.search(r"\b(?:sign in|log in|login required|please log in|authentication required)\b", title):
        return "login_shell"
    # Login/error pages often lack a useful title.  Require multiple signals
    # to avoid discarding a legitimate page that merely mentions a login.
    if re.search(r"<form[^>]+(?:login|signin|sign-in|authenticate)", folded) and re.search(
        r"\b(?:password|username|email)\b", marker
    ):
        return "login_shell"
    return None


def _decode_http_body(body: bytes, headers: Mapping[str, str]) -> bytes:
    encoding = headers.get("content-encoding", "").lower()
    if "gzip" in encoding:
        try:
            return gzip.decompress(body)
        except (OSError, EOFError):
            return body
    return body


def _write_content_artifacts(
    *,
    root: Path,
    artifact_dir: Path,
    prefix: str,
    body: bytes,
    headers: Mapping[str, str],
    provider: str,
    source_url: str,
    artifact_sink: list[dict[str, Any]],
    raw_artifact: tuple[str, str] | None = None,
) -> tuple[str, str, str | None, str | None, str]:
    """Publish body/content/optional Markdown and return path/hash metadata."""

    decoded_body = _decode_http_body(body, headers)
    kind = _body_kind(decoded_body, headers)
    if raw_artifact is None:
        raw_path = artifact_dir / f"{prefix}.raw"
        raw_hash = _write_immutable_bytes(raw_path, body)
        artifact_sink.append(_artifact_record(root=root, path=raw_path, digest=raw_hash, kind="raw_capture", provider=provider, source_url=source_url))
        raw_file_rel = _relative(raw_path, root)
    else:
        raw_file_rel, raw_hash = raw_artifact

    if kind == "pdf":
        content_path = artifact_dir / f"{prefix}.pdf"
        content_hash = _write_immutable_bytes(content_path, decoded_body)
        artifact_sink.append(_artifact_record(root=root, path=content_path, digest=content_hash, kind="decoded_content", provider=provider, source_url=source_url))
        return _relative(content_path, root), content_hash, None, None, kind

    extension = "html" if kind == "html" else "txt"
    text, encoding = _decode_text(decoded_body, headers)
    content_bytes = text.encode("utf-8")
    content_path = artifact_dir / f"{prefix}.{extension}"
    content_hash = _write_immutable_bytes(content_path, content_bytes)
    artifact_sink.append(_artifact_record(root=root, path=content_path, digest=content_hash, kind="decoded_content", provider=provider, source_url=source_url))
    markdown_path_rel: str | None = None
    markdown_hash: str | None = None
    if kind == "html":
        markdown = html_to_markdown(text)
        if markdown:
            markdown_path = artifact_dir / f"{prefix}.md"
            markdown_hash = _write_immutable_bytes(markdown_path, markdown.encode("utf-8"))
            markdown_path_rel = _relative(markdown_path, root)
            artifact_sink.append(_artifact_record(root=root, path=markdown_path, digest=markdown_hash, kind="markdown", provider=provider, source_url=source_url))
    return _relative(content_path, root), content_hash, markdown_path_rel, markdown_hash, kind


def _write_http_metadata_artifact(
    *,
    root: Path,
    artifact_dir: Path,
    prefix: str,
    metadata: Mapping[str, Any],
    provider: str,
    source_url: str,
    artifact_sink: list[dict[str, Any]],
) -> tuple[str, str]:
    path = artifact_dir / f"{prefix}.http.json"
    digest = _write_immutable_json(path, dict(metadata))
    artifact_sink.append(_artifact_record(root=root, path=path, digest=digest, kind="http_metadata", provider=provider, source_url=source_url))
    return _relative(path, root), digest


class TimeSliceExpired(RuntimeError):
    """The service reached its bounded execution slice."""


def _retry_after_seconds(value: str | None, *, now: Callable[[], float] = time.time) -> float | None:
    if not value:
        return None
    raw = value.strip()
    try:
        delay = float(raw)
        return max(0.0, delay)
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, parsed.timestamp() - now())
    except (TypeError, ValueError, OverflowError):
        return None


class CCRateLimiter:
    """Serialize Common Crawl requests per host across service processes.

    The tiny state file contains only a next-allowed timestamp and lives in a
    temporary directory.  It is not a configuration source and never stores a
    page or index response.  ``flock`` keeps multiple MCP processes using the
    same host from issuing simultaneous requests.
    """

    def __init__(
        self,
        host: str = "index.commoncrawl.org",
        *,
        interval_seconds: float | None = None,
        state_dir: str | Path | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.host = _normalize_host(host)
        if interval_seconds is None:
            raw = os.environ.get("WEB_HISTORY_CC_MIN_INTERVAL_SECONDS", str(DEFAULT_CC_MIN_INTERVAL_SECONDS)).strip()
            try:
                interval_seconds = float(raw)
            except ValueError:
                interval_seconds = DEFAULT_CC_MIN_INTERVAL_SECONDS
        self.interval_seconds = max(0.0, float(interval_seconds))
        self.sleeper = sleeper
        self.clock = clock
        base = Path(state_dir) if state_dir is not None else Path(tempfile.gettempdir()) / "codex-web-history-rate"
        base.mkdir(parents=True, exist_ok=True)
        token = hashlib.sha256(self.host.encode("utf-8")).hexdigest()[:24]
        self.path = base / f"cc-{token}.lock"
        self._handle: Any = None

    def _open(self) -> Any:
        return self.path.open("a+", encoding="ascii")

    @contextlib.contextmanager
    def slot(self, retry_after: float | None = None, *, deadline: Deadline | None = None) -> Iterator[None]:
        handle = self._open()
        self._handle = handle
        locked = False
        try:
            try:
                import fcntl
            except ImportError as exc:  # pragma: no cover - this service targets macOS
                raise HistoryServiceError("fcntl is required for the Common Crawl cross-process limiter") from exc
            try:
                while not locked:
                    if deadline is not None and deadline.expired():
                        raise TimeSliceExpired("time_slice")
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                    except BlockingIOError:
                        self.sleeper(min(0.05, deadline.remaining()) if deadline else 0.05)
            except OSError as exc:
                raise HistoryServiceError("could not acquire the Common Crawl cross-process limiter") from exc
            handle.seek(0)
            raw = handle.read().strip()
            try:
                next_allowed = float(raw)
            except ValueError:
                next_allowed = 0.0
            now = self.clock()
            wait_for = max(0.0, next_allowed - now, retry_after or 0.0)
            if wait_for:
                if deadline is not None and wait_for >= deadline.remaining():
                    # Leave the provider's future timestamp intact for a resume.
                    raise TimeSliceExpired("time_slice")
                self.sleeper(wait_for)
            if deadline is not None and deadline.expired():
                raise TimeSliceExpired("time_slice")
            yield
            next_value = self.clock() + self.interval_seconds
            if retry_after:
                next_value = max(next_value, self.clock() + retry_after)
            handle.seek(0)
            handle.truncate(0)
            handle.write(f"{next_value:.6f}\n")
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            if locked:
                with contextlib.suppress(Exception):
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
            self._handle = None


@dataclass
class CaptureCandidate:
    provider: str
    timestamp: str
    indexed_url: str
    digest: str | None = None
    mime_type: str | None = None
    status: int | None = None
    length: int | None = None
    offset: int | None = None
    filename: str | None = None
    collection_id: str | None = None
    index_url: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def identity_key(self) -> str:
        if self.digest:
            return f"digest:{self.digest}"
        return "capture:" + "|".join(
            str(value or "") for value in (self.timestamp, self.indexed_url, self.filename, self.offset, self.length)
        )


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    return str(value)


def _parse_index_json(raw: bytes) -> Any:
    if len(raw) > MAX_INDEX_BYTES:
        raise ProviderResponseError("index response exceeded size limit")
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
    if not text:
        return []
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _reject_html_index(raw: bytes, headers: Mapping[str, str] | None = None) -> None:
    """Reject a proxy/login/error page returned with HTTP 200 for an index."""

    content_type = (headers or {}).get("content-type", "").lower()
    sample = raw[:4096].lstrip().lower()
    if "html" in content_type or sample.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        raise ProviderResponseError("index returned an HTML/error shell")


def _parse_wayback_cdx(raw: bytes, requested_url: str | None = None) -> list[CaptureCandidate]:
    _reject_html_index(raw)
    payload = _parse_index_json(raw)
    if payload is None:
        raise ProviderResponseError("Wayback CDX response is not valid JSON")
    if not isinstance(payload, list):
        raise ProviderResponseError("Wayback CDX response must be a JSON array")
    rows: list[Any] = list(payload)
    if not rows:
        return []
    header: list[str] | None = None
    if isinstance(rows[0], list) and rows[0] and all(isinstance(item, str) for item in rows[0]):
        values = [str(item).lower() for item in rows[0]]
        if "timestamp" in values and "original" in values:
            header = values
            rows = rows[1:]
    if header is None:
        raise ProviderResponseError("Wayback CDX response lacks its field header")
    result: list[CaptureCandidate] = []
    for row in rows:
        if isinstance(row, list):
            values = list(row)
            fields = header
            mapped = {fields[i]: values[i] for i in range(min(len(fields), len(values)))}
            timestamp = _as_str(mapped.get("timestamp"))
            original = _as_str(mapped.get("original", mapped.get("url")))
            status = _as_int(mapped.get("statuscode", mapped.get("status")))
            mime = _as_str(mapped.get("mimetype", mapped.get("mime")))
            digest = _as_str(mapped.get("digest"))
            length = _as_int(mapped.get("length"))
            offset = _as_int(mapped.get("offset"))
            filename = _as_str(mapped.get("filename"))
            extra = mapped
        else:
            raise ProviderResponseError("Wayback CDX row is not a field array")
        if not timestamp or _timestamp_datetime(timestamp) is None or not original:
            raise ProviderResponseError("Wayback CDX row lacks a valid timestamp or original URL")
        if requested_url and not urls_equivalent(original, requested_url):
            # CDX exact can still return a canonical identity.  Keep it only
            # when the canonicalized forms match; unrelated wildcard results
            # must never be replayed as this page.
            continue
        if status is not None and status != 200:
            continue
        result.append(CaptureCandidate("wayback", timestamp, original, digest, mime, status, length, offset, filename, extra=extra))
    result.sort(key=lambda item: item.timestamp, reverse=True)
    return result


def _parse_cc_index(raw: bytes, requested_url: str | None = None, collection_id: str | None = None, index_url: str | None = None) -> list[CaptureCandidate]:
    if len(raw) > MAX_INDEX_BYTES:
        raise ProviderResponseError("Common Crawl index response exceeded size limit")
    candidates: list[CaptureCandidate] = []
    _reject_html_index(raw)
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return []
    # Common Crawl's CDX endpoint is JSON-lines.  Parse each declared line
    # independently so a malformed or proxy-generated 200 body is a provider
    # failure rather than a successful empty search.
    parsed_lines: list[Any] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            parsed_lines.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ProviderResponseError(f"Common Crawl index line {line_number} is not JSON") from exc
    rows: Iterable[Any] = parsed_lines
    for row in rows:
        if not isinstance(row, Mapping):
            raise ProviderResponseError("Common Crawl index row is not an object")
        timestamp = _as_str(row.get("timestamp", row.get("capture_timestamp")))
        original = _as_str(row.get("url", row.get("original")))
        if not timestamp or _timestamp_datetime(timestamp) is None or not original:
            raise ProviderResponseError("Common Crawl index row lacks a valid timestamp or URL")
        if requested_url and not urls_equivalent(original, requested_url):
            continue
        status = _as_int(row.get("status", row.get("statuscode", row.get("http_status"))))
        if status is not None and status != 200:
            continue
        candidates.append(
            CaptureCandidate(
                "common_crawl",
                timestamp,
                original,
                _as_str(row.get("digest")),
                _as_str(row.get("mime", row.get("mime-detected", row.get("mimetype")))),
                status,
                _as_int(row.get("length")),
                _as_int(row.get("offset")),
                _as_str(row.get("filename")),
                collection_id,
                index_url,
                dict(row),
            )
        )
    candidates.sort(key=lambda item: item.timestamp, reverse=True)
    return candidates


def _parse_collection_date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    match = re.search(r"(\d{4})[-]?(\d{2})[-]?(\d{2})", value)
    if not match:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_collection_index(raw: bytes) -> list[dict[str, Any]]:
    if not raw.strip():
        return []
    payload = _parse_index_json(raw)
    if not isinstance(payload, list):
        raise ProviderResponseError("Common Crawl collection index must be a JSON array")
    result: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, Mapping):
            raise ProviderResponseError("Common Crawl collection index row is not an object")
        collection_id = _as_str(item.get("id", item.get("name")))
        if not collection_id:
            raise ProviderResponseError("Common Crawl collection index row lacks an id")
        api = _as_str(item.get("cdx-api", item.get("cdx_api", item.get("index"))))
        if not api:
            api = f"https://index.commoncrawl.org/{urllib.parse.quote(collection_id, safe='')}-index"
        parsed = dict(item)
        parsed["id"] = collection_id
        parsed["cdx-api"] = api
        result.append(parsed)
    result.sort(key=lambda item: (str(item.get("id", "")), str(item.get("from", ""))), reverse=True)
    return result


def _collection_overlaps(item: Mapping[str, Any], bounds: QueryBounds) -> bool:
    start = _parse_collection_date(item.get("from"))
    end = _parse_collection_date(item.get("to"))
    if end is not None and end < (bounds.start_utc or datetime(1970, 1, 1, tzinfo=timezone.utc)):
        return False
    if start is not None and start >= bounds.end_utc:
        return False
    return True


@dataclass
class ArchivePayload:
    target_url: str | None
    warc_date: str | None
    timestamp: str | None
    status: int | None
    mime_type: str | None
    headers: dict[str, str]
    body: bytes
    format: str
    parse_error: str | None = None
    truncated: bool = False


def _warc_date_timestamp(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return _timestamp_from_datetime(parsed)
    except ValueError:
        pass
    match = re.search(r"(\d{4})[-](\d{2})[-](\d{2})[T ](\d{2}):(\d{2}):(\d{2})", raw)
    if match:
        return "".join(match.groups())
    if re.fullmatch(r"\d{14}", raw):
        return raw
    return None


def parse_archive_payload(raw: bytes) -> ArchivePayload | None:
    """Decode one WARC/ARC range into verified record metadata and HTTP body."""

    try:
        from warcio.archiveiterator import ArchiveIterator  # type: ignore
    except ImportError as exc:
        raise HistoryServiceError("warcio dependency is unavailable; WARC/ARC verification cannot run") from exc
    try:
        iterator = ArchiveIterator(io.BytesIO(raw), arc2warc=True)
        for record in iterator:
            rec_headers = getattr(record, "rec_headers", None)
            if rec_headers is None:
                continue
            get_header = getattr(rec_headers, "get_header", None)
            if get_header is None:
                raise HistoryServiceError("warcio record headers do not expose get_header")
            record_type = str(get_header("WARC-Type") or "").lower()
            if record_type and record_type not in {"response", "resource"}:
                continue
            target = _as_str(get_header("WARC-Target-URI"))
            date_value = _as_str(get_header("WARC-Date"))
            timestamp = _warc_date_timestamp(date_value)
            http_headers_obj = getattr(record, "http_headers", None)
            headers = _safe_header_map(getattr(http_headers_obj, "headers", None))
            status: int | None = None
            statusline = getattr(http_headers_obj, "statusline", None)
            if statusline:
                match = re.search(r"\b(\d{3})\b", str(statusline))
                if match:
                    status = int(match.group(1))
            if status is None:
                status = _as_int(get_header("WARC-Status"))
            stream = record.content_stream()
            body = stream.read(MAX_CAPTURE_BYTES + 1)
            truncated = len(body) > MAX_CAPTURE_BYTES
            if truncated:
                body = body[:MAX_CAPTURE_BYTES]
            return ArchivePayload(
                target,
                date_value,
                timestamp,
                status,
                headers.get("content-type") or _as_str(get_header("Content-Type")),
                headers,
                body,
                "warc",
                None,
                truncated,
            )
    except Exception as exc:
        # A malformed or partial range is a capture failure, not an empty
        # result.  Return a structured parse error for the provider receipt.
        return ArchivePayload(None, None, None, None, None, {}, b"", "warc", f"archive_parse_error:{_safe_error(exc)}")
    return None


def _verify_cc_range(response: Any, offset: int, length: int) -> tuple[bytes | None, str | None, str]:
    status = _response_status(response)
    body = _response_content(response)
    headers = _response_headers(response)
    if length <= 0 or offset < 0:
        return None, "invalid_index_range", "invalid"
    content_range = headers.get("content-range", "")
    if status == 206:
        match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range.strip(), re.I)
        if not match:
            return None, "missing_or_malformed_content_range", "invalid"
        actual_start, actual_end = int(match.group(1)), int(match.group(2))
        if actual_start != offset or actual_end != offset + length - 1:
            return None, "content_range_mismatch", "invalid"
        if len(body) != length:
            return None, "range_length_mismatch", "invalid"
        return body, None, "verified"
    return None, f"unexpected_range_status:{status}", "invalid"


@dataclass
class ValidatedPaths:
    root: Path
    output_file: Path
    artifact_dir: Path


def _resolve_under_root(value: Any, root: Path, parameter: str, *, must_exist: bool) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise HistoryServiceError(f"{parameter} is required")
    path = Path(value)
    if not path.is_absolute():
        raise HistoryServiceError(f"{parameter} must be an absolute path")
    if must_exist:
        try:
            info = path.lstat()
            resolved = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise HistoryServiceError(f"{parameter} must exist") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) and parameter != "artifact_dir":
            raise HistoryServiceError(f"{parameter} must be a regular file")
    else:
        if os.path.lexists(path):
            raise HistoryServiceError(f"{parameter} already exists")
        try:
            parent = path.parent.resolve(strict=True)
        except FileNotFoundError as exc:
            raise HistoryServiceError(f"{parameter} parent must already exist") from exc
        if not parent.is_dir():
            raise HistoryServiceError(f"{parameter} parent must be a directory")
        resolved = parent / path.name
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise HistoryServiceError(f"{parameter} must stay inside workspace_root") from exc
    return resolved


def _validate_paths(workspace_root: Any, output_file: Any, artifact_dir: Any) -> ValidatedPaths:
    if not isinstance(workspace_root, str) or not workspace_root.strip() or not Path(workspace_root).is_absolute():
        raise HistoryServiceError("workspace_root must be an absolute path")
    try:
        root = validate_workspace_root(workspace_root)
    except Exception as exc:
        raise HistoryServiceError(_safe_error(exc)) from exc
    root = root.resolve(strict=True)
    if root in {Path(root.anchor), Path.home().resolve()}:
        raise HistoryServiceError("workspace_root must not be / or the user home")
    output = _resolve_under_root(output_file, root, "output_file", must_exist=False)
    artifact_raw = artifact_dir
    if not isinstance(artifact_raw, str) or not artifact_raw.strip() or not Path(artifact_raw).is_absolute():
        raise HistoryServiceError("artifact_dir must be an absolute path")
    artifact = Path(artifact_raw)
    if os.path.lexists(artifact):
        try:
            info = artifact.lstat()
            artifact_resolved = artifact.resolve(strict=True)
        except FileNotFoundError as exc:
            raise HistoryServiceError("artifact_dir does not exist") from exc
        if stat.S_ISLNK(info.st_mode) or not artifact_resolved.is_dir():
            raise HistoryServiceError("artifact_dir must be a real directory")
        artifact = artifact_resolved
    else:
        # Only create the final directory, under the already validated output
        # parent; a caller cannot cause arbitrary directory trees to appear.
        try:
            artifact.parent.resolve(strict=True)
        except FileNotFoundError as exc:
            raise HistoryServiceError("artifact_dir parent must already exist") from exc
        if artifact.parent.resolve() != output.parent.resolve() and artifact != output.parent:
            raise HistoryServiceError("artifact_dir and output_file must belong to one attempt directory")
        artifact.mkdir(mode=0o700)
    try:
        artifact.relative_to(root)
    except ValueError as exc:
        raise HistoryServiceError("artifact_dir must stay inside workspace_root") from exc
    if artifact.parent.resolve() != output.parent.resolve() and artifact != output.parent:
        raise HistoryServiceError("artifact_dir and output_file must belong to one attempt directory")
    return ValidatedPaths(root, output, artifact)


def _resume_pointer(resume_from: Any, root: Path) -> tuple[dict[str, Any] | None, Path | None]:
    if resume_from is None:
        return None, None
    if not isinstance(resume_from, Mapping):
        raise HistoryServiceError("resume_from must contain a prior result pointer and SHA-256")
    pointer = resume_from.get("result_file", resume_from.get("output_file", resume_from.get("file")))
    expected = resume_from.get("result_sha256", resume_from.get("sha256"))
    if not isinstance(pointer, str) or not pointer.strip() or Path(pointer).is_absolute():
        raise HistoryServiceError("resume_from result_file must be task-relative")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise HistoryServiceError("resume_from must include a SHA-256")
    path = (root / pointer).resolve(strict=False)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise HistoryServiceError("resume_from result_file escaped workspace_root") from exc
    if not _is_regular_file(path):
        raise HistoryServiceError("resume_from result_file must be an existing regular file")
    actual = _sha256_file(path)
    if actual.lower() != expected.lower():
        raise HistoryServiceError("resume_from result SHA-256 mismatch")
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistoryServiceError(f"resume_from result is not valid JSON: {_safe_error(exc)}") from exc
    if not isinstance(prior, dict):
        raise HistoryServiceError("resume_from result must be a JSON object")
    return prior, path


def _verify_prior_artifacts(prior: Mapping[str, Any], root: Path) -> None:
    """Refuse continuation when an earlier immutable evidence file was tampered."""

    artifacts = prior.get("artifacts", [])
    if isinstance(artifacts, list):
        for item in artifacts:
            if not isinstance(item, Mapping):
                continue
            rel = item.get("file", item.get("path"))
            digest = item.get("sha256", item.get("hash"))
            if not isinstance(rel, str) or not isinstance(digest, str):
                continue
            path = (root / rel).resolve(strict=False)
            try:
                path.relative_to(root)
            except ValueError as exc:
                raise HistoryServiceError("resume artifact escaped workspace_root") from exc
            if not _is_regular_file(path) or _sha256_file(path).lower() != digest.lower():
                raise HistoryServiceError(f"resume artifact hash mismatch: {rel}")
    snapshots = prior.get("snapshots", [])
    if isinstance(snapshots, list):
        for snapshot in snapshots:
            if not isinstance(snapshot, Mapping):
                continue
            for file_key, hash_key in (("raw_file", "raw_sha256"), ("content_file", "content_sha256"), ("markdown_file", "markdown_sha256")):
                rel, digest = snapshot.get(file_key), snapshot.get(hash_key)
                if rel is None or digest is None:
                    continue
                if not isinstance(rel, str) or not isinstance(digest, str):
                    raise HistoryServiceError("resume snapshot artifact pointer is invalid")
                path = (root / rel).resolve(strict=False)
                try:
                    path.relative_to(root)
                except ValueError as exc:
                    raise HistoryServiceError("resume snapshot artifact escaped workspace_root") from exc
                if not _is_regular_file(path) or _sha256_file(path).lower() != digest.lower():
                    raise HistoryServiceError(f"resume snapshot hash mismatch: {rel}")


def _http_get(
    client: Any,
    url: str,
    *,
    params: Mapping[str, Any] | None,
    headers: Mapping[str, str],
    timeout: float,
    deadline: Deadline,
    limiter: CCRateLimiter | None = None,
) -> Any:
    if deadline.expired():
        raise TimeSliceExpired("time_slice")

    def request() -> Any:
        if deadline.expired():
            raise TimeSliceExpired("time_slice")
        # Test deadlines predating remaining() still supply expired().
        remaining = deadline.remaining() if hasattr(deadline, "remaining") else timeout
        if remaining <= 0:
            raise TimeSliceExpired("time_slice")
        request_timeout = min(timeout, remaining)
        try:
            try:
                response = client.get(url, params=params, headers=headers, timeout=request_timeout, follow_redirects=True)
            except TypeError:
                # Retain the injected-client seam used by small callers.
                response = client.get(url, params=params, headers=headers, timeout=request_timeout)
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            if deadline.expired():
                raise TimeSliceExpired("time_slice") from exc
            raise ProviderTransportError(_safe_error(exc)) from exc
        if deadline.expired():
            raise TimeSliceExpired("time_slice")
        return response

    if limiter is None:
        return request()
    with limiter.slot(deadline=deadline):
        response = request()
        retry_after = _retry_after_seconds(_response_headers(response).get("retry-after"))
        if retry_after:
            # Update the same lock-held slot with the provider's explicit
            # backoff.  No automatic retry is made; this preserves capture and
            # collection budgets under 429/503 responses.
            limiter.interval_seconds = max(limiter.interval_seconds, retry_after)
        return response


def _wayback_actual_timestamp(response: Any, requested_timestamp: str) -> tuple[str | None, str | None]:
    urls: list[str] = []
    history = getattr(response, "history", None)
    if isinstance(history, Sequence):
        urls.extend(str(getattr(item, "url", "")) for item in history if getattr(item, "url", None))
    response_url = _response_url(response)
    if response_url:
        urls.append(response_url)
    timestamps: list[str] = []
    for value in urls:
        matches = re.findall(r"/web/(\d{14})(?:[A-Za-z_]+)?/", value)
        timestamps.extend(matches)
    response_headers = _response_headers(response)
    header_timestamp = response_headers.get("x-archive-wayback-timestamp") or response_headers.get("x-wayback-timestamp")
    if header_timestamp and re.fullmatch(r"\d{14}", header_timestamp.strip()):
        timestamps.append(header_timestamp.strip())
    if timestamps and any(value != requested_timestamp for value in timestamps):
        return timestamps[-1], "replay_time_drift"
    if timestamps:
        return timestamps[-1], None
    # A real replay response carries either an archive URL or the timestamp
    # header.  A response with neither is indistinguishable from a direct
    # origin/availability response and cannot be accepted as historical proof.
    if not urls:
        return None, "replay_timestamp_unverified"
    return None, "replay_timestamp_unverified"


def _replay_original_identity(response: Any) -> str | None:
    headers = _response_headers(response)
    for key in ("x-archive-orig-url", "x-archive-orig-location", "x-archive-orig-url"):  # case-normalized map
        value = headers.get(key)
        if value:
            return value
    response_url = _response_url(response)
    if response_url:
        match = re.search(r"/web/\d{14}(?:[A-Za-z_]+)?/(https?://.+)$", response_url)
        if match:
            return urllib.parse.unquote(match.group(1))
    return None


def _snapshot_id(provider: str, timestamp: str, indexed_url: str, content_hash: str) -> str:
    token = hashlib.sha256(f"{provider}\0{timestamp}\0{indexed_url}\0{content_hash}".encode("utf-8")).hexdigest()[:24]
    return f"{provider}:{timestamp}:{token}"


def _snapshot_from_body(
    *,
    candidate: CaptureCandidate,
    requested_url: str,
    actual_fetched_url: str | None,
    actual_timestamp: str,
    captured_at: str,
    retrieved_at: str | None = None,
    http_status: int,
    headers: Mapping[str, str],
    body: bytes,
    archive_url: str | None,
    locator: Mapping[str, Any],
    root: Path,
    artifact_dir: Path,
    artifacts: list[dict[str, Any]],
    identity_discrepancies: list[str],
    range_verification: str | None = None,
    raw_artifact: tuple[str, str] | None = None,
) -> dict[str, Any]:
    digest_token = candidate.digest or _sha256_bytes(body)
    prefix = _artifact_name(candidate.provider, f"{candidate.timestamp}-{digest_token}", "")
    content_file, content_hash, markdown_file, markdown_hash, kind = _write_content_artifacts(
        root=root,
        artifact_dir=artifact_dir,
        prefix=prefix,
        body=body,
        headers=headers,
        provider=candidate.provider,
        source_url=requested_url,
        artifact_sink=artifacts,
        raw_artifact=raw_artifact,
    )
    if raw_artifact is None:
        raw_file = next(item["file"] for item in reversed(artifacts) if item.get("kind") == "raw_capture" and item.get("source_url") == requested_url)
        raw_hash = next(item["sha256"] for item in reversed(artifacts) if item.get("kind") == "raw_capture" and item.get("source_url") == requested_url)
    else:
        raw_file, raw_hash = raw_artifact
    snapshot: dict[str, Any] = {
        "snapshot_id": _snapshot_id(candidate.provider, actual_timestamp, candidate.indexed_url, content_hash),
        "provider": candidate.provider,
        "original_url": requested_url,
        "timestamp": actual_timestamp,
        "captured_at": captured_at,
        "retrieved_at": retrieved_at,
        "archive_url": archive_url,
        "mime_type": headers.get("content-type") or candidate.mime_type or "application/octet-stream",
        "http_status": http_status,
        "locator": dict(locator),
        "raw_file": raw_file,
        "raw_sha256": raw_hash,
        "content_file": content_file,
        "content_sha256": content_hash,
        "indexed_url": candidate.indexed_url,
        "fetched_url": actual_fetched_url,
        "indexed_timestamp": candidate.timestamp,
        "actual_replay_timestamp": actual_timestamp,
        "identity_verified": True,
        "timestamp_verified": actual_timestamp == candidate.timestamp,
        "identity_discrepancies": list(identity_discrepancies),
        "content_kind": kind,
    }
    if markdown_file is not None:
        snapshot["markdown_file"] = markdown_file
        snapshot["markdown_sha256"] = markdown_hash
    if range_verification is not None:
        snapshot["range_verification"] = range_verification
    return snapshot


def _record_rejected_capture_artifacts(
    *,
    root: Path,
    artifact_dir: Path,
    candidate: CaptureCandidate,
    response: Any,
    requested_url: str,
    retrieved_at: str,
    artifacts: list[dict[str, Any]],
    reason: str,
) -> None:
    body = _response_content(response)
    prefix = _artifact_name(candidate.provider, f"{candidate.timestamp}-{candidate.digest or _sha256_bytes(body)}", "")
    raw_path = artifact_dir / f"{prefix}.raw"
    raw_hash = _write_immutable_bytes(raw_path, body)
    artifacts.append(_artifact_record(root=root, path=raw_path, digest=raw_hash, kind="raw_capture", provider=candidate.provider, source_url=requested_url, accepted=False, reason=reason))
    metadata = _response_http_metadata(response, str(getattr(response, "request", None) or requested_url), retrieved_at)
    metadata["verification_error"] = reason
    _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix, metadata=metadata, provider=candidate.provider, source_url=requested_url, artifact_sink=artifacts)


def _wayback_replay_url(timestamp: str, lookup_url: str) -> str:
    encoded = urllib.parse.quote(lookup_url, safe=":/?=&%+-._~")
    return f"{WAYBACK_REPLAY_BASE}/{timestamp}id_/{encoded}"


def _candidate_to_dict(candidate: CaptureCandidate) -> dict[str, Any]:
    return {
        "provider": candidate.provider,
        "timestamp": candidate.timestamp,
        "indexed_url": candidate.indexed_url,
        "digest": candidate.digest,
        "mime_type": candidate.mime_type,
        "status": candidate.status,
        "length": candidate.length,
        "offset": candidate.offset,
        "filename": candidate.filename,
        "collection_id": candidate.collection_id,
        "index_url": candidate.index_url,
        "extra": candidate.extra,
    }


def _candidate_from_dict(value: Mapping[str, Any]) -> CaptureCandidate:
    return CaptureCandidate(
        str(value.get("provider", "wayback")),
        str(value.get("timestamp", "")),
        str(value.get("indexed_url", value.get("original_url", ""))),
        _as_str(value.get("digest")),
        _as_str(value.get("mime_type")),
        _as_int(value.get("status")),
        _as_int(value.get("length")),
        _as_int(value.get("offset")),
        _as_str(value.get("filename")),
        _as_str(value.get("collection_id")),
        _as_str(value.get("index_url")),
        dict(value.get("extra", {})) if isinstance(value.get("extra"), Mapping) else {},
    )


def _wayback_provider(
    *,
    client: Any,
    requested_url: str,
    lookup_url: str,
    bounds: QueryBounds,
    root: Path,
    artifact_dir: Path,
    artifacts: list[dict[str, Any]],
    prior_result: Mapping[str, Any] | None,
    deadline: Deadline,
    timeout: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, list[str]]:
    """Query CDX and replay up to three distinct Wayback captures."""

    previous_provider: Mapping[str, Any] = {}
    if prior_result:
        for value in prior_result.get("provider_results", []):
            if isinstance(value, Mapping) and value.get("provider") == "wayback":
                previous_provider = value
                break
    prior_cursor = prior_result.get("next_cursor") if isinstance(prior_result, Mapping) else None
    candidate_values = prior_cursor.get("wayback_candidates") if isinstance(prior_cursor, Mapping) else None
    candidates: list[CaptureCandidate] = []
    raw_candidate_count = 0
    index_artifact_file: str | None = previous_provider.get("index_file") if previous_provider else None
    index_artifact_hash: str | None = previous_provider.get("index_sha256") if previous_provider else None
    index_http_status: int | None = _as_int(previous_provider.get("index_http_status")) if previous_provider else None
    # A slice expiry remains evidence in its original immutable receipt. It
    # is not a provider failure for a later successful continuation.
    errors: list[str] = [value for value in previous_provider.get("errors", []) if value != "time_slice"] if isinstance(previous_provider.get("errors"), list) else []
    # Legacy timeout cursors serialized [] without ever obtaining CDX.
    # Neither [] nor the new flag substitutes for the SHA-bound index.
    index_loaded = bool(index_artifact_file and index_artifact_hash and index_http_status == 200)
    if isinstance(prior_cursor, Mapping) and prior_cursor.get("wayback_index_loaded") is False:
        index_loaded = False
    if isinstance(candidate_values, list) and index_loaded:
        candidates = [_candidate_from_dict(item) for item in candidate_values if isinstance(item, Mapping)]
    else:
        params: dict[str, Any] = {
            "url": lookup_url,
            "output": "json",
            "fl": "timestamp,original,statuscode,mimetype,digest,length,offset,filename",
            "filter": "statuscode:200",
            "collapse": "digest",
            "matchType": "exact",
            "to": bounds.end_utc.strftime("%Y%m%d"),
        }
        if bounds.start_utc is not None:
            params["from"] = bounds.start_utc.strftime("%Y%m%d")
        try:
            response = _http_get(client, WAYBACK_CDX_URL, params=params, headers=_HTTP_HEADERS, timeout=timeout, deadline=deadline)
        except TimeSliceExpired:
            provider = {
                "provider": "wayback",
                "status": "incomplete",
                "index_http_status": None,
                "captures_indexed": 0,
                "capture_attempts": 0,
                "distinct_content_attempts": 0,
                "errors": ["time_slice"],
            }
            return provider, [], {"wayback_candidates": [], "wayback_index_loaded": False,
                                  "wayback_next_index": 0}, ["time_slice"]
        except ProviderTransportError as exc:
            errors.append(f"transport_failure:{_safe_error(exc)}")
            provider = {
                "provider": "wayback",
                "status": "error",
                "index_http_status": None,
                "captures_indexed": 0,
                "capture_attempts": 0,
                "distinct_content_attempts": 0,
                "errors": errors,
            }
            return provider, [], None, errors
        raw = _response_content(response)
        index_http_status = _response_status(response)
        prefix = _artifact_name("wayback-index", hashlib.sha256((lookup_url + json.dumps(params, sort_keys=True)).encode("utf-8")).hexdigest(), ".raw")
        index_path = artifact_dir / prefix
        index_artifact_hash = _write_immutable_bytes(index_path, raw)
        index_artifact_file = _relative(index_path, root)
        artifacts.append(_artifact_record(root=root, path=index_path, digest=index_artifact_hash, kind="raw_index", provider="wayback", source_url=WAYBACK_CDX_URL))
        _write_http_metadata_artifact(
            root=root,
            artifact_dir=artifact_dir,
            prefix=prefix.removesuffix(".raw"),
            metadata=_response_http_metadata(response, WAYBACK_CDX_URL, _utc_now()),
            provider="wayback",
            source_url=WAYBACK_CDX_URL,
            artifact_sink=artifacts,
        )
        if index_http_status != 200:
            errors.append(f"index_http_status:{index_http_status}")
        else:
            try:
                candidates = _parse_wayback_cdx(raw, lookup_url)
                raw_candidate_count = len(candidates)
            except ProviderResponseError as exc:
                errors.append(f"index_parse_failure:{_safe_error(exc)}")
    if not candidates and index_artifact_file is None and not errors:
        errors.append("no_match")
    # Archive timestamps are filtered after parsing because a local date bound
    # must be converted to UTC before the exclusive cutoff is enforced.
    candidates = [item for item in candidates if bounds.includes(item.timestamp)]
    out_of_range_count = max(0, raw_candidate_count - len(candidates))
    candidates.sort(key=lambda item: item.timestamp, reverse=True)
    capture_attempts = _as_int(previous_provider.get("capture_attempts")) if previous_provider else 0
    distinct_attempts = _as_int(previous_provider.get("distinct_content_attempts")) if previous_provider else 0
    next_index = _as_int(prior_cursor.get("wayback_next_index")) if isinstance(prior_cursor, Mapping) else 0
    if next_index is None:
        next_index = 0
    snapshots: list[dict[str, Any]] = []
    identity_discrepancies: list[str] = []
    seen_keys: set[str] = set()
    # Keep any selected snapshots from the prior receipt.  A continuation must
    # preserve cumulative evidence and never overwrite it.
    if prior_result and isinstance(prior_result.get("snapshots"), list):
        snapshots.extend(item for item in prior_result["snapshots"] if isinstance(item, Mapping) and item.get("provider") == "wayback")
    while next_index < len(candidates):
        if deadline.expired():
            cursor = {
                "wayback_candidates": [_candidate_to_dict(item) for item in candidates],
                "wayback_index_loaded": True,
                "wayback_next_index": next_index,
                "wayback_capture_attempts": capture_attempts,
                "wayback_distinct_content_attempts": distinct_attempts,
            }
            provider = {
                "provider": "wayback",
                "status": "incomplete",
                "index_file": index_artifact_file,
                "index_sha256": index_artifact_hash,
                "index_http_status": index_http_status,
                "captures_indexed": len(candidates),
                "captures_out_of_range": out_of_range_count,
                "capture_attempts": capture_attempts,
                "distinct_content_attempts": distinct_attempts,
                "usable_snapshots": len(snapshots),
                "errors": errors + ["time_slice"],
            }
            return provider, snapshots, cursor, errors + ["time_slice"]
        candidate = candidates[next_index]
        next_index += 1
        if candidate.identity_key in seen_keys:
            continue
        seen_keys.add(candidate.identity_key)
        if distinct_attempts >= WAYBACK_CAPTURE_LIMIT:
            errors.append("capture_limit")
            break
        distinct_attempts += 1
        capture_attempts += 1
        replay_url = _wayback_replay_url(candidate.timestamp, lookup_url)
        retrieved_at = _utc_now()
        try:
            response = _http_get(client, replay_url, params=None, headers=_HTTP_HEADERS, timeout=timeout, deadline=deadline)
        except TimeSliceExpired:
            cursor = {
                "wayback_candidates": [_candidate_to_dict(item) for item in candidates],
                "wayback_index_loaded": True,
                "wayback_next_index": next_index - 1,
                "wayback_capture_attempts": capture_attempts - 1,
                "wayback_distinct_content_attempts": distinct_attempts - 1,
            }
            provider = {
                "provider": "wayback",
                "status": "incomplete",
                "index_file": index_artifact_file,
                "index_sha256": index_artifact_hash,
                "index_http_status": index_http_status,
                "captures_indexed": len(candidates),
                "captures_out_of_range": out_of_range_count,
                "capture_attempts": capture_attempts - 1,
                "distinct_content_attempts": distinct_attempts - 1,
                "usable_snapshots": len(snapshots),
                "errors": errors + ["time_slice"],
            }
            return provider, snapshots, cursor, errors + ["time_slice"]
        except ProviderTransportError as exc:
            errors.append(f"replay_transport_failure:{_safe_error(exc)}")
            continue
        body = _response_content(response)
        response_headers = _response_headers(response)
        metadata = _response_http_metadata(response, replay_url, retrieved_at)
        actual_timestamp, time_error = _wayback_actual_timestamp(response, candidate.timestamp)
        if time_error == "replay_time_drift":
            time_error = "replay_timestamp_drift"
        actual_identity = _replay_original_identity(response)
        discrepancies: list[str] = []
        if actual_identity and not urls_equivalent(actual_identity, requested_url):
            discrepancies.append(f"replay_identity:{actual_identity}")
        if actual_identity and not urls_equivalent(actual_identity, candidate.indexed_url):
            discrepancies.append(f"indexed_identity:{candidate.indexed_url}")
        reason: str | None = time_error
        status = _response_status(response)
        if reason is None and (status is None or status < 200 or status >= 300):
            reason = f"http_status:{status}"
        if reason is None and actual_identity is None:
            reason = "replay_target_identity_unverified"
        if reason is None and discrepancies:
            reason = "replay_target_identity_mismatch"
        if reason is None:
            declared = _as_int(response_headers.get("content-length"))
            if declared is not None and "content-encoding" not in response_headers and declared != len(body):
                reason = "replay_body_truncated"
        if reason is None:
            reason = _shell_or_error_reason(body, response_headers, provider="wayback")
        metadata["actual_replay_timestamp"] = actual_timestamp
        metadata["indexed_timestamp"] = candidate.timestamp
        metadata["identity_discrepancies"] = discrepancies
        if reason is not None:
            metadata["verification_error"] = reason
            _record_rejected_capture_artifacts(root=root, artifact_dir=artifact_dir, candidate=candidate, response=response, requested_url=requested_url, retrieved_at=retrieved_at, artifacts=artifacts, reason=reason)
            # The rejection helper writes its own metadata with the reason.
            errors.append(reason)
            if discrepancies and "identity" not in reason:
                errors.append("replay_target_identity_mismatch")
            continue
        prefix = _artifact_name("wayback", f"{candidate.timestamp}-{candidate.digest or _sha256_bytes(body)}", "")
        _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix, metadata=metadata, provider="wayback", source_url=requested_url, artifact_sink=artifacts)
        try:
            snapshot = _snapshot_from_body(
                candidate=candidate,
                requested_url=requested_url,
                actual_fetched_url=_response_url(response),
                actual_timestamp=actual_timestamp or candidate.timestamp,
                captured_at=_iso_utc(_timestamp_datetime(candidate.timestamp) or datetime.now(timezone.utc)),
                retrieved_at=retrieved_at,
                http_status=status or 200,
                headers=response_headers,
                body=body,
                archive_url=replay_url,
                locator={"cdx_url": WAYBACK_CDX_URL, "replay_url": replay_url, "indexed_url": candidate.indexed_url, "digest": candidate.digest},
                root=root,
                artifact_dir=artifact_dir,
                artifacts=artifacts,
                identity_discrepancies=discrepancies,
            )
        except HistoryServiceError as exc:
            errors.append(f"content_normalization_failure:{_safe_error(exc)}")
            # Raw and HTTP metadata remain immutable evidence of the failed
            # attempt; no content/Markdown file is promoted.
            continue
        snapshots.append(snapshot)
        break
    terminal_reason = "found_content" if snapshots else ("capture_limit" if "capture_limit" in errors else ("no_match" if not candidates and not errors and not out_of_range_count else "index_only"))
    provider_status = "success" if snapshots else ("error" if errors and not candidates else ("no_match" if not candidates and not out_of_range_count else "index_only"))
    provider = {
        "provider": "wayback",
        "status": provider_status,
        "index_file": index_artifact_file,
        "index_sha256": index_artifact_hash,
        "index_http_status": index_http_status,
        "captures_indexed": len(candidates),
        "captures_out_of_range": out_of_range_count,
        "capture_attempts": capture_attempts,
        "distinct_content_attempts": distinct_attempts,
        "usable_snapshots": len(snapshots),
        "stop_reason": terminal_reason,
        "errors": errors,
    }
    return provider, snapshots, None, errors


def _cc_collection_index_url(collection: Mapping[str, Any]) -> str:
    value = _as_str(collection.get("cdx-api"))
    if value:
        return value
    collection_id = _as_str(collection.get("id")) or ""
    return f"https://index.commoncrawl.org/{urllib.parse.quote(collection_id, safe='')}-index"


def _cc_data_url(filename: str) -> str:
    return f"{CC_DATA_BASE}/{filename.lstrip('/')}"


def _cc_provider(
    *,
    client: Any,
    requested_url: str,
    lookup_url: str,
    bounds: QueryBounds,
    root: Path,
    artifact_dir: Path,
    artifacts: list[dict[str, Any]],
    prior_result: Mapping[str, Any] | None,
    deadline: Deadline,
    timeout: float,
    limiter: CCRateLimiter,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, list[str]]:
    """Search up to twelve overlapping collections and replay at most three captures."""

    previous_provider: Mapping[str, Any] = {}
    if prior_result:
        for value in prior_result.get("provider_results", []):
            if isinstance(value, Mapping) and value.get("provider") == "common_crawl":
                previous_provider = value
                break
    prior_cursor = prior_result.get("next_cursor") if isinstance(prior_result, Mapping) else None
    # An earlier slice expiry belongs to its immutable receipt. A successful
    # continuation must not inherit it as a current provider failure.
    errors: list[str] = [value for value in previous_provider.get("errors", []) if value != "time_slice"] if isinstance(previous_provider.get("errors"), list) else []
    collection_index_file = previous_provider.get("collection_index_file") if previous_provider else None
    collection_index_sha = previous_provider.get("collection_index_sha256") if previous_provider else None
    collections: list[dict[str, Any]] = []
    collection_total = _as_int(prior_cursor.get("cc_collection_total")) if isinstance(prior_cursor, Mapping) else None
    collection_scope_truncated = bool(prior_cursor.get("cc_collection_scope_truncated")) if isinstance(prior_cursor, Mapping) else False
    cursor_collections = prior_cursor.get("cc_collections") if isinstance(prior_cursor, Mapping) else None
    collections_loaded = bool(prior_cursor.get("cc_collections_loaded", True)) if isinstance(prior_cursor, Mapping) else False
    if isinstance(cursor_collections, list) and collections_loaded:
        collections = [dict(item) for item in cursor_collections if isinstance(item, Mapping)]
    else:
        try:
            response = _http_get(client, CC_COLLECTIONS_URL, params=None, headers=_HTTP_HEADERS, timeout=timeout, deadline=deadline, limiter=limiter)
        except TimeSliceExpired:
            provider = {
                "provider": "common_crawl",
                "status": "incomplete",
                "cc_batch_limit": CC_BATCH_LIMIT,
                "cc_batches_queried": 0,
                "capture_attempts": 0,
                "distinct_content_attempts": 0,
                "errors": ["time_slice"],
            }
            return provider, [], {"cc_collections": [], "cc_collections_loaded": False, "cc_next_collection_index": 0}, ["time_slice"]
        except ProviderTransportError as exc:
            errors.append(f"collection_index_transport_failure:{_safe_error(exc)}")
            provider = {
                "provider": "common_crawl",
                "status": "error",
                "cc_batch_limit": CC_BATCH_LIMIT,
                "cc_batches_queried": 0,
                "capture_attempts": 0,
                "distinct_content_attempts": 0,
                "errors": errors,
            }
            return provider, [], None, errors
        raw = _response_content(response)
        prefix = _artifact_name("cc-collection-index", lookup_url, ".raw")
        path = artifact_dir / prefix
        collection_index_sha = _write_immutable_bytes(path, raw)
        collection_index_file = _relative(path, root)
        artifacts.append(_artifact_record(root=root, path=path, digest=collection_index_sha, kind="raw_index", provider="common_crawl", source_url=CC_COLLECTIONS_URL))
        _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix.removesuffix(".raw"), metadata=_response_http_metadata(response, CC_COLLECTIONS_URL, _utc_now()), provider="common_crawl", source_url=CC_COLLECTIONS_URL, artifact_sink=artifacts)
        if _response_status(response) != 200:
            errors.append(f"collection_index_http_status:{_response_status(response)}")
        else:
            try:
                eligible_collections: list[dict[str, Any]] = []
                seen_collection_ids: set[str] = set()
                for item in _parse_collection_index(raw):
                    if not _collection_overlaps(item, bounds):
                        continue
                    collection_id = _as_str(item.get("id"))
                    if not collection_id or collection_id in seen_collection_ids:
                        continue
                    seen_collection_ids.add(collection_id)
                    eligible_collections.append(item)
                collection_total = len(eligible_collections)
                collection_scope_truncated = collection_total > CC_BATCH_LIMIT
                collections = eligible_collections[:CC_BATCH_LIMIT]
            except ProviderResponseError as exc:
                errors.append(f"collection_index_parse_failure:{_safe_error(exc)}")
    # Retain only the fixed cap after continuation.  A previous cursor already
    # contains the original selected collection scope, so no new collections
    # can be smuggled in by a refreshed collinfo response.
    collections = collections[:CC_BATCH_LIMIT]
    if collection_total is None:
        collection_total = len(collections)
    next_collection = _as_int(prior_cursor.get("cc_next_collection_index")) if isinstance(prior_cursor, Mapping) else 0
    next_collection = next_collection if next_collection is not None else 0
    batches_queried = _as_int(previous_provider.get("cc_batches_queried")) if previous_provider else 0
    batches_queried = batches_queried if batches_queried is not None else 0
    capture_attempts = _as_int(previous_provider.get("capture_attempts")) if previous_provider else 0
    capture_attempts = capture_attempts if capture_attempts is not None else 0
    distinct_attempts = _as_int(previous_provider.get("distinct_content_attempts")) if previous_provider else 0
    distinct_attempts = distinct_attempts if distinct_attempts is not None else 0
    prior_keys = prior_cursor.get("cc_content_keys", []) if isinstance(prior_cursor, Mapping) else []
    seen_keys = {str(value) for value in prior_keys if isinstance(value, str)}
    snapshots: list[dict[str, Any]] = []
    if prior_result and isinstance(prior_result.get("snapshots"), list):
        snapshots.extend(item for item in prior_result["snapshots"] if isinstance(item, Mapping) and item.get("provider") == "common_crawl")
    # A continuation receipt is cumulative.  Retain the collection details
    # already recorded in the prior receipt so coverage still names every
    # queried collection after a time-sliced continuation.
    collection_details: list[dict[str, Any]] = [
        dict(item)
        for item in (previous_provider.get("collections", []) if previous_provider else [])
        if isinstance(item, Mapping)
    ]

    pending_collection_index = _as_int(prior_cursor.get("cc_pending_collection_index")) if isinstance(prior_cursor, Mapping) else None
    pending_candidate_values = prior_cursor.get("cc_pending_candidates") if isinstance(prior_cursor, Mapping) else None
    pending_candidate_index = _as_int(prior_cursor.get("cc_pending_candidate_index")) if isinstance(prior_cursor, Mapping) else 0
    pending_candidate_index = pending_candidate_index if pending_candidate_index is not None else 0
    pending_detail_value = prior_cursor.get("cc_pending_collection_detail") if isinstance(prior_cursor, Mapping) else None
    pending_candidates: list[CaptureCandidate] | None = None
    pending_detail: dict[str, Any] | None = None
    if (
        pending_collection_index is not None
        and 0 <= pending_collection_index < len(collections)
        and isinstance(pending_candidate_values, list)
    ):
        pending_candidates = [
            _candidate_from_dict(item)
            for item in pending_candidate_values
            if isinstance(item, Mapping)
        ]
        if pending_candidates:
            pending_candidate_index = max(0, min(pending_candidate_index, len(pending_candidates)))
            if isinstance(pending_detail_value, Mapping):
                pending_detail = dict(pending_detail_value)
        else:
            pending_collection_index = None

    def _upsert_collection_detail(detail: Mapping[str, Any]) -> None:
        collection_id = detail.get("id")
        for index, existing in enumerate(collection_details):
            if collection_id and existing.get("id") == collection_id:
                collection_details[index] = dict(detail)
                return
        collection_details.append(dict(detail))

    def _pending_cursor(
        *,
        collection_index: int,
        candidates: Sequence[CaptureCandidate],
        candidate_index: int,
        detail: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "cc_collections": collections,
            "cc_collections_loaded": True,
            "cc_collection_total": collection_total,
            "cc_collection_scope_truncated": collection_scope_truncated,
            "cc_next_collection_index": collection_index,
            "cc_pending_collection_index": collection_index,
            "cc_pending_candidates": [_candidate_to_dict(item) for item in candidates],
            "cc_pending_candidate_index": candidate_index,
            "cc_pending_collection_detail": dict(detail),
            "cc_batches_queried": batches_queried,
            "cc_capture_attempts": capture_attempts,
            "cc_distinct_content_attempts": distinct_attempts,
            "cc_content_keys": sorted(seen_keys),
        }

    def _time_slice_errors() -> list[str]:
        return errors if "time_slice" in errors else [*errors, "time_slice"]

    def _incomplete_provider() -> dict[str, Any]:
        return {
            "provider": "common_crawl",
            "status": "incomplete",
            "cc_batch_limit": CC_BATCH_LIMIT,
            "cc_batches_queried": batches_queried,
            "capture_attempts": capture_attempts,
            "distinct_content_attempts": distinct_attempts,
            "usable_snapshots": len(snapshots),
            "collection_index_file": collection_index_file,
            "collection_index_sha256": collection_index_sha,
            "index_file": collection_index_file,
            "index_sha256": collection_index_sha,
            "collections": collection_details,
            "cc_collections_total": collection_total,
            "cc_collection_scope_truncated": collection_scope_truncated,
            "errors": _time_slice_errors(),
        }

    while pending_candidates is not None or next_collection < len(collections):
        if pending_candidates is not None:
            collection_index = pending_collection_index
            if collection_index is None or not 0 <= collection_index < len(collections):
                pending_candidates = None
                pending_detail = None
                pending_collection_index = None
                continue
            collection = collections[collection_index]
            collection_id = _as_str(collection.get("id")) or f"collection_{collection_index + 1}"
            index_url = _as_str((pending_detail or {}).get("index_url")) or _cc_collection_index_url(collection)
            detail = dict(pending_detail or {"id": collection_id, "index_url": index_url, "status": "success"})
            detail["status"] = "success"
            candidates = pending_candidates
            candidate_start = pending_candidate_index
            pending_candidates = None
            pending_detail = None
            pending_collection_index = None
            next_collection = max(next_collection, collection_index + 1)
        else:
            if deadline.expired():
                cursor = {
                    "cc_collections": collections,
                    "cc_collections_loaded": True,
                    "cc_collection_total": collection_total,
                    "cc_collection_scope_truncated": collection_scope_truncated,
                    "cc_next_collection_index": next_collection,
                    "cc_batches_queried": batches_queried,
                    "cc_capture_attempts": capture_attempts,
                    "cc_distinct_content_attempts": distinct_attempts,
                    "cc_content_keys": sorted(seen_keys),
                }
                return _incomplete_provider(), snapshots, cursor, _time_slice_errors()
            collection_index = next_collection
            collection = collections[collection_index]
            next_collection += 1
            collection_id = _as_str(collection.get("id")) or f"collection_{collection_index + 1}"
            index_url = _cc_collection_index_url(collection)
            detail = {"id": collection_id, "index_url": index_url, "status": "unknown"}
            batches_queried += 1
            try:
                response = _http_get(
                    client,
                    index_url,
                    params={
                        "url": lookup_url,
                        "output": "json",
                        "matchType": "exact",
                        "filter": "status:200",
                        "collapse": "digest",
                        "sort": "reverse",
                    },
                    headers=_HTTP_HEADERS,
                    timeout=timeout,
                    deadline=deadline,
                    limiter=limiter,
                )
            except TimeSliceExpired:
                next_collection = collection_index
                batches_queried -= 1
                cursor = {
                    "cc_collections": collections,
                    "cc_collections_loaded": True,
                    "cc_collection_total": collection_total,
                    "cc_collection_scope_truncated": collection_scope_truncated,
                    "cc_next_collection_index": next_collection,
                    "cc_batches_queried": batches_queried,
                    "cc_capture_attempts": capture_attempts,
                    "cc_distinct_content_attempts": distinct_attempts,
                    "cc_content_keys": sorted(seen_keys),
                }
                return _incomplete_provider(), snapshots, cursor, _time_slice_errors()
            except ProviderTransportError as exc:
                detail["status"] = "error"
                detail["error"] = f"transport_failure:{_safe_error(exc)}"
                errors.append(f"{collection_id}:transport_failure:{_safe_error(exc)}")
                _upsert_collection_detail(detail)
                continue
            raw = _response_content(response)
            prefix = _artifact_name("cc-index", f"{collection_id}-{lookup_url}", ".raw")
            path = artifact_dir / prefix
            index_hash = _write_immutable_bytes(path, raw)
            index_file = _relative(path, root)
            artifacts.append(_artifact_record(root=root, path=path, digest=index_hash, kind="raw_index", provider="common_crawl", source_url=index_url))
            _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix.removesuffix(".raw"), metadata=_response_http_metadata(response, index_url, _utc_now()), provider="common_crawl", source_url=index_url, artifact_sink=artifacts)
            detail.update({"status": "success" if _response_status(response) == 200 else "error", "http_status": _response_status(response), "index_file": index_file, "index_sha256": index_hash})
            if _response_status(response) != 200:
                detail["error"] = f"index_http_status:{_response_status(response)}"
                errors.append(f"{collection_id}:index_http_status:{_response_status(response)}")
                _upsert_collection_detail(detail)
                continue
            try:
                candidates = _parse_cc_index(raw, lookup_url, collection_id, index_url)
            except ProviderResponseError as exc:
                detail["status"] = "error"
                detail["error"] = f"index_parse_failure:{_safe_error(exc)}"
                errors.append(f"{collection_id}:index_parse_failure:{_safe_error(exc)}")
                _upsert_collection_detail(detail)
                continue
            candidates = [item for item in candidates if bounds.includes(item.timestamp)]
            detail["captures_indexed"] = len(candidates)
            detail["capture_attempts"] = 0
            detail["distinct_content_attempts"] = 0
            candidate_start = 0

        for candidate_index in range(candidate_start, len(candidates)):
            candidate = candidates[candidate_index]
            if deadline.expired():
                detail["status"] = "incomplete"
                _upsert_collection_detail(detail)
                cursor = _pending_cursor(
                    collection_index=collection_index,
                    candidates=candidates,
                    candidate_index=candidate_index,
                    detail=detail,
                )
                return _incomplete_provider(), snapshots, cursor, _time_slice_errors()
            key = candidate.identity_key
            if key in seen_keys:
                detail.setdefault("duplicate_content", 0)
                detail["duplicate_content"] += 1
                continue
            if distinct_attempts >= CC_CAPTURE_LIMIT:
                errors.append("capture_limit")
                break
            seen_keys.add(key)
            distinct_attempts += 1
            capture_attempts += 1
            detail["distinct_content_attempts"] += 1
            detail["capture_attempts"] += 1
            if not candidate.filename or candidate.offset is None or candidate.length is None:
                errors.append(f"{collection_id}:invalid_range_locator")
                continue
            data_url = _cc_data_url(candidate.filename)
            range_end = candidate.offset + candidate.length - 1
            try:
                response = _http_get(
                    client,
                    data_url,
                    params=None,
                    headers={**_HTTP_HEADERS, "Accept-Encoding": "identity", "Range": f"bytes={candidate.offset}-{range_end}"},
                    timeout=timeout,
                    deadline=deadline,
                    limiter=limiter,
                )
            except TimeSliceExpired:
                # The capture budget is cumulative; do not count an attempt
                # whose HTTP call never started due to the time slice.
                distinct_attempts -= 1
                capture_attempts -= 1
                seen_keys.discard(key)
                detail["distinct_content_attempts"] -= 1
                detail["capture_attempts"] -= 1
                detail["status"] = "incomplete"
                _upsert_collection_detail(detail)
                cursor = _pending_cursor(
                    collection_index=collection_index,
                    candidates=candidates,
                    candidate_index=candidate_index,
                    detail=detail,
                )
                return _incomplete_provider(), snapshots, cursor, _time_slice_errors()
            except ProviderTransportError as exc:
                errors.append(f"{collection_id}:range_transport_failure:{_safe_error(exc)}")
                continue
            retrieved_at = _utc_now()
            range_bytes, range_error, range_status = _verify_cc_range(response, candidate.offset, candidate.length)
            prefix = _artifact_name("cc-range", f"{collection_id}-{candidate.timestamp}-{candidate.offset}-{candidate.length}-{candidate.digest or key}", "")
            raw_path = artifact_dir / f"{prefix}.raw"
            raw_hash = _write_immutable_bytes(raw_path, _response_content(response))
            artifacts.append(_artifact_record(root=root, path=raw_path, digest=raw_hash, kind="raw_capture", provider="common_crawl", source_url=data_url, accepted=range_error is None, reason=range_error))
            metadata = _response_http_metadata(response, data_url, retrieved_at)
            metadata.update({"range": {"offset": candidate.offset, "length": candidate.length, "end": range_end}, "content_range_verification": range_status})
            if range_error:
                metadata["verification_error"] = range_error
                errors.append(f"{collection_id}:{range_error}")
                _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix, metadata=metadata, provider="common_crawl", source_url=data_url, artifact_sink=artifacts)
                continue
            parser_error: str | None = None
            try:
                payload = parse_archive_payload(range_bytes or b"")
            except HistoryServiceError as exc:
                payload = None
                parser_error = f"archive_parser_failure:{_safe_error(exc)}"
                errors.append(f"{collection_id}:{parser_error}")
            reason: str | None = None
            if payload is None:
                reason = parser_error or "archive_record_unreadable"
            elif payload.parse_error:
                reason = payload.parse_error
            elif payload.truncated:
                reason = "archive_record_truncated"
            elif not payload.target_url or not urls_equivalent(payload.target_url, requested_url) or not urls_equivalent(payload.target_url, candidate.indexed_url):
                reason = "warc_target_identity_mismatch"
            elif payload.timestamp != candidate.timestamp:
                reason = "warc_capture_timestamp_mismatch"
            elif payload.status is None or payload.status < 200 or payload.status >= 300:
                reason = f"warc_http_status:{payload.status}"
            elif _shell_or_error_reason(payload.body, payload.headers, provider="common_crawl"):
                reason = _shell_or_error_reason(payload.body, payload.headers, provider="common_crawl")
            metadata.update({"warc_target_uri": payload.target_url if payload else None, "warc_timestamp": payload.timestamp if payload else None, "record_format": payload.format if payload else None})
            if reason:
                metadata["verification_error"] = reason
                errors.append(f"{collection_id}:{reason}")
                _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix, metadata=metadata, provider="common_crawl", source_url=data_url, artifact_sink=artifacts)
                continue
            _write_http_metadata_artifact(root=root, artifact_dir=artifact_dir, prefix=prefix, metadata=metadata, provider="common_crawl", source_url=data_url, artifact_sink=artifacts)
            try:
                snapshot = _snapshot_from_body(
                    candidate=candidate,
                    requested_url=requested_url,
                    actual_fetched_url=data_url,
                    actual_timestamp=candidate.timestamp,
                    captured_at=_iso_utc(_timestamp_datetime(candidate.timestamp) or datetime.now(timezone.utc)),
                    retrieved_at=retrieved_at,
                    http_status=payload.status or 200,
                    headers=payload.headers,
                    body=payload.body,
                    archive_url=None,
                    locator={"collection_id": collection_id, "index_url": index_url, "data_url": data_url, "filename": candidate.filename, "offset": candidate.offset, "length": candidate.length, "indexed_url": candidate.indexed_url, "digest": candidate.digest},
                    root=root,
                    artifact_dir=artifact_dir,
                    artifacts=artifacts,
                    # Known archive canonicalization is recorded in indexed_url
                    # and locator; after equivalence verification it is not an
                    # unresolved discrepancy for downstream receipt validation.
                    identity_discrepancies=[],
                    range_verification=range_status,
                    raw_artifact=(_relative(raw_path, root), raw_hash),
                )
            except HistoryServiceError as exc:
                errors.append(f"{collection_id}:content_normalization_failure:{_safe_error(exc)}")
                continue
            snapshots.append(snapshot)
            break
        _upsert_collection_detail(detail)
        if snapshots:
            break
        if distinct_attempts >= CC_CAPTURE_LIMIT:
            break
    reached_scope_cap = collection_scope_truncated and next_collection >= len(collections)
    complete = (next_collection >= len(collections) and not reached_scope_cap) or bool(snapshots) or distinct_attempts >= CC_CAPTURE_LIMIT
    stop_reason = "found_content" if snapshots else ("capture_limit" if distinct_attempts >= CC_CAPTURE_LIMIT else ("cc_batch_limit" if reached_scope_cap else ("no_match" if not any(item.get("captures_indexed", 0) for item in collection_details) else "index_only")))
    cursor = None
    # A fixed Common Crawl scope cap is a terminal budget decision.  It is
    # deliberately incomplete coverage, but it must not expose a cursor that
    # would let a caller reset the twelve-collection budget.
    if not complete and not reached_scope_cap:
        cursor = {
            "cc_collections": collections,
            "cc_collections_loaded": True,
            "cc_collection_total": collection_total,
            "cc_collection_scope_truncated": collection_scope_truncated,
            "cc_next_collection_index": next_collection,
            "cc_batches_queried": batches_queried,
            "cc_capture_attempts": capture_attempts,
            "cc_distinct_content_attempts": distinct_attempts,
            "cc_content_keys": sorted(seen_keys),
        }
    provider_status = "success" if snapshots else ("error" if errors and stop_reason not in {"capture_limit", "cc_batch_limit", "time_slice"} and not any(item.get("captures_indexed", 0) for item in collection_details) else ("no_match" if stop_reason == "no_match" else "index_only"))
    provider = {
        "provider": "common_crawl",
        "status": provider_status,
        "cc_batch_limit": CC_BATCH_LIMIT,
        "cc_batches_queried": batches_queried,
        "capture_attempts": capture_attempts,
        "distinct_content_attempts": distinct_attempts,
        "usable_snapshots": len(snapshots),
        "collection_index_file": collection_index_file,
        "collection_index_sha256": collection_index_sha,
        "index_file": collection_index_file,
        "index_sha256": collection_index_sha,
        "collections": collection_details,
        "cc_collections_total": collection_total,
        "cc_collection_scope_truncated": collection_scope_truncated,
        "stop_reason": stop_reason,
        "errors": errors,
    }
    return provider, snapshots, cursor, errors


def _provider_capture_counts(provider_results: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    counts = {"wayback": 0, "common_crawl": 0}
    for provider in provider_results:
        name = provider.get("provider")
        value = _as_int(provider.get("capture_attempts")) or 0
        if name in counts:
            counts[str(name)] = max(counts[str(name)], value)
    return counts


def _merge_provider_results(
    prior: Sequence[Any],
    updates: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = [dict(item) for item in prior if isinstance(item, Mapping)]
    for update in updates:
        provider = update.get("provider")
        merged = [item for item in merged if item.get("provider") != provider]
        merged.append(dict(update))
    return merged


def _merge_snapshots(
    prior: Sequence[Any],
    updates: Sequence[Any],
) -> list[dict[str, Any]]:
    """Merge continuation evidence without duplicating immutable snapshots."""

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in (*prior, *updates):
        if not isinstance(value, Mapping):
            continue
        item = dict(value)
        key = _as_str(item.get("snapshot_id")) or "|".join(
            str(item.get(field, ""))
            for field in ("provider", "timestamp", "indexed_url", "content_sha256")
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def _dedupe_artifacts(values: Sequence[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        if not isinstance(value, Mapping):
            continue
        item = dict(value)
        key = (str(item.get("file", "")), str(item.get("sha256", "")))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _select_snapshot(snapshots: Sequence[Any]) -> dict[str, Any] | None:
    valid = [dict(item) for item in snapshots if isinstance(item, Mapping) and item.get("snapshot_id") and item.get("timestamp")]
    if not valid:
        return None
    valid.sort(key=lambda item: str(item.get("timestamp", "")), reverse=True)
    return valid[0]


def _archive_status(
    snapshots: Sequence[Any],
    providers: Sequence[Mapping[str, Any]],
    cursor: Mapping[str, Any] | None,
) -> tuple[str, str]:
    if snapshots:
        return "found_content", "found_content"
    if cursor is not None:
        return "incomplete", "time_slice"
    # Budget stops describe bounded coverage even when the provider could only
    # verify indexes.  Check them before provider error/index-only labels so a
    # terminal cap is never mistaken for exhaustive coverage.
    if any(item.get("stop_reason") in {"capture_limit", "cc_batch_limit", "time_slice"} for item in providers):
        return "incomplete", next(str(item.get("stop_reason")) for item in providers if item.get("stop_reason") in {"capture_limit", "cc_batch_limit", "time_slice"})
    statuses = {str(item.get("status")) for item in providers}
    if "error" in statuses and not (statuses - {"error", "no_match"}):
        return "error", "provider_error"
    if "error" in statuses:
        return "error", "provider_error"
    if any(status in {"index_only", "success"} for status in statuses):
        return "index_only", "index_only"
    return "no_match", "no_match"


def _query_date_compact(value: str | None) -> str | None:
    # ``claimed_publication_date`` is optional for the wider lookup.  Keep
    # compatibility with callers that serialized an unknown date as an empty
    # string, while leaving non-empty values on the strict date parser.  The
    # corroboration-mode requirement is enforced by ``_build_bounds`` after
    # this normalization, so an empty string cannot authorize that query.
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _parse_date(value, "claimed_publication_date").strftime("%Y%m%d")


class _DeadlineHTTPClient:
    """Buffer the whole response within one absolute request budget.

    HTTPX's read timeout resets for each chunk. Cancelling the asynchronous
    request bounds headers, redirects and the complete body together, and
    closes the in-flight connection before returning to the sync dispatcher.
    """

    def __init__(self, timeout: float) -> None:
        self.loop = asyncio.new_event_loop()
        self.timeout = timeout
        self.client: httpx.AsyncClient | None = None

    async def _get(self, url: str, kwargs: Mapping[str, Any]) -> Any:
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=self.timeout)
        return await self.client.get(url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> Any:
        budget = kwargs["timeout"]
        return self.loop.run_until_complete(
            asyncio.wait_for(self._get(url, kwargs), timeout=budget)
        )

    def close(self) -> None:
        try:
            if self.client is not None:
                self.loop.run_until_complete(self.client.aclose())
        finally:
            self.loop.close()


def _new_http_client(client: Any, timeout: float) -> tuple[Any, bool]:
    if client is not None:
        return client, False
    return _DeadlineHTTPClient(timeout), True


def _write_receipt(
    *,
    receipt: Mapping[str, Any],
    paths: ValidatedPaths,
) -> tuple[str, str]:
    digest = _write_immutable_json(paths.output_file, receipt)
    return _relative(paths.output_file, paths.root), digest


def _failure_without_receipt(error: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": PUBLIC_TOOL_NAME,
        "status": "failed",
        "archive_status": "error",
        "error": _safe_error(error),
    }


def check_web_history(
    url: str,
    prior_art_cutoff_date: str,
    mode: str,
    workspace_root: str,
    output_file: str,
    artifact_dir: str,
    cutoff_timezone: str = DEFAULT_TIMEZONE,
    claimed_publication_date: str | None = None,
    claimed_date_evidence: Any = None,
    resume_from: Mapping[str, Any] | None = None,
    *,
    client: Any = None,
    time_budget_seconds: float | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Check one page's historical archive evidence and publish a receipt.

    The first seven parameters mirror the frozen MCP contract.  ``client`` and
    timing keyword arguments are intentionally private conveniences for
    deterministic service tests; they are absent from the MCP input schema.
    """

    try:
        requested_url = _validate_http_url(url)
        lookup_url = _archive_lookup_url(requested_url)
        if mode not in {"corroborate_claimed_date", "find_pre_cutoff_version"}:
            raise HistoryServiceError("mode must be corroborate_claimed_date or find_pre_cutoff_version")
        compact_claimed = _query_date_compact(claimed_publication_date)
        bounds = _build_bounds(prior_art_cutoff_date, mode, compact_claimed, cutoff_timezone)
        paths = _validate_paths(workspace_root, output_file, artifact_dir)
        prior, _prior_path = _resume_pointer(resume_from, paths.root)
        if prior is not None:
            _verify_prior_artifacts(prior, paths.root)
            prior_query = prior.get("query")
            if isinstance(prior_query, Mapping):
                if prior_query.get("url") != requested_url:
                    raise HistoryServiceError("resume_from query URL does not match")
                if prior_query.get("mode") != mode:
                    raise HistoryServiceError("resume_from query mode does not match")
                if prior_query.get("prior_art_cutoff_date") != str(prior_art_cutoff_date).strip():
                    raise HistoryServiceError("resume_from cutoff does not match")
                if prior_query.get("cutoff_timezone", DEFAULT_TIMEZONE) != cutoff_timezone:
                    raise HistoryServiceError("resume_from cutoff timezone does not match")
                if prior_query.get("claimed_publication_date") != compact_claimed:
                    raise HistoryServiceError("resume_from claimed publication date does not match")
                if prior_query.get("claimed_date_evidence") != claimed_date_evidence:
                    raise HistoryServiceError("resume_from claimed date evidence does not match")
                if prior_query.get("derived_utc_bounds") != bounds.as_dict():
                    raise HistoryServiceError("resume_from derived UTC bounds do not match")
        timeout = _configured_timeout() if timeout_seconds is None else float(timeout_seconds)
        if timeout <= 0:
            raise HistoryServiceError("timeout_seconds must be positive")
        deadline = Deadline(_time_slice_seconds(time_budget_seconds))
        artifacts: list[dict[str, Any]] = _dedupe_artifacts(prior.get("artifacts", []) if isinstance(prior, Mapping) else [])
        snapshots: list[dict[str, Any]] = [dict(item) for item in prior.get("snapshots", []) if isinstance(item, Mapping)] if isinstance(prior, Mapping) else []
        provider_results: list[dict[str, Any]] = [dict(item) for item in prior.get("provider_results", []) if isinstance(item, Mapping)] if isinstance(prior, Mapping) else []
        prior_cursor = prior.get("next_cursor") if isinstance(prior, Mapping) else None
        provider_updates: list[dict[str, Any]] = []
        new_snapshots: list[dict[str, Any]] = []
        cursor: dict[str, Any] | None = None
        errors: list[str] = []
        http_client, should_close = _new_http_client(client, timeout)
        limiter = CCRateLimiter()
        try:
            if not bounds.valid:
                # The requested half-open interval contains no instant.  This
                # is a complete, truthful no-match without touching providers.
                provider_results = provider_results or [
                    {"provider": "wayback", "status": "not_queried", "captures_indexed": 0, "capture_attempts": 0, "distinct_content_attempts": 0},
                    {"provider": "common_crawl", "status": "not_queried", "cc_batches_queried": 0, "capture_attempts": 0, "distinct_content_attempts": 0},
                ]
                stop_reason = "empty_date_range"
                archive_status = "no_match"
            elif prior is not None and prior_cursor is None:
                stop_reason = str((prior.get("coverage") or {}).get("stop_reason", "prior_terminal")) if isinstance(prior.get("coverage"), Mapping) else "prior_terminal"
                archive_status = str(prior.get("archive_status", "no_match"))
            elif isinstance(prior_cursor, Mapping) and ("cc_collections" in prior_cursor or "cc_next_collection_index" in prior_cursor):
                provider, new_snapshots, cursor, provider_errors = _cc_provider(
                    client=http_client,
                    requested_url=requested_url,
                    lookup_url=lookup_url,
                    bounds=bounds,
                    root=paths.root,
                    artifact_dir=paths.artifact_dir,
                    artifacts=artifacts,
                    prior_result=prior,
                    deadline=deadline,
                    timeout=timeout,
                    limiter=limiter,
                )
                provider_updates.append(provider)
                errors.extend(provider_errors)
                snapshots = _merge_snapshots(snapshots, new_snapshots)
                archive_status, stop_reason = _archive_status(snapshots, _merge_provider_results(provider_results, provider_updates), cursor)
            elif isinstance(prior_cursor, Mapping) and "wayback_candidates" in prior_cursor:
                provider, new_snapshots, cursor, provider_errors = _wayback_provider(
                    client=http_client,
                    requested_url=requested_url,
                    lookup_url=lookup_url,
                    bounds=bounds,
                    root=paths.root,
                    artifact_dir=paths.artifact_dir,
                    artifacts=artifacts,
                    prior_result=prior,
                    deadline=deadline,
                    timeout=timeout,
                )
                provider_updates.append(provider)
                errors.extend(provider_errors)
                snapshots = _merge_snapshots(snapshots, new_snapshots)
                if new_snapshots:
                    archive_status, stop_reason = "found_content", "found_content"
                elif cursor is None:
                    # Wayback continuation exhausted its indexed captures;
                    # Common Crawl remains the mandated fallback provider.
                    cc_provider, cc_snapshots, cc_cursor, cc_errors = _cc_provider(
                        client=http_client,
                        requested_url=requested_url,
                        lookup_url=lookup_url,
                        bounds=bounds,
                        root=paths.root,
                        artifact_dir=paths.artifact_dir,
                        artifacts=artifacts,
                        prior_result=prior,
                        deadline=deadline,
                        timeout=timeout,
                        limiter=limiter,
                    )
                    provider_updates.append(cc_provider)
                    errors.extend(cc_errors)
                    snapshots = _merge_snapshots(snapshots, cc_snapshots)
                    cursor = cc_cursor
                    archive_status, stop_reason = _archive_status(snapshots, _merge_provider_results(provider_results, provider_updates), cursor)
                else:
                    archive_status, stop_reason = _archive_status(snapshots, _merge_provider_results(provider_results, provider_updates), cursor)
            else:
                wayback_provider, wayback_snapshots, wayback_cursor, wayback_errors = _wayback_provider(
                    client=http_client,
                    requested_url=requested_url,
                    lookup_url=lookup_url,
                    bounds=bounds,
                    root=paths.root,
                    artifact_dir=paths.artifact_dir,
                    artifacts=artifacts,
                    prior_result=None,
                    deadline=deadline,
                    timeout=timeout,
                )
                provider_updates.append(wayback_provider)
                errors.extend(wayback_errors)
                snapshots = _merge_snapshots(snapshots, wayback_snapshots)
                if wayback_snapshots:
                    archive_status, stop_reason = "found_content", "found_content"
                elif wayback_cursor is not None:
                    cursor = wayback_cursor
                    archive_status, stop_reason = "incomplete", "time_slice"
                else:
                    # Wayback candidates at or after the exclusive cutoff
                    # were filtered before replay; continue with Common Crawl
                    # without ever replaying those out-of-range captures.
                    cc_provider, cc_snapshots, cc_cursor, cc_errors = _cc_provider(
                        client=http_client,
                        requested_url=requested_url,
                        lookup_url=lookup_url,
                        bounds=bounds,
                        root=paths.root,
                        artifact_dir=paths.artifact_dir,
                        artifacts=artifacts,
                        prior_result=None,
                        deadline=deadline,
                        timeout=timeout,
                        limiter=limiter,
                    )
                    provider_updates.append(cc_provider)
                    errors.extend(cc_errors)
                    snapshots = _merge_snapshots(snapshots, cc_snapshots)
                    cursor = cc_cursor
                    archive_status, stop_reason = _archive_status(snapshots, _merge_provider_results([], provider_updates), cursor)
        finally:
            if should_close:
                with contextlib.suppress(Exception):
                    http_client.close()
        provider_results = _merge_provider_results(provider_results, provider_updates)
        # A selected snapshot is only historical content validated in this
        # invocation or an integrity-checked prior continuation.
        selected = _select_snapshot(snapshots)
        counts = _provider_capture_counts(provider_results)
        prior_coverage = prior.get("coverage") if isinstance(prior, Mapping) else None
        cc_batches = max(
            _as_int((prior_coverage or {}).get("cc_batches_queried")) or 0 if isinstance(prior_coverage, Mapping) else 0,
            max((_as_int(item.get("cc_batches_queried")) or 0 for item in provider_results if item.get("provider") == "common_crawl"), default=0),
        )
        coverage: dict[str, Any] = {
            "cc_batch_limit": CC_BATCH_LIMIT,
            "cc_capture_limit": CC_CAPTURE_LIMIT,
            "cc_batches_queried": cc_batches,
            "complete": cursor is None and stop_reason not in {"capture_limit", "cc_batch_limit", "provider_error", "time_slice"},
            "stop_reason": stop_reason,
            "provider_capture_attempts": counts,
            "wayback_capture_attempts": counts["wayback"],
            "common_crawl_capture_attempts": counts["common_crawl"],
            "provider_distinct_content_attempts": {
                "wayback": max((_as_int(item.get("distinct_content_attempts")) or 0 for item in provider_results if item.get("provider") == "wayback"), default=0),
                "common_crawl": max((_as_int(item.get("distinct_content_attempts")) or 0 for item in provider_results if item.get("provider") == "common_crawl"), default=0),
            },
        }
        cc_ids: list[str] = []
        cc_total: int | None = None
        cc_scope_truncated = False
        for item in provider_results:
            if item.get("provider") != "common_crawl":
                continue
            value = _as_int(item.get("cc_collections_total"))
            if value is not None:
                cc_total = max(cc_total or 0, value)
            cc_scope_truncated = cc_scope_truncated or bool(item.get("cc_collection_scope_truncated"))
            if isinstance(item.get("collections"), list):
                for collection in item.get("collections", []):
                    if not isinstance(collection, Mapping):
                        continue
                    collection_id = _as_str(collection.get("id"))
                    if collection_id and collection_id not in cc_ids:
                        cc_ids.append(collection_id)
        if cc_total is not None:
            coverage["cc_collections_total"] = cc_total
        coverage["cc_collection_scope_truncated"] = cc_scope_truncated
        coverage["cc_collection_ids_queried"] = cc_ids
        query: dict[str, Any] = {
            "url": requested_url,
            "mode": mode,
            "claimed_publication_date": compact_claimed,
            "claimed_date_evidence": claimed_date_evidence,
            "prior_art_cutoff_date": str(prior_art_cutoff_date).strip(),
            "cutoff_timezone": cutoff_timezone,
            "derived_utc_bounds": bounds.as_dict(),
        }
        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "tool": PUBLIC_TOOL_NAME,
            "query": query,
            "archive_status": archive_status,
            "provider_results": provider_results,
            "snapshots": snapshots,
            "selected_snapshot": selected,
            "coverage": coverage,
            "artifacts": _dedupe_artifacts(artifacts),
            "next_cursor": cursor,
        }
        result_file, result_hash = _write_receipt(receipt=receipt, paths=paths)
        response = dict(receipt)
        response.update({"status": "completed", "result_file": result_file, "result_sha256": result_hash, "receipt_file": result_file, "receipt_sha256": result_hash})
        if errors:
            response["provider_errors"] = errors[:32]
        return response
    except (HistoryServiceError, WorkspaceError, OSError, ValueError) as exc:
        return _failure_without_receipt(_safe_error(exc))


def _tool_list() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": TOOL_NAME,
                "description": (
                    "Verify historical web content before an exclusive patent cutoff. "
                    "Wayback CDX is checked first, then Common Crawl WARC/ARC ranges. "
                    "The result is a compact immutable receipt; bodies are stored only "
                    "under the explicit artifact_dir."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "url": {"type": "string", "description": "Exact page URL to corroborate."},
                        "prior_art_cutoff_date": {"type": "string", "pattern": "^[0-9]{8}$", "description": "Exclusive local cutoff date in YYYYMMDD."},
                        "mode": {"type": "string", "enum": ["corroborate_claimed_date", "find_pre_cutoff_version"]},
                        "workspace_root": {"type": "string", "description": "Absolute case workspace root."},
                        "output_file": {"type": "string", "description": "Absolute new result receipt path under the workspace."},
                        "artifact_dir": {"type": "string", "description": "Absolute artifact directory beside output_file under the same attempt."},
                        "cutoff_timezone": {"type": "string", "default": DEFAULT_TIMEZONE},
                        "claimed_publication_date": {
                            "type": "string",
                            "description": (
                                "Optional page-claimed date (YYYYMMDD or YYYY-MM-DD); omit when unknown. "
                                "An empty string is treated as omitted only in find_pre_cutoff_version; "
                                "corroborate_claimed_date requires a non-empty valid date."
                            ),
                        },
                        "claimed_date_evidence": {"description": "Caller supplied quote or source pointer retained as a hint."},
                        "resume_from": {"type": "object", "description": "Prior task-relative result_file plus result_sha256."},
                    },
                    "required": ["url", "prior_art_cutoff_date", "mode", "workspace_root", "output_file", "artifact_dir"],
                },
            }
        ]
    }


def _response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_request(request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Handle one newline-delimited JSON-RPC/MCP message."""

    method = request.get("method")
    req_id = request.get("id")
    if method == "initialize":
        requested_version = (request.get("params") or {}).get("protocolVersion")
        version = requested_version if isinstance(requested_version, str) else "2024-11-05"
        return _response(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
            },
        )
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "ping":
        return _response(req_id, {})
    if method == "tools/list":
        return _response(req_id, _tool_list())
    if method == "tools/call":
        params = request.get("params")
        if not isinstance(params, Mapping):
            return _error(req_id, -32602, "tools/call params must be an object")
        if params.get("name") != TOOL_NAME:
            return _error(req_id, -32602, f"unknown tool: {params.get('name')!r}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, Mapping):
            result = _failure_without_receipt("tool arguments must be an object")
        else:
            result = check_web_history(
                arguments.get("url", ""),
                arguments.get("prior_art_cutoff_date", ""),
                arguments.get("mode", ""),
                arguments.get("workspace_root", ""),
                arguments.get("output_file", ""),
                arguments.get("artifact_dir", ""),
                arguments.get("cutoff_timezone", DEFAULT_TIMEZONE),
                arguments.get("claimed_publication_date"),
                arguments.get("claimed_date_evidence"),
                arguments.get("resume_from"),
            )
        payload: dict[str, Any] = {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)}]
        }
        if result.get("status") == "failed":
            payload["isError"] = True
        return _response(req_id, payload)
    if req_id is None:
        return None
    return _error(req_id, -32601, f"method not found: {method!r}")


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        request_id = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("JSON-RPC request must be an object")
            request_id = request.get("id")
            response = handle_request(request)
        except json.JSONDecodeError:
            response = _error(None, -32700, "invalid JSON")
        except ValueError as exc:
            response = _error(request_id, -32600, _safe_error(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
