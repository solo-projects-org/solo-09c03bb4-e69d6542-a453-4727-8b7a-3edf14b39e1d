"""业务逻辑层：入库、撤回、矩形领图、查订正。

所有方法均在调用方给定的单个事务内执行，保证一次请求内的多条
SELECT 读到同一份已提交快照（WAL 读快照 / IMMEDIATE 写锁）。
"""
from __future__ import annotations

import sqlite3
from typing import Optional

from . import db


class ConflictError(Exception):
    """唯一性冲突（重复测次号、同测次内重复格坐标）。"""


class NotFoundError(Exception):
    """目标记录不存在（如领取号查无此图）。"""


# ---------------------------------------------------------------- 入库 / 撤回

def insert_round(
    conn: sqlite3.Connection,
    round_no: str,
    cells: list[tuple[int, int, int]],
) -> int:
    """整批入库一个测次，返回其收件顺序号 seq。

    任一约束冲突整体回滚，库内不留半成品。
    """
    try:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM rounds").fetchone()
        next_seq = row["m"] + 1
        conn.execute(
            "INSERT INTO rounds(round_no, seq, received_at, withdrawn) VALUES (?, ?, ?, 0)",
            (round_no, next_seq, db.utcnow_iso()),
        )
        conn.executemany(
            "INSERT INTO grids(round_no, x, y, elevation_mm) VALUES (?, ?, ?, ?)",
            [(round_no, x, y, mm) for x, y, mm in cells],
        )
    except sqlite3.IntegrityError as exc:
        raise ConflictError(str(exc)) from exc
    return next_seq


def withdraw_round(conn: sqlite3.Connection, round_no: str) -> bool:
    """撤回测次；返回 False 表示此前已撤回（重复撤回不重复生效）。

    测次不存在抛 NotFoundError。
    """
    row = conn.execute(
        "SELECT withdrawn FROM rounds WHERE round_no = ?", (round_no,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"round_no 不存在: {round_no}")
    if row["withdrawn"] == 1:
        return False
    conn.execute("UPDATE rounds SET withdrawn = 1 WHERE round_no = ?", (round_no,))
    # withdrawals 主键冲突仅可能在并发首撤竞争时出现，交由事务回滚处理
    conn.execute(
        "INSERT INTO withdrawals(round_no, withdrawn_at) VALUES (?, ?)",
        (round_no, db.utcnow_iso()),
    )
    return True


# ---------------------------------------------------------------- 矩形读取

def latest_elevation_sql() -> str:
    """矩形内每格“最新未撤回读数”的查询片段。

    每格取未撤回测次中收件序号最大者；没有任何合格读数则不产出行
    （由调用方补 NULL = 缺测）。:cutoff_seq 命名参数由调用方按需绑定；
    外层与 NOT EXISTS 子查询必须施加同一边界，否则领图后入库的测次
    会把 cutoff 内的正确读数误判为“已被更新”而过滤掉。
    """
    return """
        SELECT g.x AS x, g.y AS y, g.elevation_mm AS elevation_mm
        FROM grids g
        JOIN rounds r ON r.round_no = g.round_no
        WHERE g.x BETWEEN :x_min AND :x_max
          AND g.y BETWEEN :y_min AND :y_max
          AND r.withdrawn = 0
          {outer_cutoff}
          AND NOT EXISTS (
              SELECT 1
              FROM grids g2
              JOIN rounds r2 ON r2.round_no = g2.round_no
              WHERE g2.x = g.x AND g2.y = g.y
                AND r2.withdrawn = 0
                AND r2.seq > r.seq
                {inner_cutoff}
          )
    """


def _rectangle_params(x_min: int, x_max: int, y_min: int, y_max: int,
                      cutoff_seq: Optional[int] = None) -> tuple[str, dict]:
    params = {"x_min": x_min, "x_max": x_max, "y_min": y_min, "y_max": y_max}
    if cutoff_seq is not None:
        # 只统计领图时已入库（seq <= cutoff）的测次，内外层同一边界
        sql = latest_elevation_sql().format(
            outer_cutoff="AND r.seq <= :cutoff_seq",
            inner_cutoff="AND r2.seq <= :cutoff_seq",
        )
        params["cutoff_seq"] = cutoff_seq
    else:
        sql = latest_elevation_sql().format(outer_cutoff="", inner_cutoff="")
    return sql, params


def create_claim(
    conn: sqlite3.Connection,
    x_min: int,
    x_max: int,
    y_min: int,
    y_max: int,
) -> dict:
    """矩形领图：生成领取号并冻结底图快照。"""
    # 领取时刻“已入库”的边界 = 当前最大 seq（同一事务快照内读取）
    cutoff_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM rounds").fetchone()
    cutoff_seq = cutoff_row["m"]

    cur = conn.execute(
        "INSERT INTO claims(x_min, x_max, y_min, y_max, cutoff_seq, claimed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (x_min, x_max, y_min, y_max, cutoff_seq, db.utcnow_iso()),
    )
    claim_id = cur.lastrowid

    sql, params = _rectangle_params(x_min, x_max, y_min, y_max)
    latest = {
        (r["x"], r["y"]): r["elevation_mm"]
        for r in conn.execute(sql, params).fetchall()
    }

    # 全量落格：无读数的格写 NULL（缺测），保证订正时缺测也能参与比较
    snapshot_rows = []
    cells = []
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            mm = latest.get((x, y))  # 键不存在即缺测；elevation_mm 列为 NOT NULL
            snapshot_rows.append((claim_id, x, y, mm))
            cells.append({"x": x, "y": y, "elevation_mm": mm,
                          "is_missing": (x, y) not in latest})
    conn.executemany(
        "INSERT INTO claim_cells(claim_id, x, y, elevation_mm) VALUES (?, ?, ?, ?)",
        snapshot_rows,
    )
    return {
        "claim_id": claim_id,
        "x_min": x_min, "x_max": x_max, "y_min": y_min, "y_max": y_max,
        "cutoff_seq": cutoff_seq,
        "cells": cells,
    }


def get_corrections(conn: sqlite3.Connection, claim_id: int) -> dict:
    """凭领取号查订正。

    合格测次 = 领图时已入库（seq <= cutoff_seq）且查询时仍未撤回；
    取每格最新值与冻结底图逐格比较，缺测（None）同样参与比较，
    仅列出发生变化的格。
    """
    claim = conn.execute(
        "SELECT * FROM claims WHERE claim_id = ?", (claim_id,)
    ).fetchone()
    if claim is None:
        raise NotFoundError(f"claim_id 不存在: {claim_id}")

    sql, params = _rectangle_params(
        claim["x_min"], claim["x_max"], claim["y_min"], claim["y_max"],
        cutoff_seq=claim["cutoff_seq"],
    )
    current = {
        (r["x"], r["y"]): r["elevation_mm"]
        for r in conn.execute(sql, params).fetchall()
    }

    old_rows = conn.execute(
        "SELECT x, y, elevation_mm FROM claim_cells WHERE claim_id = ? ORDER BY x, y",
        (claim_id,),
    ).fetchall()

    changes = []
    for row in old_rows:
        key = (row["x"], row["y"])
        old_mm = row["elevation_mm"]
        had_reading = key in current
        new_mm = current[key] if had_reading else None
        # old_mm is None 表示领图时缺测；new 侧用 had_reading 区分缺测
        old_missing = old_mm is None
        new_missing = not had_reading
        if old_mm != new_mm or old_missing != new_missing:
            changes.append({
                "x": row["x"], "y": row["y"],
                "old_elevation_mm": old_mm,
                "old_is_missing": old_missing,
                "new_elevation_mm": new_mm,
                "new_is_missing": new_missing,
            })

    return {
        "claim_id": claim_id,
        "x_min": claim["x_min"], "x_max": claim["x_max"],
        "y_min": claim["y_min"], "y_max": claim["y_max"],
        "cutoff_seq": claim["cutoff_seq"],
        "change_count": len(changes),
        "changes": changes,
    }
