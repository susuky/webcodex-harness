import asyncio
import json
import os
import socket
import sys

from webcodex import cli as module
from webcodex.cli import arguments
from webcodex.config import RunnerConfig, ServerConfig, load_config


def test_server_loop_selection(monkeypatch):
    observed = []

    class FakeServer:
        def __init__(self, config):
            pass

        async def serve(self):
            observed.append(asyncio.get_running_loop())

    monkeypatch.setattr(module.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(module.uvicorn, "Config", lambda *a, **kw: None)
    monkeypatch.setattr(module.sys, "platform", "win32")
    module._serve_app(object(), "127.0.0.1", 0)
    assert isinstance(observed[0], asyncio.SelectorEventLoop)
    assert isinstance(observed[0], module._WindowsServerLoop)
    assert observed[0].is_closed()


def test_windows_server_retries_blocked_response(monkeypatch):
    # Exercise the Windows send path even when the test host supports sendmsg.
    monkeypatch.setattr(asyncio.selector_events, "_HAS_SENDMSG", False, raising=False)
    payload = b"queued response"
    send = socket.socket.send
    attempts = 0

    def delayed_send(sock, data, *args):
        nonlocal attempts
        if data == payload:
            attempts += 1
            if attempts <= 2:  # Both the initial write and its first retry would block.
                raise BlockingIOError
        return send(sock, data, *args)

    def respond(reader, writer):
        writer.write(payload)
        writer.close()

    async def exchange():
        async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
            try:
                assert await asyncio.wait_for(reader.read(), 3) == payload
            finally:
                writer.close()
                await writer.wait_closed()

    monkeypatch.setattr(socket.socket, "send", delayed_send)
    with asyncio.Runner(loop_factory=module._WindowsServerLoop) as runner:
        runner.run(exchange())
    assert attempts == 3


def test_non_windows_server_retains_uvicorn_default(monkeypatch):
    calls = []
    app = object()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    module._serve_app(app, "127.0.0.1", 0)
    assert calls == [((app,), {"host": "127.0.0.1", "port": 0, "access_log": False})]


async def test_cli_initialization_doctor_and_bom_arguments(tmp_path):
    project = tmp_path / "中文 repo"
    project.mkdir()
    directory = tmp_path / "private settings"

    async def cli(*args):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "webcodex",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), 15)
        assert proc.returncode == 0, err.decode(errors="replace")
        return json.loads(out)

    initialized = await cli(
        "init", "--project", str(project), "--config-dir", str(directory), "--port", "9876"
    )
    assert initialized["mcp_url"] == "http://127.0.0.1:9876/mcp"
    assert "token" not in initialized
    assert (
        load_config(directory / "runner.json", RunnerConfig).projects["project"]
        == project.resolve()
    )
    legacy_runner = load_config(directory / "runner.json", RunnerConfig)
    assert not legacy_runner.project_roots and "projects" not in legacy_runner.permissions
    enabled = await cli(
        "allow-root", str(project), "--name", "work", "--config-dir", str(directory)
    )
    assert enabled["project_root"] == "local/work" and "trusted" not in enabled
    assert load_config(directory / "server.json", ServerConfig).clients["owner"].project_roots == [
        "local/work"
    ]
    roots_directory = tmp_path / "roots settings"
    initialized = await cli(
        "init", "--project-root", str(project), "--config-dir", str(roots_directory)
    )
    assert initialized["project"] is None and initialized["project_root"] == "local/projects"
    root_runner = load_config(roots_directory / "runner.json", RunnerConfig)
    root_client = load_config(roots_directory / "server.json", ServerConfig).clients["owner"]
    assert root_runner.projects == {} and root_runner.project_roots == {"projects": project}
    assert "projects" in root_runner.permissions
    assert root_client.project_roots == ["local/projects"] and root_client.projects == []
    assert "projects" in root_client.permissions
    assert "approval_required" not in root_client.model_dump()
    doctor = await cli("doctor")
    assert doctor["platform"] == sys.platform
    assert doctor["command_shell"] == ("powershell" if os.name == "nt" else "bash")
    assert doctor["supported_runner"]
    assert isinstance(doctor["computer"]["available"], bool)
    desktop_directory = tmp_path / "desktop settings"
    await cli(
        "init", "--project", str(project), "--config-dir", str(desktop_directory), "--computer-use"
    )
    assert {"computer_observe", "computer_control"} <= load_config(
        desktop_directory / "runner.json", RunnerConfig
    ).permissions
    payload = tmp_path / "args.json"
    payload.write_text('\ufeff{"title":"繁體中文"}', encoding="utf-8")
    assert arguments("@" + str(payload)) == {"title": "繁體中文"}
