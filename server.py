#!/usr/bin/env python3
"""巴菲特建仓时机模拟 — A1 自托管服务（纯标准库，2026-12-11 移植）。

路由：
  GET  /              index.html（自包含页面）
  GET  /api/data      {"dashboard": ..., "history": [...]}
  POST /api/refresh   触发 compute.py 重抓重算；单飞锁 + 10 分钟最小间隔
                      （本机 timer 带 X-Refresh-Source: timer 头可绕过间隔，
                      但仍受单飞锁约束；仅限 127.0.0.1 来源）
  GET  /healthz       ok

端口由环境变量 PORT 控制，默认 8080（systemd 里设 80）。
"""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
PORT = int(os.environ.get("PORT", "8080"))
MIN_REFRESH_INTERVAL = 600  # 秒

_refresh_lock = threading.Lock()
_last_refresh_start = 0.0
_state_lock = threading.Lock()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = "BuffettTiming/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            try:
                with open(os.path.join(BASE, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, {"ok": False, "error": "index.html missing"})
        elif path == "/api/data":
            dashboard = load_json(os.path.join(DATA, "dashboard_data.json"), None)
            history = load_json(os.path.join(DATA, "score_history.json"), [])
            if dashboard is None:
                self._send(503, {"ok": False, "error": "no data yet"})
            else:
                dashboard.pop("_source_state", None)  # 内部字段不外发
                self._send(200, {"dashboard": dashboard, "history": history})
        elif path == "/healthz":
            self._send(200, "ok\n", "text/plain; charset=utf-8")
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/refresh":
            self._send(404, {"ok": False, "error": "not found"})
            return
        # 读掉请求体，避免连接复用问题
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)

        global _last_refresh_start
        is_timer = (self.headers.get("X-Refresh-Source") == "timer"
                    and self.client_address[0] in ("127.0.0.1", "::1"))
        now = time.time()
        with _state_lock:
            wait = MIN_REFRESH_INTERVAL - (now - _last_refresh_start)
            if wait > 0 and not is_timer:
                self._send(429, {"ok": False, "error": "rate_limited",
                                 "retry_after_seconds": int(wait) + 1})
                return
        if not _refresh_lock.acquire(blocking=False):
            self._send(409, {"ok": False, "error": "refresh_in_progress"})
            return
        try:
            with _state_lock:
                _last_refresh_start = time.time()
            proc = subprocess.run(
                [sys.executable, os.path.join(BASE, "compute.py")],
                capture_output=True, text=True, timeout=600, cwd=BASE)
            dashboard = load_json(os.path.join(DATA, "dashboard_data.json"), {})
            if proc.returncode != 0:
                self._send(500, {"ok": False, "error": "compute_failed",
                                 "detail": (proc.stderr or proc.stdout)[-500:]})
                return
            self._send(200, {
                "ok": True,
                "composite_score": dashboard.get("composite_score"),
                "stage": dashboard.get("stage"),
                "generated_at": dashboard.get("generated_at"),
                "data_as_of": dashboard.get("data_as_of"),
                "warnings": dashboard.get("warnings", []),
                "stale_fields": dashboard.get("stale_fields", []),
            })
        except subprocess.TimeoutExpired:
            self._send(504, {"ok": False, "error": "compute_timeout"})
        finally:
            _refresh_lock.release()


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"buffett-timing listening on 127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
