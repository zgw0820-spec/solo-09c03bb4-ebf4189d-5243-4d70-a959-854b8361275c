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


def create_app(backends: dict[str, str] | None = None) -> FastAPI:
    backend_map = backends if backends is not None else load_backends()
    store = RuleStore()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            app.state.client = client
            yield

    app = FastAPI(title="shared-domain GET proxy", lifespan=lifespan)
    app.state.store = store
    app.state.backends = backend_map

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
        base = backend_map[rule.backend]
        query = request.url.query
        url = base + path + ("?" + query if query else "")
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _SKIP_REQUEST_HEADERS
        }
        try:
            upstream = await request.app.state.client.get(url, headers=headers)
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
