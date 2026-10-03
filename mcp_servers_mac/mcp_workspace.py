"""Strict case-workspace validation and immutable text publication for MCPs."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


class WorkspaceError(ValueError):
    """Raised before a file operation or provider request can proceed."""


def _absolute(value: str, parameter: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"{parameter} is required")
    path = Path(value)
    if not path.is_absolute():
        raise WorkspaceError(f"{parameter} must be an absolute path")
    return path


def validate_workspace_root(workspace_root: str, caller_root: str | None = None) -> Path:
    root_input = _absolute(workspace_root, "workspace_root")
    caller_value = caller_root or os.environ.get("MCP_CALLER_WORKSPACE_ROOT", "")
    caller_input = _absolute(caller_value, "MCP_CALLER_WORKSPACE_ROOT")
    try:
        caller = caller_input.resolve(strict=True)
        root = root_input.resolve(strict=True)
    except FileNotFoundError as exc:
        raise WorkspaceError("workspace_root and MCP_CALLER_WORKSPACE_ROOT must exist") from exc
    if not caller.is_dir() or caller in {Path(caller.anchor), Path.home().resolve()}:
        raise WorkspaceError("MCP_CALLER_WORKSPACE_ROOT must be a safe directory")
    if not root.is_dir():
        raise WorkspaceError("workspace_root must be an existing directory")
    if root == Path(root.anchor) or root == Path.home().resolve():
        raise WorkspaceError("workspace_root must not be / or the user home")
    try:
        relative = root.relative_to(caller)
    except ValueError as exc:
        raise WorkspaceError("workspace_root must stay under MCP_CALLER_WORKSPACE_ROOT") from exc
    if "workspace" not in relative.parts[:-1]:
        raise WorkspaceError("workspace_root must stay under MCP_CALLER_WORKSPACE_ROOT/workspace")
    for state in (root / "workflow_state.json", root / "workflow.sqlite"):
        try:
            state_info = state.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISLNK(state_info.st_mode) and stat.S_ISREG(state_info.st_mode):
            break
    else:
        raise WorkspaceError("workspace_root must contain workflow_state.json or workflow.sqlite")
    return root


def workspace_file(
    value: str,
    workspace_root: str,
    parameter: str,
    *,
    must_exist: bool,
) -> Path:
    root = validate_workspace_root(workspace_root)
    path = _absolute(value, parameter)
    if must_exist:
        try:
            info = path.lstat()
            resolved = path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise WorkspaceError(f"{parameter} must be an existing file") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise WorkspaceError(f"{parameter} must be a regular file")
    else:
        if os.path.lexists(path):
            raise WorkspaceError(f"{parameter} already exists")
        try:
            parent = path.parent.resolve(strict=True)
        except FileNotFoundError as exc:
            raise WorkspaceError(f"{parameter} parent must already exist") from exc
        if not parent.is_dir():
            raise WorkspaceError(f"{parameter} parent must be a directory")
        resolved = parent / path.name
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise WorkspaceError(f"{parameter} must stay inside workspace_root") from exc
    return resolved


class StagedText:
    """Private temporary text and its held publication-directory descriptor."""

    def __init__(self, path, parent_fd, temporary_name):
        self.path = path
        self.parent_fd = parent_fd
        self.temporary_name = temporary_name

    def private_identity(self):
        info = os.stat(self.temporary_name, dir_fd=self.parent_fd, follow_symlinks=False)
        return info.st_dev, info.st_ino

    def rollback(self, identity):
        """Remove only the link to the frozen private inode owned by this write."""
        try:
            info = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) == identity:
                os.unlink(self.path.name, dir_fd=self.parent_fd)
        except FileNotFoundError:
            pass

    def publish(self, *, before_publish=None, after_publish=None):
        identity = self.private_identity()
        published = False
        try:
            if before_publish is not None:
                before_publish()
            try:
                os.link(self.temporary_name, self.path.name, src_dir_fd=self.parent_fd,
                        dst_dir_fd=self.parent_fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise WorkspaceError("output_file already exists") from exc
            published = True
            os.fsync(self.parent_fd)
            if after_publish is not None:
                after_publish()
        except BaseException:
            if published:
                self.rollback(identity)
            raise

    def close(self):
        if self.parent_fd >= 0:
            try:
                os.unlink(self.temporary_name, dir_fd=self.parent_fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(self.parent_fd)
                self.parent_fd = -1


def reserve_staged_text(path: Path, *, prefix: str = ".mcp-") -> StagedText:
    """Hold the publication directory and one exact private temporary name."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(path.parent, flags)
    except OSError as exc:
        raise WorkspaceError("output parent is not a stable directory") from exc
    return StagedText(path, parent_fd, f"{prefix}{secrets.token_hex(16)}.tmp")


def stage_text(path: Path, text: str, *, prefix: str = ".mcp-",
               staged: StagedText | None = None) -> StagedText:
    """Prepare private bytes, optionally using a supervisor-held reservation."""
    if staged is None:
        staged = reserve_staged_text(path, prefix=prefix)
    elif staged.path != path or staged.parent_fd < 0:
        raise WorkspaceError("private text reservation does not match output")
    temporary_fd = -1
    try:
        temporary_fd = os.open(
            staged.temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=staged.parent_fd,
        )
        with os.fdopen(temporary_fd, "w", encoding="utf-8") as handle:
            temporary_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        return staged
    except BaseException:
        staged.close()
        raise
    finally:
        if temporary_fd >= 0:
            os.close(temporary_fd)


def atomic_write_text(path: Path, text: str, *, prefix: str = ".mcp-",
                      before_publish=None, after_publish=None) -> None:
    """Publish once through a held directory fd; never replace a target."""
    staged = stage_text(path, text, prefix=prefix)
    try:
        staged.publish(before_publish=before_publish, after_publish=after_publish)
    finally:
        staged.close()
