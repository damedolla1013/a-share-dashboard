#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地静态服务 · 只服务本项目目录

为什么需要它
------------
「真实仓位」要由页面直接写回 data/positions.csv，用的是浏览器
File System Access API。该 API 要求页面来源是 http/https：
用 file:// 双击打开时，浏览器出于安全会禁止网页写本地文件。
所以在本地预览请走 127.0.0.1 的 http 服务（功能与线上 Pages 一致）。

用法
----
    python scripts/serve.py              # 起服务并自动打开浏览器
    python scripts/serve.py --no-open    # 只起服务（供 bat 先起后用）
    python scripts/serve.py --port 8900  # 换端口

端口已被占用时不重复起服务，直接打开页面（幂等，可反复双击）。
"""
from __future__ import annotations

import argparse
import functools
import http.server
import socket
import socketserver
import threading
import urllib.parse
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = "择时-评估体系(权益).html"
DEFAULT_PORT = 8899


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        return s.connect_ex(("127.0.0.1", port)) == 0


def page_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/{urllib.parse.quote(PAGE)}"


class Handler(http.server.SimpleHTTPRequestHandler):
    """静态文件 + 禁缓存：每次刷新都拿到刚生成的页面，而不是浏览器缓存。"""

    def do_GET(self) -> None:                            # noqa: D102
        # 访问根路径直接跳到看板，避免先看到一眼目录列表
        # （「启动.bat」打开的地址就是 http://127.0.0.1:8899/）。
        if self.path in ("/", "/index.html", "/index.htm"):
            self.send_response(302)
            self.send_header("Location", "/" + urllib.parse.quote(PAGE))
            self.end_headers()      # end_headers 里已统一加禁缓存头
            return
        super().do_GET()

    def end_headers(self) -> None:                       # noqa: D102
        self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()

    def log_message(self, fmt: str, *args) -> None:      # noqa: D102
        pass                                             # 静默，不刷屏


def main() -> int:
    ap = argparse.ArgumentParser(description="起本地静态服务预览看板")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args()

    url = page_url(args.port)

    if port_busy(args.port):
        if not args.no_open:
            webbrowser.open(url)
        return 0

    handler = functools.partial(Handler, directory=str(ROOT))
    socketserver.TCPServer.allow_reuse_address = True
    try:
        httpd = socketserver.ThreadingTCPServer(("127.0.0.1", args.port), handler)
    except OSError as exc:
        print(f"[error] 端口 {args.port} 起不来：{exc}")
        return 1

    with httpd:
        httpd.daemon_threads = True
        print(f"本地服务已启动：{url}")
        print("提示：关闭此窗口即停止服务；页面本身仍可离线用 file:// 打开，"
              "但不能直写 CSV。")
        if not args.no_open:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
