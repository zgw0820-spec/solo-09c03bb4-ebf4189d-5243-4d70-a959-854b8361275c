"""FastAPI 应用：单域名 GET 代理 + 团队规则发布 API。

路由顺序：管理 API（/__admin__/...）注册在前，GET 兜底代理注册在后。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .models import PublishRequest, validate_team
from .routing import Rule
from .store import RuleStore
from .upstream import BackendPoolManager

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# 响应体经 httpx 解码后，这两个头不再适用，由本服务按实际内容重设。
_SKIP_RESPONSE_HEADERS = _HOP_BY_HOP | {"content-length", "content-encoding"}
_SKIP_REQUEST_HEADERS = _HOP_BY_HOP | {"host", "content-length"}


def load_backends() -> dict[str, str]:
    """从环境变量 BACKENDS（JSON: {名字: 基础URL}）加载预置后端。"""
    raw = os.environ.get("BACKENDS", "{}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"BACKENDS is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise RuntimeError("BACKENDS must be a non-empty JSON object of name -> base URL")
    return {str(name): str(url).rstrip("/") for name, url in data.items()}


def _rule_dict(rule: Rule) -> dict:
    return {
        "team": rule.team,
        "path": rule.path,
        "match": rule.match.value,
        "backend": rule.backend,
    }


def create_app(
    backends: dict[str, str] | None = None,
    client_factory=None,
) -> FastAPI:
    backend_map = backends if backends is not None else load_backends()
    pools = BackendPoolManager(backend_map, client_factory=client_factory)
    # 成功发布后在同一把发布锁内调整连接池，保证池状态不会落后于规则表。
    store = RuleStore(on_commit=pools.apply_rules)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await pools.aclose()

    app = FastAPI(title="shared-domain GET proxy", lifespan=lifespan)
    app.state.store = store
    app.state.backends = backend_map
    app.state.pools = pools

    # ---------------- 管理 API ----------------

    @app.get("/__admin__/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/__admin__/rules")
    async def list_rules() -> dict:
        table = store.snapshot()
        rules = sorted(table.rules, key=lambda r: (r.team, r.path, r.match.value))
        return {"rules": [_rule_dict(r) for r in rules]}

    @app.get("/__admin__/teams/{team}/rules")
    async def list_team_rules(team: str) -> dict:
        table = store.snapshot()
        rules = [r for r in table.rules if r.team == team]
        rules.sort(key=lambda r: (r.path, r.match.value))
        return {"team": team, "rules": [_rule_dict(r) for r in rules]}

    @app.get("/__admin__/upstreams")
    async def list_upstreams() -> dict:
        """代理侧每个后端的连接池状态与生命周期事件（不含源站内部统计）。"""
        return pools.snapshot()

    @app.get("/__admin__/backends")
    async def list_backends() -> dict:
        """代理侧池状态 + 各样例后端自己统计的源站连接生命周期。"""
        origin: dict[str, object] = {}
        for name, base in backend_map.items():
            try:
                async with httpx.AsyncClient(timeout=2.0) as stats_client:
                    resp = await stats_client.get(
                        base + "/_stats", headers={"connection": "close"}
                    )
                origin[name] = resp.json()
            except Exception as exc:  # 源站不可达时仍返回池状态
                origin[name] = {"error": f"{type(exc).__name__}: {exc}"}
        return {"pools": pools.snapshot(), "origin": origin}

    @app.put("/__admin__/teams/{team}/rules", status_code=200)
    async def publish(team: str, body: PublishRequest):
        try:
            validate_team(team)
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"detail": str(exc)})

        # 批次内校验：后端必须预置；(match, path) 批内唯一。
        errors: list[str] = []
        seen: set[tuple[str, str]] = set()
        for i, r in enumerate(body.rules):
            if r.backend not in backend_map:
                errors.append(f"rules[{i}]: unknown backend {r.backend!r}")
            key = (r.match.value, r.path)
            if key in seen:
                errors.append(f"rules[{i}]: duplicate rule {r.match.value} {r.path}")
            seen.add(key)
        if errors:
            return JSONResponse(
                status_code=422,
                content={"detail": "invalid rule set", "errors": errors},
            )

        rules = [
            Rule(team=team, path=r.path, match=r.match, backend=r.backend)
            for r in body.rules
        ]
        conflicts = await store.replace_team(team, rules)
        if conflicts:
            # 发布被拒：规则表与所有连接池都保持原样，复用照常。
            return JSONResponse(
                status_code=409,
                content={
                    "detail": (
                        f"publish rejected: {len(conflicts)} path(s) would be "
                        "re-routed away from other teams"
                    ),
                    "team": team,
                    "conflicts": conflicts,
                },
            )
        # 仅成功发布才会在锁内触发 on_commit 调整连接池：仍被引用的后端不动，
        # 失去最后引用的按需回收。
        return {"status": "published", "team": team, "rules": len(rules)}

    # ---------------- GET 代理（兜底，注册在最后） ----------------

    @app.get("/{full_path:path}")
    async def proxy(full_path: str, request: Request):
        path = "/" + full_path
        rule = store.snapshot().resolve(path)
        if rule is None:
            return JSONResponse(
                status_code=404, content={"detail": "no route", "path": path}
            )
        # 解析与取池之间没有 await：发布无法在这两步之间插进来，
        # 因此“已选定后端”的请求一定继续用它当时对应的那一代连接池。
        pool = pools.acquire(rule.backend)
        base = backend_map[rule.backend]
        query = request.url.query
        url = base + path + ("?" + query if query else "")
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _SKIP_REQUEST_HEADERS
        }
        try:
            upstream = await pool.client.get(url, headers=headers)
        except httpx.TimeoutException:
            return JSONResponse(
                status_code=504,
                content={"detail": "backend timeout", "backend": rule.backend},
            )
        except httpx.HTTPError:
            return JSONResponse(
                status_code=502,
                content={"detail": "backend unreachable", "backend": rule.backend},
            )
        finally:
            # 成功或报错都在这里收尾；若是该后端最后一批在途请求且规则已撤下，
            # 旧代池会在此刻关闭。
            await pools.release(pool)
        resp = Response(content=upstream.content, status_code=upstream.status_code)
        raw = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in upstream.headers.multi_items()
            if k.lower() not in _SKIP_RESPONSE_HEADERS
        ]
        raw.append((b"content-length", str(len(upstream.content)).encode()))
        resp.raw_headers = raw
        return resp

    return app


app = create_app()
