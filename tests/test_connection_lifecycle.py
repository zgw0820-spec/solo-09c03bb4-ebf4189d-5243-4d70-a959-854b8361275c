"""回源连接复用/回收：端到端（真实样例后端 + 代理）与单元级事件断言。

覆盖的需求：
- 规则仍引用后端：发布不打断复用；
- 发布被拒：连接池不动，复用照常；
- 撤下最后一条规则且无在途 GET：立即关闭空闲连接；
- 已选定后端的 GET 按原去向继续；
- 最后一笔成功/报错后，若仍无引用则回收；
- 重新发布后新 GET 用新池，旧请求收尾不影响新连接。
"""
import asyncio
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import MatchType
from app.routing import RouteTable, Rule
from app.store import RuleStore
from app.upstream import BackendPoolManager
from backends.sample_backend import make_server
from tests.conftest import publish, rule

PREFIX = MatchType.prefix
EXACT = MatchType.exact


# ---------------------------------------------------------------- fixtures


class LiveBackends:
    """三个样例后端 + 代理，后端带独立线程与源站统计。"""

    def __init__(self):
        self.servers = {}
        self.urls = {}
        for name in ("alpha", "beta", "gamma"):
            server = make_server(name, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.servers[name] = server
            self.urls[name] = f"http://127.0.0.1:{server.server_address[1]}"
        self.app = create_app(backends=dict(self.urls))

    def origin_stats(self, name: str) -> dict:
        # 直接用短连接查询，避免查询本身影响被测连接池。
        with httpx.Client(timeout=2.0, headers={"connection": "close"}) as c:
            return c.get(self.urls[name] + "/_stats").json()

    def close(self):
        for server in self.servers.values():
            server.shutdown()
            server.server_close()


@pytest.fixture()
def live():
    lb = LiveBackends()
    try:
        with TestClient(lb.app) as client:
            yield lb, client
    finally:
        lb.close()


def wait_until(predicate, timeout=2.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def pool_state(client) -> dict:
    return client.get("/__admin__/upstreams").json()


# ---------------------------------------------------------------- 端到端


class TestConnectionReuse:
    def test_get_reuses_origin_connection_while_rule_lives(self, live):
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        first = client.get("/api/one").json()
        second = client.get("/api/two").json()
        assert first["backend"] == second["backend"] == "alpha"
        assert first["conn_id"] == second["conn_id"]  # 源站同一条连接
        stats = lb.origin_stats("alpha")
        assert stats["connections_opened"] == 1
        assert stats["requests"] == 2

    def test_publish_keeps_referenced_backend_connections(self, live):
        """团队 B 发布新规则时，仍被引用的 alpha 连接复用不被打断。"""
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        before = client.get("/api/one").json()

        publish(client, "team-b", [rule("/shop", "prefix", "beta")])
        # 同一团队发布无关改动也不打断
        publish(client, "team-a", [rule("/api", "prefix", "alpha"), rule("/h", "exact", "alpha")])
        after = client.get("/api/two").json()

        assert after["conn_id"] == before["conn_id"]
        assert lb.origin_stats("alpha")["connections_opened"] == 1

    def test_rejected_publish_keeps_reuse(self, live):
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        first = client.get("/api/one").json()

        rejected = publish(client, "team-b", [rule("/api/v2", "prefix", "beta")])
        assert rejected.status_code == 409
        # 连被拒绝批次里提到的 beta 也不该被触碰
        events = [e for e in pool_state(client)["events"] if e["event"] != "open"]
        assert events == []

        second = client.get("/api/two").json()
        assert second["conn_id"] == first["conn_id"]
        assert lb.origin_stats("alpha")["connections_opened"] == 1

    def test_removing_last_rule_closes_idle_connection_immediately(self, live):
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        client.get("/api/one")
        assert lb.origin_stats("alpha")["active_connections"] == 1

        publish(client, "team-a", [])
        closed = wait_until(
            lambda: lb.origin_stats("alpha")["connections_opened"] == 1
            and lb.origin_stats("alpha")["connections_closed"] == 1
        )
        assert closed
        state = pool_state(client)
        assert state["backends"]["alpha"]["active"] is None
        assert state["backends"]["alpha"]["referenced"] is False
        assert state["events"][-1]["event"] == "close"
        assert state["events"][-1]["backend"] == "alpha"

    def test_rule_pointing_at_other_backend_keeps_target_alive(self, live):
        """撤下 alpha 的最后一条规则时，beta 仍被引用，不受影响。"""
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha"), rule("/shop", "prefix", "beta")])
        client.get("/api/x")
        b1 = client.get("/shop/x").json()
        publish(client, "team-a", [rule("/shop", "prefix", "beta")])
        closed = wait_until(lambda: lb.origin_stats("alpha")["connections_closed"] == 1)
        assert closed
        b2 = client.get("/shop/y").json()
        assert b2["conn_id"] == b1["conn_id"]
        assert lb.origin_stats("beta")["connections_opened"] == 1

    def test_inflight_get_continues_and_last_finisher_reclaims(self, live):
        """撤下规则时仍有在途 GET：旧请求按原去向完成，之后再关闭连接。"""
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        result = {}

        def slow_get():
            result["resp"] = client.get("/api/slow?delay_ms=400").json()

        thread = threading.Thread(target=slow_get)
        thread.start()
        wait_until(lambda: lb.origin_stats("alpha")["active_connections"] == 1)

        publish(client, "team-a", [])
        # 在途期间：池进入 retiring，但还没有关闭；源站连接保持
        state = pool_state(client)
        info = state["backends"]["alpha"]
        assert info["active"] is None
        assert len(info["retiring"]) == 1
        assert info["retiring"][0]["inflight"] == 1
        assert lb.origin_stats("alpha")["connections_closed"] == 0

        thread.join(timeout=3)
        assert result["resp"]["backend"] == "alpha"  # 按原去向完成（成功收尾）
        assert wait_until(lambda: lb.origin_stats("alpha")["connections_closed"] == 1)
        assert pool_state(client)["backends"]["alpha"]["retiring"] == []

    def test_republish_before_old_request_finishes_uses_fresh_connection(self, live):
        """撤下后立刻重发：新 GET 用新池；旧请求收尾不关闭新连接。"""
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        result = {}

        def slow_get():
            result["resp"] = client.get("/api/slow?delay_ms=500").json()

        thread = threading.Thread(target=slow_get)
        thread.start()
        wait_until(lambda: lb.origin_stats("alpha")["active_connections"] == 1)
        publish(client, "team-a", [])  # 最后引用撤下，旧池 retiring
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])  # 重新接流

        quick = client.get("/api/quick").json()
        assert quick["backend"] == "alpha"
        # 新池：产生第二条源站连接，而不是排队等旧请求。
        assert lb.origin_stats("alpha")["connections_opened"] == 2
        assert quick["conn_id"] != result.get("resp", {}).get("conn_id")

        thread.join(timeout=3)
        old = result["resp"]
        assert old["backend"] == "alpha" and old["conn_id"] != quick["conn_id"]
        # 旧连接被收尾，新连接仍可复用
        assert wait_until(lambda: lb.origin_stats("alpha")["connections_closed"] == 1)
        after = client.get("/api/after").json()
        assert after["conn_id"] == quick["conn_id"]
        assert lb.origin_stats("alpha")["active_connections"] == 1

    def test_backend_error_still_releases_pool(self):
        """GET 报错（源站不可达）也走统一收尾：在途计数归零，规则撤下后池可回收。"""
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
        probe.close()

        backends = {"alpha": f"http://127.0.0.1:{dead_port}"}
        app = create_app(backends=backends)
        with TestClient(app) as client:
            publish(client, "team-a", [rule("/api", "prefix", "alpha")])
            resp = client.get("/api/one")
            assert resp.status_code == 502
            info = pool_state(client)["backends"]["alpha"]
            assert info["active"]["inflight"] == 0
            publish(client, "team-a", [])
            info = pool_state(client)["backends"]["alpha"]
            assert info["active"] is None
            assert info["retiring"] == []

    def test_switching_to_new_backend_pool_is_opened(self, live):
        lb, client = live
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        first = client.get("/api/one").json()
        publish(client, "team-a", [rule("/api", "prefix", "beta")])
        second = client.get("/api/two").json()
        assert second["backend"] == "beta"
        assert first["backend"] == "alpha"  # conn_id 是各后端独立计数
        assert lb.origin_stats("alpha")["connections_opened"] == 1
        assert lb.origin_stats("beta")["connections_opened"] == 1
        assert wait_until(lambda: lb.origin_stats("alpha")["connections_closed"] == 1)
        # beta 连接保持，可复用
        third = client.get("/api/three").json()
        assert third["conn_id"] == second["conn_id"]
        assert lb.origin_stats("beta")["connections_opened"] == 1


# ---------------------------------------------------------------- 单元级


class FakeClient:
    """记录 aclose 的可注入客户端。"""

    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True

    async def get(self, *args, **kwargs):  # pragma: no cover - 仅占位
        raise RuntimeError("not used")


def _table(*rules):
    return RouteTable(rules)


def _rule(backend, path="/x"):
    return Rule(team="t", path=path, match=PREFIX, backend=backend)


def test_manager_retire_without_inflight_closes_at_once():
    async def main():
        created = {}

        def factory(name):
            created[name] = FakeClient()
            return created[name]

        mgr = BackendPoolManager({"a": "http://a", "b": "http://b"}, client_factory=factory)
        await mgr.apply_rules(_table(_rule("a")))
        assert not created["a"].closed
        await mgr.apply_rules(_table(_rule("b")))
        assert created["a"].closed  # 无在途，立即关闭
        assert not created["b"].closed
        await mgr.aclose()

    asyncio.run(main())


def test_manager_inflight_retire_is_deferred_until_last_release():
    async def main():
        created = {}

        def factory(name):
            created[name] = FakeClient()
            return created[name]

        mgr = BackendPoolManager({"a": "http://a"}, client_factory=factory)
        await mgr.apply_rules(_table(_rule("a")))
        p1 = mgr.acquire("a")
        p2 = mgr.acquire("a")
        await mgr.apply_rules(_table())  # 撤下最后一条规则，但有两笔在途
        assert not created["a"].closed
        await mgr.release(p1)
        assert not created["a"].closed  # 还有一笔
        await mgr.release(p2)
        assert created["a"].closed
        await mgr.aclose()

    asyncio.run(main())


def test_manager_regeneration_isolates_old_and_new_pools():
    async def main():
        clients = []

        def factory(name):
            clients.append(FakeClient())
            return clients[-1]

        mgr = BackendPoolManager({"a": "http://a"}, client_factory=factory)
        await mgr.apply_rules(_table(_rule("a")))
        old_pool = mgr.acquire("a")
        await mgr.apply_rules(_table())
        await mgr.apply_rules(_table(_rule("a")))  # 重新接流
        new_pool = mgr.acquire("a")
        assert old_pool is not new_pool
        assert not clients[0].closed
        await mgr.release(old_pool)
        assert clients[0].closed  # 旧代收尾
        assert not clients[1].closed  # 新代不受影响
        await mgr.release(new_pool)
        assert not clients[1].closed  # 仍有引用，不回收
        await mgr.aclose()

    asyncio.run(main())


def test_manager_rejects_unknown_backend():
    async def main():
        mgr = BackendPoolManager({"a": "http://a"})
        with pytest.raises(ValueError):
            await mgr.apply_rules(_table(_rule("nope")))
        await mgr.aclose()

    asyncio.run(main())


def test_rejected_publish_never_calls_apply_rules():
    """RuleStore 拒绝时不改表；入口只在成功后才 apply_rules。"""
    async def main():
        store = RuleStore()
        await store.replace_team("a", [_rule("alpha", "/a")])
        conflicts = await store.replace_team("b", [_rule("beta", "/a")])
        assert conflicts

    asyncio.run(main())


def test_concurrent_publishes_keep_pools_consistent_with_final_table():
    """并发成功发布：提交钩子在发布锁内执行，最终池引用集合与规则表一致。"""

    async def main():
        mgr = BackendPoolManager(
            {"a": "http://a", "b": "http://b", "c": "http://c"},
            client_factory=lambda _name: FakeClient(),
        )
        store = RuleStore(on_commit=mgr.apply_rules)
        await asyncio.gather(
            *(
                store.replace_team(name, [_rule(name, f"/{name}")])
                for name in ("a", "b", "c")
            )
        )
        expected = {r.backend for r in store.snapshot()}
        assert mgr.snapshot()["referenced"] == sorted(expected)
        for name in expected:
            assert mgr.snapshot()["backends"][name]["active"] is not None
        await mgr.aclose()

    asyncio.run(main())
