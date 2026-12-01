import json
import os
import threading
from http.server import ThreadingHTTPServer

import pytest

# app.main 在模块级创建 app，需要 BACKENDS；测试导入前先注入。
os.environ.setdefault(
    "BACKENDS",
    json.dumps(
        {
            "alpha": "http://alpha.invalid:9001",
            "beta": "http://beta.invalid:9002",
            "gamma": "http://gamma.invalid:9003",
        }
    ),
)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from backends.sample_backend import make_handler  # noqa: E402

BACKENDS = {
    "alpha": "http://alpha.invalid:9001",
    "beta": "http://beta.invalid:9002",
    "gamma": "http://gamma.invalid:9003",
}


@pytest.fixture()
def client():
    """仅管理 API 的客户端（后端地址不可达，不经过代理转发）。"""
    app = create_app(backends=dict(BACKENDS))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def live_client():
    """后端替换成本机真实样例后端（线程内 http.server）的客户端。"""
    servers = []
    backends = {}
    for name in ("alpha", "beta", "gamma"):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(name))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        backends[name] = f"http://127.0.0.1:{httpd.server_address[1]}"
    app = create_app(backends=backends)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        for httpd in servers:
            httpd.shutdown()
            httpd.server_close()


def publish(client, team, rules):
    return client.put(f"/__admin__/teams/{team}/rules", json={"rules": rules})


def rule(path, match, backend):
    return {"path": path, "match": match, "backend": backend}
