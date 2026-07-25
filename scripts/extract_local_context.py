#!/usr/bin/env python3
"""Return bounded local context around one match with provenance."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def _uses_cjk_neighborhood(text: str, match_offset: int, match_end: int) -> bool:
    neighborhood = text[max(0, match_offset - 256) : min(len(text), match_end + 256)]
    cjk_count = sum("\u3400" <= char <= "\u9fff" for char in neighborhood)
    latin_count = sum(char.isascii() and char.isalnum() for char in neighborhood)
    return cjk_count > latin_count


def _nth_match(text: str, query: str, match_index: int) -> int:
    if match_index < 0:
        raise ValueError("match_index must be non-negative")
    offset = -1
    for _ in range(match_index + 1):
        offset = text.find(query, offset + 1)
        if offset < 0:
            raise ValueError("requested query match not found")
    return offset


def extract_context(
    path: Path,
    query: str,
    *,
    source_id: str,
    before: int = 100,
    after: int = 100,
    reason: str,
    match_index: int = 0,
    match_offset: int | None = None,
) -> dict[str, object]:
    if not query:
        raise ValueError("query must not be empty")
    if before < 0 or after < 0:
        raise ValueError("context sizes must be non-negative")
    expanded = before > 100 or after > 100
    if expanded and not reason.strip():
        raise ValueError("expanded local context requires a reason")
    text = path.read_text(encoding="utf-8")
    if match_offset is None:
        match_offset = _nth_match(text, query, match_index)
    elif (
        isinstance(match_offset, bool)
        or match_offset < 0
        or text[match_offset : match_offset + len(query)] != query
    ):
        raise ValueError("match_offset does not identify the query")
    match_end = match_offset + len(query)
    if _uses_cjk_neighborhood(text, match_offset, match_end):
        start = max(0, match_offset - before)
        end = min(len(text), match_end + after)
        unit = "unicode_char"
        actual_before = match_offset - start
        actual_after = end - match_end
    else:
        words = list(re.finditer(r"\S+", text))
        first = next((index for index, word in enumerate(words) if word.end() > match_offset), 0)
        last = next(
            (index for index, word in enumerate(words[first:], first) if word.start() >= match_end),
            len(words),
        )
        start_word = max(0, first - before)
        end_word = min(len(words), last + after)
        start = words[start_word].start() if words else match_offset
        end = words[end_word - 1].end() if end_word else match_end
        unit = "word"
        actual_before = first - start_word
        actual_after = end_word - last
    return {
        "source_id": source_id,
        "path": str(path),
        "query": query,
        "match_offset": match_offset,
        "match_end_offset": match_end,
        "context_start_offset": start,
        "context_end_offset": end,
        "context_before": actual_before,
        "context_after": actual_after,
        "context_unit": unit,
        "expanded": expanded,
        "reason": reason,
        "text": text[start:end],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("query")
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--before", type=int, default=100)
    parser.add_argument("--after", type=int, default=100)
    parser.add_argument("--reason", required=True)
    parser.add_argument("--match-index", type=int, default=0)
    parser.add_argument("--match-offset", type=int)
    args = parser.parse_args()
    print(
        json.dumps(
            extract_context(
                args.path,
                args.query,
                source_id=args.source_id,
                before=args.before,
                after=args.after,
                reason=args.reason,
                match_index=args.match_index,
                match_offset=args.match_offset,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
