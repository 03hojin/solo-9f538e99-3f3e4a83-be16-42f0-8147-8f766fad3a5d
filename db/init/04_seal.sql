-- =====================================================================
-- 04_seal.sql
-- 发布单封单（停止收件）与交班清单。
--
-- 语义：
--   * release_order_seals 记录“某张发布单在某一时刻被封单”：
--     sealed_at / sealed_by / event_count / note。
--   * release_order_seal_events 是封单那一刻的快照：只收 release_events
--     原表里 release_order_id = 该单的全部事件，逐条存 event_id、uuid、
--     类型、来源、原上报时间。快照只增不改，页面刷新 / 数据库卷重启后
--     仍读取同一份清单。
--   * release_events_seal_guard() 触发器在 release_events 的每次
--     INSERT / UPDATE OF release_order_id 时：
--       1) 先对 “发布单 ID” 取事务级共享 advisory lock；
--       2) 若该单已封单，直接 RAISE EXCEPTION（SQLSTATE 55000），
--          普通 SQL 插入也绕不过去。
--     封单事务取同一个 key 的排他 advisory lock，因此：
--       - 有同单上报事务尚未提交时，封单会等它提交后再生成快照；
--       - 封单等待/执行期间，其他发布单用不同 key，上报照常进行；
--       - wait 模式超时或 nowait 抢锁失败时整个封单事务回滚，
--         发布单保持“接收中”，不会出现半封单状态。
--
-- 幂等：可重复执行。
-- 注意：已有数据卷不会自动重跑 /docker-entrypoint-initdb.d；升级旧卷时
--       需手工执行本文件（或 docker compose down -v 后重新初始化）。
-- =====================================================================

CREATE TABLE IF NOT EXISTS release_order_seals (
    release_order_id BIGINT PRIMARY KEY
        REFERENCES release_orders (id),
    order_code       TEXT NOT NULL,
    sealed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    sealed_by        TEXT NOT NULL DEFAULT 'duty-page',
    event_count      INTEGER NOT NULL DEFAULT 0,
    note             TEXT
);

CREATE TABLE IF NOT EXISTS release_order_seal_events (
    release_order_id    BIGINT NOT NULL
        REFERENCES release_order_seals (release_order_id) ON DELETE RESTRICT,
    event_id            BIGINT NOT NULL,
    event_uuid          UUID NOT NULL,
    event_type          TEXT NOT NULL,
    payload             JSONB NOT NULL,
    source              TEXT NOT NULL,
    original_created_at TIMESTAMPTZ NOT NULL,
    snapshot_seq        INTEGER NOT NULL,
    PRIMARY KEY (release_order_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_seal_events_event
    ON release_order_seal_events (event_id);

-- ---------------------------------------------------------------------
-- 收件闸门：封单后数据库层面拒收该单的新事件。
-- 共享 advisory lock 让封单快照与“尚在事务中、未提交”的同单上报互斥，
-- 同时不影响其他发布单（key 按发布单 ID 区分）。
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION release_events_seal_guard() RETURNS trigger AS $$
DECLARE
    seal_record release_order_seals%ROWTYPE;
    lock_key    BIGINT;
BEGIN
    IF NEW.release_order_id IS NOT NULL THEN
        lock_key := hashtext('gsb:release-order-seal:' || NEW.release_order_id::text)::bigint;
        PERFORM pg_advisory_xact_lock_shared(lock_key);

        SELECT * INTO seal_record
        FROM release_order_seals
        WHERE release_order_id = NEW.release_order_id;

        IF FOUND THEN
            RAISE EXCEPTION
                'RELEASE_ORDER_SEALED: 发布单 % 已封单（%），拒绝接收新事件',
                NEW.release_order_id, seal_record.order_code
                USING ERRCODE = '55000',
                      DETAIL = format(
                          'release_order_id=%s, sealed_at=%s, sealed_by=%s',
                          NEW.release_order_id, seal_record.sealed_at, seal_record.sealed_by
                      ),
                      HINT = '封单后该发布单停止收件；如需恢复收件须由数据库管理员解封';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_release_events_seal_guard ON release_events;
CREATE TRIGGER trg_release_events_seal_guard
    BEFORE INSERT OR UPDATE OF release_order_id ON release_events
    FOR EACH ROW
    EXECUTE FUNCTION release_events_seal_guard();

-- 如实记录当前封单相关对象，便于初始化日志核对
SELECT c.relname AS object, c.relkind
FROM pg_class c
WHERE c.relname IN ('release_order_seals', 'release_order_seal_events')
ORDER BY c.relname;
