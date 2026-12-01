"""路由表：不可变快照 + 最长前缀（完整路径段）匹配，同长精确优先。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator

from .models import MatchType


@dataclass(frozen=True, slots=True)
class Rule:
    team: str
    path: str
    match: MatchType
    backend: str


def is_segment_prefix(prefix: str, path: str) -> bool:
    """prefix 是否按完整路径段匹配 path。

    /api 匹配 /api 与 /api/x，不匹配 /apiary；根前缀 / 匹配一切。
    """
    if prefix == "/":
        return path.startswith("/")
    return path == prefix or path.startswith(prefix + "/")


class RouteTable:
    """全团队规则的不可变快照。全局保证 (match, path) 唯一，因此解析无歧义。"""

    __slots__ = ("rules", "_by_key")

    def __init__(self, rules: Iterable[Rule]):
        rules = tuple(rules)
        by_key: dict[tuple[MatchType, str], Rule] = {}
        for r in rules:
            key = (r.match, r.path)
            if key in by_key:
                raise ValueError(f"duplicate rule: {r.match.value} {r.path}")
            by_key[key] = r
        self.rules = rules
        self._by_key = by_key

    def __iter__(self) -> Iterator[Rule]:
        return iter(self.rules)

    def without_team(self, team: str) -> "RouteTable":
        return RouteTable([r for r in self.rules if r.team != team])

    def rule_at(self, match: MatchType, path: str) -> Rule | None:
        return self._by_key.get((match, path))

    def resolve(self, path: str) -> Rule | None:
        """解析单个请求路径：最长匹配优先，同长精确优先于前缀。"""
        best: Rule | None = None
        best_key = (-1, -1)
        for r in self.rules:
            if r.match is MatchType.exact:
                hit = r.path == path
            else:
                hit = is_segment_prefix(r.path, path)
            if not hit:
                continue
            key = (len(r.path), 1 if r.match is MatchType.exact else 0)
            if key > best_key:
                best_key = key
                best = r
        return best

    def region_resolve(self, prefix_path: str) -> Rule | None:
        """子树区域的“默认归属”：忽略比 prefix_path 更深的规则后，
        比 prefix_path 更深一层的路径会命中的规则（只可能是前缀规则）。
        用于检测新增前缀规则是否会接管其他团队的子树。"""
        best: Rule | None = None
        for r in self.rules:
            if r.match is not MatchType.prefix:
                continue
            if not is_segment_prefix(r.path, prefix_path):
                continue
            if best is None or len(r.path) > len(best.path):
                best = r
        return best
