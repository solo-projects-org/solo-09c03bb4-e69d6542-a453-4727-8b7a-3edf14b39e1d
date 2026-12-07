"""SQLite 持久化层。

设计要点
--------
* 收件顺序：rounds.seq 为应用内维护的严格递增收件序号（max(seq)+1，
  与 seq 的唯一约束一起保证并发下不重号），“最新读数”即 seq 最大的读数。
* 撤回状态：rounds.withdrawn 为权威标志，withdrawals 以 round_no 为主键
  留痕并保证“重复撤回只生效一次”。
* 快照一致：WAL 模式下读事务在 BEGIN 时取一份已提交快照，事务内所有
  SELECT 看到同一份数据；领取/查订正全程在同一事务内完成，故
  领取号与底图、订正与撤回状态分别对应同一份已提交数据。
* 写入失败：每个写操作包在单事务里，冲突即 ROLLBACK，库内不留半成品，
  已提交数据与读服务不受影响（“写入失败照旧供数”）。
* 接边复核缓存：grid_touches 随生效写事务记录被触及格点；
  seam_review_cache 按矩形保存与差限无关的比对结果，凭触及水位复用/失效。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from . import config

_init_lock = threading.Lock()
_initialized = False


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def get_conn() -> sqlite3.Connection:
    """打开一个连接（短连接，随请求关闭）。"""
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        config.DB_PATH,
        timeout=30.0,            # 写锁冲突时等待，而非立刻报错
        isolation_level=None,    # 事务完全手工控制
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_no    TEXT PRIMARY KEY,                 -- 测次号唯一
    seq         INTEGER NOT NULL UNIQUE,          -- 收件顺序（严格递增）
    received_at TEXT NOT NULL,                    -- 入库时间（UTC ISO）
    withdrawn   INTEGER NOT NULL DEFAULT 0        -- 撤回权威标志
);

CREATE TABLE IF NOT EXISTS grids (
    round_no  TEXT NOT NULL REFERENCES rounds(round_no),
    x         INTEGER NOT NULL,
    y         INTEGER NOT NULL,
    elevation_mm INTEGER NOT NULL,                -- 毫米高程
    PRIMARY KEY (round_no, x, y)                  -- 同测次内格坐标唯一
);
CREATE INDEX IF NOT EXISTS idx_grids_cell ON grids(x, y);

CREATE TABLE IF NOT EXISTS withdrawals (
    round_no     TEXT PRIMARY KEY REFERENCES rounds(round_no),
    withdrawn_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    x_min       INTEGER NOT NULL,
    x_max       INTEGER NOT NULL,
    y_min       INTEGER NOT NULL,
    y_max       INTEGER NOT NULL,
    cutoff_seq  INTEGER NOT NULL,                 -- 领图时已入库测次的最大 seq
    claimed_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claim_cells (
    claim_id    INTEGER NOT NULL REFERENCES claims(claim_id),
    x           INTEGER NOT NULL,
    y           INTEGER NOT NULL,
    elevation_mm INTEGER,                         -- NULL = 领图时缺测
    PRIMARY KEY (claim_id, x, y)
);

-- 格点触及日志：每次“生效的”入库/撤回在同一事务内为受影响格点写一行。
-- 接边复核缓存据此判断某矩形的相关格域是否被触及；写失败随事务回滚，不留日志。
CREATE TABLE IF NOT EXISTS grid_touches (
    touch_id   INTEGER PRIMARY KEY AUTOINCREMENT, -- 单调水位，缓存只关心 id > built_touch_id
    event      TEXT NOT NULL,                    -- ingest（入库）| withdraw（撤回）
    round_no   TEXT NOT NULL,
    x          INTEGER NOT NULL,
    y          INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grid_touches_cell ON grid_touches(x, y, touch_id);

-- 同一矩形的接边比对缓存：存与差限无关的全量比对记录（JSON），
-- 改差限只需重新过滤；相关格域未被触及时直接复用，不重读原始格点。
CREATE TABLE IF NOT EXISTS seam_review_cache (
    cache_key        TEXT PRIMARY KEY,           -- x_min|x_max|y_min|y_max
    x_min            INTEGER NOT NULL,
    x_max            INTEGER NOT NULL,
    y_min            INTEGER NOT NULL,
    y_max            INTEGER NOT NULL,
    built_touch_id   INTEGER NOT NULL,           -- 计算时 grid_touches 的最大水位
    computed_at      TEXT NOT NULL,
    record_count     INTEGER NOT NULL,
    comparisons_json TEXT NOT NULL                -- 全量候选边比对记录（含无对照标记）
);
"""


def init_db() -> None:
    global _initialized
    with _init_lock:
        if _initialized:
            return
        conn = get_conn()
        try:
            # executescript 会自行提交，且 CREATE TABLE IF NOT EXISTS 可重复执行
            conn.executescript(SCHEMA)
        finally:
            conn.close()
        _initialized = True


@contextmanager
def transaction(conn: sqlite3.Connection, write: bool = False) -> Iterator[sqlite3.Connection]:
    """事务上下文：写事务用 BEGIN IMMEDIATE 立即取写锁；异常统一回滚。"""
    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def utcnow_iso() -> str:
    return _utcnow_iso()
