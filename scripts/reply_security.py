"""Small stdlib-only filesystem primitives for Reply V1 trust boundaries."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, NamedTuple


class SecurityError(ValueError):
    """A fail-closed filesystem or snapshot error."""


class Snapshot(NamedTuple):
    path: Path
    identity: tuple[int, int, int, int, int]
    digest: str
    data: bytes


def _directory_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _file_flags() -> int:
    return os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _parts(value: Path | str, *, absolute: bool) -> tuple[Path, tuple[str, ...]]:
    # Check the caller's representation before Path() erases '.', empty, and
    # repeated components.  Reply paths are canonical POSIX strings.
    raw = value if isinstance(value, str) else str(value) if isinstance(value, Path) else None
    if raw is not None:
        raw_absolute = raw.startswith("/")
        if absolute and not raw_absolute:
            raise SecurityError("path must be absolute")
        if not absolute and raw_absolute:
            raise SecurityError("path must be relative")
        if "\\" in raw or (len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":"):
            raise SecurityError("path must use canonical POSIX separators")
        raw_parts = raw.split("/")
        if raw_absolute:
            if raw.startswith("//"):
                raise SecurityError("path must use canonical POSIX separators")
            raw_parts = raw_parts[1:]
        if not raw_parts or any(part in {"", ".", ".."} for part in raw_parts):
            raise SecurityError("path must not contain empty, '.', or '..' components")
    path = Path(value)
    if absolute and not path.is_absolute():
        raise SecurityError("path must be absolute")
    if not absolute and path.is_absolute():
        raise SecurityError("path must be relative")
    parts = path.parts[1:] if path.is_absolute() else path.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise SecurityError("path must not contain empty, '.', or '..' components")
    return path, tuple(parts)


def relative_parts(value: Path | str) -> tuple[str, ...]:
    return _parts(value, absolute=False)[1]


def lexical_path(root: Path, relative: Path | str) -> Path:
    """Return a lexical child path after rejecting traversal components."""
    root = Path(root)
    _parts(relative, absolute=False)
    return root / Path(relative)


def validate_root_selected_attempt(
    root: Path,
    task_key: object,
    attempt_id: object,
    attempt_dir: object,
    output_file: object,
    *,
    payload: dict | None = None,
    label: str = "root selected attempt",
) -> tuple[Path, Path]:
    """Validate root selection identity and bind its output to its attempt dir."""
    if not isinstance(task_key, str) or not task_key:
        raise SecurityError(f"{label} task_key is invalid")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise SecurityError(f"{label} attempt_id is invalid")
    if not isinstance(attempt_dir, str) or not attempt_dir:
        raise SecurityError(f"{label} attempt_dir is invalid")
    if not isinstance(output_file, str) or not output_file:
        raise SecurityError(f"{label} output_file is invalid")
    try:
        attempt_dir_path = lexical_path(root, attempt_dir)
        output_path = lexical_path(root, output_file)
    except SecurityError as exc:
        raise SecurityError(f"{label} paths are not safely relative") from exc
    if output_path == attempt_dir_path:
        raise SecurityError(f"{label} output_file must be inside attempt_dir")
    try:
        output_path.relative_to(attempt_dir_path)
    except ValueError as exc:
        raise SecurityError(f"{label} output_file must be inside attempt_dir") from exc
    if payload is not None:
        if not isinstance(payload, dict):
            raise SecurityError(f"{label} payload is not an object")
        if payload.get("task_key") != task_key or payload.get("attempt_id") != attempt_id:
            raise SecurityError(f"{label} identity mismatch")
    return attempt_dir_path, output_path


def _normalize_system_alias(path: Path) -> Path:
    """Normalize macOS's fixed /var and /tmp aliases without following workspace links."""
    path = Path(path)
    if not path.is_absolute() or path.anchor != os.sep:
        return path
    parts = path.parts[1:]
    if not parts or parts[0] not in {"var", "tmp"}:
        return path
    alias = Path(os.sep) / parts[0]
    try:
        target = Path(os.readlink(alias))
    except OSError:
        return path
    target = (alias.parent / target).absolute()
    allowed = {Path("/private/var"), Path("/private/tmp")}
    if target not in allowed:
        return path
    return target.joinpath(*parts[1:])


def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def _open_root(root: Path) -> int:
    root = Path(root)
    if not root.is_absolute():
        raise SecurityError("root must be absolute")
    try:
        fd = os.open(str(root), _directory_flags())
    except OSError as exc:
        raise SecurityError("root directory is not safely openable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise SecurityError("root is not a directory")
        return fd
    except Exception:
        os.close(fd)
        raise


@contextmanager
def open_parent(root: Path, relative: Path | str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    """Yield a descriptor-bound parent directory and leaf name."""
    _path, parts = _parts(relative, absolute=False)
    root_fd = _open_root(Path(root))
    current = root_fd
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, _directory_flags(), dir_fd=current)
            except FileNotFoundError:
                if not create:
                    raise SecurityError("parent directory is missing")
                try:
                    os.mkdir(part, 0o700, dir_fd=current)
                except FileExistsError:
                    pass
                child = os.open(part, _directory_flags(), dir_fd=current)
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise SecurityError("parent path contains an untrusted symlink or non-directory") from exc
                raise SecurityError("parent path is not a trusted directory") from exc
            os.close(current)
            current = child
    except SecurityError:
        raise
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise SecurityError("parent path contains an untrusted symlink or non-directory") from exc
        raise SecurityError("parent path is not safely openable") from exc
    try:
        yield current, parts[-1]
    finally:
        os.close(current)


def make_directory(
    root: Path,
    relative: Path | str,
    *,
    exist_ok: bool = False,
    mode: int = 0o700,
    created: list[Path] | None = None,
) -> Path:
    """Create/open a relative directory, optionally recording new components."""
    _path, parts = _parts(relative, absolute=False)
    root_fd = _open_root(Path(root))
    current = root_fd
    try:
        for index, part in enumerate(parts):
            made = False
            try:
                os.mkdir(part, mode, dir_fd=current)
                made = True
            except FileExistsError:
                if not exist_ok and index == len(parts) - 1:
                    raise
            if made and created is not None:
                created.append(Path(*parts[: index + 1]))
            child = os.open(part, _directory_flags(), dir_fd=current)
            os.close(current)
            current = child
        return lexical_path(Path(root), relative)
    except FileExistsError:
        raise
    except SecurityError:
        raise
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise SecurityError("directory path contains an untrusted symlink or non-directory") from exc
        raise SecurityError("directory path is not safely openable") from exc
    finally:
        os.close(current)


def _open_relative(root: Path, relative: Path | str) -> tuple[int, Path]:
    path = lexical_path(root, relative)
    with open_parent(root, relative) as (parent_fd, leaf):
        try:
            fd = os.open(leaf, _file_flags(), dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SecurityError("file path contains an untrusted symlink") from exc
            raise SecurityError("file is not safely openable") from exc
    return fd, path


def _read_fd(fd: int, path: Path, label: str) -> Snapshot:
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise SecurityError(f"{label} is not a unique regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        identity = _identity(before)
        if _identity(after) != identity:
            raise SecurityError(f"{label} changed while reading")
        data = b"".join(chunks)
        return Snapshot(path, identity, hashlib.sha256(data).hexdigest(), data)
    except SecurityError:
        raise
    except OSError as exc:
        raise SecurityError(f"{label} is unreadable") from exc


def read_relative(root: Path, relative: Path | str, label: str = "file") -> Snapshot:
    fd, path = _open_relative(Path(root), relative)
    try:
        return _read_fd(fd, path, label)
    finally:
        os.close(fd)


def read_path(path: Path, label: str = "file") -> Snapshot:
    path = Path(path)
    if not path.is_absolute():
        raise SecurityError("file path must be absolute")
    path = _normalize_system_alias(path)
    _path, parts = _parts(path, absolute=True)
    root = Path(path.anchor or os.sep)
    relative = Path(*parts)
    return read_relative(root, relative, label)


def parse_json(snapshot: Snapshot, label: str = "JSON") -> dict:
    try:
        value = json.loads(snapshot.data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise SecurityError(f"{label} is unreadable") from exc
    if not isinstance(value, dict):
        raise SecurityError(f"{label} is not an object")
    return value


def decode_text(snapshot: Snapshot, label: str = "text") -> str:
    try:
        return snapshot.data.decode("utf-8")
    except UnicodeError as exc:
        raise SecurityError(f"{label} is not UTF-8") from exc


def verify(snapshot: Snapshot, label: str = "file") -> None:
    current = read_path(snapshot.path, label)
    if current.identity != snapshot.identity or current.digest != snapshot.digest or current.data != snapshot.data:
        raise SecurityError(f"{label} changed after reading")


def _temp_name(prefix: str, suffix: str) -> str:
    return f".{prefix}{secrets.token_hex(12)}{suffix}"


def _new_temp(parent_fd: int, prefix: str, suffix: str) -> tuple[int, str]:
    for _ in range(32):
        name = _temp_name(prefix, suffix)
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=parent_fd,
            )
            return fd, name
        except FileExistsError:
            continue
    raise SecurityError("could not allocate a private temporary file")


def _read_existing(parent_fd: int, leaf: str, path: Path, label: str) -> Snapshot | None:
    try:
        fd = os.open(leaf, _file_flags(), dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SecurityError(f"{label} is not a unique regular file") from exc
    try:
        return _read_fd(fd, path, label)
    finally:
        os.close(fd)


def _write_temp(parent_fd: int, prefix: str, data: bytes) -> str:
    fd, name = _new_temp(parent_fd, prefix, ".tmp")
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        return name
    except Exception:
        os.close(fd)
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def install_bytes(
    path: Path,
    data: bytes,
    *,
    allow_existing_same: bool,
    label: str = "immutable file",
) -> bool:
    """Publish bytes with descriptor-bound parent and no-replace semantics."""
    path = Path(path)
    if not path.is_absolute():
        raise SecurityError(f"{label} path must be absolute")
    path = _normalize_system_alias(path)
    _path, parts = _parts(path, absolute=True)
    root = Path(path.anchor or os.sep)
    relative = Path(*parts)
    with open_parent(root, relative, create=True) as (parent_fd, leaf):
        current = _read_existing(parent_fd, leaf, path, label)
        if current is not None:
            if current.identity[4] != 1:
                raise SecurityError(f"{label} must be a unique regular file")
            if allow_existing_same and current.data == data:
                return False
            if not allow_existing_same:
                raise FileExistsError(path)
            raise SecurityError(f"{label} collision")
        temporary = _write_temp(parent_fd, path.name, data)
        try:
            try:
                os.link(temporary, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            except FileExistsError:
                current = _read_existing(parent_fd, leaf, path, label)
                if current is None or current.identity[4] != 1 or not allow_existing_same or current.data != data:
                    raise SecurityError(f"{label} collision")
                return False
            return True
        finally:
            try:
                os.unlink(temporary, dir_fd=parent_fd)
            except FileNotFoundError:
                pass


def copy_bytes(
    source: Path,
    destination: Path,
    expected_sha256: str,
    *,
    source_data: bytes | None = None,
    label: str = "immutable copy",
) -> None:
    if len(expected_sha256) != 64 or any(char not in "0123456789abcdef" for char in expected_sha256):
        raise SecurityError("expected_sha256 must be a SHA-256 hex digest")
    snapshot = read_path(source, "source") if source_data is None else Snapshot(Path(source), (), hashlib.sha256(source_data).hexdigest(), source_data)
    if snapshot.digest != expected_sha256:
        raise SecurityError("source changed while copying")
    install_bytes(Path(destination), snapshot.data, allow_existing_same=True, label=label)


def snapshot_path(root: Path, snapshot: Snapshot) -> Path:
    suffix = snapshot.path.suffix.casefold()
    suffix = suffix if suffix in {".json", ".md", ".txt", ".pdf"} else ".bin"
    return Path(root) / ".reply-snapshots" / f"{snapshot.digest}{suffix}"


def materialize(
    root: Path,
    snapshots: list[Snapshot] | tuple[Snapshot, ...],
    label: str = "selection dependency",
) -> tuple[dict[Path, Path], tuple[Path, ...]]:
    """Bind read-once bytes to content-addressed files without touching sources."""
    unique: dict[Path, Snapshot] = {snapshot.path: snapshot for snapshot in snapshots}
    for snapshot in unique.values():
        verify(snapshot, label)
    bindings: dict[Path, Path] = {}
    created: list[Path] = []
    try:
        for snapshot in unique.values():
            destination = snapshot_path(root, snapshot)
            was_created = install_bytes(
                destination, snapshot.data, allow_existing_same=True, label=label
            )
            bindings[snapshot.path] = destination
            if was_created:
                created.append(destination)
    except Exception:
        for destination in reversed(created):
            try:
                unlink_path(destination, label)
            except (OSError, SecurityError):
                pass
        raise
    return bindings, tuple(created)


def unlink_path(path: Path, label: str = "snapshot") -> None:
    path = Path(path)
    if not path.is_absolute():
        raise SecurityError(f"{label} path must be absolute")
    path = _normalize_system_alias(path)
    _path, parts = _parts(path, absolute=True)
    root = Path(path.anchor or os.sep)
    relative = Path(*parts)
    with open_parent(root, relative) as (parent_fd, leaf):
        try:
            os.unlink(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


def remove_directory(root: Path, relative: Path | str, label: str = "directory") -> None:
    """Remove one directory through its descriptor-bound parent."""
    with open_parent(Path(root), relative) as (parent_fd, leaf):
        try:
            os.rmdir(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
