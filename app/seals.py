"""发布单封单：停止收件 + 交班事件清单（服务层）。

核心语义：

1. 封单与同单“尚未提交”的上报互斥。
   数据库触发器 `release_events_seal_guard()` 在每条插入前对
   `hashtext('gsb:release-order-seal:<id>')` 取事务级共享 advisory lock；
   封单事务取同一 key 的排他 advisory lock。
   因此：
     - 封单开始时若还有同单上报事务未提交，封单会等待它结束再生成快照
       （wait 模式），或直接告诉值班员稍后重试（try 模式）；
     - 等待期间其他发布单使用不同 key，上报照常进行；
     - 封单失败（超时 / 抢锁失败 / 插入冲突）整个事务回滚，
       release_orders 保持原收件状态，已发生在其他发布单上的写入不受影响。

2. 清单是封单那一刻的持久快照。
   快照写入 `release_order_seal_events`（逐条 event_id / uuid / payload /
   原上报时间），与 `release_order_seals` 一起提交。刷新页面、重启应用、
   用原数据卷重启数据库后仍按同一份快照展示。

3. 封单后数据库层拒收该单新事件。
   触发器在 INSERT / UPDATE OF release_order_id 时再次检查封单表并
   `RAISE EXCEPTION ... ERRCODE = '55000'`，普通 SQL 插入同样被拒绝。
"""

from __future__ import annotations

from typing import Any

import psycopg2
import psycopg2.errors

from .db import dict_cursor
from .services import ApiError, jsonable

SEAL_LOCK_TIMEOUT_MS = 3000

SEAL_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock("
    "hashtext('gsb:release-order-seal:' || %s::text)::bigint)"
)
SEAL_TRY_LOCK_SQL = (
    "SELECT pg_try_advisory_xact_lock("
    "hashtext('gsb:release-order-seal:' || %s::text)::bigint) AS got"
)


def _order_from_payload(cur, payload: dict[str, Any]) -> dict | None:
    """按 ID 或单号定位发布单；两侧冲突时报 400。"""
    raw_id = payload.get("release_order_id")
    code = (payload.get("order_code") or "").strip() or None
    if raw_id in (None, "") and not code:
        raise ApiError(400, "bad_request", "封单必须提供 release_order_id 或 order_code")

    oid = None
    if raw_id not in (None, ""):
        try:
            oid = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "bad_request", "release_order_id 必须是整数") from exc
        if oid <= 0:
            raise ApiError(400, "bad_request", "release_order_id 必须为正整数")

    if oid is not None and code:
        cur.execute(
            "SELECT id, order_code FROM release_orders WHERE id = %s OR order_code = %s",
            (oid, code),
        )
        rows = cur.fetchall()
        if len(rows) > 1 or (rows and rows[0]["id"] != oid):
            raise ApiError(
                400,
                "bad_request",
                f"release_order_id={oid} 与 order_code={code} 指向不同的发布单",
            )

    if oid is not None:
        cur.execute(
            "SELECT id, order_code, title, created_at FROM release_orders WHERE id = %s",
            (oid,),
        )
    else:
        cur.execute(
            "SELECT id, order_code, title, created_at FROM release_orders WHERE order_code = %s",
            (code,),
        )
    row = cur.fetchone()
    return dict(row) if row else None


def _sealed_order_error(cur, order_id: int, order_code: str | None) -> ApiError:
    cur.execute(
        """
        SELECT s.release_order_id, s.order_code, s.sealed_at, s.sealed_by,
               s.event_count
        FROM release_order_seals s
        WHERE s.release_order_id = %s
        """,
        (order_id,),
    )
    seal = cur.fetchone()
    seal_detail = jsonable(dict(seal)) if seal else {"release_order_id": order_id}
    return ApiError(
        409,
        "order_already_sealed",
        f"发布单 {order_code or order_id} 已封单，不能重复封单",
        seal_detail,
    )


def _report_in_progress_error(order_id: int, order_code: str, lock_got: bool) -> ApiError:
    if lock_got:
        return ApiError(
            503,
            "seal_lock_timeout",
            f"发布单 {order_code} 还有同单上报事务未结束，本次封单已超时取消；"
            "发布单保持接收状态，请稍后重试",
            {"release_order_id": order_id, "mode": "wait",
             "lock_timeout_ms": SEAL_LOCK_TIMEOUT_MS},
        )
    return ApiError(
        409,
        "report_in_progress",
        f"发布单 {order_code} 还有同单上报事务未提交，暂不能封单；请稍后重试",
        {"release_order_id": order_id, "mode": "try"},
    )


def seal_release_order(conn, payload: dict[str, Any],
                       operator: str = "duty-page") -> dict[str, Any]:
    """封单并生成交班清单。

    ``?mode=wait``（默认）等待同单上报结束（最多 SEAL_LOCK_TIMEOUT_MS）；
    ``?mode=try`` 抢不到锁立即返回，供值班员稍后重试。
    """
    mode = (payload.get("mode") or "wait").strip().lower()
    if mode not in ("wait", "try"):
        raise ApiError(400, "bad_request", "mode 只能是 wait 或 try")

    try:
        # 定位发布单（短读事务，不占锁）
        with dict_cursor(conn) as cur:
            order = _order_from_payload(cur, payload)
            if order is None:
                raise ApiError(
                    404,
                    "order_not_found",
                    "找不到该发布单，无法封单",
                    {"release_order_id": payload.get("release_order_id"),
                     "order_code": payload.get("order_code")},
                )
        conn.commit()

        # 封单事务：取排他 advisory lock（会被同单未提交上报的共享锁挡住）
        with dict_cursor(conn) as cur:
            if mode == "try":
                cur.execute(SEAL_TRY_LOCK_SQL, (order["id"],))
                lock_got = bool(cur.fetchone()["got"])
                if not lock_got:
                    raise _report_in_progress_error(order["id"], order["order_code"], False)
            else:
                cur.execute("SET LOCAL lock_timeout = %s", (f"{SEAL_LOCK_TIMEOUT_MS}ms",))
                try:
                    cur.execute(SEAL_LOCK_SQL, (order["id"],))
                except psycopg2.errors.LockNotAvailable as exc:
                    raise _report_in_progress_error(
                        order["id"], order["order_code"], True
                    ) from exc

            # 真正检查是否已封单（并发封单时，后到者在这里被唯一键挡住）
            cur.execute(
                "SELECT 1 FROM release_order_seals WHERE release_order_id = %s",
                (order["id"],),
            )
            if cur.fetchone() is not None:
                raise _sealed_order_error(cur, order["id"], order["order_code"])

            # 生成快照：封单时刻原表中该单的全部事件（一次 SELECT 的稳定视图）
            cur.execute(
                """
                INSERT INTO release_order_seals
                    (release_order_id, order_code, sealed_by, event_count, note)
                SELECT %s, %s, %s, count(*), %s
                FROM release_events
                WHERE release_order_id = %s
                """,
                (order["id"], order["order_code"], operator,
                 payload.get("note"), order["id"]),
            )
            cur.execute(
                """
                INSERT INTO release_order_seal_events
                    (release_order_id, event_id, event_uuid, event_type,
                     payload, source, original_created_at, snapshot_seq)
                SELECT %s, e.id, e.event_uuid, e.event_type, e.payload,
                       e.source, e.created_at,
                       row_number() OVER (ORDER BY e.created_at, e.id)
                FROM release_events e
                WHERE e.release_order_id = %s
                """,
                (order["id"], order["id"]),
            )
            cur.execute(
                """
                SELECT release_order_id, order_code, sealed_at, sealed_by,
                       event_count, note
                FROM release_order_seals
                WHERE release_order_id = %s
                """,
                (order["id"],),
            )
            seal = dict(cur.fetchone())
        conn.commit()
    except ApiError:
        conn.rollback()
        raise
    except psycopg2.errors.UniqueViolation as exc:
        # 并发封单：两个请求同时通过了“是否已封单”检查，后到者在唯一键上失败
        conn.rollback()
        raise ApiError(
            409,
            "order_already_sealed",
            f"发布单 {order['order_code']} 已被其他值班操作封单",
            {"pg_error": str(exc).strip()},
        ) from exc
    except psycopg2.Error as exc:
        conn.rollback()
        raise ApiError(
            500,
            "seal_failed",
            "封单失败，发布单保持原收件状态",
            {"pg_error": str(exc).strip()},
        ) from exc

    return jsonable(
        {
            "order": order,
            "seal": seal,
            "event_ids": _snapshot_ids(conn, order["id"]),
        }
    )


def _snapshot_ids(conn, order_id: int) -> list[int]:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT event_id
            FROM release_order_seal_events
            WHERE release_order_id = %s
            ORDER BY snapshot_seq
            """,
            (order_id,),
        )
        return [r["event_id"] for r in cur.fetchall()]


def get_sealed_list(conn, raw_order_id: str) -> dict[str, Any]:
    """交班清单：只读封单快照，不读当前原表，所以事件后续被退回/补单都不影响清单。"""
    try:
        order_id = int(raw_order_id)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "bad_request", "发布单 ID 必须是整数") from exc

    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT s.release_order_id, s.order_code, s.sealed_at, s.sealed_by,
                   s.event_count, s.note
            FROM release_order_seals s
            WHERE s.release_order_id = %s
            """,
            (order_id,),
        )
        seal = cur.fetchone()
        if seal is None:
            raise ApiError(
                404,
                "seal_not_found",
                f"发布单 {order_id} 尚未封单，没有交班清单",
            )

        cur.execute(
            """
            SELECT e.event_id, e.event_uuid, e.event_type, e.payload,
                   e.source, e.original_created_at, e.snapshot_seq
            FROM release_order_seal_events e
            WHERE e.release_order_id = %s
            ORDER BY e.snapshot_seq
            """,
            (order_id,),
        )
        events = [dict(r) for r in cur.fetchall()]

    return jsonable({"seal": dict(seal), "events": events})


def get_seals(conn) -> list[dict[str, Any]]:
    with dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT s.release_order_id, s.order_code, s.sealed_at, s.sealed_by,
                   s.event_count, s.note,
                   (SELECT count(*) FROM release_order_seal_events e
                     WHERE e.release_order_id = s.release_order_id) AS snapshot_count,
                   (SELECT count(*) FROM release_events r
                     WHERE r.release_order_id = s.release_order_id) AS current_event_count
            FROM release_order_seals s
            ORDER BY s.sealed_at DESC, s.release_order_id DESC
            """
        )
        seals = [dict(r) for r in cur.fetchall()]
    return jsonable(seals)
