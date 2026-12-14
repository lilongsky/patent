# Third-Party Notices

This repository (`main` and `runtime/claudecode` branches) incorporates, integrates with, or depends on the following third-party projects and packages.

## Upstream Projects & References

- **github.com/patent-dev/epo-ops** — MIT License  
  Upstream reference for EPO Open Patent Services (OPS) integration (`https://github.com/patent-dev/epo-ops`).
- **CanXiangCC/aminer-open-skill** — MIT License  
  Reference origin for `aminer_mcp` (`https://github.com/CanXiangCC/aminer-open-skill`).
- **iosifache/annas-mcp** — MIT License (`https://github.com/iosifache/annas-mcp`)  
  Optional external binary, **not bundled** in this repository. Users are solely responsible for complying with all applicable laws, regulations, and third-party terms of service if they choose to install or enable it.

## Python Dependencies

- **paddleocr** — Apache-2.0 License
- **pypdf** — BSD-3-Clause License
- **pypdfium2** — Apache-2.0 / BSD-3-Clause License
- **httpx** — BSD-3-Clause License
- **python-dotenv** — BSD-3-Clause License
- **markdownify** — MIT License
- **warcio** — Apache-2.0 License
- **pillow** — MIT-CMU License
- **chardet** — LGPL-2.1 License *(transitive runtime dependency of `paddleocr`)*

## Archived Branches Note

> **Note:** The archived experimental branch `codex/langgraph-rewrite-baseline` is **not** part of the main release (`main` or `runtime/claudecode`) and still references `pymupdf` (AGPL-3.0). Neither `main` nor `runtime/claudecode` includes or depends on `pymupdf`.
