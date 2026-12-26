"""Exercise the opt-in Chrome provider against a real page and a manual handoff."""

import asyncio
import functools
import json
import os
import shutil
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.mark.skipif(
    not os.getenv("WEBCODEX_TEST_BROWSER_MCP"),
    reason="Requires the Playwright MCP CLI, Node and a desktop Chrome session",
)
async def test_visible_browser_handoff(tmp_path):
    tests = Path(__file__).parent
    plugin = tests.parent / "examples/plugins/browser-tools"
    spec = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["browser-visible"]
    handler = functools.partial(SimpleHTTPRequestHandler, directory=tests / "fixtures")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    origin = f"http://127.0.0.1:{httpd.server_port}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    params = StdioServerParameters(
        command=shutil.which("node"),
        env={k: os.environ[k] for k in ("DISPLAY", "XAUTHORITY") if k in os.environ},
        args=[
            str(plugin / "visible.cjs"),
            os.environ["WEBCODEX_TEST_BROWSER_MCP"],
            str(tmp_path),
            origin,
        ],
    )
    try:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            assert set(spec["allowedTools"]) <= {t.name for t in (await client.list_tools()).tools}

            async def call(name, **args):
                response = await client.call_tool(name, args)
                assert not response.isError, response.content
                return response.content[0].text

            await call("browser_navigate", url=origin + "/browser.html")
            await call("browser_show")
            check = """() => {
                const edge = document.querySelector('[popover]:popover-open');
                window.before = edge;
                return edge && getComputedStyle(edge).pointerEvents === 'none' &&
                    edge.offsetWidth === innerWidth && edge.offsetHeight === innerHeight;
            }"""
            assert "### Result\ntrue" in await call("browser_evaluate", function=check)
            await asyncio.sleep(3.5)
            removed = "() => !window.before.isConnected"
            assert "### Result\ntrue" in await call("browser_evaluate", function=removed)
            assert "### Result\ntrue" in await call("browser_evaluate", function=check)
            await call("browser_handoff")
            assert (await client.call_tool("browser_snapshot", {})).isError
            await call("browser_resume")
            assert "### Result\ntrue" in await call("browser_evaluate", function=removed)
            await call("browser_mouse_move_xy", x=310, y=180)
            cursor = """() => document.querySelector('[popover]:popover-open')
                .style.getPropertyValue('--webcodex-point')"""
            assert "translate(310px, 180px)" in await call("browser_evaluate", function=cursor)
            await call("browser_type", target="#name", text="WebCodex")
            assert "translate(310px, 180px)" not in await call("browser_evaluate", function=cursor)
            isolated = "() => typeof window.__webcodexControl === 'undefined'"
            assert "### Result\ntrue" in await call("browser_evaluate", function=isolated)
            await call("browser_click", target="button")
            pos = await call("browser_evaluate", function="() => [innerWidth/2,innerHeight-40]")
            x, y = json.loads(pos.split("### Result\n")[1].split("###")[0])
            await call("browser_mouse_click_xy", x=x, y=y)
            assert (await client.call_tool("browser_resume", {})).isError
            assert (await client.call_tool("browser_snapshot", {})).isError
    finally:
        await asyncio.to_thread(httpd.shutdown)
        httpd.server_close()
        thread.join(timeout=5)
