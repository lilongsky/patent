#!/usr/bin/env python3
"""CLI compatibility wrapper for :mod:`reply_evidence`."""

from __future__ import annotations

import importlib.util
from pathlib import Path


_SPEC = importlib.util.spec_from_file_location(
    "reply_evidence_cli", Path(__file__).with_name("reply_evidence.py")
)
assert _SPEC and _SPEC.loader
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)

main = _MODULE.main


if __name__ == "__main__":
    raise SystemExit(main())
