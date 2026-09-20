#!/usr/bin/env python3
"""Apply the reviewed Patent Codex tool policy to a generated model catalog.

The catalog is generated outside this repository, so the checked-in JSON
policy is the durable source and this script is the only supported handoff to
the profile's configured catalog.  By default the command is read-only;
``--apply`` is required before replacing a catalog file.  ``--output`` writes a
project-local projection without modifying the configured source catalog.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    tomllib = None  # type: ignore[assignment]


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / ".codex" / "model-tool-policy.json"
DEFAULT_CATALOG = Path(
    os.environ.get(
        "PATENT_MODEL_CATALOG",
        str(Path(os.environ.get("CODEX_HOME", "~/.codex-patent-cli")).expanduser() / "patent-ccload-model-catalog.json"),
    )
)


class PolicyError(ValueError):
    """The catalog or checked-in policy is malformed or incomplete."""


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyError(f"unable to read JSON: {path}") from exc
    if not isinstance(value, dict):
        raise PolicyError(f"JSON root must be an object: {path}")
    return value


def load_policy(path: Path = POLICY_PATH) -> dict[str, Any]:
    policy = _load_json(path)
    models = policy.get("models")
    if policy.get("schema_version") != 1 or not isinstance(models, dict) or not models:
        raise PolicyError("Patent model-tool policy must have schema_version=1 and non-empty models")
    for slug, entry in models.items():
        if not isinstance(slug, str) or not slug.startswith("patent.") or not isinstance(entry, dict):
            raise PolicyError("Patent model-tool policy contains an invalid model entry")
        if entry.get("supports_search_tool") is not False:
            raise PolicyError(f"{slug}: supports_search_tool must be false")
        if "multi_agent_version" in entry and entry["multi_agent_version"] != "disabled":
            raise PolicyError(f"{slug}: multi_agent_version must be disabled")
        remove_fields = entry.get("remove_fields")
        if not isinstance(remove_fields, list) or not all(isinstance(field, str) for field in remove_fields):
            raise PolicyError(f"{slug}: remove_fields must be a string array")
    return policy


def apply_policy(catalog: dict[str, Any], policy: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    models = catalog.get("models")
    if not isinstance(models, list):
        raise PolicyError("model catalog must have a models array")
    by_slug: dict[str, dict[str, Any]] = {}
    for item in models:
        if not isinstance(item, dict) or not isinstance(item.get("slug"), str):
            raise PolicyError("model catalog contains an invalid model entry")
        slug = item["slug"]
        if slug in by_slug:
            raise PolicyError(f"model catalog contains duplicate slug: {slug}")
        by_slug[slug] = item

    changed = False
    for slug, settings in policy["models"].items():
        item = by_slug.get(slug)
        if item is None:
            raise PolicyError(f"model catalog is missing reviewed alias: {slug}")
        for field in ("supports_search_tool", "multi_agent_version"):
            if field not in settings:
                continue
            value = settings[field]
            if item.get(field) != value:
                item[field] = value
                changed = True
        for field in settings["remove_fields"]:
            if field in item:
                del item[field]
                changed = True
    return catalog, changed


def _write_atomically(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _load_toml(path: Path, *, label: str) -> dict[str, Any]:
    if tomllib is None:  # pragma: no cover - Python 3.10 compatibility
        raise PolicyError("--profile-config requires Python 3.11")
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PolicyError(f"unable to read {label}: {path}") from exc
    if not isinstance(value, dict):
        raise PolicyError(f"{label} must contain a TOML table: {path}")
    return value


def _catalog_from_profile(profile_path: Path) -> Path:
    profile = _load_toml(profile_path, label="profile config")
    configured = profile.get("model_catalog_json")
    if configured is None:
        base_path = profile_path.parent / "config.toml"
        base = _load_toml(base_path, label="base config")
        configured = base.get("model_catalog_json")
    if not isinstance(configured, str) or not configured.strip():
        raise PolicyError(f"profile/base config has no model_catalog_json: {profile_path}")
    path = Path(configured).expanduser()
    return path if path.is_absolute() else profile_path.parent / path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--catalog", type=Path, default=None)
    source.add_argument(
        "--profile-config",
        type=Path,
        help="read model_catalog_json from this Codex profile config",
    )
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    parser.add_argument(
        "--output",
        type=Path,
        help="write the transformed catalog here without modifying the source",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="atomically replace the catalog after applying policy")
    mode.add_argument(
        "--check",
        action="store_true",
        help="verify that the catalog already matches the checked-in policy",
    )
    args = parser.parse_args()
    if args.output is not None and (args.apply or args.check):
        parser.error("--output cannot be combined with --apply or --check")

    policy = load_policy(args.policy)
    if args.profile_config is not None:
        catalog_path = _catalog_from_profile(args.profile_config)
    else:
        catalog_path = args.catalog or DEFAULT_CATALOG
    if args.output is not None and args.output.resolve() == catalog_path.resolve():
        parser.error("--output must differ from the source catalog")
    catalog = _load_json(catalog_path)
    catalog, changed = apply_policy(catalog, policy)
    encoded = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
    written = False
    if args.output is not None:
        source_mode = catalog_path.stat().st_mode & 0o777
        _write_atomically(args.output, encoded.encode("utf-8"), mode=source_mode)
        written = True
    elif args.apply and changed:
        _write_atomically(catalog_path, encoded.encode("utf-8"))
        written = True
    result = {
        "catalog": str(catalog_path),
        "changed": changed,
        "applied": bool(args.apply and changed),
        "written": written,
    }
    if args.output is not None:
        result["output"] = str(args.output)
    print(json.dumps(result, sort_keys=True))
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
