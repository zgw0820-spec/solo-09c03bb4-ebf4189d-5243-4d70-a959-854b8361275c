"""发布 API：整组替换、批次校验、跨团队冲突检测。"""
from tests.conftest import publish, rule


class TestPublishBasics:
    def test_publish_and_list(self, client):
        resp = publish(client, "team-a", [rule("/api/v1", "prefix", "alpha")])
        assert resp.status_code == 200
        assert resp.json() == {"status": "published", "team": "team-a", "rules": 1}
        listed = client.get("/__admin__/teams/team-a/rules").json()
        assert listed["rules"] == [
            {"team": "team-a", "path": "/api/v1", "match": "prefix", "backend": "alpha"}
        ]

    def test_replace_is_wholesale(self, client):
        publish(client, "team-a", [rule("/a", "exact", "alpha"), rule("/b", "exact", "alpha")])
        publish(client, "team-a", [rule("/c", "exact", "beta")])
        rules = client.get("/__admin__/teams/team-a/rules").json()["rules"]
        assert [r["path"] for r in rules] == ["/c"]

    def test_empty_rules_clears_team(self, client):
        publish(client, "team-a", [rule("/a", "exact", "alpha")])
        resp = publish(client, "team-a", [])
        assert resp.status_code == 200
        assert client.get("/__admin__/teams/team-a/rules").json()["rules"] == []

    def test_other_teams_untouched_by_replace(self, client):
        publish(client, "team-a", [rule("/a", "exact", "alpha")])
        publish(client, "team-b", [rule("/b", "exact", "beta")])
        publish(client, "team-a", [rule("/a2", "exact", "alpha")])
        all_rules = client.get("/__admin__/rules").json()["rules"]
        by_team = {}
        for r in all_rules:
            by_team.setdefault(r["team"], []).append(r["path"])
        assert by_team == {"team-a": ["/a2"], "team-b": ["/b"]}


class TestBatchValidation:
    def test_duplicate_in_batch_rejected(self, client):
        resp = publish(
            client,
            "team-a",
            [rule("/x", "exact", "alpha"), rule("/x", "exact", "beta")],
        )
        assert resp.status_code == 422
        assert "duplicate" in resp.json()["errors"][0]

    def test_same_path_different_match_types_allowed(self, client):
        resp = publish(
            client,
            "team-a",
            [rule("/x", "exact", "alpha"), rule("/x", "prefix", "alpha")],
        )
        assert resp.status_code == 200

    def test_unknown_backend_rejected(self, client):
        resp = publish(client, "team-a", [rule("/x", "exact", "no-such-backend")])
        assert resp.status_code == 422
        assert "unknown backend" in resp.json()["errors"][0]

    def test_bad_paths_rejected(self, client):
        for bad in ("no-slash", "/trailing/", "/double//slash", "/has space"):
            resp = publish(client, "team-a", [rule(bad, "exact", "alpha")])
            assert resp.status_code == 422, bad

    def test_reserved_admin_prefix_rejected(self, client):
        for bad in ("/__admin__", "/__admin__/rules"):
            resp = publish(client, "team-a", [rule(bad, "prefix", "alpha")])
            assert resp.status_code == 422, bad

    def test_bad_team_name_rejected(self, client):
        resp = publish(client, "bad!team", [rule("/x", "exact", "alpha")])
        assert resp.status_code == 422

    def test_failed_publish_leaves_table_unchanged(self, client):
        publish(client, "team-a", [rule("/a", "exact", "alpha")])
        publish(client, "team-a", [rule("/b", "exact", "ghost-backend")])
        rules = client.get("/__admin__/teams/team-a/rules").json()["rules"]
        assert [r["path"] for r in rules] == ["/a"]


class TestCrossTeamConflicts:
    def test_duplicate_match_path_across_teams(self, client):
        publish(client, "team-a", [rule("/x", "exact", "alpha")])
        resp = publish(client, "team-b", [rule("/x", "exact", "beta")])
        assert resp.status_code == 409
        c = resp.json()["conflicts"][0]
        assert c["path"] == "/x"
        assert c["before"]["team"] == "team-a"
        assert c["before"]["backend"] == "alpha"
        assert c["after"]["team"] == "team-b"
        assert c["after"]["backend"] == "beta"

    def test_exact_steals_point_from_other_teams_prefix(self, client):
        publish(client, "team-a", [rule("/pay", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/pay", "exact", "beta")])
        assert resp.status_code == 409
        c = resp.json()["conflicts"][0]
        assert c["path"] == "/pay"
        assert c["before"]["team"] == "team-a"
        assert c["after"]["team"] == "team-b"

    def test_prefix_under_other_teams_root_prefix_steals(self, client):
        publish(client, "team-a", [rule("/", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/api", "prefix", "beta")])
        assert resp.status_code == 409
        conflicts = resp.json()["conflicts"]
        # 点冲突（/api 本身）+ 区域冲突（/api 之下某条可复现路径）
        assert [c["path"] for c in conflicts][0] == "/api"
        assert conflicts[1]["path"].startswith("/api/")
        for c in conflicts:
            assert c["before"] == {
                "team": "team-a",
                "backend": "alpha",
                "rule_path": "/",
                "match": "prefix",
            }
            assert c["after"]["team"] == "team-b"

    def test_region_conflict_witness_path(self, client):
        # team-b 先占 /api 精确点，team-a 再占根前缀（更深规则不受影响，允许），
        # 之后 team-b 发布 /api 前缀：点 /api 是自己的，但下一层区域归 team-a。
        publish(client, "team-b", [rule("/api", "exact", "beta")])
        publish(client, "team-a", [rule("/", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/api", "prefix", "beta")])
        assert resp.status_code == 409
        conflicts = resp.json()["conflicts"]
        assert len(conflicts) == 1
        c = conflicts[0]
        assert c["path"].startswith("/api/")
        assert c["before"]["team"] == "team-a"
        assert c["after"] == {
            "team": "team-b",
            "backend": "beta",
            "rule_path": "/api",
            "match": "prefix",
        }

    def test_longer_prefix_under_other_team_steals(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/api/v2", "prefix", "beta")])
        assert resp.status_code == 409
        c = resp.json()["conflicts"][0]
        assert c["path"].startswith("/api/v2")
        assert c["before"]["team"] == "team-a"

    def test_exact_under_other_teams_prefix_steals(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/api/health", "exact", "beta")])
        assert resp.status_code == 409
        assert resp.json()["conflicts"][0]["path"] == "/api/health"

    def test_batch_rejected_atomically(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(
            client,
            "team-b",
            [rule("/shop", "prefix", "beta"), rule("/api", "prefix", "beta")],
        )
        assert resp.status_code == 409
        # 整批退回：/shop 也不生效
        assert client.get("/__admin__/teams/team-b/rules").json()["rules"] == []


class TestAllowedPublishes:
    def test_claim_unrouted_paths(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/shop", "prefix", "beta")])
        assert resp.status_code == 200

    def test_own_traffic_can_move_backends(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-a", [rule("/api", "prefix", "beta")])
        assert resp.status_code == 200

    def test_own_traffic_can_be_dropped(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        publish(client, "team-b", [rule("/", "prefix", "beta")])
        # team-a 撤掉自己的前缀，/api 回落到 team-b 的根前缀 —— 不冲突
        resp = publish(client, "team-a", [])
        assert resp.status_code == 200

    def test_prefix_coexists_with_other_teams_exact_same_path(self, client):
        publish(client, "team-a", [rule("/x", "exact", "alpha")])
        resp = publish(client, "team-b", [rule("/x", "prefix", "beta")])
        assert resp.status_code == 200  # /x 本身仍归 team-a 的精确规则

    def test_deeper_prefix_under_own_prefix(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(
            client,
            "team-a",
            [rule("/api", "prefix", "alpha"), rule("/api/v2", "prefix", "beta")],
        )
        assert resp.status_code == 200

    def test_republish_identical_rules(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        assert resp.status_code == 200

    def test_shallower_prefix_over_deeper_rule_allowed(self, client):
        # 最长匹配保护更深规则：/api/v1 子树仍归 team-a，team-b 只接管其余空档
        publish(client, "team-a", [rule("/api/v1", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/api", "prefix", "beta")])
        assert resp.status_code == 200

    def test_root_prefix_allowed_over_deeper_rules(self, client):
        publish(client, "team-a", [rule("/api", "prefix", "alpha")])
        resp = publish(client, "team-b", [rule("/", "prefix", "beta")])
        assert resp.status_code == 200
