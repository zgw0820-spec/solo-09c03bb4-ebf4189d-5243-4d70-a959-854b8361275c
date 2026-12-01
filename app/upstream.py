"""按后端隔离的回源连接池：规则引用 + 在途请求驱动的代际回收。

一个后端对应一个 ``httpx.AsyncClient``（即一组 keep-alive 连接）。发布成功后，
管理器根据**整张新规则表**计算每个后端的规则引用：

- 仍被任何规则引用：池原样保留，发布不触碰连接，复用照常；
- 最后一条引用被撤下且没有在途 GET：立即 ``aclose()``，空闲连接当场释放；
- 最后一条引用被撤下但还有在途 GET：旧池进入 ``retiring``，等在途请求全部
  成功/报错收尾后回收；在途请求用的仍是旧池，按原去向继续；
- 撤下后又重新发布指向该后端的规则：立刻建立**新一代**池，新 GET 直接使用
  新池，不必等旧请求收尾；旧请求收尾只关闭旧池，不会碰到新池的连接。

发布被拒时不会调用 :meth:`apply_rules`，因此连接状态完全不变。
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from typing import Callable, Mapping

import httpx

from .routing import RouteTable


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _default_client_factory(backend: str) -> httpx.AsyncClient:
    # 每个后端独立池：连接只在本后端内部复用，回收时不会波及其他后端。
    return httpx.AsyncClient(timeout=10.0, follow_redirects=False)


class BackendPool:
    """某个后端在某一代上的连接池。代际隔离保证旧请求收尾不影响新请求。"""

    __slots__ = ("backend", "generation", "client", "inflight", "state")

    def __init__(self, backend: str, generation: int, client: httpx.AsyncClient):
        self.backend = backend
        self.generation = generation
        self.client = client
        self.inflight = 0
        self.state = "active"  # active -> retiring -> closed

    @property
    def closed(self) -> bool:
        return self.state == "closed"

    def describe(self) -> dict:
        return {
            "backend": self.backend,
            "generation": self.generation,
            "state": self.state,
            "inflight": self.inflight,
        }


class BackendPoolManager:
    """规则表 -> 后端连接池生命周期。所有状态变更在事件循环内同步完成。"""

    def __init__(
        self,
        backends: Mapping[str, str],
        client_factory: Callable[[str], httpx.AsyncClient] | None = None,
        event_log_size: int = 256,
    ) -> None:
        self._backends = dict(backends)
        self._client_factory = client_factory or _default_client_factory
        self._active: dict[str, BackendPool] = {}
        self._retiring: set[BackendPool] = set()
        self._referenced: set[str] = set()
        self._generation = 0
        self._events: deque[dict] = deque(maxlen=event_log_size)
        self._shut_down = False

    # ---------------- 请求路径 ----------------

    def acquire(self, backend: str) -> BackendPool:
        """请求选定后端后立刻调用（与解析同处一个同步段，发布无法插入）。

        返回的池在请求期间保持打开；调用方必须在 finally 中 ``release``。
        """
        pool = self._active.get(backend)
        if pool is None:
            # 正常情况下 apply_rules 已为被引用的后端建好池；这里的兜底
            # 不会发生在“撤下最后一条规则”之后，因为解析和 acquire 同步完成。
            pool = self._new_pool(backend)
            self._active[backend] = pool
            self._log("open", pool)
        pool.inflight += 1
        return pool

    async def release(self, pool: BackendPool) -> None:
        """成功或报错后统一调用；最后一笔在途请求结束才回收旧代。"""
        if pool.inflight > 0:
            pool.inflight -= 1
        if pool.state == "retiring" and pool.inflight == 0:
            await self._close(pool)

    # ---------------- 发布路径 ----------------

    async def apply_rules(self, table: RouteTable) -> None:
        """按新规则表处理池生命周期。仅成功发布后调用。"""
        if self._shut_down:
            return
        referenced = {rule.backend for rule in table}
        unknown = referenced.difference(self._backends)
        if unknown:
            raise ValueError(f"rules reference unknown backend(s): {sorted(unknown)}")

        # 先同步更新引用集合与池状态，再 await 真正关闭，避免与请求路径交错。
        self._referenced = referenced
        to_close: list[BackendPool] = []
        for name, pool in list(self._active.items()):
            if name in referenced:
                continue
            del self._active[name]
            pool.state = "retiring"
            self._retiring.add(pool)
            self._log("retire", pool)
            if pool.inflight == 0:
                to_close.append(pool)

        # 被引用但当前没有池：首次发布，或旧代仍在收尾时的重新接流。
        # 新代独立建池，因此新 GET 不需要等旧代在途请求。
        for name in sorted(referenced):
            if name not in self._active:
                pool = self._new_pool(name)
                self._active[name] = pool
                self._log("open", pool)

        for pool in to_close:
            await self._close(pool)

    # ---------------- 运维/演示 ----------------

    def snapshot(self) -> dict:
        """当前池状态与生命周期事件，供管理 API/演示查看。"""
        per_backend = {}
        retiring = sorted(self._retiring, key=lambda p: (p.backend, p.generation))
        for name in sorted(self._backends):
            per_backend[name] = {
                "referenced": name in self._referenced,
                "active": (
                    self._active[name].describe() if name in self._active else None
                ),
                "retiring": [
                    pool.describe() for pool in retiring if pool.backend == name
                ],
            }
        return {
            "referenced": sorted(self._referenced),
            "backends": per_backend,
            "events": list(self._events),
        }

    async def aclose(self) -> None:
        """应用关闭：回收所有活动池与仍在收尾的旧代。"""
        self._shut_down = True
        pools = [*self._active.values(), *self._retiring]
        self._active.clear()
        for pool in pools:
            await self._close(pool)

    # ---------------- 内部 ----------------

    def _new_pool(self, backend: str) -> BackendPool:
        self._generation += 1
        return BackendPool(backend, self._generation, self._client_factory(backend))

    async def _close(self, pool: BackendPool) -> None:
        if pool.closed:
            self._retiring.discard(pool)
            return
        pool.state = "closed"
        self._retiring.discard(pool)
        try:
            await pool.client.aclose()
        except Exception:  # 关闭失败不应影响请求收尾/发布成功
            pass
        finally:
            self._log("close", pool)

    def _log(self, event: str, pool: BackendPool) -> None:
        self._events.append(
            {
                "at": _utcnow(),
                "event": event,
                "backend": pool.backend,
                "generation": pool.generation,
                "inflight": pool.inflight,
                "referenced": pool.backend in self._referenced,
            }
        )
