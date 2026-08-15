#!/usr/bin/env python3
"""MCP-compatible OCR fallback backed by DeepSeek-OCR-2 in LM Studio."""

import asyncio
import base64
import io
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request
import urllib.parse
from typing import Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from mcp_workspace import atomic_write_text, workspace_file

BASE_URL = os.environ.get("LMSTUDIO_OCR_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")
MODEL_KEY = os.environ.get("LMSTUDIO_OCR_MODEL_KEY", "deepseek-ocr-2")
MODEL_IDENTIFIER = os.environ.get("LMSTUDIO_OCR_MODEL_IDENTIFIER", MODEL_KEY)
MAX_TOKENS = int(os.environ.get("LMSTUDIO_OCR_MAX_TOKENS", "4096"))
TIMEOUT = int(os.environ.get("LMSTUDIO_OCR_TIMEOUT", "600"))
MAX_IMAGE_DIMENSION = int(os.environ.get("LMSTUDIO_OCR_MAX_IMAGE_DIMENSION", "1600"))
PDF_SCALE = float(os.environ.get("LMSTUDIO_OCR_PDF_SCALE", "2"))
PROMPT = os.environ.get(
    "LMSTUDIO_OCR_PROMPT",
    "<|grounding|>Convert the document to markdown. Preserve formulas as LaTeX and tables as HTML. Ignore ordinary images. Output Markdown only.",
)


def _workspace_path(
    value: str, parameter: str, workspace_root: Optional[str] = None
) -> pathlib.Path:
    if workspace_root is not None:
        return workspace_file(value, workspace_root, parameter, must_exist=parameter == "input_data")
    root_value = os.environ.get("PATENT_WORKSPACE_ROOT")
    if not root_value:
        raise RuntimeError("PATENT_WORKSPACE_ROOT must be set for OCR file access")
    path = pathlib.Path(value)
    if not path.is_absolute():
        raise ValueError(f"{parameter} must be an absolute path under PATENT_WORKSPACE_ROOT")
    root = pathlib.Path(root_value).resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{parameter} must stay under PATENT_WORKSPACE_ROOT") from exc
    return resolved


def _urlopen(request, timeout):
    """Bypass inherited proxies for the loopback-only LM Studio endpoint."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        request, timeout=timeout
    )


def _server_ready() -> bool:
    try:
        with _urlopen(f"{BASE_URL}/models", timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def _management_url(path: str) -> str:
    parsed = urllib.parse.urlsplit(BASE_URL)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"/api/v1/{path}", "", ""))


def _management_request(path: str, payload: Optional[dict] = None) -> dict:
    request = urllib.request.Request(
        _management_url(path),
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method="POST" if payload is not None else "GET",
    )
    with _urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _loaded_instance_id() -> Optional[str]:
    try:
        models = _management_request("models").get("models", [])
    except (json.JSONDecodeError, OSError, urllib.error.URLError):
        return None
    for model in models:
        if model.get("key") == MODEL_KEY and model.get("loaded_instances"):
            return model["loaded_instances"][0].get("id")
    return None


def _ensure_backend() -> str:
    if not _server_ready():
        raise RuntimeError("LM Studio API is unavailable on 127.0.0.1:1234; start its local server once")

    instance_id = _loaded_instance_id()
    if instance_id:
        return instance_id
    return _management_request("models/load", {
        "model": MODEL_KEY,
        "context_length": 8192,
        "parallel": 1,
    })["instance_id"]


def _unload_backend(instance_id: str) -> None:
    try:
        _management_request("models/unload", {"instance_id": instance_id})
    except (json.JSONDecodeError, OSError, urllib.error.URLError) as exc:
        print(f"warning: could not unload LM Studio OCR model: {exc}", file=sys.stderr)


def _prepare_image(image):
    image = image.convert("RGB")
    if max(image.size) > MAX_IMAGE_DIMENSION:
        image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
    return image


def _iter_page_images(path: pathlib.Path, file_type: Optional[str]):
    from PIL import Image

    detected = file_type or ("pdf" if path.suffix.lower() == ".pdf" else "image")
    if detected not in {"pdf", "image"}:
        raise ValueError("file_type must be 'pdf' or 'image'")
    if detected == "image":
        with Image.open(path) as image:
            yield _prepare_image(image.copy())
        return

    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        for page in document:
            yield _prepare_image(page.render(scale=PDF_SCALE).to_pil())
    finally:
        document.close()


def _image_data_url(image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _strip_markdown_fence(text: str) -> str:
    text = re.sub(
        r"<\|ref\|>.*?<\|/ref\|>\s*<\|det\|>.*?<\|/det\|>",
        "",
        text,
        flags=re.DOTALL,
    ).strip()
    text = text.replace("请在此处输入以下内容：", "").strip()
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].strip().lower() in {"```", "```markdown", "```md"} and lines[-1].strip() == "```":
        text = "\n".join(lines[1:-1]).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def _chat_completion(image, prompt: Optional[str] = None) -> str:
    payload = json.dumps(
        {
            "model": MODEL_IDENTIFIER,
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt or PROMPT},
                        {"type": "image_url", "image_url": {"url": _image_data_url(image)}},
                    ],
                }
            ],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _urlopen(request, timeout=TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LM Studio OCR request failed ({exc.code}): {detail[:500]}") from exc
    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("LM Studio returned no OCR content") from exc
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("LM Studio returned empty OCR content")
    return _strip_markdown_fence(content)


def _atomic_write(path: pathlib.Path, text: str) -> None:
    atomic_write_text(path, text, prefix=".deepseek-ocr-")


def _lmstudio_ocr(
    input_data: str,
    output_file: Optional[str] = None,
    file_type: Optional[str] = None,
    workspace_root: Optional[str] = None,
) -> str:
    path = _workspace_path(input_data, "input_data", workspace_root)
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {input_data}")
    output_path = (
        _workspace_path(output_file, "output_file", workspace_root)
        if output_file
        else None
    )
    instance_id = _ensure_backend()
    try:
        parts = []
        for image in _iter_page_images(path, file_type):
            parts.append(_chat_completion(image))
        markdown = "\n\n".join(part for part in parts if part.strip())
        if not markdown:
            raise RuntimeError("DeepSeek OCR produced no text")
        if output_path is not None:
            _atomic_write(output_path, markdown)
            return json.dumps(
                {
                    "status": "success",
                    "output_file": str(output_file),
                    "char_count": len(markdown),
                },
                ensure_ascii=False,
            )
        return markdown
    finally:
        _unload_backend(instance_id)


TOOLS = [
    {
        "name": "paddleocr_vl",
        "description": (
            "Extract structured markdown from a local PDF or image using the local "
            "DeepSeek-OCR-2 model in LM Studio. This fallback intentionally uses the same "
            "tool name, input schema, output artifact, and summary contract as PaddleOCR-VL. "
            "Formulas and tables are prioritized; ordinary images are not guaranteed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_data": {
                    "type": "string",
                    "description": "Absolute path to a local PDF or image under workspace_root.",
                },
                "output_file": {
                    "type": "string",
                    "description": (
                        "Absolute path under workspace_root where extracted markdown should be written. "
                        "When provided, returns {status, output_file, char_count} instead of full text. "
                        "Recommended for all patent full-text extraction to avoid context overflow."
                    ),
                },
                "file_type": {
                    "type": "string",
                    "enum": ["pdf", "image"],
                    "description": "File type override. Auto-detected from file extension when omitted.",
                },
                "workspace_root": {
                    "type": "string",
                    "description": "Absolute existing case directory under the caller's workspace/ directory; it must contain workflow_state.json.",
                },
            },
            "required": ["input_data", "workspace_root"],
        },
    }
]


async def _handle(request: dict) -> Optional[dict]:
    method = request.get("method", "")
    request_id = request.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "deepseek-ocr-lmstudio", "version": "1.0.0"},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call" and request.get("params", {}).get("name") == "paddleocr_vl":
        arguments = request.get("params", {}).get("arguments", {})
        try:
            text = await asyncio.to_thread(
                _lmstudio_ocr,
                arguments["input_data"],
                arguments.get("output_file"),
                arguments.get("file_type"),
                arguments["workspace_root"],
            )
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(
                        {"status": "error", "error": str(exc)}, ensure_ascii=False
                    )}],
                    "isError": True,
                },
            }
    if request_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


async def _main() -> None:
    loop = asyncio.get_event_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.get("id")
            response = await _handle(request)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
        except json.JSONDecodeError:
            continue
        except Exception as exc:
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": str(exc)},
            }) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(_main())
