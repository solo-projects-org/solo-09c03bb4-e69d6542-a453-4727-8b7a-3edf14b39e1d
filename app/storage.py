"""业务逻辑层：入库、撤回、矩形领图、查订正、接边复核。

所有方法均在调用方给定的单个事务内执行，保证一次请求内的多条
SELECT 读到同一份已提交快照（WAL 读快照 / IMMEDIATE 写锁）。
"""
from __future__ import annotations

import json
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
        # 触及日志与入库同事务：入库生效即记录本测次全部格点，
        # 供接边复核缓存按矩形相关格域判断失效；事务回滚则日志一并消失。
        now = db.utcnow_iso()
        conn.executemany(
            "INSERT INTO grid_touches(event, round_no, x, y, created_at) "
            "VALUES ('ingest', ?, ?, ?, ?)",
            [(round_no, x, y, now) for x, y, _mm in cells],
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
    # 撤回生效：该测次曾有的全部格点都属于“被触及”的格域，
    # 接边复核须按当前来源重新核对（即使回退后高程相同，测次配对也要重算）。
    grid_rows = conn.execute(
        "SELECT x, y FROM grids WHERE round_no = ?", (round_no,)
    ).fetchall()
    now = db.utcnow_iso()
    conn.executemany(
        "INSERT INTO grid_touches(event, round_no, x, y, created_at) "
        "VALUES ('withdraw', ?, ?, ?, ?)",
        [(round_no, row["x"], row["y"], now) for row in grid_rows],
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


# ================================================================ 接边复核

SEAM_HORIZONTAL = "horizontal"   # 横边：(x,y)-(x+1,y)
SEAM_VERTICAL = "vertical"       # 竖边：(x,y)-(x,y+1)


def seam_cache_key(x_min: int, x_max: int, y_min: int, y_max: int) -> str:
    """同一矩形的缓存键（差限不参与键：比对数据与限值无关）。"""
    return f"{x_min}|{x_max}|{y_min}|{y_max}"


def footprint_params(x_min: int, x_max: int, y_min: int, y_max: int) -> dict:
    """复核相关格域 F(R) 的绑定参数。

    F(R) = 框内格 + 与框内格共边的框外格（一圈四邻域 halo，
    不含对角外角点——那些格不可能成为受检边的端点或同格对照点）。
    """
    return {
        "x_min": x_min, "x_max": x_max,
        "y_min": y_min, "y_max": y_max,
        "x_lo": x_min - 1, "x_hi": x_max + 1,
        "y_lo": y_min - 1, "y_hi": y_max + 1,
    }


FOOTPRINT_SQL = """
    (
        (x BETWEEN :x_min AND :x_max AND y BETWEEN :y_min AND :y_max)
        OR (y BETWEEN :y_min AND :y_max AND x IN (:x_lo, :x_hi))
        OR (x BETWEEN :x_min AND :x_max AND y IN (:y_lo, :y_hi))
    )
"""


def enumerate_seam_edges(
    x_min: int, x_max: int, y_min: int, y_max: int,
) -> list[tuple[str, int, int, int, int]]:
    """枚举至少一端在闭矩形内的全部单位横竖邻边。

    返回规范端点顺序（横边左->右、竖边下->上）的
    (orientation, x1, y1, x2, y2) 列表。
    """
    edges: list[tuple[str, int, int, int, int]] = []
    # 横边 H(x,y)=(x,y)-(x+1,y)：框内 y 行；左端点 x 可取 x_min-1..x_max
    for y in range(y_min, y_max + 1):
        for x in range(x_min - 1, x_max + 1):
            edges.append((SEAM_HORIZONTAL, x, y, x + 1, y))
    # 竖边 V(x,y)=(x,y)-(x,y+1)：框内 x 列；下端点 y 可取 y_min-1..y_max
    for y in range(y_min - 1, y_max + 1):
        for x in range(x_min, x_max + 1):
            edges.append((SEAM_VERTICAL, x, y, x, y + 1))
    return edges


LATEST_SOURCE_SQL = """
    SELECT g.x AS x, g.y AS y,
           g.elevation_mm AS elevation_mm,
           g.round_no AS round_no, r.seq AS seq
    FROM grids g
    JOIN rounds r ON r.round_no = g.round_no
    WHERE g.x BETWEEN :bb_xmin AND :bb_xmax
      AND g.y BETWEEN :bb_ymin AND :bb_ymax
      AND r.withdrawn = 0
      AND NOT EXISTS (
          SELECT 1
          FROM grids g2
          JOIN rounds r2 ON r2.round_no = g2.round_no
          WHERE g2.x = g.x AND g2.y = g.y
            AND r2.withdrawn = 0
            AND r2.seq > r.seq
      )
"""


def compute_seam_comparisons(
    conn: sqlite3.Connection,
    x_min: int, x_max: int, y_min: int, y_max: int,
) -> list[dict]:
    """在当前事务快照内重读原始格点，构建与差限无关的全量边比对记录。

    取数沿用领图规则：每个格点取未撤回测次中 seq 最大的一笔读数作为
    当前来源；只保留两端都有读数且来源测次不同的边。对每条这样的边，
    以较早测次（seq 较小）在较新来源端点格点上的读数作同格对照：
    较早测次在该格无读数时 diff_mm=None（没有对照）。
    """
    rows = conn.execute(
        LATEST_SOURCE_SQL,
        {
            "bb_xmin": x_min - 1, "bb_xmax": x_max + 1,
            "bb_ymin": y_min - 1, "bb_ymax": y_max + 1,
        },
    ).fetchall()
    source: dict[tuple[int, int], dict] = {
        (r["x"], r["y"]): {
            "round_no": r["round_no"],
            "seq": r["seq"],
            "elevation_mm": r["elevation_mm"],
        }
        for r in rows
    }

    records: list[dict] = []
    for orientation, x1, y1, x2, y2 in enumerate_seam_edges(
        x_min, x_max, y_min, y_max
    ):
        p = (x1, y1)
        q = (x2, y2)
        src_p = source.get(p)
        src_q = source.get(q)
        # 两端都要有当前读数
        if src_p is None or src_q is None:
            continue
        # 两端当前来源必须来自不同测次（同测次内部接边不是拼图接边）
        if src_p["round_no"] == src_q["round_no"]:
            continue

        if src_p["seq"] < src_q["seq"]:
            # p 端来源较早、q 端来源较新：对照格点是较新来源所在的 q
            earlier, newer = src_p, src_q
            newer_point = q
        else:
            # q 端来源较早、p 端来源较新：对照格点是较新来源所在的 p
            earlier, newer = src_q, src_p
            newer_point = p
        nx, ny = newer_point

        # 较早测次在“较新一端格点”上的高程 —— 同格对照的另一笔
        ref_row = conn.execute(
            "SELECT elevation_mm FROM grids WHERE round_no = ? AND x = ? AND y = ?",
            (earlier["round_no"], nx, ny),
        ).fetchone()
        earlier_mm = ref_row["elevation_mm"] if ref_row is not None else None
        newer_mm = newer["elevation_mm"]
        diff_mm = abs(newer_mm - earlier_mm) if earlier_mm is not None else None

        records.append({
            "edge_id": f"{'H' if orientation == SEAM_HORIZONTAL else 'V'}:{x1}:{y1}",
            "orientation": orientation,
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "endpoints": [
                {"x": x1, "y": y1,
                 "round_no": src_p["round_no"], "elevation_mm": src_p["elevation_mm"]},
                {"x": x2, "y": y2,
                 "round_no": src_q["round_no"], "elevation_mm": src_q["elevation_mm"]},
            ],
            "round_no_1": src_p["round_no"],
            "round_no_2": src_q["round_no"],
            "earlier_round_no": earlier["round_no"],
            "newer_round_no": newer["round_no"],
            "compare_point": {"x": nx, "y": ny},
            "compare_x": nx,
            "compare_y": ny,
            "earlier_elevation_mm": earlier_mm,
            "newer_elevation_mm": newer_mm,
            "diff_mm": diff_mm,
        })

    records.sort(key=lambda r: (r["x1"], r["y1"], r["x2"], r["y2"]))
    return records


def _edge_view(record: dict, status: str) -> dict:
    """把缓存记录塑造成对外响应项；附带少量同义键便于不同调用方取值。"""
    view = dict(record)
    diff = record["diff_mm"]
    view.update({
        "status": status,                 # suspect | within_limit | uncompared
        "is_suspect": status == "suspect",
        "difference_mm": diff,             # diff_mm 的同义名
        "abs_diff_mm": diff,
        "reference_elevation_mm": record["earlier_elevation_mm"],
        "comparison_elevation_mm": record["newer_elevation_mm"],
        "round_nos": [record["earlier_round_no"], record["newer_round_no"]],
        "elevations_mm": [
            record["earlier_elevation_mm"], record["newer_elevation_mm"],
        ],
    })
    return view


def assemble_seam_review(
    x_min: int, x_max: int, y_min: int, y_max: int,
    limit_mm: int, records: list[dict], cache_hit: bool, watermark: int,
) -> dict:
    """按本次差限对全量比对记录做过滤（纯内存，不碰原始格点）。"""
    suspect_edges: list[dict] = []
    uncompared_edges: list[dict] = []
    all_edges: list[dict] = []
    compared_count = 0

    for record in records:
        diff = record["diff_mm"]
        if diff is None:
            status = "uncompared"
        elif diff > limit_mm:  # 严格“超过”：恰好等于限值不算疑似
            status = "suspect"
            compared_count += 1
        else:
            status = "within_limit"
            compared_count += 1
        edge = _edge_view(record, status)
        all_edges.append(edge)
        if status == "suspect":
            suspect_edges.append(edge)
        elif status == "uncompared":
            uncompared_edges.append(edge)

    return {
        "x_min": x_min, "x_max": x_max,
        "y_min": y_min, "y_max": y_max,
        "limit_mm": limit_mm,
        "cache_hit": cache_hit,
        "snapshot_touch_id": watermark,
        "candidate_edge_count": len(records),
        "compared_edge_count": compared_count,
        "within_limit_count": compared_count - len(suspect_edges),
        "suspect_count": len(suspect_edges),
        "uncompared_count": len(uncompared_edges),
        "suspect_edges": suspect_edges,
        "uncompared_edges": uncompared_edges,
        "edges": all_edges,
    }


def review_seams(
    conn: sqlite3.Connection,
    x_min: int, x_max: int, y_min: int, y_max: int,
    limit_mm: int,
) -> dict:
    """接边复核入口（调用方已开事务，全程同一份已提交快照）。

    缓存策略：
    * 缓存键只含矩形；缓存内容是与差限无关的全量比对记录。
    * 若缓存水位之后、相关格域 F(R) 内没有任何生效触及，直接复用缓存
      （改差限也只在 assemble 阶段过滤）。
    * 否则重读原始格点重算，并 UPSERT 缓存。触及判定只看 grid_touches
      坐标，不看高程是否变化——高程相同也要重新核对测次配对。
    """
    key = seam_cache_key(x_min, x_max, y_min, y_max)
    cached = conn.execute(
        "SELECT * FROM seam_review_cache WHERE cache_key = ?", (key,)
    ).fetchone()

    records: Optional[list[dict]] = None
    cache_hit = False
    watermark = 0

    if cached is not None:
        stale = conn.execute(
            f"SELECT 1 FROM grid_touches "
            f"WHERE touch_id > :built_touch_id AND {FOOTPRINT_SQL} LIMIT 1",
            {"built_touch_id": cached["built_touch_id"],
             **footprint_params(x_min, x_max, y_min, y_max)},
        ).fetchone()
        if stale is None:
            records = json.loads(cached["comparisons_json"])
            cache_hit = True
            watermark = cached["built_touch_id"]

    if records is None:
        watermark = conn.execute(
            "SELECT COALESCE(MAX(touch_id), 0) AS m FROM grid_touches"
        ).fetchone()["m"]
        records = compute_seam_comparisons(
            conn, x_min, x_max, y_min, y_max
        )
        conn.execute(
            """
            INSERT INTO seam_review_cache(
                cache_key, x_min, x_max, y_min, y_max,
                built_touch_id, computed_at, record_count, comparisons_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                x_min = excluded.x_min,
                x_max = excluded.x_max,
                y_min = excluded.y_min,
                y_max = excluded.y_max,
                built_touch_id = excluded.built_touch_id,
                computed_at = excluded.computed_at,
                record_count = excluded.record_count,
                comparisons_json = excluded.comparisons_json
            """,
            (
                key, x_min, x_max, y_min, y_max,
                watermark, db.utcnow_iso(), len(records),
                json.dumps(records, ensure_ascii=False),
            ),
        )

    return assemble_seam_review(
        x_min, x_max, y_min, y_max, limit_mm,
        records, cache_hit, watermark,
    )
