#!/usr/bin/env bash
# 搬页后归还示例（纯 curl + python3 美化 JSON）。
#
# 覆盖需求：
#   1. 普通页申请返回分配号 alloc_id；
#   2. 大页确认把该页搬走后，按原页号已无法归还，按分配号仍能释放当前占用页；
#   3. 同号归还重试幂等；页号被重新分配后重试也不会动新占用；
#   4. 试算后同页号同页主但换了一笔分配，确认时整批退回；
#   5. 重置台账后旧分配号失效。
#
# 用法：
#   ./scripts/demo_allocation.sh
#   BASE_URL=http://host:8000 ./scripts/demo_allocation.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
j() { python3 -m json.tool; }
# 预期非 2xx 的请求：打印状态码但不中断脚本
expect_status() { curl -sS -o /tmp/demo_resp.json -w 'HTTP %{http_code}\n' "$@"; cat /tmp/demo_resp.json | j; }

echo "== 0. 健康检查 =="
curl -fsS "$BASE_URL/health" | j

echo
echo "== 1. 录入 13 页台账（固定页 / 可移动占用页 / 空闲页混合） =="
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' -d '{
  "pages": [
    {"pfn": 0,  "owner": "db",    "movable": false},
    {"pfn": 1,  "owner": "db",    "movable": false},
    {"pfn": 2,  "owner": "app-x", "movable": true},
    {"pfn": 3},
    {"pfn": 4},
    {"pfn": 5},
    {"pfn": 6},
    {"pfn": 7},
    {"pfn": 8,  "owner": "app-y", "movable": true},
    {"pfn": 9,  "owner": "pin",   "movable": false},
    {"pfn": 10},
    {"pfn": 11, "owner": "pin2",  "movable": false},
    {"pfn": 12}
  ]
}' | j

echo
echo "== 2. 普通页申请 pfn4 -> 返回分配号 alloc_id =="
ALLOC_JSON=$(curl -fsS -X POST "$BASE_URL/pages/allocate" \
  -H 'Content-Type: application/json' -d '{"owner": "job-move", "pfn": 4}')
echo "$ALLOC_JSON" | j
ALLOC_ID=$(echo "$ALLOC_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["alloc_id"])')
echo "分配号：$ALLOC_ID"

echo
echo "== 3. 试算并确认大页：区间 [4,8) 预留，pfn4 上的分配被搬到区间外 =="
PLAN_JSON=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d '{
  "move_budget": 4,
  "requests": [{"vm_id": "vm-a", "size": 4}]
}')
echo "$PLAN_JSON" | j
PLAN_ID=$(echo "$PLAN_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["plan_id"])')
curl -fsS -X POST "$BASE_URL/plans/$PLAN_ID/confirm" | j

echo
echo "== 4. 分配号视角：该分配当前已不在 pfn4，而在搬页目的地上 =="
curl -fsS "$BASE_URL/allocations/$ALLOC_ID" | j

echo
echo "== 5. 按原页号 pfn4 释放 -> 预期 409（pfn4 已是大页预留页） =="
expect_status -X POST "$BASE_URL/pages/free" \
  -H 'Content-Type: application/json' -d '{"pfn": 4}'

echo
echo "== 6. 按分配号归还 -> 预期 200，释放的是当前占用页（搬页目的地） =="
curl -fsS -X POST "$BASE_URL/pages/free_by_id" \
  -H 'Content-Type: application/json' -d "{\"alloc_id\": \"$ALLOC_ID\"}" | j

echo
echo "== 7. 同号重试归还 -> 预期 200 already_returned（幂等，不推进版本号） =="
curl -fsS -X POST "$BASE_URL/pages/free_by_id" \
  -H 'Content-Type: application/json' -d "{\"alloc_id\": \"$ALLOC_ID\"}" | j

echo
echo "== 8. 目的页被新分配占用后，旧号重试仍成功且不动新占用 =="
# 规划器按 pfn 升序在获选区间外选目的地，pfn4 首搬必然落到 pfn3
DST_PFN=3
ALLOC2_JSON=$(curl -fsS -X POST "$BASE_URL/pages/allocate" \
  -H 'Content-Type: application/json' -d "{\"owner\": \"job-2\", \"pfn\": $DST_PFN}")
echo "$ALLOC2_JSON" | j
ALLOC2_ID=$(echo "$ALLOC2_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["alloc_id"])')
curl -fsS -X POST "$BASE_URL/pages/free_by_id" \
  -H 'Content-Type: application/json' -d "{\"alloc_id\": \"$ALLOC_ID\"}" | j
echo "--- pfn$DST_PFN 仍归新分配 $ALLOC2_ID 所有： ---"
curl -fsS "$BASE_URL/state" | python3 -c "
import sys, json
page = next(p for p in json.load(sys.stdin)['pages'] if p['pfn'] == $DST_PFN)
print(json.dumps(page, ensure_ascii=False, indent=2))
assert page['alloc_id'] == '$ALLOC2_ID', '新占用被旧号误释放！'
print('OK：旧分配号没有触碰新占用')
"

echo
echo "== 9. 确认冲突：同页号同页主但换了一笔分配，整批退回 =="
curl -fsS -X POST "$BASE_URL/pages/free" \
  -H 'Content-Type: application/json' -d "{\"pfn\": $DST_PFN}" >/dev/null
# 在 pfn3 上申请（pfn3 是当前可移动占用页，会被后续计划搬走）
A1=$(curl -fsS -X POST "$BASE_URL/pages/allocate" \
  -H 'Content-Type: application/json' -d '{"owner": "job-same", "pfn": 3}' \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["alloc_id"])')
PLAN2=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d '{
  "move_budget": 4,
  "requests": [{"vm_id": "vm-b", "size": 2}]
}')
PLAN2_ID=$(echo "$PLAN2" | python3 -c 'import sys,json; print(json.load(sys.stdin)["plan_id"])')
echo "试算计划 $PLAN2_ID 依赖 pfn3（分配号 $A1）"
# 释放后由同一个页主重新申请：页号/owner 全相同，仅 alloc_id 变了
curl -fsS -X POST "$BASE_URL/pages/free" \
  -H 'Content-Type: application/json' -d '{"pfn": 3}' >/dev/null
A2=$(curl -fsS -X POST "$BASE_URL/pages/allocate" \
  -H 'Content-Type: application/json' -d '{"owner": "job-same", "pfn": 3}' \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["alloc_id"])')
echo "重新申请后的新分配号：$A2（与试算时的 $A1 不同）"
expect_status -X POST "$BASE_URL/plans/$PLAN2_ID/confirm"

echo
echo "== 10. 重置台账后旧分配号失效 -> 预期 404 =="
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' -d '{
  "pages": [{"pfn": 0}, {"pfn": 1}, {"pfn": 2}, {"pfn": 3}]
}' >/dev/null
expect_status -X POST "$BASE_URL/pages/free_by_id" \
  -H 'Content-Type: application/json' -d "{\"alloc_id\": \"$A2\"}"

echo
echo "全部示例执行完毕。"
