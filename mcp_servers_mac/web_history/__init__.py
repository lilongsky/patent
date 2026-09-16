"""Historical web evidence MCP service."""

from .main import (
    PUBLIC_TOOL_NAME,
    TOOL_NAME,
    check_web_history,
    handle_request,
)

__all__ = ["PUBLIC_TOOL_NAME", "TOOL_NAME", "check_web_history", "handle_request"]
