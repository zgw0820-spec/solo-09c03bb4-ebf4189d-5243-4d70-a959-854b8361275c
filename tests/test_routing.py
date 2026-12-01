"""路由表匹配语义单元测试。"""
import pytest

from app.models import MatchType
from app.routing import RouteTable, Rule, is_segment_prefix

EXACT = MatchType.exact
PREFIX = MatchType.prefix


def R(team, path, match, backend="b"):
    return Rule(team=team, path=path, match=match, backend=backend)


class TestSegmentPrefix:
    @pytest.mark.parametrize(
        "prefix,path,expected",
        [
            ("/api", "/api", True),
            ("/api", "/api/users", True),
            ("/api", "/apiary", False),  # 必须按完整路径段
            ("/api", "/api/v1/users", True),
            ("/api", "/ap", False),
            ("/", "/anything", True),  # 根前缀匹配一切
            ("/", "/", True),
            ("/a/b", "/a/b", True),
            ("/a/b", "/a/b/c", True),
            ("/a/b", "/a/bc", False),
        ],
    )
    def test_segment_boundary(self, prefix, path, expected):
        assert is_segment_prefix(prefix, path) is expected


class TestResolve:
    def test_exact_match(self):
        t = RouteTable([R("a", "/health", EXACT)])
        assert t.resolve("/health").team == "a"
        assert t.resolve("/health/") is None
        assert t.resolve("/health/x") is None

    def test_prefix_match(self):
        t = RouteTable([R("a", "/api", PREFIX)])
        assert t.resolve("/api").team == "a"
        assert t.resolve("/api/users").team == "a"
        assert t.resolve("/apiary") is None

    def test_longest_prefix_wins(self):
        t = RouteTable(
            [R("a", "/api", PREFIX), R("b", "/api/v1", PREFIX, backend="b2")]
        )
        assert t.resolve("/api/v1/users").team == "b"
        assert t.resolve("/api/v2/users").team == "a"

    def test_exact_beats_prefix_on_tie(self):
        t = RouteTable([R("a", "/x", PREFIX), R("b", "/x", EXACT, backend="b2")])
        assert t.resolve("/x").team == "b"  # 同长精确优先
        assert t.resolve("/x/y").team == "a"  # 更深路径仍归前缀

    def test_exact_beats_shorter_prefix(self):
        t = RouteTable([R("a", "/", PREFIX), R("b", "/x", EXACT, backend="b2")])
        assert t.resolve("/x").team == "b"
        assert t.resolve("/other").team == "a"

    def test_root_prefix_catches_all(self):
        t = RouteTable([R("a", "/", PREFIX)])
        assert t.resolve("/").team == "a"
        assert t.resolve("/deep/path").team == "a"

    def test_no_match(self):
        t = RouteTable([R("a", "/api", PREFIX)])
        assert t.resolve("/other") is None

    def test_duplicate_match_path_rejected(self):
        with pytest.raises(ValueError):
            RouteTable([R("a", "/x", EXACT), R("b", "/x", EXACT)])
        # 同路径不同类型允许共存
        RouteTable([R("a", "/x", EXACT), R("a", "/x", PREFIX)])


class TestRegionResolve:
    def test_region_owner_is_longest_prefix_ancestor(self):
        t = RouteTable(
            [R("a", "/", PREFIX), R("b", "/api", PREFIX, backend="b2")]
        )
        assert t.region_resolve("/api/v1").team == "b"
        assert t.region_resolve("/other").team == "a"

    def test_region_ignores_exact_rules(self):
        t = RouteTable([R("a", "/api", EXACT)])
        assert t.region_resolve("/api") is None

    def test_region_ignores_deeper_rules(self):
        t = RouteTable(
            [R("a", "/api", PREFIX), R("b", "/api/v1", PREFIX, backend="b2")]
        )
        # /api 下一层的默认归属仍是 a（/api/v1 只影响它自己的子树）
        assert t.region_resolve("/api").team == "a"
