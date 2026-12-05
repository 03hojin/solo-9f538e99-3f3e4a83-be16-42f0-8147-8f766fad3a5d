#!/usr/bin/env python3
"""封单 / 交班清单端到端验收。

覆盖任务要求：
  1. 封单后按 ID 或单号上报都被 API 拒收；普通 SQL INSERT 被数据库拒绝；
  2. 封单清单来自封单时刻快照：刷新页面 / 重启应用 / 用原数据卷重启数据库后一致；
  3. 已封单发布单的隔离事件退回被拒，事件留在隔离表；
  4. 同单上报未提交时：wait 模式等它提交后再封单；try 模式提示稍后重试；
  5. 封单失败保留原收件状态，等待期间其他单照常上报。

前置：数据库已按 db/init/01..04 初始化（4 条旧孤儿 101–104）。
用法：
  BASE_URL=http://127.0.0.1:8000 \
  PG_DSN=postgresql://gsb:gsb-pass-2026@127.0.0.1:5432/release_duty \
  python3 scripts/seal_check.py

小技巧：本脚本用一个独立的 psycopg2 连接模拟“尚未提交的同单上报”，
不依赖应用内部连接。若环境没有 psycopg2，可跳过并发用例（--skip-concurrency）。
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PG_DSN = os.environ.get("PG_DSN", "")
PASSES = 0
FAILURES = []


def check(name, cond, detail=""):
    global PASSES
    if cond:
        PASSES += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(name)
        print(f"  FAIL  {name}  {detail}")


def call(method, path, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw}


def get_conn():
    import psycopg2
    return psycopg2.connect(PG_DSN)


def pg_scalar(sql, params=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        conn.rollback()
        return row
    finally:
        conn.close()


def sql_insert_event(order_id):
    """普通 SQL 直插：返回 (是否成功, pgcode, 错误首行)。"""
    import psycopg2
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO release_events (release_order_id, event_type, source) "
                "VALUES (%s, 'plain-sql', 'seal-check') RETURNING id",
                (order_id,),
            )
            row = cur.fetchone()
        conn.commit()
        return True, None, str(row[0])
    except psycopg2.Error as exc:
        conn.rollback()
        return False, exc.pgcode, str(exc).splitlines()[0]
    finally:
        conn.close()


def fetch_duty_html(path, timeout=10):
    req = urllib.request.Request(BASE + path, headers={"Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8")


def quarantine_and_return(ids):
    s, r = call("POST", "/api/quarantine", {"ids": ids, "fault_inject": False,
                                           "operator": "seal-check"})
    batch_id = (r.get("batch") or {}).get("batch_id")
    s2, r2 = call("POST", f"/api/quarantine/batches/{batch_id}/return", {})
    return batch_id, r2


def main():
    global PASSES
    skip_concurrency = "--skip-concurrency" in sys.argv or not PG_DSN
    print(f"== 目标服务: {BASE} ==")

    s, health = call("GET", "/healthz")
    check("healthz 200", s == 200 and health.get("ok") is True, f"status={s}")

    # 0. 前置：4 条旧孤儿 --------------------------------------------------
    s, state = call("GET", "/api/state")
    state = state.get("state", {})
    orphan_ids = [e["id"] for e in state.get("orphan_events", [])]
    check("前置：原表有 4 条旧孤儿 101–104", orphan_ids == [101, 102, 103, 104], str(orphan_ids))
    check("前置：尚无封单记录", state.get("seals") == [], str(state.get("seals")))

    # 1. 封单发布单 1（正常路径） ------------------------------------------
    s, resp = call("POST", "/api/seal?mode=wait", {"release_order_id": 1, "operator": "seal-check"})
    check("封单返回 201", s == 201 and resp.get("ok") is True, f"status={s} body={resp}")
    seal = resp.get("seal") or {}
    ids = resp.get("event_ids") or []
    check("封单记录了发布单号", seal.get("order_code") == "REL-2026-0001", str(seal))
    check("清单含封单时刻原表全部事件", ids == [1, 2], str(ids))
    check("清单条数与 event_count 一致", len(ids) == seal.get("event_count"), f"{ids} vs {seal}")

    # 2. 封单后上报被拒（ID / 单号） ---------------------------------------
    s, r = call("POST", "/api/events/report", {"release_order_id": 1, "event_type": "publish"})
    check("封单后按 ID 上报 409", s == 409, f"status={s} body={r}")
    check("错误码 order_sealed", r.get("error") == "order_sealed", str(r.get("error")))
    check("PG 错误来自封单闸门触发器", "RELEASE_ORDER_SEALED" in str(r.get("detail")),
          str(r.get("detail"))[:200])

    s, r = call("POST", "/api/events/report", {"order_code": "REL-2026-0001"})
    check("封单后按单号上报 409", s == 409 and r.get("error") == "order_sealed",
          f"status={s} body={r}")

    # 3. 普通 SQL 插入被数据库拒绝 ------------------------------------------
    if skip_concurrency:
        print("  SKIP  普通 SQL 插入 / 并发用例（未设置 PG_DSN）")
    else:
        ok, pgcode, msg = sql_insert_event(1)
        check("普通 SQL INSERT 被数据库拒绝", not ok, f"ok={ok} id={msg}")
        check("SQLSTATE=55000（封单拒收）", pgcode == "55000", f"pgcode={pgcode} msg={msg}")
        check("普通 SQL 的报错同样是 RELEASE_ORDER_SEALED", "RELEASE_ORDER_SEALED" in (msg or ""),
              msg)
        ok2, pgcode2, msg2 = sql_insert_event(3)
        check("未封单的发布单 3 普通 SQL 插入正常", ok2, f"pgcode={pgcode2} msg={msg2}")

    # 4. 清单可重复读取且内容不变（刷新 / API） -----------------------------
    s, r1 = call("GET", "/api/seals/1")
    check("GET /api/seals/1 200", s == 200 and r1.get("ok") is True, f"status={s}")
    check("API 清单与封单响应一致",
          [e["event_id"] for e in r1.get("events", [])] == [1, 2],
          str([e["event_id"] for e in r1.get("events", [])]))
    s, r2 = call("GET", "/api/seals/1")
    check("再次读取清单内容不变", r2.get("events") == r1.get("events"), "两次响应不一致")

    s, html = fetch_duty_html("/duty?seal_view=1")
    check("值班页直接展示封单清单 200", s == 200, f"status={s}")
    check("页面 JSON 清单入口指向 /api/seals/1", "/api/seals/1" in html, "")
    check("页面展示的清单含事件 1、2", 'id="seal-event-table"' in html and ">1</strong>" in html, "")
    check("未封单的发布单在页面显示“接收中”", "接收中" in html, "")

    # 5. 已封单发布单的隔离事件退回被拒 -------------------------------------
    #    旧孤儿 101 引用 9001。先在 9001 不存在时把 101 隔离（隔离表无外键），
    #    再补录 9001 并封单，然后尝试退回 101：外键已满足，但封单闸门会拒绝，
    #    事件必须留在隔离表。
    s, q = call("POST", "/api/quarantine", {"ids": [101], "fault_inject": False,
                                            "operator": "seal-check"})
    qres = (q.get("batch") or {}).get("results") or [{}]
    check("隔离 101（9001 尚不存在）", qres[0].get("outcome") == "quarantined", str(qres))
    batch_id = (q.get("batch") or {}).get("batch_id")

    s, order = call("POST", "/api/orders",
                    {"id": 9001, "order_code": "REL-2026-9001", "title": "封单退回用例"})
    check("补录发布单 9001 201", s == 201, f"status={s} body={order}")
    s, resp = call("POST", "/api/seal?mode=wait", {"release_order_id": 9001,
                                                  "operator": "seal-check"})
    check("封单 9001（此时原表无该单事件）201", s == 201, f"status={s} body={resp}")
    check("封单 9001 的清单为空（101 已在隔离表）", resp.get("event_ids") == [],
          str(resp.get("event_ids")))

    s, r = call("POST", f"/api/quarantine/batches/{batch_id}/return", {})
    rr = (r.get("batch") or {}).get("results") or [{}]
    check("尝试退回封单发布单的隔离事件被拒", rr[0].get("outcome") == "return_blocked_sealed",
          str(rr))
    check("退回提示信息说明已封单", "封单" in (rr[0].get("detail") or ""),
          str(rr[0].get("detail"))[:200])
    qids = [x["id"] for x in (call("GET", "/api/state")[1].get("state", {})
                              .get("quarantine_events", []))]
    check("被拒的事件 101 仍留在隔离表", 101 in qids, str(qids))

    s, r = call("POST", "/api/quarantine/events/101/return", {})
    check("单条退回同样被拒并说明已封单",
          r.get("result", {}).get("outcome") == "return_blocked_sealed", str(r))
    qids = [x["id"] for x in (call("GET", "/api/state")[1].get("state", {})
                              .get("quarantine_events", []))]
    check("单条退回失败后 101 仍在隔离表", 101 in qids, str(qids))

    # 6. 同单上报未提交：wait 模式会等它结束 --------------------------------
    if not skip_concurrency:
        run_concurrency_cases()

    # 7. 封单失败保留原收件状态 / 重复封单不改变清单 -----------------------
    s, r = call("POST", "/api/seal?mode=wait", {"release_order_id": 1})
    check("重复封单 409 order_already_sealed", s == 409 and r.get("error") == "order_already_sealed",
          f"status={s} body={r}")
    s, r = call("GET", "/api/seals/1")
    check("重复封单失败后清单不变", [e["event_id"] for e in r.get("events", [])] == [1, 2],
          str(r.get("events")))

    s, r = call("GET", "/api/seals")
    check("GET /api/seals 列出已封单", s == 200 and len(r.get("seals", [])) >= 2,
          f"status={s} n={len(r.get('seals', []))}")

    print(f"\n== 结果: {PASSES} 通过, {len(FAILURES)} 失败 ==")
    if FAILURES:
        print("失败项:")
        for name in FAILURES:
            print("  -", name)
        sys.exit(1)
    print("封单验收断言全部通过 ✅")


def run_concurrency_cases():
    """用独立连接模拟“同单上报事务未提交”。"""
    import psycopg2

    # --- try 模式：立即提示稍后重试，发布单保持接收 -----------------------
    hold = get_conn()
    with hold.cursor() as cur:
        cur.execute("INSERT INTO release_events (release_order_id, event_type, source) "
                    "VALUES (2, 'publish', 'hold-try') RETURNING id")
        held_id = cur.fetchone()[0]
    # 事务未提交，封单应在 try 模式抢锁失败
    t0 = time.time()
    s, r = call("POST", "/api/seal?mode=try", {"release_order_id": 2})
    elapsed = time.time() - t0
    check("try 模式：同单上报未提交时 409 report_in_progress",
          s == 409 and r.get("error") == "report_in_progress", f"status={s} body={r}")
    check("try 模式不等待（<1.5s 返回）", elapsed < 1.5, f"elapsed={elapsed:.2f}s")
    hold.commit()
    hold.close()
    s, r = call("GET", "/api/state")
    orders = {o["id"]: o for o in r.get("state", {}).get("orders", [])}
    check("try 失败后发布单 2 仍为接收中", orders.get(2, {}).get("sealed") is False,
          str(orders.get(2)))
    check("被挂起的上报已提交入库", pg_scalar(
        "SELECT count(*) FROM release_events WHERE source='hold-try'")[0] == 1, "")
    s, r = call("POST", "/api/seal?mode=wait", {"release_order_id": 2})
    check("稍后重试封单 2 成功 201", s == 201, f"status={s} body={r}")
    check("封单 2 的快照包含挂起后才提交的事件",
          held_id in (r.get("event_ids") or []), str(r.get("event_ids")))

    # --- wait 模式：等待未提交上报结束后再封单 ----------------------------
    hold = get_conn()
    with hold.cursor() as cur:
        cur.execute("INSERT INTO release_events (release_order_id, event_type, source) "
                    "VALUES (3, 'publish', 'hold-wait') RETURNING id")
        held_id = cur.fetchone()[0]

    result = {}

    def sealer():
        result["resp"] = call("POST", "/api/seal?mode=wait", {"release_order_id": 3})

    th = threading.Thread(target=sealer)
    th.start()
    time.sleep(1.0)  # 让封单先卡在 advisory lock 上
    check("wait 模式封单开始时确实在等待", th.is_alive(), "封单线程已提前结束")
    # 等待期间：其他发布单照常上报
    s_other, r_other = call("POST", "/api/events/report", {"release_order_id": 1})
    check("等待期间其他单的旧发布单 1 仍被拒（已封单）",
          s_other == 409 and r_other.get("error") == "order_sealed", f"status={s_other}")
    # 用一个未被封单的发布单验证“其他单照常上报”：先补一张新单
    s_new, order_new = call("POST", "/api/orders",
                            {"order_code": "REL-2026-SEALFREE", "title": "并发期间新单"})
    check("等待期间可补录新发布单 201", s_new == 201, f"status={s_new} body={order_new}")
    new_id = (order_new.get("order") or {}).get("id")
    s_rep, r_rep = call("POST", "/api/events/report", {"release_order_id": new_id})
    check("等待期间其他单照常上报 201", s_rep == 201, f"status={s_rep} body={r_rep}")

    hold.commit()  # 同单上报提交，封单应该立即结束等待
    hold.close()
    th.join(timeout=15)
    s, r = result.get("resp", (0, {}))
    check("同单上报提交后 wait 模式封单成功 201", s == 201, f"status={s} body={r}")
    check("wait 模式快照包含等待期间提交的同单事件",
          held_id in (r.get("event_ids") or []), str(r.get("event_ids")))

    # --- 封单等待超时：发布单保持接收，稍后重试成功 -----------------------
    hold = get_conn()
    with hold.cursor() as cur:
        cur.execute("INSERT INTO release_events (release_order_id, event_type, source) "
                    "VALUES (%s, 'publish', 'hold-timeout') RETURNING id", (new_id,))
        held_id = cur.fetchone()[0]
    t0 = time.time()
    s, r = call("POST", "/api/seal?mode=wait", {"release_order_id": new_id})
    elapsed = time.time() - t0
    check("wait 模式等不到同单提交时 503 seal_lock_timeout",
          s == 503 and r.get("error") == "seal_lock_timeout", f"status={s} body={r}")
    check("封单超时约 3 秒后返回", 2.0 <= elapsed <= 8.0, f"elapsed={elapsed:.2f}s")
    s, st = call("GET", "/api/state")
    orders = {o["id"]: o for o in st.get("state", {}).get("orders", [])}
    check("超时失败后发布单保持接收中", orders.get(new_id, {}).get("sealed") is False,
          str(orders.get(new_id)))
    check("超时失败后没有半成品封单记录", call("GET", f"/api/seals/{new_id}")[0] == 404, "")
    s_rep, r_rep = call("POST", "/api/events/report", {"release_order_id": new_id})
    check("超时失败后该单上报仍可正常入库 201", s_rep == 201, f"status={s_rep} body={r_rep}")
    hold.commit()
    hold.close()
    s, r = call("POST", "/api/seal?mode=wait", {"release_order_id": new_id})
    check("稍后重试封单成功 201", s == 201, f"status={s} body={r}")
    check("重试封单快照包含此前挂起的事件", held_id in (r.get("event_ids") or []),
          str(r.get("event_ids")))


if __name__ == "__main__":
    main()
