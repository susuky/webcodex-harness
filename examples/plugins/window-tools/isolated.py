"""A disposable, offline Windows desktop. Input goes only to its virtual HID devices."""

import io
import json
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP, Image
from PIL import Image as Bitmap

sys.path.insert(0, sys.argv[2])
server = FastMCP("isolated-desktop")
vm = None
size = None
disk = None
PARTITION_OFFSET = 1024 * 1024


def command(name, **args):
    if vm is None or vm.poll() is not None:
        raise RuntimeError("Start the isolated desktop first.")
    vm.stdin.write(json.dumps({"execute": name, "arguments": args}) + "\n")
    vm.stdin.flush()
    for line in vm.stdout:
        message = json.loads(line)
        if "error" in message:
            raise RuntimeError(message["error"]["desc"])
        if "return" in message:
            return
    raise RuntimeError("The virtual desktop exited.")


@server.tool()
def desktop_start() -> str:
    """Boot an offline Windows snapshot on explicit request. Changes vanish on close. Wait for boot before input."""
    global vm
    if vm is not None and vm.poll() is None:
        raise ValueError("The desktop is already running.")
    root = Path(sys.argv[1])
    qemu = root / "qemu"
    vm = subprocess.Popen(
        [
            str(qemu / "qemu-system-x86_64.exe"),
            "-L",
            str(qemu / "share"),
            "-name",
            "WebCodex isolated desktop",
            "-accel",
            "whpx",
            "-machine",
            "pc",
            "-cpu",
            "host",
            "-rtc",
            "base=localtime",
            "-m",
            "4096",
            "-smp",
            "3,sockets=1,cores=3,threads=1",
            "-display",
            "none",
            "-vga",
            "none",
            "-device",
            "VGA,vgamem_mb=64,xres=1280,yres=800",
            "-nodefaults",
            "-monitor",
            "none",
            "-qmp",
            "stdio",
            "-nic",
            "none",
            "-snapshot",
            "-drive",
            f"file={root / 'Win11-PinLens.qcow2'},format=qcow2,if=ide,index=0,snapshot=on",
            "-device",
            "qemu-xhci",
            "-device",
            "usb-tablet",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if not vm.stdout.readline():
        raise RuntimeError("QEMU could not start. Check WHPX and the Windows image.")
    command("qmp_capabilities")
    return "Booting. Use desktop_screen to check readiness."


@server.tool()
def desktop_export_drive() -> str:
    """Attach an empty USB drive after Windows starts. Save guest files there to export them."""
    global disk
    from pyfatfs.PyFat import PyFat

    if disk:
        raise ValueError("An export drive is already attached.")
    folder = Path(tempfile.mkdtemp(prefix="webcodex-drive-"))
    file = folder / "exports.img"
    file.touch()
    volume = PyFat(offset=PARTITION_OFFSET)
    volume.mkfs(str(file), PyFat.FAT_TYPE_FAT16, size=32 * 1024 * 1024, label="WEBCODEX")
    volume.close()
    # Windows enumerates QEMU USB storage as a fixed disk and expects a partition table.
    with file.open("r+b") as drive:
        drive.seek(446)
        drive.write(
            struct.pack(
                "<B3sB3sII",
                0,
                b"\x20\x21\x00",
                0x0E,
                b"\xfe\xff\xff",
                PARTITION_OFFSET // 512,
                32 * 1024 * 1024 // 512,
            )
        )
        drive.seek(510)
        drive.write(b"\x55\xaa")
    command(
        "blockdev-add",
        driver="raw",
        file={"driver": "file", "filename": str(file)},
        **{"node-name": "outbox"},
    )
    command("device_add", driver="usb-storage", drive="outbox", id="exports")
    disk = file
    return "Save files in the root of the WEBCODEX USB drive (32 MiB). desktop_close exports them."


@server.tool()
def desktop_screen() -> Image:
    """View the isolated desktop at native size. Use these pixel coordinates for input."""
    global size
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "screen.ppm"
        command("screendump", filename=str(file))
        with Bitmap.open(file) as screen:
            size = screen.size
            data = io.BytesIO()
            screen.save(data, format="PNG")
    return Image(data=data.getvalue(), format="png")


@server.tool()
def desktop_key(keys: list[str]) -> str:
    """Press a QEMU qcode chord, for example ["meta_l", "r"] or ["ret"]."""
    command("send-key", keys=[{"type": "qcode", "data": k} for k in keys], **{"hold-time": 45})
    time.sleep(0.1)
    return "Sent"


@server.tool()
def desktop_keys(sequence: list[list[str]]) -> str:
    """Send sequential QEMU key chords in one round trip, e.g. [["a"], ["b"], ["ret"]]."""
    if len(sequence) > 500:
        raise ValueError("Send at most 500 chords per batch.")
    for keys in sequence:
        desktop_key(keys)
    return "Sent"


@server.tool()
def desktop_strokes(paths: list[list[tuple[int, int]]]) -> str:
    """Click with a one-point path, or draw/drag along each polyline. Coordinates are guest pixels."""
    if not size:
        raise ValueError("Call desktop_screen first.")
    w, h = size
    if (
        not paths
        or any(not p for p in paths)
        or any(not (0 <= x < w and 0 <= y < h) for path in paths for x, y in path)
    ):
        raise ValueError("Use nonempty paths inside the guest screen.")
    if sum(len(p) for p in paths) > 4000 or len(paths) > 100:
        raise ValueError("Split the drawing into batches of at most 4000 points and 100 strokes.")

    def move(x, y, down=None):
        events = [
            {"type": "abs", "data": {"axis": axis, "value": int(32767 * v / (limit - 1))}}
            for axis, v, limit in (("x", x, w), ("y", y, h))
        ]
        if down is not None:
            events.append({"type": "btn", "data": {"button": "left", "down": down}})
        command("input-send-event", events=events)

    for path in paths:
        move(*path[0])
        time.sleep(0.04)
        move(*path[0], True)
        try:
            time.sleep(0.035)
            for point in path[1:]:
                move(*point)
                time.sleep(0.009)
            time.sleep(0.025)
        finally:
            move(*path[-1], False)
        time.sleep(0.13 if len(path) == 1 else 0.055)
    return f"Sent {len(paths)} strokes"


@server.tool()
def desktop_close() -> str:
    """Close the guest, export files from the USB root, and discard the system snapshot."""
    global vm, size, disk
    if vm is not None and vm.poll() is None:
        command("quit")
        vm.wait(timeout=10)
    vm = size = None
    if not disk:
        return "Closed"
    from pyfatfs.PyFatFS import PyFatFS

    output = Path(sys.argv[3])
    output.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="exports-", dir=output))
    with PyFatFS(str(disk), read_only=True, offset=PARTITION_OFFSET) as fs:
        for name in fs.listdir("/"):
            if fs.isfile(name) and Path(name).name == name and ":" not in name:
                with (folder / name).open("xb") as out:
                    fs.download(name, out)
    disk.unlink()
    disk.parent.rmdir()
    disk = None
    return f"Closed. Exported files: {list(str(p) for p in folder.iterdir())}"


if __name__ == "__main__":
    try:
        server.run()
    finally:
        desktop_close()
