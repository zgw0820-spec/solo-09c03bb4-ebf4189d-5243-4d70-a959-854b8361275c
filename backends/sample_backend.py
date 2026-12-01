#!/usr/bin/env python3
"""本地样例后端：GET 时回显自身名字、路径与查询串（仅用标准库）。

环境变量：BACKEND_NAME（默认 backend）、PORT（默认 9001）。
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def make_handler(name: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SampleBackend/1.0"

        def do_GET(self):
            parts = urlsplit(self.path)
            body = json.dumps(
                {
                    "backend": name,
                    "method": "GET",
                    "path": parts.path,
                    "query": parts.query,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # 静默访问日志
            pass

    return Handler


def main() -> None:
    name = os.environ.get("BACKEND_NAME", "backend")
    port = int(os.environ.get("PORT", "9001"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(name))
    print(f"backend {name!r} listening on :{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
