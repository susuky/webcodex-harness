"""Windows-only provider for WebCodex installations with desktop access."""

from typing import Literal

from mcp import types
from mcp.server.fastmcp import FastMCP

from webcodex.computer import Computer

server = FastMCP("window-tools")
desktop = Computer()


@server.tool()
def window_observe(
    action: Literal["windows", "tree", "find", "window_image"],
    window: dict | None = None,
    selector: dict | None = None,
    max_depth: int = 6,
    max_nodes: int = 200,
) -> types.CallToolResult:
    """List windows, then pass window={window_id: ...} to inspect controls or capture that window."""
    result = desktop.observe_ui(action, window, selector, max_depth, max_nodes)
    native = result.pop("mcp_result", {})
    return types.CallToolResult(
        content=native.get("content", []), structuredContent=result, isError=not result["ok"]
    )


@server.tool()
def window_control(
    action: Literal["invoke", "set_text"],
    window: dict,
    selector: dict,
    text: str | None = None,
) -> dict:
    """Use an exact UI Automation selector. Inspect the window after dispatch. Never send secrets."""
    return desktop.control_ui(action, window, selector, text, background=True)


if __name__ == "__main__":
    server.run()
