"""Exercise background control without sending system-wide input."""

import base64
import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from webcodex.computer import Computer, windows_dpi_awareness


def test_background_rejects_focus():
    with pytest.raises(ValueError, match="without focus"):
        Computer().control_ui("focus", {"pid": 1}, {"role": "edit"}, background=True)


@pytest.mark.skipif(
    os.name != "nt" or os.environ.get("WEBCODEX_TEST_DESKTOP") != "1",
    reason="Requires an unlocked Windows desktop",
)
def test_background_native_controls(tmp_path):
    import win32gui
    from PIL import Image

    windows_dpi_awareness()
    desktop = Computer()
    out = tmp_path / "applied.json"
    fixture = Path(__file__).parent / "fixtures/semantic_windows_fixture.ps1"
    proc = subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(fixture),
            "-ResultPath",
            str(out),
            "-Background",
        ],
        stdout=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        info = json.loads(proc.stdout.readline())
        hwnd = win32gui.FindWindow(None, info["name"])
        win32gui.SetWindowPos(hwnd, 1, 0, 0, 0, 0, 0x13)  # bottom, no activation or resize
        windows = desktop.observe_ui("windows")["windows"]
        identity = next(w["window_id"] for w in windows if w["pid"] == proc.pid)
        window = {"window_id": identity}
        tree = desktop.observe_ui("tree", window)
        supported = {n["automation_id"]: n.get("background_action") for n in tree["elements"]}
        assert supported["message"] == "set_text" and supported["apply"] == "invoke"
        assert supported["password"] is None
        foreground, cursor = win32gui.GetForegroundWindow(), win32gui.GetCursorPos()
        assert foreground != hwnd
        for action, name, text in (("set_text", "message", "背景輸入"), ("invoke", "apply", None)):
            result = desktop.control_ui(
                action, window, {"automation_id": name}, text, background=True
            )
            assert result["ok"] and not result["foreground_changed"]
            assert win32gui.GetForegroundWindow() == foreground
            assert win32gui.GetCursorPos() == cursor
        saved = json.loads(out.read_text(encoding="utf-8"))
        assert saved["text"] == "背景輸入" and saved["count"] == 1
        result = desktop.observe_ui("window_image", window)
        image = Image.open(io.BytesIO(base64.b64decode(result["mcp_result"]["content"][0]["data"])))
        assert image.size == (result["width"], result["height"])
        assert image.convert("L").getextrema()[0] < image.convert("L").getextrema()[1]
        assert win32gui.GetForegroundWindow() == foreground and win32gui.GetCursorPos() == cursor
        stale = {"window_id": identity + "0"}
        assert not desktop.observe_ui("window_image", stale)["ok"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)
