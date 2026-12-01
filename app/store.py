"""规则存储：原子整组替换 + 跨团队冲突检测。

并发模型：
- 转发路径只读 snapshot()，从不开锁 —— 校验期间按已生效规则照常转发。
- 发布（校验 + 替换）在同一把 asyncio.Lock 内串行完成，因此每次校验
  针对的就是“实际将被替换的那张规则表”，不存在校验与替换之间的竞态。
"""
from __future__ import annotations

import asyncio
import secrets
from typing import Awaitable, Callable, Iterable

from .models import MatchType
from .routing import RouteTable, Rule


def _endpoint(rule: Rule | None) -> dict | None:
    if rule is None:
        return None
    return {
        "team": rule.team,
        "backend": rule.backend,
        "rule_path": rule.path,
        "match": rule.match.value,
    }


def find_conflicts(
    old: RouteTable, new: RouteTable, team: str, added: Iterable[Rule]
) -> list[dict]:
    """找出新增规则会把“其他团队原先接到的路径”改投的所有情形。

    对每条新增规则做两类检查（删除本团队旧规则只会影响本团队流量，无需检查）：
    1. 点检查：规则路径本身在新旧表中的归属是否易主；
    2. 区域检查（仅前缀规则）：该前缀下一层子树的默认归属是否易主。
    返回的每条冲突都带一个可复现的具体请求路径和前后去向。
    """
    conflicts: list[dict] = []
    seen_paths: set[str] = set()

    def add(path: str, before: Rule | None, after: Rule | None) -> None:
        if path in seen_paths:
            return
        seen_paths.add(path)
        conflicts.append(
            {"path": path, "before": _endpoint(before), "after": _endpoint(after)}
        )

    for rule in added:
        # 0. 跨团队同 (match, path)：全局唯一性，直接冲突。
        existing = old.rule_at(rule.match, rule.path)
        if existing is not None and existing.team != team:
            add(rule.path, existing, rule)
            continue
        # 1. 点检查
        before = old.resolve(rule.path)
        after = new.resolve(rule.path)
        if before is not None and before.team != team and before != after:
            add(rule.path, before, after)
        # 2. 区域检查
        if rule.match is MatchType.prefix:
            before_r = old.region_resolve(rule.path)
            after_r = new.region_resolve(rule.path)
            if before_r is not None and before_r.team != team and before_r != after_r:
                add(_find_witness(old, new, team, rule.path), before_r, after_r)
    return conflicts


def _find_witness(
    old: RouteTable, new: RouteTable, team: str, prefix_path: str, attempts: int = 8
) -> str:
    """为区域冲突生成一个可复现的具体请求路径（新旧表解析结果确实不同）。"""
    for _ in range(attempts):
        candidate = f"{prefix_path}/~probe-{secrets.token_hex(4)}"
        before = old.resolve(candidate)
        after = new.resolve(candidate)
        if before is not None and before.team != team and before != after:
            return candidate
    # 理论兜底：区域归属已变，足够长的随机段不会撞上任何已配置规则。
    return f"{prefix_path}/~probe-{'0' * 32}"


class RuleStore:
    """当前生效的规则表（写时复制，整体换快照）。"""

    def __init__(
        self,
        validate_hook: Callable[[str], Awaitable[None]] | None = None,
        on_commit: Callable[[RouteTable], Awaitable[None]] | None = None,
    ) -> None:
        self._table = RouteTable(())
        self._lock = asyncio.Lock()
        # 测试钩子：在持锁校验前调用，用于验证“校验期间转发不受影响”。
        self._validate_hook = validate_hook
        # 提交钩子：在持锁替换成功后调用（如按新表调整连接池），保证池状态
        # 与规则表的提交顺序一致，并发成功发布不会让池落后于表。
        self._on_commit = on_commit

    def snapshot(self) -> RouteTable:
        return self._table

    async def replace_team(self, team: str, rules: list[Rule]) -> list[dict]:
        """校验并原子替换一个团队的整组规则；返回冲突列表（空 = 成功）。"""
        async with self._lock:
            if self._validate_hook is not None:
                await self._validate_hook(team)
            current = self._table
            # 先查跨团队同 (match, path)，否则构造新表时会因唯一性约束抛错。
            dup_conflicts: list[dict] = []
            for rule in rules:
                existing = current.rule_at(rule.match, rule.path)
                if existing is not None and existing.team != team:
                    dup_conflicts.append(
                        {
                            "path": rule.path,
                            "before": _endpoint(existing),
                            "after": _endpoint(rule),
                        }
                    )
            if dup_conflicts:
                return dup_conflicts
            base = current.without_team(team)
            new_table = RouteTable([*base.rules, *rules])
            conflicts = find_conflicts(current, new_table, team, rules)
            if conflicts:
                return conflicts
            self._table = new_table
            if self._on_commit is not None:
                # 仍在发布锁内：池状态变更与表替换顺序一致。
                await self._on_commit(new_table)
            return []
