#!/usr/bin/env python3
"""MCP-compatible OCR fallback backed by PaddleOCR-VL in LM Studio.

The module and tool keep their historical DeepSeek-OCR-2 names for MCP
compatibility.  The configured LM Studio model is PaddleOCR-VL by default.
"""

import asyncio
import base64
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from typing import Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from mcp_workspace import atomic_write_text, workspace_file
from mcp_ocr_lifecycle import ModelLease, RequestDeadline, UnconfirmedLoadError, serve, worker_main

BASE_URL = os.environ.get("LMSTUDIO_OCR_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")
DEFAULT_MODEL_KEY = "paddleocr-vl-1.6-mlx"
MODEL_KEY = os.environ.get("LMSTUDIO_OCR_MODEL_KEY", DEFAULT_MODEL_KEY).strip() or DEFAULT_MODEL_KEY
MODEL_IDENTIFIER = os.environ.get("LMSTUDIO_OCR_MODEL_IDENTIFIER", MODEL_KEY).strip() or MODEL_KEY
MAX_TOKENS = int(os.environ.get("LMSTUDIO_OCR_MAX_TOKENS", "4096"))
TIMEOUT = int(os.environ.get("LMSTUDIO_OCR_TIMEOUT", "600"))
CONTEXT_LENGTH = int(os.environ.get("LMSTUDIO_OCR_CONTEXT_LENGTH", "16384"))
STARTUP_TIMEOUT = float(os.environ.get("LMSTUDIO_OCR_STARTUP_TIMEOUT", "60"))
MAX_IMAGE_DIMENSION = int(os.environ.get("LMSTUDIO_OCR_MAX_IMAGE_DIMENSION", "1600"))
PDF_SCALE = float(os.environ.get("LMSTUDIO_OCR_PDF_SCALE", "2"))
DEFAULT_PROMPT = (
    "Transcribe only the visible text in the image. Do not infer, repeat, summarize, "
    "continue, or invent text that is not visible. Output only the text that can be "
    "read from this page in Markdown. After the final visible line, stop immediately."
)
OFFICIAL_PROMPT = "OCR:"
PROMPT = os.environ.get("LMSTUDIO_OCR_PROMPT", "").strip() or DEFAULT_PROMPT

_server_process: Optional[subprocess.Popen] = None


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


def _server_port() -> int:
    parsed = urllib.parse.urlsplit(BASE_URL)
    if parsed.port is not None:
        return parsed.port
    return 443 if parsed.scheme == "https" else 80


def _start_lms_server() -> bool:
    """Start the supported LM Studio local server CLI without touching models."""
    global _server_process
    lms = shutil.which("lms")
    if not lms:
        return False
    if _server_process is not None and _server_process.poll() is None:
        return True
    try:
        _server_process = subprocess.Popen(
            [
                lms,
                "server",
                "start",
                "--port",
                str(_server_port()),
                "--bind",
                "127.0.0.1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        print(f"warning: could not start LM Studio server with lms: {exc}", file=sys.stderr)
        _server_process = None
        return False
    return True


def _start_lmstudio_app() -> bool:
    """Open the installed Mac app when the standalone CLI cannot start the server."""
    if sys.platform != "darwin":
        return False
    app_path = pathlib.Path("/Applications/LM Studio.app")
    open_command = shutil.which("open") or "/usr/bin/open"
    if not app_path.exists() or not pathlib.Path(open_command).exists():
        return False
    try:
        subprocess.Popen(
            [open_command, "-a", "LM Studio"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        print(f"warning: could not open LM Studio: {exc}", file=sys.stderr)
        return False
    return True


def _wait_for_server(timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _server_ready():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.5, remaining))


def _ensure_server() -> None:
    """Ensure LM Studio's local API is reachable, starting it when necessary."""
    if _server_ready():
        return

    cli_started = _start_lms_server()
    cli_wait = min(10.0, max(0.0, STARTUP_TIMEOUT)) if cli_started else 0.0
    if cli_wait and _wait_for_server(cli_wait):
        return

    app_started = _start_lmstudio_app()
    if (app_started or cli_started) and _wait_for_server(STARTUP_TIMEOUT):
        return
    raise RuntimeError(
        f"LM Studio API is unavailable at {BASE_URL}; "
        "could not start its local server or observe it becoming ready"
    )


def _management_url(path: str) -> str:
    parsed = urllib.parse.urlsplit(BASE_URL)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"/api/v1/{path}", "", ""))


async def _bounded_management_request(url: str, payload, deadline) -> dict:
    """Close the actual HTTP operation at one absolute budget, including body."""
    parsed = urllib.parse.urlsplit(url)
    secure = parsed.scheme == "https"
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid LM Studio management endpoint")
    reader, writer = await asyncio.open_connection(
        parsed.hostname, parsed.port or (443 if secure else 80),
        ssl=ssl.create_default_context() if secure else None,
    )
    try:
        data = json.dumps(payload).encode() if payload is not None else b""
        method = "POST" if payload is not None else "GET"
        target = urllib.parse.urlunsplit(("", "", parsed.path, parsed.query, "")) or "/"
        headers = f"{method} {target} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n"
        if payload is not None:
            headers += f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
        writer.write((headers + "\r\n").encode() + data)
        await writer.drain()
        header = await reader.readuntil(b"\r\n\r\n")
        lines = header.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split()[1])
        fields = {name.strip().lower(): value.strip() for name, value in
                  (line.split(":", 1) for line in lines[1:] if ":" in line)}
        if not 200 <= status < 300:
            raise RuntimeError(f"LM Studio management HTTP {status}")
        if fields.get("transfer-encoding", "").lower() == "chunked":
            chunks = []
            while size := int((await reader.readline()).split(b";", 1)[0], 16):
                chunks.append(await reader.readexactly(size))
                if await reader.readexactly(2) != b"\r\n":
                    raise RuntimeError("invalid LM Studio chunk framing")
            body = b"".join(chunks)
        elif "content-length" in fields:
            body = await reader.readexactly(int(fields["content-length"]))
        else:
            body = await reader.read()
        deadline.check()
        return json.loads(body)
    finally:
        writer.close()
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), timeout=0.05)


def _management_request(path: str, payload: Optional[dict] = None, *, deadline=None) -> dict:
    if deadline is not None:
        async def bounded():
            return await asyncio.wait_for(
                _bounded_management_request(_management_url(path), payload, deadline),
                timeout=min(TIMEOUT, deadline.remaining()),
            )
        try:
            return asyncio.run(bounded())
        except TimeoutError as exc:
            raise TimeoutError("OCR request timed out during model management") from exc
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


def _loaded_instance_ids(deadline) -> list[str]:
    models = _management_request("models", deadline=deadline).get("models")
    if not isinstance(models, list):
        raise RuntimeError("LM Studio model inventory is not verifiable")
    for model in models:
        if model.get("key") == MODEL_KEY:
            instances = model.get("loaded_instances")
            if not isinstance(instances, list) or any(not isinstance(item.get("id"), str) or
                                                     not item["id"] for item in instances):
                raise RuntimeError("LM Studio instance inventory is not verifiable")
            return list({item["id"] for item in instances})
    raise RuntimeError("LM Studio configured model is absent from inventory")


def _load_backend(*, deadline=None) -> str:
    arguments = ("models/load", {"model": MODEL_KEY, "context_length": CONTEXT_LENGTH, "parallel": 1})
    loaded = (_management_request(*arguments, deadline=deadline) if deadline is not None
              else _management_request(*arguments))
    instance_id = loaded.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise RuntimeError("LM Studio did not return an OCR model instance id")
    return instance_id


def _ensure_backend(*, lease=None) -> tuple[str, bool]:
    """Return ``(instance_id, owns_instance)`` for the configured OCR model."""
    _ensure_server()
    deadline = lease.deadline if lease is not None else None
    instances = _loaded_instance_ids(deadline) if lease is not None else None
    instance_id = instances[0] if instances else _loaded_instance_id() if lease is None else None
    if instances and lease.marker.exists():
        managed = json.loads(lease.marker.read_text()).get("instance_id")
        if managed in instances:
            instance_id = managed
    if instance_id:
        return instance_id, False
    if lease is not None and lease.pending.exists():
        # Empty inventory cannot prove that an accepted asynchronous LOAD
        # will never finish. Do not submit a duplicate or guess ownership.
        raise UnconfirmedLoadError("unconfirmed LOAD has no verified existing OCR instance to borrow")
    instance_id = lease.request_load(instances) if lease is not None else _load_backend()
    if lease is not None:
        lease.loaded(instance_id)
    return instance_id, True


def _unload_backend(instance_id: str, *, deadline=None) -> None:
    if deadline is not None:
        # A previously submitted unload may already have completed remotely.
        # Reconcile its exact instance before retrying; never unload a model key.
        if instance_id not in _loaded_instance_ids(deadline):
            return
        _management_request("models/unload", {"instance_id": instance_id}, deadline=deadline)
        deadline.check()
        return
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
    text = text.strip()
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].strip().lower() in {"```", "```markdown", "```md"} and lines[-1].strip() == "```":
        text = "\n".join(lines[1:-1]).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def _chat_completion(image, prompt: Optional[str] = None) -> str:
    image_url = _image_data_url(image)

    def request_once(request_prompt: str) -> tuple[str, Optional[str]]:
        payload = json.dumps(
            {
                "model": MODEL_IDENTIFIER,
                "temperature": 0,
                "max_tokens": MAX_TOKENS,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": request_prompt},
                            {"type": "image_url", "image_url": {"url": image_url}},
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
            choice = result["choices"][0]
            content = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("LM Studio returned no OCR content") from exc
        return content, finish_reason

    content, finish_reason = request_once(prompt or PROMPT)
    if finish_reason == "length":
        content, finish_reason = request_once(OFFICIAL_PROMPT)
        if finish_reason == "length":
            raise RuntimeError("LM Studio OCR response remained truncated after one OCR retry")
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
    def ensure():
        backend = _ensure_backend(lease=lease)
        return backend if isinstance(backend, tuple) else (backend, True)

    lease = ModelLease(BASE_URL, MODEL_KEY, ensure, _unload_backend,
                       deadline=RequestDeadline.from_worker_environment(), inventory=_loaded_instance_ids)
    with lease:
        parts = []
        for image in _iter_page_images(path, file_type):
            parts.append(_chat_completion(image))
        markdown = "\n\n".join(part for part in parts if part.strip())
        if not markdown:
            raise RuntimeError("Local OCR produced no text")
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


TOOLS = [
    {
        "name": "paddleocr_vl",
        "description": (
            "Extract structured markdown from a local PDF or image using the configured "
            "PaddleOCR-VL model in LM Studio. This fallback intentionally keeps the historical "
            "DeepSeek-OCR-2 MCP name and uses the same "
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
    await serve(_handle, __file__, _workspace_path, prefix=".deepseek-ocr-",
                timeout=float(os.environ.get("LMSTUDIO_OCR_DOCUMENT_TIMEOUT", "1150")),
                lease_factory=lambda deadline: ModelLease(BASE_URL, MODEL_KEY, None, _unload_backend,
                                                          deadline=deadline, load=_load_backend))


if __name__ == "__main__":
    asyncio.run(worker_main(_handle) if "--ocr-worker" in sys.argv else _main())
