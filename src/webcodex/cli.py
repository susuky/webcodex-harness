from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import sqlite3
import sys
from pathlib import Path

import httpx
import uvicorn

from . import __version__
from .config import (
    RunnerConfig,
    ServerConfig,
    allow_project_root,
    initialize,
    load_config,
    server_url,
)

DEFAULT_DIR = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "webcodex-harness"
    if os.name == "nt"
    else Path("~/.config/webcodex-harness").expanduser()
)


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def profile(path: str) -> dict:
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8-sig"))


def arguments(value: str) -> dict:
    if value == "-":
        value = sys.stdin.read()
    elif value.startswith("@"):
        value = Path(value[1:]).read_text(encoding="utf-8-sig")
    value = value.lstrip("\ufeff")
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("Tool arguments must be a JSON object")
    return result


class _ServerSocket(socket.socket):
    def send(self, data, flags=0):
        try:
            return super().send(data, flags)
        except (BlockingIOError, InterruptedError):
            # CPython's Windows selector pops the queued chunk before send().
            # A zero-length write keeps the whole chunk queued for the next turn.
            return 0


class _WindowsServerLoop(asyncio.SelectorEventLoop):
    def _make_socket_transport(self, sock, protocol, waiter=None, *, extra=None, server=None):
        if server is not None:
            sock = _ServerSocket(sock.family, sock.type, sock.proto, fileno=sock.detach())
            sock.setblocking(False)
        return super()._make_socket_transport(sock, protocol, waiter, extra=extra, server=server)


def _serve_app(app, host: str, port: int):
    if sys.platform == "win32":
        # Only the HTTP server uses SelectorEventLoop. The Runner and bridge
        # retain the native Windows loop, including subprocess support.
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False))
        with asyncio.Runner(loop_factory=_WindowsServerLoop) as runner:
            runner.run(server.serve())
    else:
        uvicorn.run(app, host=host, port=port, access_log=False)


def main():
    if os.name == "nt":
        for stream in [sys.stdin, sys.stdout, sys.stderr]:
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="WebCodex：讓 MCP 用戶端操作你指定的本機專案")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("init", help="建立獨立的 Server、Runner 與用戶端設定")
    setup.add_argument("--project", type=Path, help="登記既有專案")
    setup.add_argument("--project-root", type=Path, help="允許建立或登記新專案的既有父目錄")
    setup.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    setup.add_argument("--port", type=int, default=8765)
    setup.add_argument("--trusted", action="store_true", help=argparse.SUPPRESS)
    setup.add_argument("--computer-use", action="store_true", help="啟用整個桌面的截圖與輸入操作")
    root = commands.add_parser("allow-root", help="加入可建立專案的父目錄，保留既有設定與憑證")
    root.add_argument("path", type=Path)
    root.add_argument("--name", help="父目錄識別名稱；既有目錄沿用原名稱")
    root.add_argument("--client", default="owner")
    root.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    root.add_argument("--trusted", action="store_true", help=argparse.SUPPRESS)
    for name, filename in [
        ("serve", "server.json"),
        ("runner", "runner.json"),
        ("bridge", "client.json"),
    ]:
        sub = commands.add_parser(name)
        sub.add_argument("--config", default=str(DEFAULT_DIR / filename))
    call = commands.add_parser("call", help="以 REST 呼叫與 MCP 相同的工具")
    call.add_argument("name")
    call.add_argument("--arguments", default="{}", help="JSON、@檔案路徑，或 - 代表 stdin")
    call.add_argument("--config", default=str(DEFAULT_DIR / "client.json"))
    tools = commands.add_parser("tools", help="列出工具及完整 schema")
    tools.add_argument("--config", default=str(DEFAULT_DIR / "client.json"))
    for name in ["questions", "answer"]:
        sub = commands.add_parser(name)
        sub.add_argument("--config", default=str(DEFAULT_DIR / "server.json"))
        if name == "answer":
            sub.add_argument("id")
        if name == "answer":
            sub.add_argument("text")
    doctor_cmd = commands.add_parser("doctor", help="檢查安裝、連線與依賴")
    doctor_cmd.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    doctor_cmd.add_argument("--share", action="store_true", help="遮蔽私人路徑，產生可分享診斷")
    doctor_cmd.add_argument("--output", type=Path, help="另存 JSON 診斷")
    check = commands.add_parser(
        "update-check", help="確認 Runner 是否仍有工作，退出碼 2 表示暫緩重啟"
    )
    check.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    backup_cmd = commands.add_parser("backup", help="備份設定與 SQLite 狀態")
    backup_cmd.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    backup_cmd.add_argument("--destination", type=Path)
    research = commands.add_parser(
        "export-research", help="將任務與程序紀錄匯出為獨立 SQLite 資料庫"
    )
    research.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    research.add_argument("--destination", type=Path, required=True)
    research.add_argument("--task-id")
    research.add_argument(
        "--include-arguments", action="store_true", help="包含可能有敏感內容的工具參數"
    )
    images = commands.add_parser("prune-images", help="移除已完成或封存任務的 view_image 回傳圖")
    images.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    images.add_argument("--days", type=int, required=True)
    images.add_argument("--apply", action="store_true")
    clean = commands.add_parser("retention", help="預覽或清理已結束工作的輸出與附件")
    clean.add_argument("--config-dir", default=DEFAULT_DIR, type=Path)
    clean.add_argument("--days", type=int)
    clean.add_argument("--max-mib", type=int)
    clean.add_argument("--save-policy", action="store_true")
    clean.add_argument("--apply", action="store_true", help="套用預覽的清理規則")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # State/logs inherit restrictive permissions, including SQLite WAL and process output.
    os.umask(0o077)
    try:
        if args.command == "init":
            output(
                initialize(
                    args.config_dir,
                    args.project,
                    args.port,
                    args.trusted,
                    args.computer_use,
                    args.project_root,
                )
            )
        elif args.command == "allow-root":
            output(
                allow_project_root(
                    args.config_dir,
                    args.path,
                    client_id=args.client,
                    name=args.name,
                    trusted=args.trusted,
                )
            )
        elif args.command == "serve":
            from .server import create_app

            config = load_config(args.config, ServerConfig)
            _serve_app(create_app(config), config.host, config.port)
        elif args.command == "runner":
            from .runner import run_runner

            asyncio.run(run_runner(load_config(args.config, RunnerConfig)))
        elif args.command == "bridge":
            from .bridge import run_bridge

            config = profile(args.config)
            asyncio.run(run_bridge(config["server_url"], config["token"]))
        elif args.command == "doctor":
            from .maintenance import doctor

            report = doctor(args.config_dir, share=args.share)
            if args.output:
                args.output.expanduser().write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            output(report)
        elif args.command == "update-check":
            from .maintenance import update_check

            report = update_check(args.config_dir)
            output(report)
            if not report["runner_restart_ready"]:
                raise SystemExit(2)
        elif args.command == "backup":
            from .maintenance import backup

            output(backup(args.config_dir, args.destination))
        elif args.command == "export-research":
            from .research import export_research

            server = load_config(args.config_dir / "server.json", ServerConfig)
            output(
                export_research(
                    server.state_dir / "state.sqlite3",
                    args.destination,
                    task_id=args.task_id,
                    include_arguments=args.include_arguments,
                )
            )
        elif args.command == "prune-images":
            from .image_retention import prune_images

            server = load_config(args.config_dir / "server.json", ServerConfig)
            output(prune_images(server.state_dir / "state.sqlite3", args.days, apply=args.apply))
        elif args.command == "retention":
            from .maintenance import retention

            output(
                retention(
                    args.config_dir,
                    days=args.days,
                    max_mib=args.max_mib,
                    apply=args.apply,
                    save_policy=args.save_policy,
                )
            )
        else:
            config = profile(args.config)
            admin = args.command in {"questions", "answer"}
            url = server_url(config["public_url"] if admin else config["server_url"])
            token = config["admin_token"] if admin else config["token"]
            with httpx.Client(
                base_url=url,
                headers={"Authorization": "Bearer " + token},
                timeout=30,
                trust_env=False,
            ) as client:
                if args.command == "call":
                    response = client.post(
                        "/api/call",
                        json={"name": args.name, "arguments": arguments(args.arguments)},
                        timeout=httpx.Timeout(30, read=60),
                    )
                elif args.command == "tools":
                    response = client.get("/api/tools")
                elif args.command == "questions":
                    response = client.get("/api/admin/" + args.command)
                else:
                    response = client.post(
                        "/api/admin/questions/" + args.id, json={"answer": args.text}
                    )
                output(response.json())
                if response.is_error:
                    raise SystemExit(1)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError) as error:
        print(f"錯誤：{error}", file=sys.stderr)
        raise SystemExit(1) from None
