"""GET 代理转发：真实本机样例后端端到端。"""
import json

from tests.conftest import publish, rule


class TestProxyForwarding:
    def test_get_proxied_to_matched_backend(self, live_client):
        publish(live_client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = live_client.get("/api/users")
        assert resp.status_code == 200
        body = resp.json()
        assert body["backend"] == "alpha"
        assert body["path"] == "/api/users"

    def test_query_string_preserved(self, live_client):
        publish(live_client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = live_client.get("/api/users?page=2&tag=a&tag=b")
        assert resp.json()["query"] == "page=2&tag=a&tag=b"

    def test_longest_prefix_routing(self, live_client):
        publish(
            live_client,
            "team-a",
            [rule("/api", "prefix", "alpha"), rule("/api/special", "prefix", "beta")],
        )
        assert live_client.get("/api/special/x").json()["backend"] == "beta"
        assert live_client.get("/api/other").json()["backend"] == "alpha"

    def test_exact_beats_prefix_same_path(self, live_client):
        publish(live_client, "team-a", [rule("/x", "exact", "alpha")])
        publish(live_client, "team-b", [rule("/x", "prefix", "beta")])
        assert live_client.get("/x").json()["backend"] == "alpha"
        assert live_client.get("/x/deeper").json()["backend"] == "beta"

    def test_root_path(self, live_client):
        publish(live_client, "team-a", [rule("/", "prefix", "alpha")])
        assert live_client.get("/").json()["path"] == "/"

    def test_no_route_returns_404(self, live_client):
        resp = live_client.get("/nowhere")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "no route"

    def test_non_get_methods_rejected(self, live_client):
        publish(live_client, "team-a", [rule("/", "prefix", "alpha")])
        assert live_client.post("/api", content="x").status_code == 405
        assert live_client.put("/api").status_code == 405
        assert live_client.delete("/api").status_code == 405

    def test_content_type_passed_through(self, live_client):
        publish(live_client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = live_client.get("/api/x")
        assert resp.headers["content-type"] == "application/json"

    def test_conflict_path_is_reproducible(self, live_client):
        """409 返回的路径：GET 它仍落在原团队后端（整批已退回）。"""
        publish(live_client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(live_client, "team-b", [rule("/api/v2", "prefix", "beta")])
        assert resp.status_code == 409
        for conflict in resp.json()["conflicts"]:
            got = live_client.get(conflict["path"])
            assert got.status_code == 200
            assert got.json()["backend"] == "alpha"  # 去向未变

    def test_coexistence_deeper_rule_keeps_its_subtree(self, live_client):
        """team-b 的更浅前缀不会抢走 team-a 更深前缀的子树。"""
        publish(live_client, "team-a", [rule("/api/v1", "prefix", "alpha")])
        resp = publish(live_client, "team-b", [rule("/api", "prefix", "beta")])
        assert resp.status_code == 200
        assert live_client.get("/api/v1/users").json()["backend"] == "alpha"
        assert live_client.get("/api/v2/users").json()["backend"] == "beta"

    def test_admin_api_not_shadowed_by_root_prefix(self, live_client):
        publish(live_client, "team-a", [rule("/", "prefix", "alpha")])
        assert live_client.get("/__admin__/healthz").json() == {"status": "ok"}
        rules = live_client.get("/__admin__/rules")
        assert rules.status_code == 200
