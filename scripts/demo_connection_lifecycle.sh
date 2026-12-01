#!/usr/bin/env bash
# 回源连接生命周期演示：复用 / 发布不打断 / 撤下后立即关闭 / 在途请求 /
# 重新接流。每一步都打印代理侧的池事件与源站侧的连接计数。
#
# 先启动服务：
#   docker compose up --build        # 代理在 http://localhost:8080
# 然后执行：
#   bash scripts/demo_connection_lifecycle.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8080}"
pp() { python3 -m json.tool 2>/dev/null || cat; }
pub() { # pub <team> <json-rules>
  curl -s -X PUT "$BASE/__admin__/teams/$1/rules" \
    -H 'Content-Type: application/json' -d "$2"
}
# 代理池状态 + 各源站 connections_opened/closed/active/requests
state() { curl -s "$BASE/__admin__/backends" | pp; }
# 只看 alpha / beta / gamma 的源站计数
origin() {
  curl -s "$BASE/__admin__/backends" | python3 -c '
import json, sys
data = json.load(sys.stdin)
for name in ("alpha", "beta", "gamma"):
    o = data["origin"].get(name, {})
    opened = o.get("connections_opened", "?")
    closed = o.get("connections_closed", "?")
    active = o.get("active_connections", "?")
    requests = o.get("requests", "?")
    print(f"  {name}: opened={opened} closed={closed} "
          f"active={active} requests={requests}")
'
}

echo "== 0. 清空全部团队规则（源站计数从服务启动起累计）=="
pub team-a '{"rules": []}' >/dev/null
pub team-b '{"rules": []}' >/dev/null
pub team-c '{"rules": []}' >/dev/null
origin

echo "== 1. team-a 发布 /api -> alpha =="
pub team-a '{"rules": [{"path": "/api", "match": "prefix", "backend": "alpha"}]}' | pp

echo "== 2. 连续两次 GET：源站同一条连接（响应里的 conn_id 相同）=="
curl -s "$BASE/api/one" | pp
curl -s "$BASE/api/two" | pp
origin

echo "== 3. team-b 发布无关规则，仍引用 alpha 的发布：复用不被打断 =="
pub team-b '{"rules": [{"path": "/shop", "match": "prefix", "backend": "beta"}]}' | pp
pub team-a '{"rules": [
  {"path": "/api", "match": "prefix", "backend": "alpha"},
  {"path": "/health", "match": "exact",  "backend": "alpha"}]}' | pp
curl -s "$BASE/api/three" | pp
origin

echo "== 4. 发布被拒（409）：连接池不动，下一次 GET 仍复用 =="
pub team-c '{"rules": [{"path": "/api/v2", "match": "prefix", "backend": "gamma"}]}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("HTTP 409:", d["detail"]); print("冲突路径:", [c["path"] for c in d["conflicts"]])'
curl -s "$BASE/api/four" | pp
origin

echo "== 5. 撤下 alpha 的最后一条规则（无在途 GET）：空闲连接立即关闭 =="
pub team-a '{"rules": []}' | pp
sleep 0.3
origin
echo "-- 代理侧 alpha 应为 active=null、retiring=[]，最后事件 close --"
curl -s "$BASE/__admin__/upstreams" | pp

echo "== 6. 重新发布 /api -> alpha，再 GET：新连接 =="
pub team-a '{"rules": [{"path": "/api", "match": "prefix", "backend": "alpha"}]}' | pp
curl -s "$BASE/api/five" | pp
origin

echo "== 7. 在途 GET（delay_ms=1500）+ 撤下最后一条规则 =="
echo "-- 后台发起慢请求，然后立刻撤下规则 --"
curl -s "$BASE/api/slow?delay_ms=1500" > /tmp/slow_body.json &
SLOW_PID=$!
sleep 0.3
pub team-a '{"rules": []}' | pp
echo "-- 撤下瞬间：alpha 池应为 retiring（inflight=1），源站尚未 closed --"
curl -s "$BASE/__admin__/upstreams" | pp
origin
wait "$SLOW_PID"
echo "-- 慢请求完成（仍回到 alpha）：--"
cat /tmp/slow_body.json | pp
sleep 0.2
origin
echo "-- 最后一笔收尾后自动 close --"
curl -s "$BASE/__admin__/upstreams" | pp

echo "== 8. 撤下后立刻重新接流：新 GET 用新代连接，旧请求收尾不关新连接 =="
pub team-a '{"rules": [{"path": "/api", "match": "prefix", "backend": "alpha"}]}' | pp
echo "-- 先来一次 GET 建立连接 A --"
curl -s "$BASE/api/warm" | pp
echo "-- 后台慢请求（复用连接 A），撤下规则，立刻重新发布，再发新 GET --"
curl -s "$BASE/api/slow2?delay_ms=1500" > /tmp/slow2_body.json &
SLOW2_PID=$!
sleep 0.3
pub team-a '{"rules": []}' | pp
pub team-a '{"rules": [{"path": "/api", "match": "prefix", "backend": "alpha"}]}' | pp
echo "-- 新 GET 不等旧请求：应拿到新连接（conn_id 与慢请求不同）--"
curl -s "$BASE/api/new" | pp
sleep 0.2
origin
wait "$SLOW2_PID"
echo "-- 旧请求完成：旧连接关闭，新连接仍在 --"
cat /tmp/slow2_body.json | pp
sleep 0.2
origin
curl -s "$BASE/api/new2" | pp
origin

echo "== 9. 最终规则与池状态 =="
curl -s "$BASE/__admin__/rules" | pp
curl -s "$BASE/__admin__/upstreams" | pp
