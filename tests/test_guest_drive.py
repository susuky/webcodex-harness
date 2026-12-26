"""Exercise the same USB layout used by the offline Windows provider."""

import importlib.util
import os
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not os.getenv("WEBCODEX_FAT_LIB"), reason="Requires the USB export libraries")
def test_guest_drive_roundtrip(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "examples/plugins/window-tools/isolated.py"
    spec = importlib.util.spec_from_file_location("isolated", script)
    provider = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(
        sys, "argv", [str(script), "", os.environ["WEBCODEX_FAT_LIB"], str(tmp_path)]
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec.loader.exec_module(provider)
    from pyfatfs.PyFatFS import PyFatFS

    sent = []
    monkeypatch.setattr(provider, "command", lambda name, **kw: sent.append((name, kw)))
    provider.desktop_export_drive()
    assert [op for op, _ in sent] == ["blockdev-add", "device_add"]
    with provider.disk.open("rb") as f:
        mbr = f.read(512)
    offset = int.from_bytes(mbr[454:458], "little") * 512
    assert offset == provider.PARTITION_OFFSET
    with PyFatFS(str(provider.disk), offset=offset) as guest:
        guest.writebytes("drawing.txt", b"drawn in guest")
    provider.desktop_close()
    assert next(tmp_path.glob("exports-*/drawing.txt")).read_bytes() == b"drawn in guest"
