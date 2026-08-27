#!/usr/bin/env python3
"""Apply the reviewed Patent Codex tool policy to a generated model catalog.

The catalog is generated outside this repository, so the checked-in JSON
policy is the durable source and this script is the only supported handoff to
the profile's configured catalog.  By default the command is read-only;
``--apply`` is required before replacing a catalog file.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / ".codex" / "model-tool-policy.json"
DEFAULT_CATALOG = Path(
    os.environ.get(
        "PATENT_MODEL_CATALOG",
        str(Path(os.environ.get("CODEX_HOME", "~/.codex-patent-cli")).expanduser() / "patent-litellm-model-catalog.json"),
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
        if entry.get("multi_agent_version") != "disabled":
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
            value = settings[field]
            if item.get(field) != value:
                item[field] = value
                changed = True
        for field in settings["remove_fields"]:
            if field in item:
                del item[field]
                changed = True
    return catalog, changed


def _write_atomically(path: Path, data: bytes) -> None:
    mode = path.stat().st_mode & 0o777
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="atomically replace the catalog after applying policy")
    mode.add_argument(
        "--check",
        action="store_true",
        help="verify that the catalog already matches the checked-in policy",
    )
    args = parser.parse_args()

    policy = load_policy(args.policy)
    catalog = _load_json(args.catalog)
    catalog, changed = apply_policy(catalog, policy)
    if args.apply and changed:
        encoded = json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
        _write_atomically(args.catalog, encoded.encode("utf-8"))
    print(json.dumps({"catalog": str(args.catalog), "changed": changed, "applied": bool(args.apply and changed)}, sort_keys=True))
    return 1 if args.check and changed else 0


if __name__ == "__main__":
    raise SystemExit(main())
