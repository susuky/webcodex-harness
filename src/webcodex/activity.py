"""Non-activating Windows desktop activity indicator, in physical pixels."""

import ctypes
import queue
import threading
import time
from concurrent.futures import Future

import win32api
import win32con as wc
import win32event
import win32gui as gui

_requests = queue.Queue()
_lock = threading.Lock()
_worker = None
IDLE_SECONDS = 10
_stop = win32event.CreateEvent(None, True, False, r"Local\WebCodexDesktopStopped")


def stopped():
    return win32event.WaitForSingleObject(_stop, 0) == win32event.WAIT_OBJECT_0


def check_control():
    if stopped():
        raise PermissionError("The user stopped WebCodex desktop control. Wait for manual resume.")


def _toggle(hwnd, msg, wp, lp):
    if stopped():
        win32event.ResetEvent(_stop)
    else:
        win32event.SetEvent(_stop)
    return 0


def show(monitors):
    global _worker
    check_control()
    ready = Future()
    with _lock:
        if not _worker or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name="WebCodex frame", daemon=True)
            _worker.start()
        _requests.put((monitors, ready))
    ready.result(timeout=3)
    check_control()


def _run():
    # Windows owns these windows on the creating thread, including their message pump.
    ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    cls = gui.WNDCLASS()
    cls.lpszClassName = "WebCodexActivityFrame"
    cls.hInstance = win32api.GetModuleHandle(None)
    brush = gui.CreateSolidBrush(win32api.RGB(255, 211, 0))

    def paint(hwnd, msg, wp, lp):
        dc, ps = gui.BeginPaint(hwnd)
        gui.FillRect(dc, gui.GetClientRect(hwnd), brush)
        gui.EndPaint(hwnd, ps)
        return 0

    cls.lpfnWndProc = {wc.WM_PAINT: paint}
    cls.hbrBackground = brush
    gui.RegisterClass(cls)
    panel = gui.WNDCLASS()
    panel.lpszClassName = "WebCodexControl"
    panel.hInstance = cls.hInstance
    panel.hCursor = gui.LoadCursor(0, wc.IDC_HAND)

    panel.lpfnWndProc = {
        wc.WM_PAINT: _paint_panel,
        wc.WM_MOUSEACTIVATE: lambda *_: wc.MA_NOACTIVATE,
        wc.WM_LBUTTONUP: _toggle,
    }
    gui.RegisterClass(panel)
    windows = []
    active = []
    paused = False
    until = 0
    while True:
        gui.PumpWaitingMessages()
        try:
            monitors, ready = _requests.get(timeout=0.03 if windows else None)
            until = time.monotonic() + IDLE_SECONDS
        except queue.Empty:
            monitors, ready = active, None
        try:
            off = stopped()
            if not off and (paused or time.monotonic() >= until):
                monitors = []
            if active != monitors or paused != off:
                for hwnd in windows:
                    gui.DestroyWindow(hwnd)
                windows.clear()
                active = []
                for m in monitors:
                    if not off:
                        _draw(cls, windows, m)
                    _panel(panel, windows, m, off)
                active, paused = monitors, off
            if ready:
                ready.set_result(None)
        except Exception as exc:
            if not ready:
                raise
            ready.set_exception(exc)


def _paint_panel(hwnd, msg, wp, lp):
    dc, ps = gui.BeginPaint(hwnd)
    rect = gui.GetClientRect(hwnd)
    bg = gui.CreateSolidBrush(win32api.RGB(26, 27, 31))
    gui.FillRect(dc, rect, bg)
    gui.DeleteObject(bg)
    font = gui.LOGFONT()
    font.lfFaceName = "Microsoft JhengHei UI"
    font.lfHeight = -round(rect[3] * 0.38)
    font.lfWeight = 600
    handle = gui.CreateFontIndirect(font)
    old = gui.SelectObject(dc, handle)
    gui.SetBkMode(dc, wc.TRANSPARENT)
    gui.SetTextColor(dc, win32api.RGB(255, 221, 79))
    text = gui.GetWindowText(hwnd)
    gui.DrawText(dc, text, -1, rect, wc.DT_CENTER | wc.DT_VCENTER | wc.DT_SINGLELINE)
    gui.SelectObject(dc, old)
    gui.DeleteObject(handle)
    gui.EndPaint(hwnd, ps)
    return 0


def _panel(cls, windows, m, off):
    scale = m.get("dpi_x", 96) / 96
    w, h = round(240 * scale), round(40 * scale)
    x, y = m["x"] + (m["width"] - w) // 2, m["y"] + round(14 * scale)
    title = "WebCodex 已停止　｜　恢復" if off else "WebCodex 控制中　｜　停止"
    style = wc.WS_EX_LAYERED | wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE
    hwnd = gui.CreateWindowEx(
        style, cls.lpszClassName, title, wc.WS_POPUP, x, y, w, h, 0, 0, cls.hInstance, None
    )
    windows.append(hwnd)
    region = gui.CreateRoundRectRgn(0, 0, w + 1, h + 1, h, h)
    gui.SetWindowRgn(hwnd, region, False)
    region.Detach()
    gui.SetLayeredWindowAttributes(hwnd, 0, 218, wc.LWA_ALPHA)
    gui.SetWindowPos(hwnd, wc.HWND_TOPMOST, x, y, w, h, wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
    gui.UpdateWindow(hwnd)


def _draw(cls, windows, m):
    x, y, w, h = (m[k] for k in ("x", "y", "width", "height"))
    d = round(5 * m.get("dpi_x", 96) / 96)
    style = wc.WS_EX_LAYERED | wc.WS_EX_TRANSPARENT | wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE
    for rect in (
        (x, y, w, d),
        (x, y + h - d, w, d),
        (x, y + d, d, h - 2 * d),
        (x + w - d, y + d, d, h - 2 * d),
    ):
        hwnd = gui.CreateWindowEx(
            style, cls.lpszClassName, "", wc.WS_POPUP, *rect, 0, 0, cls.hInstance, None
        )
        windows.append(hwnd)
        gui.SetLayeredWindowAttributes(hwnd, 0, 175, wc.LWA_ALPHA)
        gui.SetWindowPos(hwnd, wc.HWND_TOPMOST, *rect, wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
        gui.UpdateWindow(hwnd)


def indicate(monitors, *, monitor_id=None, window=None, points=()):
    if window is not None:
        parts = window.get("window_id", "").split(":")
        hwnd = int(parts[1]) if len(parts) == 4 and parts[1].isdigit() else 0
        if hwnd and gui.IsWindow(hwnd):
            monitor_id = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Device"]
        else:
            monitor_id = "desktop"
    if points:
        targets = [
            m
            for m in monitors
            if any(
                m["x"] <= x < m["x"] + m["width"] and m["y"] <= y < m["y"] + m["height"]
                for x, y in points
            )
        ]
    else:
        targets = [m for m in monitors if monitor_id == "desktop" or m["id"] == monitor_id]
    show(targets or monitors)
