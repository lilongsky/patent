"""Minimal exact-DOI public open-access adapter for the M4.10 slice."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .config import ConfigError


OPENALEX_WORKS_URL = "https://api.openalex.org/works/"
PUBLIC_DOI_RESPONSE_SCHEMA_VERSION = 1
PUBLIC_DOI_MAX_REDIRECTS = 3
PUBLIC_DOI_MIN_BYTES = len(b"%PDF-")
PUBLIC_DOI_MAX_BYTES = 40 * 1024 * 1024
PUBLIC_DOI_MAX_JSON_BYTES = 2 * 1024 * 1024
PUBLIC_DOI_TIMEOUT_SECONDS = 20.0
PUBLIC_DOI_ERROR_CLASSES = frozenset({
    "public_doi_invalid_doi",
    "public_doi_invalid_request",
    "public_doi_unavailable",
    "public_doi_timeout",
    "public_doi_http_error",
    "public_doi_http_429",
    "public_doi_http_5xx",
    "public_doi_redirect_limit",
    "public_doi_unsafe_url",
    "public_doi_response_invalid",
    "public_doi_response_too_large",
    "public_doi_content_length_invalid",
    "public_doi_content_length_mismatch",
    "public_doi_content_type_mismatch",
    "public_doi_oversize",
    "public_doi_pdf_magic_mismatch",
    "public_doi_path_invalid",
    "public_doi_identity_mismatch",
    "public_doi_content_integrity_failed",
    "public_doi_client_error",
})

_PUBLIC_DOI_FILENAMES = ("public-doi.pdf", ".public-doi.pdf.tmp")


class PublicDoiError(ConfigError):
    def __init__(self, error_class: str):
        self.error_class = error_class
        super().__init__(error_class)


def _doi(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value)
    value = re.sub(r"^doi:", "", value).strip()
    return value if re.fullmatch(r"10\.\d{4,9}/[^\s\"<>]+", value) else None


def _safe_url(value: object, *, expected_host: str | None = None) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise PublicDoiError("public_doi_unsafe_url")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise PublicDoiError("public_doi_unsafe_url") from None
    if (
        parts.scheme != "https"
        or host is None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or (port is not None and port != 443)
    ):
        raise PublicDoiError("public_doi_unsafe_url")
    host = host.rstrip(".").lower()
    if expected_host is not None and host != expected_host.rstrip(".").lower():
        raise PublicDoiError("public_doi_unsafe_url")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".localhost", ".local", ".internal", ".lan")
    ):
        raise PublicDoiError("public_doi_unsafe_url")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise PublicDoiError("public_doi_unsafe_url")
    return value


def _root_chain_is_safe(root: Path) -> bool:
    current = root
    try:
        while True:
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                return False
            parent = current.parent
            if parent == current:
                return True
            current = parent
    except OSError:
        return False


def _safe_root(value: object) -> Path:
    if not isinstance(value, str):
        raise PublicDoiError("public_doi_path_invalid")
    root = Path(value)
    if not root.is_absolute() or root.is_symlink() or ".." in root.parts:
        raise PublicDoiError("public_doi_path_invalid")
    try:
        resolved = root.resolve(strict=True)
        info = os.lstat(root)
    except OSError:
        raise PublicDoiError("public_doi_path_invalid") from None
    if (
        resolved != root
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or not _root_chain_is_safe(root)
    ):
        raise PublicDoiError("public_doi_path_invalid")
    return root


def _root_open_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or not directory or os.open not in getattr(os, "supports_dir_fd", ()):
        raise PublicDoiError("public_doi_path_invalid")
    return os.O_RDONLY | directory | nofollow | getattr(os, "O_CLOEXEC", 0)


def _open_root(value: object) -> tuple[Path, int, tuple[int, int]]:
    root = _safe_root(value)
    fd = None
    keep_fd = False
    try:
        flags = _root_open_flags()
        fd = os.open(os.sep, flags)
        for part in root.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise PublicDoiError("public_doi_path_invalid")
        keep_fd = True
        return root, fd, (info.st_dev, info.st_ino)
    except PublicDoiError:
        raise
    except OSError:
        raise PublicDoiError("public_doi_path_invalid") from None
    finally:
        if fd is not None and not keep_fd:
            try:
                os.close(fd)
            except OSError:
                pass


def _root_is_intact(root: Path, root_fd: int, identity: tuple[int, int]) -> bool:
    try:
        fd_info = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(fd_info.st_mode)
            or (fd_info.st_dev, fd_info.st_ino) != identity
            or not _root_chain_is_safe(root)
            or root.resolve(strict=True) != root
        ):
            return False
        path_info = os.lstat(root)
        return (
            stat.S_ISDIR(path_info.st_mode)
            and not stat.S_ISLNK(path_info.st_mode)
            and (path_info.st_dev, path_info.st_ino) == identity
        )
    except OSError:
        return False


def _unlink_at(root_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=root_fd)
    except FileNotFoundError:
        return
    except OSError:
        return


def _cleanup_root_files(root_fd: int) -> None:
    for name in _PUBLIC_DOI_FILENAMES:
        _unlink_at(root_fd, name)
    try:
        os.fsync(root_fd)
    except OSError:
        pass


def _at_exists(root_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        raise PublicDoiError("public_doi_path_invalid") from None
    return True


def _open_exclusive_at(root_fd: int, name: str) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or os.open not in getattr(os, "supports_dir_fd", ()):
        raise PublicDoiError("public_doi_path_invalid")
    try:
        return os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=root_fd,
        )
    except OSError:
        raise PublicDoiError("public_doi_path_invalid") from None


def _open_readonly_at(root_fd: int, name: str) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or os.open not in getattr(os, "supports_dir_fd", ()):
        raise PublicDoiError("public_doi_path_invalid")
    try:
        return os.open(
            name,
            os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
            dir_fd=root_fd,
        )
    except OSError:
        raise PublicDoiError("public_doi_path_invalid") from None


def _status_error(status_code: int) -> str | None:
    if status_code == 404:
        return "public_doi_unavailable"
    if status_code == 429:
        return "public_doi_http_429"
    if status_code >= 500:
        return "public_doi_http_5xx"
    if status_code != 200:
        return "public_doi_unavailable"
    return None


def _resolve_endpoints(
    host: str,
    port: int,
    resolver: Callable[..., list[tuple]],
) -> list[tuple[int, tuple]]:
    try:
        records = list(resolver(host, port, type=socket.SOCK_STREAM))
    except TypeError:
        try:
            records = list(resolver(host, port))
        except (OSError, socket.gaierror, ValueError, TypeError):
            raise PublicDoiError("public_doi_unsafe_url") from None
    except (OSError, socket.gaierror, ValueError, TypeError):
        raise PublicDoiError("public_doi_unsafe_url") from None
    endpoints = []
    for record in records:
        if not isinstance(record, tuple) or len(record) < 5:
            raise PublicDoiError("public_doi_unsafe_url")
        family, _socktype, _protocol, _canonname, sockaddr = record[:5]
        if family not in {socket.AF_INET, socket.AF_INET6} or not isinstance(sockaddr, tuple):
            raise PublicDoiError("public_doi_unsafe_url")
        if not sockaddr or not isinstance(sockaddr[0], str):
            raise PublicDoiError("public_doi_unsafe_url")
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            raise PublicDoiError("public_doi_unsafe_url") from None
        if not address.is_global:
            raise PublicDoiError("public_doi_unsafe_url")
        endpoints.append((family, (sockaddr[0], port, *sockaddr[2:])))
    if not endpoints:
        raise PublicDoiError("public_doi_unsafe_url")
    return endpoints


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, endpoint: tuple[int, tuple], timeout: float):
        self._endpoint_family, self._endpoint = endpoint
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )

    def connect(self) -> None:
        sock = socket.socket(self._endpoint_family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._endpoint)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


class _PinnedStream(httpx.SyncByteStream):
    def __init__(self, connection: _PinnedHTTPSConnection, response: http.client.HTTPResponse, request):
        self.connection = connection
        self.response = response
        self.request = request

    def __iter__(self):
        try:
            while True:
                chunk = self.response.read(64 * 1024)
                if not chunk:
                    return
                yield chunk
        except socket.timeout as error:
            raise httpx.ReadTimeout("public DOI timeout", request=self.request) from error
        except OSError as error:
            raise httpx.ReadError("public DOI HTTP error", request=self.request) from error

    def close(self) -> None:
        try:
            self.response.close()
        finally:
            self.connection.close()


class _PinnedTransport(httpx.BaseTransport):
    def __init__(
        self,
        resolver: Callable[..., list[tuple]],
        timeout_seconds: float,
        connection_factory: Callable[[str, int, tuple[int, tuple], float], _PinnedHTTPSConnection],
    ):
        self.resolver = resolver
        self.timeout_seconds = timeout_seconds
        self.connection_factory = connection_factory

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https" or request.url.port not in {None, 443}:
            raise httpx.UnsupportedProtocol("public DOI HTTPS required")
        host = request.url.host
        port = request.url.port or 443
        endpoints = _resolve_endpoints(host, port, self.resolver)
        target = request.url.raw_path.decode("ascii") or "/"
        headers = {
            name: value
            for name, value in request.headers.multi_items()
            if name.lower() not in {"host", "connection", "accept-encoding"}
        }
        for endpoint in endpoints:
            connection = None
            try:
                connection = self.connection_factory(
                    host, port, endpoint, self.timeout_seconds
                )
                connection.request("GET", target, headers=headers)
                response = connection.getresponse()
                return httpx.Response(
                    response.status,
                    headers=response.getheaders(),
                    stream=_PinnedStream(connection, response, request),
                    request=request,
                )
            except (socket.timeout, TimeoutError) as error:
                if connection is not None:
                    connection.close()
                raise httpx.ConnectTimeout("public DOI timeout", request=request) from error
            except OSError as error:
                if connection is not None:
                    connection.close()
                continue
        raise httpx.ConnectError("public DOI connection failed", request=request)

    def close(self) -> None:
        return None


def _get_json(client: httpx.Client, url: str) -> dict:
    current = _safe_url(url, expected_host="api.openalex.org")
    for _ in range(PUBLIC_DOI_MAX_REDIRECTS + 1):
        try:
            response_context = client.stream("GET", current, follow_redirects=False)
            with response_context as response:
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location")
                    if not isinstance(location, str) or not location:
                        raise PublicDoiError("public_doi_unsafe_url")
                    current = _safe_url(
                        urljoin(current, location), expected_host="api.openalex.org"
                    )
                    continue
                error_class = _status_error(response.status_code)
                if error_class is not None:
                    raise PublicDoiError(error_class)
                length = response.headers.get("content-length")
                if length is not None and (
                    not length.isdigit() or int(length) > PUBLIC_DOI_MAX_JSON_BYTES
                ):
                    raise PublicDoiError("public_doi_response_too_large")
                chunks = []
                size = 0
                try:
                    for chunk in response.iter_bytes(64 * 1024):
                        size += len(chunk)
                        if size > PUBLIC_DOI_MAX_JSON_BYTES:
                            raise PublicDoiError("public_doi_response_too_large")
                        chunks.append(chunk)
                except PublicDoiError:
                    raise
                except httpx.TimeoutException:
                    raise PublicDoiError("public_doi_timeout") from None
                except httpx.HTTPError:
                    raise PublicDoiError("public_doi_http_error") from None
                try:
                    payload = json.loads(b"".join(chunks))
                except (ValueError, UnicodeError):
                    raise PublicDoiError("public_doi_response_invalid") from None
                if not isinstance(payload, dict):
                    raise PublicDoiError("public_doi_response_invalid")
                return payload
        except httpx.TimeoutException:
            raise PublicDoiError("public_doi_timeout") from None
        except httpx.HTTPError:
            raise PublicDoiError("public_doi_http_error") from None
    raise PublicDoiError("public_doi_redirect_limit")


def _pdf_url(payload: dict) -> str:
    locations = []
    for key in ("best_oa_location", "primary_location"):
        value = payload.get(key)
        if isinstance(value, dict):
            locations.append(value)
    value = payload.get("locations")
    if isinstance(value, list):
        locations.extend(item for item in value if isinstance(item, dict))
    for location in locations:
        value = location.get("pdf_url")
        if isinstance(value, str) and value.strip():
            return _safe_url(value)
    raise PublicDoiError("public_doi_unavailable")


def _work_metadata(payload: dict, doi: str) -> tuple[dict, str]:
    observed = _doi(payload.get("doi"))
    if observed is None and isinstance(payload.get("ids"), dict):
        observed = _doi(payload["ids"].get("doi"))
    if observed != doi:
        raise PublicDoiError("public_doi_identity_mismatch")
    title = payload.get("title")
    year = payload.get("publication_year")
    authorships = payload.get("authorships", [])
    if not isinstance(title, str) or not title.strip():
        raise PublicDoiError("public_doi_response_invalid")
    if year is not None and (not isinstance(year, int) or isinstance(year, bool)):
        raise PublicDoiError("public_doi_response_invalid")
    if not isinstance(authorships, list):
        raise PublicDoiError("public_doi_response_invalid")
    authors = []
    for authorship in authorships:
        if not isinstance(authorship, dict):
            raise PublicDoiError("public_doi_response_invalid")
        author = authorship.get("author")
        name = author.get("display_name") if isinstance(author, dict) else None
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise PublicDoiError("public_doi_response_invalid")
            authors.append(name)
    return {
        "schema_version": PUBLIC_DOI_RESPONSE_SCHEMA_VERSION,
        "status": "success",
        "doi": observed,
        "title": title,
        "year": year,
        "authors": list(dict.fromkeys(authors)),
    }, _pdf_url(payload)


def _verify_final(
    root_fd: int,
    root_path: Path,
    expected_size: int,
    expected_sha256: str,
) -> tuple[Path, str, int]:
    check_fd = _open_readonly_at(root_fd, "public-doi.pdf")
    try:
        info = os.fstat(check_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
            raise PublicDoiError("public_doi_path_invalid")
        digest = hashlib.sha256()
        first = b""
        while True:
            chunk = os.read(check_fd, 64 * 1024)
            if not chunk:
                break
            if len(first) < 5:
                first += chunk[: 5 - len(first)]
            digest.update(chunk)
        if first != b"%PDF-":
            raise PublicDoiError("public_doi_pdf_magic_mismatch")
        if digest.hexdigest() != expected_sha256:
            raise PublicDoiError("public_doi_path_invalid")
    finally:
        os.close(check_fd)
    return root_path / "public-doi.pdf", digest.hexdigest(), expected_size


def _write_pdf(
    client: httpx.Client,
    url: str,
    root_path: Path,
    root_fd: int,
    root_identity: tuple[int, int],
) -> tuple[Path, str, int]:
    current = _safe_url(url)
    origin_host = urlsplit(current).hostname
    if origin_host is None:
        raise PublicDoiError("public_doi_unsafe_url")
    for _ in range(PUBLIC_DOI_MAX_REDIRECTS + 1):
        try:
            with client.stream("GET", current, follow_redirects=False) as response:
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location")
                    if not isinstance(location, str) or not location:
                        raise PublicDoiError("public_doi_unsafe_url")
                    current = _safe_url(
                        urljoin(current, location), expected_host=origin_host
                    )
                    continue
                error_class = _status_error(response.status_code)
                if error_class is not None:
                    raise PublicDoiError(error_class)
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if content_type != "application/pdf":
                    raise PublicDoiError("public_doi_content_type_mismatch")
                content_length = response.headers.get("content-length")
                declared = None
                if content_length is not None:
                    if not content_length.isdigit():
                        raise PublicDoiError("public_doi_content_length_invalid")
                    declared = int(content_length)
                    if declared > PUBLIC_DOI_MAX_BYTES:
                        raise PublicDoiError("public_doi_oversize")
                if not _root_is_intact(root_path, root_fd, root_identity):
                    raise PublicDoiError("public_doi_path_invalid")
                if _at_exists(root_fd, "public-doi.pdf") or _at_exists(
                    root_fd, ".public-doi.pdf.tmp"
                ):
                    raise PublicDoiError("public_doi_path_invalid")
                fd = _open_exclusive_at(root_fd, ".public-doi.pdf.tmp")
                size = 0
                digest = hashlib.sha256()
                try:
                    try:
                        output = os.fdopen(fd, "wb")
                    except Exception:
                        os.close(fd)
                        raise
                    with output:
                        for chunk in response.iter_bytes(64 * 1024):
                            size += len(chunk)
                            if size > PUBLIC_DOI_MAX_BYTES:
                                raise PublicDoiError("public_doi_oversize")
                            digest.update(chunk)
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                except Exception:
                    _unlink_at(root_fd, ".public-doi.pdf.tmp")
                    raise
                if declared is not None and declared != size:
                    _unlink_at(root_fd, ".public-doi.pdf.tmp")
                    raise PublicDoiError("public_doi_content_length_mismatch")
                if not _root_is_intact(root_path, root_fd, root_identity):
                    _cleanup_root_files(root_fd)
                    raise PublicDoiError("public_doi_path_invalid")
                try:
                    os.rename(
                        ".public-doi.pdf.tmp",
                        "public-doi.pdf",
                        src_dir_fd=root_fd,
                        dst_dir_fd=root_fd,
                    )
                except OSError:
                    _unlink_at(root_fd, ".public-doi.pdf.tmp")
                    raise PublicDoiError("public_doi_path_invalid") from None
                os.fsync(root_fd)
                return _verify_final(
                    root_fd, root_path, size, digest.hexdigest()
                )
        except PublicDoiError:
            _cleanup_root_files(root_fd)
            raise
        except httpx.TimeoutException:
            _cleanup_root_files(root_fd)
            raise PublicDoiError("public_doi_timeout") from None
        except httpx.HTTPError:
            _cleanup_root_files(root_fd)
            raise PublicDoiError("public_doi_http_error") from None
        except OSError:
            _cleanup_root_files(root_fd)
            raise PublicDoiError("public_doi_client_error") from None
    _cleanup_root_files(root_fd)
    raise PublicDoiError("public_doi_redirect_limit")


class PublicDoiClient:
    """Stateless per-call client; each fetch owns and closes its HTTP client."""

    def __init__(
        self,
        timeout_seconds: float = PUBLIC_DOI_TIMEOUT_SECONDS,
        *,
        resolver: Callable[..., list[tuple]] | None = None,
        connection_factory: Callable[[str, int, tuple[int, tuple], float], _PinnedHTTPSConnection]
        | None = None,
    ):
        self.timeout_seconds = timeout_seconds
        self.resolver = resolver or socket.getaddrinfo
        self.connection_factory = connection_factory or _PinnedHTTPSConnection

    def validate(self) -> None:
        _safe_url(OPENALEX_WORKS_URL, expected_host="api.openalex.org")

    def close(self) -> None:
        # ponytail: no shared client means no global lock and no client to drain.
        return None

    def fetch_source(self, request: dict) -> dict:
        request_fields = {
            "doi", "download_root", "expected_root_dev", "expected_root_ino",
        }
        if not isinstance(request, dict) or set(request) != request_fields:
            return {"status": "failed", "error_class": "public_doi_invalid_request"}
        if any(
            isinstance(request[key], bool) or not isinstance(request[key], int)
            for key in ("expected_root_dev", "expected_root_ino")
        ):
            return {"status": "failed", "error_class": "public_doi_invalid_request"}
        doi = _doi(request.get("doi"))
        if doi is None:
            return {"status": "failed", "error_class": "public_doi_invalid_doi"}
        root_fd = None
        try:
            root_path, root_fd, root_identity = _open_root(request["download_root"])
            opened = os.fstat(root_fd)
            if (opened.st_dev, opened.st_ino) != (
                request["expected_root_dev"],
                request["expected_root_ino"],
            ):
                raise PublicDoiError("public_doi_path_invalid")
            result = None
            error = None
            try:
                api_url = OPENALEX_WORKS_URL + "https://doi.org/" + quote(doi, safe="/")
                timeout = httpx.Timeout(
                    self.timeout_seconds,
                    connect=min(5.0, self.timeout_seconds),
                )
                transport = _PinnedTransport(
                    self.resolver, self.timeout_seconds, self.connection_factory
                )
                with httpx.Client(
                    transport=transport,
                    timeout=timeout,
                    follow_redirects=False,
                    headers={"Accept": "application/json"},
                ) as client:
                    payload = _get_json(client, api_url)
                    metadata, pdf_url = _work_metadata(payload, doi)
                    file_path, content_sha256, content_size = _write_pdf(
                        client, pdf_url, root_path, root_fd, root_identity
                    )
                    result = {
                        **metadata,
                        "file_path": str(file_path),
                        "content_sha256": content_sha256,
                        "content_size": content_size,
                    }
            except PublicDoiError as caught:
                error = caught
            except Exception:
                error = PublicDoiError("public_doi_client_error")
            if not _root_is_intact(root_path, root_fd, root_identity):
                _cleanup_root_files(root_fd)
                error = PublicDoiError("public_doi_path_invalid")
                result = None
            elif error is not None:
                _cleanup_root_files(root_fd)
            if error is not None:
                return {"status": "failed", "error_class": error.error_class}
            return result
        except PublicDoiError as error:
            if root_fd is not None:
                _cleanup_root_files(root_fd)
            return {"status": "failed", "error_class": error.error_class}
        except Exception:
            if root_fd is not None:
                _cleanup_root_files(root_fd)
            return {"status": "failed", "error_class": "public_doi_client_error"}
        finally:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError:
                    pass

    def tool_adapters(self) -> dict[str, Callable[[dict], dict]]:
        return {"fetch_source": self.fetch_source}
