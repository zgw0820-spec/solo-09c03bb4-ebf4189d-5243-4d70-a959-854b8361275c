#!/usr/bin/env python3
"""本地样例后端：回显自身名字、路径与查询串，并暴露源站连接统计。

- **长连接**：使用 HTTP/1.1 + Content-Length，连接可被代理复用；
- **延迟回包**：查询参数 ``delay_ms``（毫秒）或环境变量 ``DEFAULT_DELAY_MS``
  让本次响应晚一点返回，便于制造“在途请求”；
- **源站视角统计**：``GET /_stats``（不计入下面的计数）返回
  ``connections_opened / connections_closed / active_connections / requests``，
  以及每条响应里的 ``conn_id``，用来观察源站连接何时建立、复用、关闭。

环境变量：BACKEND_NAME（默认 backend）、PORT（默认 9001）、
DEFAULT_DELAY_MS（默认 0）。
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def make_handler(name: str, default_delay_ms: int = 0):
    stats_lock = threading.Lock()
    stats = {
        "connections_opened": 0,
        "connections_closed": 0,
        "active_connections": 0,
        "requests": 0,
        "next_conn_id": 1,
    }

    class Handler(BaseHTTPRequestHandler):
        server_version = "SampleBackend/2.0"
        protocol_version = "HTTP/1.1"  # 允许 keep-alive

        def setup(self):
            super().setup()
            # 每个 Handler 实例对应一条连接；是否计入统计在首个数据请求时决定，
            # 这样查询 /_stats 自身不会污染连接生命周期计数。
            self._counted = False
            self._conn_id = None

        def _count_request(self) -> None:
            if self._counted:
                return
            self._counted = True
            with stats_lock:
                self._conn_id = stats["next_conn_id"]
                stats["next_conn_id"] += 1
                stats["connections_opened"] += 1
                stats["active_connections"] += 1

        def finish(self):
            if self._counted:
                with stats_lock:
                    stats["connections_closed"] += 1
                    stats["active_connections"] -= 1
            super().finish()

        def _send_json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path == "/_stats":
                with stats_lock:
                    payload = {
                        "backend": name,
                        "default_delay_ms": default_delay_ms,
                        **stats,
                    }
                self._send_json(payload)
                return

            query = parse_qs(parts.query, keep_blank_values=True)
            raw_delay = query.get("delay_ms", [None])[0]
            try:
                delay_ms = max(0, int(raw_delay)) if raw_delay is not None else default_delay_ms
            except ValueError:
                self._send_json({"error": "delay_ms must be an integer"}, status=400)
                return

            self._count_request()
            with stats_lock:
                stats["requests"] += 1
                conn_id = self._conn_id
            if delay_ms:
                time.sleep(delay_ms / 1000.0)

            body = json.dumps(
                {
                    "backend": name,
                    "method": "GET",
                    "path": parts.path,
                    "query": parts.query,
                    "delay_ms": delay_ms,
                    "conn_id": conn_id,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # 静默访问日志
            pass

    Handler.stats = stats
    Handler.stats_lock = stats_lock
    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True


def make_server(name: str, port: int, default_delay_ms: int = 0) -> _Server:
    return _Server(("0.0.0.0", port), make_handler(name, default_delay_ms))


def main() -> None:
    name = os.environ.get("BACKEND_NAME", "backend")
    port = int(os.environ.get("PORT", "9001"))
    default_delay_ms = int(os.environ.get("DEFAULT_DELAY_MS", "0"))
    server = make_server(name, port, default_delay_ms)
    print(
        f"backend {name!r} listening on :{port} (delay={default_delay_ms}ms)",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
