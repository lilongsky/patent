import hashlib
import os
import re
from pathlib import Path


SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ArtifactError(ValueError):
    pass


def relative_path(value: str | Path) -> Path:
    text = str(value)
    path = Path(text)
    if not text or "\\" in text or path.is_absolute() or ".." in path.parts or not path.parts:
        raise ArtifactError(f"invalid relative artifact path: {value}")
    return path


def secure_path(workspace: Path, value: str | Path, *, must_exist: bool) -> Path:
    relative = relative_path(value)
    if workspace.is_symlink():
        raise ArtifactError("case workspace must not be a symlink")
    root = workspace.resolve(strict=True)
    current = workspace
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ArtifactError(f"artifact path contains a symlink: {relative.as_posix()}")
    try:
        resolved = current.resolve(strict=must_exist)
    except FileNotFoundError as error:
        raise ArtifactError(f"artifact path does not exist: {relative.as_posix()}") from error
    if not resolved.is_relative_to(root):
        raise ArtifactError(f"artifact path escapes case workspace: {relative.as_posix()}")
    if not must_exist:
        try:
            resolved.parent.resolve(strict=True)
        except FileNotFoundError as error:
            raise ArtifactError(f"artifact parent does not exist: {relative.as_posix()}") from error
    return current


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def commit_file(
    workspace: Path,
    attempt_dir: str | Path,
    temporary_path: str | Path,
    final_path: str | Path,
    expected_sha256: str,
) -> tuple[str, str, int]:
    attempt = relative_path(attempt_dir)
    temporary = relative_path(temporary_path)
    final = relative_path(final_path)
    if not temporary.is_relative_to(attempt) or not final.is_relative_to(attempt):
        raise ArtifactError("artifact paths must stay inside the attempt directory")
    if temporary == final:
        raise ArtifactError("temporary and final artifact paths must differ")
    if not SHA256.fullmatch(expected_sha256):
        raise ArtifactError("expected_sha256 must be a lowercase SHA-256")

    source = secure_path(workspace, temporary, must_exist=True)
    if not source.is_file():
        raise ArtifactError("temporary artifact must be a regular file")
    destination = secure_path(workspace, final, must_exist=False)
    if destination.exists():
        raise ArtifactError("final artifact already exists")
    actual_sha256, _ = sha256_file(source)
    if actual_sha256 != expected_sha256:
        raise ArtifactError("artifact SHA-256 mismatch before commit")

    os.replace(source, destination)
    committed_sha256, size = sha256_file(secure_path(workspace, final, must_exist=True))
    if committed_sha256 != expected_sha256:
        raise ArtifactError("artifact SHA-256 mismatch after commit")
    return final.as_posix(), committed_sha256, size
