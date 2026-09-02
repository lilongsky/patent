import asyncio
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deepseek = load_module(
    "deepseek_ocr_lmstudio",
    ROOT / "mcp_servers_mac" / "deepseek_ocr_lmstudio" / "main.py",
)
paddle = load_module(
    "paddleocr_direct",
    ROOT / "mcp_servers_mac" / "paddleocr_direct" / "main.py",
)


def test_tool_name_and_input_schema_match_paddleocr():
    assert deepseek.TOOLS[0]["name"] == paddle.TOOLS[0]["name"]
    assert deepseek.TOOLS[0]["inputSchema"] == paddle.TOOLS[0]["inputSchema"]


def test_output_summary_matches_paddle_contract(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"image placeholder")
    output = tmp_path / "ocr.md"

    with (
        mock.patch.dict(os.environ, {"PATENT_WORKSPACE_ROOT": str(tmp_path)}),
        mock.patch.object(deepseek, "_ensure_backend", return_value=("paddleocr-instance", True)),
        mock.patch.object(deepseek, "_unload_backend") as unload,
        mock.patch.object(deepseek, "_iter_page_images", return_value=["one", "two"]),
        mock.patch.object(deepseek, "_chat_completion", side_effect=["first", "second"]),
    ):
        result = json.loads(deepseek._lmstudio_ocr(str(source), str(output), "image"))

    assert result == {
        "status": "success",
        "output_file": str(output),
        "char_count": len("first\n\nsecond"),
    }
    assert output.read_text(encoding="utf-8") == "first\n\nsecond"
    unload.assert_called_once_with("paddleocr-instance")


def test_preloaded_instance_is_reused_without_unloading(tmp_path):
    source = tmp_path / "page.png"
    source.write_bytes(b"image placeholder")

    with (
        mock.patch.dict(os.environ, {"PATENT_WORKSPACE_ROOT": str(tmp_path)}),
        mock.patch.object(deepseek, "_ensure_backend", return_value=("preloaded", False)),
        mock.patch.object(deepseek, "_unload_backend") as unload,
        mock.patch.object(deepseek, "_iter_page_images", return_value=["one"]),
        mock.patch.object(deepseek, "_chat_completion", return_value="text"),
    ):
        assert deepseek._lmstudio_ocr(str(source), file_type="image") == "text"

    unload.assert_not_called()


def test_markdown_fence_is_removed_only_when_it_wraps_entire_response():
    assert deepseek._strip_markdown_fence("```markdown\n# 标题\n```") == "# 标题"
    assert deepseek._strip_markdown_fence("text\n```\ncode\n```") == "text\n```\ncode\n```"


def test_paddle_cleanup_preserves_model_markers_and_placeholder_text():
    raw = "<|ref|>text<|/ref|><|det|>[[120, 55, 333, 75]]<|/det|>\n\n\n请在此处输入以下内容：\n正文"
    assert deepseek._strip_markdown_fence(raw) == (
        "<|ref|>text<|/ref|><|det|>[[120, 55, 333, 75]]<|/det|>\n\n"
        "请在此处输入以下内容：\n正文"
    )


def _ocr_response(content, finish_reason):
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(
        {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": finish_reason,
                }
            ]
        }
    ).encode("utf-8")
    return response


def test_default_model_and_prompt_settings_are_stable():
    assert deepseek.MODEL_KEY == "paddleocr-vl-1.6-mlx"
    assert deepseek.MODEL_IDENTIFIER == "paddleocr-vl-1.6-mlx"
    assert deepseek.CONTEXT_LENGTH == 16384
    assert deepseek.MAX_TOKENS == 4096
    assert deepseek.DEFAULT_PROMPT == (
        "Transcribe only the visible text in the image. Do not infer, repeat, summarize, "
        "continue, or invent text that is not visible. Output only the text that can be "
        "read from this page in Markdown. After the final visible line, stop immediately."
    )
    assert deepseek.OFFICIAL_PROMPT == "OCR:"
    assert deepseek.PROMPT == deepseek.DEFAULT_PROMPT


def test_chat_completion_returns_content_for_normal_stop():
    with (
        mock.patch.object(deepseek, "_image_data_url", return_value="data:image/png;base64,abc"),
        mock.patch.object(deepseek, "_urlopen", return_value=_ocr_response("正文", "stop")),
    ):
        assert deepseek._chat_completion(object()) == "正文"


def test_chat_completion_retries_once_with_official_prompt_after_length():
    responses = [_ocr_response("截断内容", "length"), _ocr_response("完整内容", "stop")]
    prompts = []

    def fake_urlopen(request, timeout):
        payload = json.loads(request.data.decode("utf-8"))
        prompts.append(payload["messages"][0]["content"][0]["text"])
        return responses.pop(0)

    with (
        mock.patch.object(deepseek, "_image_data_url", return_value="data:image/png;base64,abc"),
        mock.patch.object(deepseek, "_urlopen", side_effect=fake_urlopen),
    ):
        assert deepseek._chat_completion(object()) == "完整内容"

    assert prompts == [deepseek.DEFAULT_PROMPT, deepseek.OFFICIAL_PROMPT]
    assert responses == []


def test_chat_completion_fails_after_two_length_responses():
    responses = [_ocr_response("第一段截断", "length"), _ocr_response("第二段截断", "length")]
    prompts = []

    def fake_urlopen(request, timeout):
        payload = json.loads(request.data.decode("utf-8"))
        prompts.append(payload["messages"][0]["content"][0]["text"])
        return responses.pop(0)

    with (
        mock.patch.object(deepseek, "_image_data_url", return_value="data:image/png;base64,abc"),
        mock.patch.object(deepseek, "_urlopen", side_effect=fake_urlopen),
    ):
        try:
            deepseek._chat_completion(object())
        except RuntimeError as exc:
            assert "truncated after one OCR retry" in str(exc)
        else:
            raise AssertionError("expected repeated length finish reason to fail")

    assert prompts == [deepseek.DEFAULT_PROMPT, deepseek.OFFICIAL_PROMPT]
    assert responses == []


def test_lifecycle_loads_configured_model_through_rest_api():
    with (
        mock.patch.object(deepseek, "_server_ready", return_value=True),
        mock.patch.object(deepseek, "_loaded_instance_id", return_value=None),
        mock.patch.object(
            deepseek,
            "_management_request",
            return_value={"instance_id": "deepseek-ocr-2"},
        ) as request,
    ):
        assert deepseek._ensure_backend() == ("deepseek-ocr-2", True)

    request.assert_called_once_with("models/load", {
        "model": "paddleocr-vl-1.6-mlx",
        "context_length": 16384,
        "parallel": 1,
    })


def test_lifecycle_reuses_preloaded_model_without_loading():
    with (
        mock.patch.object(deepseek, "_server_ready", return_value=True),
        mock.patch.object(deepseek, "_loaded_instance_id", return_value="already-loaded"),
        mock.patch.object(deepseek, "_management_request") as request,
    ):
        assert deepseek._ensure_backend() == ("already-loaded", False)

    request.assert_not_called()


def test_lifecycle_starts_supported_lms_server_when_api_is_down():
    with (
        mock.patch.object(deepseek, "_server_ready", return_value=False),
        mock.patch.object(deepseek, "_start_lms_server", return_value=True) as start_lms,
        mock.patch.object(deepseek, "_wait_for_server", return_value=True) as wait,
        mock.patch.object(deepseek, "_start_lmstudio_app") as start_app,
    ):
        deepseek._ensure_server()

    start_lms.assert_called_once_with()
    wait.assert_called_once_with(10.0)
    start_app.assert_not_called()


def test_lifecycle_opens_lmstudio_app_if_lms_cli_cannot_start():
    with (
        mock.patch.object(deepseek, "_server_ready", return_value=False),
        mock.patch.object(deepseek, "_start_lms_server", return_value=False),
        mock.patch.object(deepseek, "_start_lmstudio_app", return_value=True) as start_app,
        mock.patch.object(deepseek, "_wait_for_server", return_value=True) as wait,
    ):
        deepseek._ensure_server()

    start_app.assert_called_once_with()
    wait.assert_called_once_with(60.0)


def test_lms_server_start_uses_supported_cli_flags():
    process = mock.Mock()
    process.poll.return_value = None
    deepseek._server_process = None
    with (
        mock.patch.object(deepseek.shutil, "which", return_value="/usr/local/bin/lms"),
        mock.patch.object(deepseek, "_server_port", return_value=1234),
        mock.patch.object(deepseek.subprocess, "Popen", return_value=process) as popen,
    ):
        assert deepseek._start_lms_server()

    assert popen.call_args.args[0] == [
        "/usr/local/bin/lms",
        "server",
        "start",
        "--port",
        "1234",
        "--bind",
        "127.0.0.1",
    ]
    deepseek._server_process = None


def test_ocr_paths_must_stay_within_workspace(tmp_path):
    outside = tmp_path.parent / "outside.pdf"
    with mock.patch.dict(os.environ, {"PATENT_WORKSPACE_ROOT": str(tmp_path)}):
        assert paddle._workspace_path(str(tmp_path / "inside.pdf"), "input_data") == (tmp_path / "inside.pdf")
        try:
            deepseek._workspace_path(str(outside), "input_data")
        except ValueError as exc:
            assert "PATENT_WORKSPACE_ROOT" in str(exc)
        else:
            raise AssertionError("expected path outside workspace to fail")


def test_strict_workspace_root_rejects_output_before_ocr_network(tmp_path):
    caller = tmp_path / "container"
    case = caller / "patent" / "workspace" / "CN1A1"
    case.mkdir(parents=True)
    (case / "workflow_state.json").write_text("{}", encoding="utf-8")
    source = case / "input.pdf"
    source.write_bytes(b"pdf")
    outside = tmp_path / "outside.md"

    with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
        with mock.patch.object(deepseek, "_ensure_backend") as ensure:
            try:
                deepseek._lmstudio_ocr(str(source), str(outside), "pdf", str(case))
            except ValueError as exc:
                assert "workspace_root" in str(exc)
            else:
                raise AssertionError("workspace escape was accepted")
        ensure.assert_not_called()

    with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
        called = False

        async def fake_ocr(_path):
            nonlocal called
            called = True
            return "unused"

        with mock.patch.object(paddle, "_call_aistudio", side_effect=fake_ocr):
            try:
                asyncio.run(paddle._paddleocr_vl(str(source), str(outside), "pdf", str(case)))
            except ValueError as exc:
                assert "workspace_root" in str(exc)
            else:
                raise AssertionError("PaddleOCR workspace escape was accepted")
        assert not called


class OcrWorkspaceContractTest(unittest.TestCase):
    def test_both_ocr_tools_require_workspace_root(self):
        for module in (deepseek, paddle):
            self.assertIn("workspace_root", module.TOOLS[0]["inputSchema"]["required"])

    def test_both_ocr_tools_reject_escape_before_network(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            caller = base / "container"
            case = caller / "patent" / "workspace" / "CN1A1"
            case.mkdir(parents=True)
            (case / "workflow_state.json").write_text("{}", encoding="utf-8")
            source = case / "input.pdf"
            source.write_bytes(b"pdf")
            outside = base / "outside.md"
            with mock.patch.dict(os.environ, {"MCP_CALLER_WORKSPACE_ROOT": str(caller)}):
                with mock.patch.object(deepseek, "_ensure_backend") as ensure:
                    with self.assertRaises(ValueError):
                        deepseek._lmstudio_ocr(str(source), str(outside), "pdf", str(case))
                    ensure.assert_not_called()
                called = False

                async def fake_ocr(_path):
                    nonlocal called
                    called = True
                    return "unused"

                with mock.patch.object(paddle, "_call_aistudio", side_effect=fake_ocr):
                    with self.assertRaises(ValueError):
                        asyncio.run(paddle._paddleocr_vl(str(source), str(outside), "pdf", str(case)))
                self.assertFalse(called)
