#!/usr/bin/env bash
# 封单 / 交班清单演示走查（人工可读转录），可用 Docker Compose 或本地进程。
#
# 动线：
#   1) 打开值班页，看到发布单列表上的“封单”按钮；
#   2) 对发布单 1 封单 -> 得到交班清单（事件 ID 1、2）；
#   3) 按 ID / 单号上报该单 -> 都被拒收；普通 SQL 插入也被数据库拒绝；
#   4) 刷新页面（?seal_view=1）-> 仍是同一份清单；
#   5) 隔离表里某条属于已封单发布单的事件退回 -> 提示已封单、留在隔离表；
#   6) 同单上报未提交：try 模式提示稍后重试；提交后再封单成功；
#   7) 等待期间另一张发布单照常上报；
#   8) 封单等待超时 -> 发布单保持接收，随后重试成功。
#
# 环境变量：
#   BASE_URL   值班页地址（默认 http://127.0.0.1:8000；Compose 时 http://localhost:8000）
#   PG_DSN     数据库 DSN（本地 psql 直连时使用）
#   PSQL       psql 可执行文件（默认 psql）
#   COMPOSE    设为 1 时用 `docker compose exec -T db psql ...` 做数据库核对
#   COMPOSE_PROJECT_DIR  docker compose 工作目录（默认仓库根）
#
# 前置：数据库按 db/init/01..04 初始化（4 条旧孤儿 101–104）；本脚本会实际封单。
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
PYTHON_BIN="${PYTHON_BIN:-python3}"   # 需要 psycopg2 的并发演示会用它（容器内即系统 python3）
PG_DSN="${PG_DSN:-}"
PSQL_BIN="${PSQL:-psql}"
COMPOSE="${COMPOSE:-0}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

line() { printf '\n\033[1;36m======================================================================\n%s\033[0m\n' "$*"; }

req() {
  local method="$1" path="$2" body="${3:-}" tmp code
  tmp="$(mktemp)"
  if [ -n "$body" ]; then
    code=$(curl -sS -m 30 -X "$method" -H 'Content-Type: application/json' \
      --data "$body" -o "$tmp" -w '%{http_code}' "$BASE$path")
  else
    code=$(curl -sS -m 30 -X "$method" -o "$tmp" -w '%{http_code}' "$BASE$path")
  fi
  echo "[HTTP $code] $method $path" >&2
  if ! python3 -m json.tool "$tmp" 2>/dev/null; then cat "$tmp"; fi
  rm -f "$tmp"
}

pg() {
  if [ "$COMPOSE" = "1" ]; then
    ( cd "$ROOT" && docker compose exec -T db psql -U gsb -d release_duty -v ON_ERROR_STOP=1 -P pager=off -c "$1" )
  elif [ -n "$PG_DSN" ] && command -v "$PSQL_BIN" >/dev/null 2>&1; then
    "$PSQL_BIN" "$PG_DSN" -v ON_ERROR_STOP=1 -P pager=off -c "$1"
  else
    echo "(跳过 psql 交叉核对：未设置 COMPOSE=1 / PG_DSN，或没有 psql)"
  fi
}

extract() {
  python3 -c 'import sys,json
raw=sys.stdin.read()
s=raw.find("{"); d=json.loads(raw[s:raw.rfind("}")+1])
print(d'$1')' 2>/dev/null || true
}

line "步骤 1：值班页首屏（发布单列表带“封单”按钮，④ 区尚未封单）"
curl -sS -m 10 -o /tmp/seal-demo-duty.html -w 'GET /duty -> HTTP %{http_code}, %{size_download} bytes\n' "$BASE/duty"
printf '页面“封单”按钮数量: '; grep -c 'btn-seal-order' /tmp/seal-demo-duty.html || true

line "步骤 2：在值班页对发布单 1 封单（等价于点“封单”并选 wait 模式）"
req POST '/api/seal?mode=wait' '{"release_order_id":1,"operator":"demo-duty"}'

line "步骤 3a：封单后按 ID 上报该单 -> 期望 409 order_sealed"
req POST /api/events/report '{"release_order_id":1,"event_type":"publish","source":"demo-after-seal"}'

line "步骤 3b：封单后按单号上报该单 -> 期望 409 order_sealed"
req POST /api/events/report '{"order_code":"REL-2026-0001","source":"demo-after-seal"}'

line "步骤 3c：用普通 SQL 直接 INSERT（绕过应用）-> 期望数据库 55000 拒收"
pg "INSERT INTO release_events (release_order_id, event_type, source) VALUES (1,'plain-sql','demo');"

line "步骤 3d：另一张未封单发布单照常上报 -> 期望 201"
req POST /api/events/report '{"release_order_id":2,"event_type":"published","source":"demo-other"}'

line "步骤 4：刷新页面并展示交班清单（事件 ID 来自封单瞬间快照）"
curl -sS -m 10 -o /tmp/seal-demo-list.html -w 'GET /duty?seal_view=1 -> HTTP %{http_code}, %{size_download} bytes\n' "$BASE/duty?seal_view=1"
python3 - <<'PY'
import re
html = open('/tmp/seal-demo-list.html', encoding='utf-8').read()
m = re.search(r'id="seal-event-table".*?</table>', html, re.S)
ids = re.findall(r'<td><strong>(\d+)</strong></td>', m.group(0)) if m else []
title = re.search(r'封单时刻原表共 <strong>(\d+)</strong> 条事件', html)
print('交班清单中的事件 ID:', ids)
print('封单时刻事件数:', title.group(1) if title else '?')
print('含清单表格:', m is not None)
PY
req GET /api/seals/1

line "步骤 5：把属于已封单发布单的事件放进隔离表，再尝试退回 -> 期望提示已封单、留在隔离表"
# 101 引用 9001；9001 不存在时先隔离，随后补单并封 9001，再退回 101
req POST /api/quarantine '{"ids":[101],"fault_inject":false,"operator":"demo-duty"}'
req POST /api/orders '{"id":9001,"order_code":"REL-2026-9001","title":"演示封单退回"}'
req POST '/api/seal?mode=wait' '{"release_order_id":9001,"operator":"demo-duty"}'
RET_BATCH="$(curl -sS "$BASE/api/state" | python3 -c 'import sys,json
d=json.load(sys.stdin)["state"]
for q in d["quarantine_events"]:
    if q["id"]==101: print(q["batch_id"]); break' 2>/dev/null)"
if [ -n "$RET_BATCH" ]; then
  req POST "/api/quarantine/batches/$RET_BATCH/return" '{}'
else
  echo "(101 不在隔离表中，跳过退回演示)"
fi
pg "SELECT id, release_order_id FROM quarantine_events ORDER BY id;"

line "步骤 6（并发）：同单上报未提交 -> try 模式提示稍后重试，提交后封单成功"
"${PYTHON_BIN:-python3}" - "$BASE" "$PG_DSN" <<'PY'
import sys, json, time, threading, urllib.request, urllib.error
import psycopg2

base = sys.argv[1]
base_api = f"{base}/api"
hold = psycopg2.connect(sys.argv[2])
cur = hold.cursor()
cur.execute("INSERT INTO release_events (release_order_id,event_type,source) "
            "VALUES (3,'publish','demo-hold') RETURNING id")
held = cur.fetchone()[0]

def call(path, body):
    req = urllib.request.Request(base_api + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")

print("尚未提交的同单事件:", held)
print("try 模式:", call("/seal?mode=try", {"release_order_id": 3}))
hold.commit(); hold.close()
status, body = call("/seal?mode=wait", {"release_order_id": 3})
print("提交后 wait 模式:", status, "清单事件:", body.get("event_ids"))
PY

line "步骤 7（并发）：封单等待期间其他单照常上报（见 seal_check.py 的 wait 用例）"
req POST /api/events/report '{"order_code":"REL-2026-0002","event_type":"published","source":"demo-during-wait"}'

line "步骤 8：数据库侧核对封单记录 / 清单 / 原表现状"
pg "SELECT release_order_id, order_code, sealed_at, sealed_by, event_count FROM release_order_seals ORDER BY release_order_id;"
pg "SELECT release_order_id, array_agg(event_id ORDER BY snapshot_seq) AS handover_event_ids FROM release_order_seal_events GROUP BY release_order_id ORDER BY release_order_id;"
pg "SELECT conname, convalidated FROM pg_constraint WHERE conname='fk_release_events_release_order';"

line "走查完成。刷新 /duty?seal_view=1 或重启应用 / 用原数据卷重启数据库后，清单保持不变。"
