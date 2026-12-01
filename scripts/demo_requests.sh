#!/usr/bin/env bash
# 可试跑的 API 请求演示。先启动服务：
#   docker compose up --build        # 代理在 http://localhost:8080
# 然后执行：bash scripts/demo_requests.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8080}"
pp() { python3 -m json.tool 2>/dev/null || cat; }
pub() { # pub <team> <json-rules>
  curl -s -X PUT "$BASE/__admin__/teams/$1/rules" \
    -H 'Content-Type: application/json' -d "$2"
}

echo "== 0. 健康检查 =="
curl -s "$BASE/__admin__/healthz" | pp

echo "== 1. team-a 发布：/api/v1 前缀 + /health 精确 -> alpha =="
pub team-a '{"rules": [
  {"path": "/api/v1", "match": "prefix", "backend": "alpha"},
  {"path": "/health", "match": "exact",  "backend": "alpha"}]}' | pp

echo "== 2. team-b 发布：/shop 前缀 -> beta（路径未被认领，允许）=="
pub team-b '{"rules": [{"path": "/shop", "match": "prefix", "backend": "beta"}]}' | pp

echo "== 3. 转发：/api/v1/users?limit=2 -> alpha =="
curl -s "$BASE/api/v1/users?limit=2" | pp

echo "== 4. 转发：/shop/item/42 -> beta =="
curl -s "$BASE/shop/item/42" | pp

echo "== 5. 未被任何规则认领的路径 -> 404 =="
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/nowhere"

echo "== 6. 冲突：team-c 抢 team-a 的 /api/v1 前缀 -> 409 整批退回 =="
pub team-c '{"rules": [{"path": "/api/v1", "match": "prefix", "backend": "gamma"}]}' | pp

echo "== 7. team-c 改发根前缀 / -> gamma：允许（/api/v1、/shop 等更深规则不受影响）=="
pub team-c '{"rules": [{"path": "/", "match": "prefix", "backend": "gamma"}]}' | pp

echo "== 8. 未认领路径现在归 team-c 的根前缀 -> gamma =="
curl -s "$BASE/anything/else" | pp

echo "== 9. 冲突：team-d 发 /cdn 前缀 -> 409（/cdn 原先经根前缀归 team-c）=="
RESP=$(pub team-d '{"rules": [{"path": "/cdn", "match": "prefix", "backend": "beta"}]}')
echo "$RESP" | pp

echo "== 10. 用 409 返回的可复现路径发 GET：去向未变，仍是 gamma =="
PROBE=$(echo "$RESP" | python3 -c "import sys,json;print(json.load(sys.stdin)['conflicts'][0]['path'])")
echo "GET $PROBE ->"
curl -s "$BASE$PROBE" | pp

echo "== 11. team-a 把自己的 /api/v1 改投 beta 后端：自己的流量，允许 =="
pub team-a '{"rules": [
  {"path": "/api/v1", "match": "prefix", "backend": "beta"},
  {"path": "/health", "match": "exact",  "backend": "alpha"}]}' | pp
curl -s "$BASE/api/v1/users" | pp

echo "== 12. 当前全部规则 =="
curl -s "$BASE/__admin__/rules" | pp
