"""Live Windows frame, click-through, and user stop/resume regression."""

import os
import time

import pytest


@pytest.mark.skipif(
    os.name != "nt" or os.environ.get("WEBCODEX_TEST_DESKTOP") != "1",
    reason="Requires an unlocked Windows desktop",
)
def test_desktop_indicator(monkeypatch):
    import win32con
    import win32event
    import win32gui as gui

    from webcodex import activity
    from webcodex.computer import Computer, windows_dpi_awareness, windows_monitors

    windows_dpi_awareness()
    monkeypatch.setattr(activity, "_stop", win32event.CreateEvent(None, True, False, None))
    monkeypatch.setattr(activity, "IDLE_SECONDS", 2)
    desktop = Computer()
    foreground = gui.GetForegroundWindow()

    def panel():
        return gui.FindWindow("WebCodexControl", None)

    def wait_for(predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            assert time.monotonic() < deadline
            time.sleep(0.03)

    for m in windows_monitors():
        corner = (m["x"] + 2, m["y"] + 2)
        under = gui.WindowFromPoint(corner)
        desktop.screenshot("frame", 512, m["id"])
        assert gui.GetForegroundWindow() == foreground
        assert gui.WindowFromPoint(corner) == under
        left, top, right, bottom = gui.GetWindowRect(panel())
        assert m["x"] <= left < right <= m["x"] + m["width"]
        assert gui.WindowFromPoint(((left + right) // 2, (top + bottom) // 2)) == panel()

    gui.PostMessage(panel(), win32con.WM_LBUTTONUP, 0, 0)
    wait_for(lambda: activity.stopped() and "恢復" in gui.GetWindowText(panel()))
    assert not gui.FindWindow("WebCodexActivityFrame", None)
    with pytest.raises(PermissionError):
        desktop.screenshot("frame", 512)
    gui.PostMessage(panel(), win32con.WM_LBUTTONUP, 0, 0)
    wait_for(lambda: not activity.stopped() and not panel())
    desktop.screenshot("frame", 512)
    wait_for(lambda: not panel())
