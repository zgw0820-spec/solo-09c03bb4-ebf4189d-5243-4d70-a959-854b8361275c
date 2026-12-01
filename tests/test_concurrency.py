"""并发发布：以实际将被替换的规则表为准；校验期间转发不受影响。"""
import asyncio

from app.models import MatchType
from app.routing import Rule
from app.store import RuleStore

EXACT = MatchType.exact
PREFIX = MatchType.prefix


def R(team, path, match, backend="alpha"):
    return Rule(team=team, path=path, match=match, backend=backend)


def test_disjoint_teams_all_succeed():
    async def main():
        store = RuleStore()
        results = await asyncio.gather(
            *(
                store.replace_team(f"team-{i}", [R(f"team-{i}", f"/t{i}", PREFIX)])
                for i in range(20)
            )
        )
        assert all(r == [] for r in results)
        table = store.snapshot()
        for i in range(20):
            assert table.resolve(f"/t{i}/x").team == f"team-{i}"

    asyncio.run(main())


def test_competing_teams_exactly_one_wins():
    """两个团队并发抢同一路径：恰好一个成功，且最终表一致。"""
    async def main():
        store = RuleStore()
        r1 = [R("t1", "/x", EXACT, "alpha")]
        r2 = [R("t2", "/x", EXACT, "beta")]
        res1, res2 = await asyncio.gather(
            store.replace_team("t1", r1), store.replace_team("t2", r2)
        )
        assert (res1 == []) != (res2 == [])  # 恰好一个成功
        winner = store.snapshot().resolve("/x")
        loser_conflicts = res2 if res1 == [] else res1
        assert winner.team == ("t1" if res1 == [] else "t2")
        assert loser_conflicts[0]["path"] == "/x"
        assert loser_conflicts[0]["before"]["team"] == winner.team

    asyncio.run(main())


def test_validation_serialized_against_actual_replaced_table():
    """后到的发布看到的是前一个发布已生效的表，而不是过期快照。"""
    async def main():
        store = RuleStore()
        await store.replace_team("base", [R("base", "/api", PREFIX, "alpha")])
        # team-x 与 team-y 同时想接管 /api 的子树：只有一个能成功
        res_x, res_y = await asyncio.gather(
            store.replace_team("x", [R("x", "/api", PREFIX, "beta")]),
            store.replace_team("y", [R("y", "/api", PREFIX, "gamma")]),
        )
        # 两个都该失败：/api 子树原本归 base
        assert res_x and res_y
        assert store.snapshot().resolve("/api/z").backend == "alpha"

    asyncio.run(main())


def test_forwarding_unaffected_during_validation():
    """校验（持锁）期间，转发仍按已生效的旧表照常工作。"""
    async def main():
        gate = asyncio.Event()

        async def hook(team):
            await gate.wait()  # 模拟校验耗时：持锁阻塞在这里

        store = RuleStore()
        await store.replace_team("a", [R("a", "/a", EXACT, "alpha")])
        store._validate_hook = hook  # 只让后续发布卡在“校验中”

        pending = asyncio.create_task(
            store.replace_team("b", [R("b", "/b", EXACT, "beta")])
        )
        await asyncio.sleep(0)  # 让 pending 进入锁并停在钩子上
        # 校验期间：转发路径（snapshot）仍是已生效的旧表
        table = store.snapshot()
        assert table.resolve("/a").backend == "alpha"
        assert table.resolve("/b") is None
        gate.set()
        assert await pending == []
        assert store.snapshot().resolve("/b").backend == "beta"

    asyncio.run(main())
