# 单域名 GET 代理（多团队共享内网域名）

多个团队共用一个内网域名。本服务是该域名入口的 **GET 反向代理**：所有团队的规则
放在同一张路由表里，各团队通过发布 API **整组替换**自己的规则；发布会校验——只要
有其他团队原先接到的任一路径会被改投，整批退回。

## 快速开始

```bash
docker compose up --build     # 代理: http://localhost:8080，3 个样例后端不暴露端口
bash scripts/demo_requests.sh             # 规则发布/转发/冲突全流程
bash scripts/demo_connection_lifecycle.sh # 回源连接复用/撤下/在途/重新接流
```

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
BACKEND_NAME=alpha PORT=9001 python backends/sample_backend.py &
BACKEND_NAME=beta  PORT=9002 python backends/sample_backend.py &
BACKENDS='{"alpha":"http://127.0.0.1:9001","beta":"http://127.0.0.1:9002"}' \
  uvicorn app.main:app --port 8080
PYTHONPATH=. pytest tests/ -q
```

预置后端通过环境变量 `BACKENDS`（JSON：`{名字: 基础URL}`）配置，规则里只能引用
已预置的名字。

样例后端支持 `?delay_ms=1500` 延迟回包、`GET /_stats` 查看源站连接计数
（`connections_opened/closed/active_connections`），响应里的 `conn_id` 就是源站
连接编号，可直接看出是否复用了同一条连接。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| `PUT` | `/__admin__/teams/{team}/rules` | 整组替换该团队规则（空数组=清空）。成功 `200`；批次非法 `422`；跨团队冲突 `409` |
| `GET` | `/__admin__/rules` | 当前全部规则 |
| `GET` | `/__admin__/teams/{team}/rules` | 某团队规则 |
| `GET` | `/__admin__/upstreams` | 各后端连接池状态（代际、在途数）与生命周期事件 |
| `GET` | `/__admin__/backends` | 连接池状态 + 各源站自己统计的连接计数 |
| `GET` | `/__admin__/healthz` | 健康检查 |
| `GET` | `/{任意路径}` | 代理转发（兜底路由）；无匹配 `404`，非 GET `405` |

规则格式：`{"path": "/api/v1", "match": "prefix"|"exact", "backend": "alpha"}`。

## 匹配语义

- **前缀按完整路径段匹配**：`/api` 命中 `/api`、`/api/x`，不命中 `/apiary`；根前缀 `/` 命中一切。
- **最长匹配优先**；同长时**精确优先于前缀**（同一条路径可以同时存在一条精确和一条前缀规则）。
- **同类同路径全局唯一**：`(match, path)` 全表只能有一条规则。批内重复 → `422`；
  与其他团队重复 → `409`。

## 发布与冲突检测

`PUT .../rules` 把该团队的规则**整组原子替换**（校验通过才生效，失败则原表不动）。
对批次中每条新增规则做两类检查（删除本团队旧规则只影响本团队流量，无需检查）：

1. **点检查**：规则路径本身在新旧两张表中的解析结果。若旧结果属于其他团队且前后
   不同 → 冲突。
2. **区域检查**（仅前缀规则）：该前缀**下一层子树的默认归属**（忽略更深规则后，
   该区域归哪条前缀规则）。若旧归属是其他团队 → 冲突，并生成一个可复现的具体
   请求路径作为证据。

推论（由最长匹配语义保证，已有测试钉住）：

- 更浅的前缀**不会**抢走其他团队更深规则的子树（如对方有 `/api/v1`，你发 `/api`
  是允许的，只接管剩余空档）；
- 根前缀 `/` 可以在任何表上叠加，只接管未被认领的路径；
- 自己团队的路径可以随意改投、撤销——冲突检查只保护**其他团队原先接到的**路径。

`409` 响应体带有每条冲突的**可复现请求路径**和**前后去向**：

```json
{
  "detail": "publish rejected: 1 path(s) would be re-routed away from other teams",
  "team": "team-d",
  "conflicts": [
    {"path": "/cdn",
     "before": {"team": "team-c", "backend": "gamma", "rule_path": "/", "match": "prefix"},
     "after":  {"team": "team-d", "backend": "beta",  "rule_path": "/cdn", "match": "prefix"}}
  ]
}
```

## 并发模型

- 路由表是不可变快照，**转发路径只读快照、从不开锁**——校验期间按已生效规则照常转发。
- 发布（校验 + 替换）在同一把 `asyncio.Lock` 内串行完成，因此每次校验针对的就是
  **实际将被替换的那张规则表**；并发抢同一路径时恰好一个成功（有测试覆盖）。

## 回源连接生命周期

每个后端有**独立**的 `httpx.AsyncClient`（即一组 keep-alive 连接），所以回收一个
后端的池不会波及别的后端。``app/upstream.py`` 的 `BackendPoolManager` 按“规则引用 +
在途请求”驱动池的开关：

| 事件 | 对连接池的影响 |
|---|---|
| 发布成功，后端仍被任一条规则引用 | **完全不动**，连接继续复用（发布本身不打断复用） |
| 发布被拒（`409`/`422`） | 不调用 `apply_rules`，规则表与所有池保持原样，复用照常 |
| 撤下指向某后端的**最后一条**规则，且无在途 GET | 立即 `aclose()`，空闲连接当场释放 |
| 撤下最后一条规则时仍有在途 GET | 池进入 `retiring`；在途请求**按原去向**继续并正常返回，重定向到别的后端不受影响 |
| 最后一笔在途 GET 成功或报错收尾，且该后端仍无规则引用 | 在该请求的 `finally` 里回收旧池 |
| 撤下后又重新发布指向该后端 | 立刻建**新一代**池，新 GET 直接用新池、不等旧请求；旧请求收尾只关闭旧代，不碰新连接 |
| 后端被换掉（规则改投） | 新后端建池；旧后端走上面的回收规则 |

实现要点：

- `acquire()` 在解析出规则的同一个同步段里调用（中间没有 `await`），因此“已选定
  后端”的请求拿到的一定是它当时那一代池，发布无法插进来把它换掉。
- 池按代际编号：同一后端 1 代、2 代……各自独立关闭；`/__admin__/upstreams` 的
  `events` 会记录 `open/retire/close` 及当时的 `inflight`，可直接观察。
- 空闲连接的“立即关闭”发生在撤下最后一条规则的 `PUT` 返回之前；有在途请求时则
  等最后一笔结束。

## 实测

- `pytest tests/`：**77 passed**。其中 `tests/test_connection_lifecycle.py` 用真实
  样例后端端到端验证：连续 GET 复用同一源站 `conn_id`、无关发布/被拒发布不打断复用、
  撤下最后一条规则后连接立即关闭（源站 `connections_closed` 增加）、在途慢请求按原
  去向完成后才回收、撤下后立刻重发时新 GET 用新连接而旧请求收尾不关闭它、报错 502 也
  会正确释放；另有 `BackendPoolManager` 的单元级代际/在途断言。
- `scripts/demo_requests.sh` 已对本机真实进程（uvicorn + 3 个样例后端）完整跑通：
  发布/替换、最长前缀与精确优先转发、404、两类 409、用 409 返回的路径发 GET 验证去向
  未变、根前缀共存、本团队改投后端。
- `scripts/demo_connection_lifecycle.sh` 已对本机真实进程完整跑通，关键观测：
  - 步骤 2：两次 GET 的 `conn_id` 均为 1，源站 `opened=1 requests=2`；
  - 步骤 3/4：无关发布与 `409` 被拒后 `conn_id` 仍是 1；
  - 步骤 5：撤下 alpha 最后一条规则后立即 `opened=1 closed=1 active=0`，
    `/__admin__/upstreams` 里 alpha `active=null`、最后事件为 `close`；
  - 步骤 7：撤下瞬间 alpha 池 `retiring` 且 `inflight=1`、源站 `closed` 不变；
    慢请求仍返回 alpha 的 `conn_id=2`，随后才 `closed=2`；
  - 步骤 8：旧的慢请求用 `conn_id=3`，重新发布后的新 GET 拿到 `conn_id=4`
    （`opened=4`）；旧请求完成后 `closed=3`、`active=1`，`conn_id=4` 仍可复用。
- 本环境无 Docker，`docker compose` **未实际启动**；compose 配置已做 YAML 解析
  校验，Dockerfile 与本地运行命令一致（同一镜像跑代理和样例后端）。

## 限制与未完成项

- 规则表在**内存**中，重启即丢失（未做持久化/快照文件）。
- 仅支持 **GET**；非 GET 一律 405。
- 管理 API **无鉴权**（内网前提；如需可接网关或加 token）。
- 后端为静态预置（`BACKENDS` 环境变量），无健康检查、无负载均衡；后端超时 10s，
  不可达返回 502、超时 504。
- 响应体整体缓冲后返回（未做流式）；转发头做了 hop-by-hop 过滤，未透传 `Host`。
- **连接池粒度是“每个后端一个池”**，不是 Per-connection 精细控制；池内连接数仍由
  httpx 默认上限决定，没有按团队/规则拆池。
- “在途”按代理自己的请求计数：请求在代理侧收尾（成功或报错）即释放，源站若在
  连接上仍有残留数据，由 `aclose()` 关闭 socket 兜底；未做半关闭/优雅等待配置。
- 回收时机依赖事件循环调度：撤下最后一条规则时若恰好有请求刚解析完但还没
  `acquire`（两者间无 `await`，实际不会发生），理论上的竞态窗口为零，但未做压测。
- 区域冲突的“可复现路径”用随机探针段生成并在新旧两表上验证后才返回；理论上
  极端构造的规则路径可能让探针需要多次尝试（实现里重试 8 次后兜底）。
- 请求路径按 FastAPI 解码后的字符串匹配，未对 `%2F` 等编码做额外归一化。
