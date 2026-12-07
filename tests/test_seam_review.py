"""接边复核 API 端到端自测。

覆盖任务口径：
* 至少一端在闭矩形内的横竖邻边枚举；
* 沿用领图取数规则（每格最新未撤回读数），只复核两端有读数且不同测次的边；
* 较早测次在较新一端格点上的同格对照，严格超过差限才报警；
* 无对照边单列；差限边界（等于限值不报警）与参数校验；
* 同一矩形比对缓存复用（改差限不重读原始格点）；
* 入库/撤回触及相关格域（框内格 + 共边框外格）后按当前来源复查，
  高程相同也要重核测次；无关格点（远格、对角外角）不失效；
* 写入失败不破坏既有复核缓存，仍按原数据复核；
* 路径/字段别名与 GET 形式。
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import tempfile

import pytest
from fastapi.testclient import TestClient


RECT = {"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setenv("ELEVATION_DB", os.path.join(tmpdir, "test-seam.db"))
    monkeypatch.setenv("MAX_CELLS", "100")
    import app.config
    import app.db
    import app.main
    importlib.reload(app.config)
    importlib.reload(app.db)
    importlib.reload(app.main)
    app.db._initialized = False
    app.db.init_db()
    with TestClient(app.main.app) as c:
        yield c


def ingest(client, round_no, cells):
    return client.post("/rounds", json={"round_no": round_no, "cells": cells})


def review(client, payload, path="/reviews/seams"):
    return client.post(path, json=payload)


def ingest_seam_dataset(client):
    """A(seq1) 全区 100mm 框架（含 halo）；B(seq2) 覆盖右列并与 A 同格重叠，
    同格差 12/18；C(seq3) 给出两个框外新格，与 B 构成无对照边。"""
    r = ingest(client, "SEAM-A", [
        {"x": -1, "y": 0, "elevation_mm": 100},
        {"x": 0, "y": 0, "elevation_mm": 100},
        {"x": 1, "y": 0, "elevation_mm": 100},
        {"x": -1, "y": 1, "elevation_mm": 100},
        {"x": 0, "y": 1, "elevation_mm": 100},
        {"x": 1, "y": 1, "elevation_mm": 100},
        {"x": 0, "y": -1, "elevation_mm": 100},
        {"x": 0, "y": 2, "elevation_mm": 100},
    ])
    assert r.status_code == 201
    r = ingest(client, "SEAM-B", [
        {"x": 1, "y": 0, "elevation_mm": 112},
        {"x": 1, "y": 1, "elevation_mm": 118},
    ])
    assert r.status_code == 201 and r.json()["seq"] == 2
    r = ingest(client, "SEAM-C", [
        {"x": 2, "y": 0, "elevation_mm": 300},
        {"x": 1, "y": -1, "elevation_mm": 200},
    ])
    assert r.status_code == 201 and r.json()["seq"] == 3


def by_id(edges):
    return {e["edge_id"]: e for e in edges}


# ---------------------------------------------------------------- 口径与输出

def test_seam_review_core_contract(client):
    ingest_seam_dataset(client)
    r = review(client, {**RECT, "limit_mm": 10})
    assert r.status_code == 200
    b = r.json()

    assert b["x_min"] == 0 and b["x_max"] == 1 and b["y_min"] == 0 and b["y_max"] == 1
    assert b["limit_mm"] == 10
    assert b["cache_hit"] is False
    assert b["snapshot_touch_id"] == 12  # 8 + 2 + 2 个格点触及
    assert b["candidate_edge_count"] == 4
    assert b["compared_edge_count"] == 2
    assert b["within_limit_count"] == 0
    assert b["suspect_count"] == 2
    assert b["uncompared_count"] == 2

    suspects = by_id(b["suspect_edges"])
    assert set(suspects) == {"H:0:0", "H:0:1"}

    h00 = suspects["H:0:0"]
    assert h00["orientation"] == "horizontal"
    assert (h00["x1"], h00["y1"], h00["x2"], h00["y2"]) == (0, 0, 1, 0)
    assert h00["endpoints"] == [
        {"x": 0, "y": 0, "round_no": "SEAM-A", "elevation_mm": 100},
        {"x": 1, "y": 0, "round_no": "SEAM-B", "elevation_mm": 112},
    ]
    assert h00["round_no_1"] == "SEAM-A" and h00["round_no_2"] == "SEAM-B"
    assert h00["earlier_round_no"] == "SEAM-A"
    assert h00["newer_round_no"] == "SEAM-B"
    # 对照发生在较新来源 B 的端点 (1,0)：A 在该格也有读数 100
    assert h00["compare_point"] == {"x": 1, "y": 0}
    assert (h00["compare_x"], h00["compare_y"]) == (1, 0)
    assert h00["earlier_elevation_mm"] == 100
    assert h00["newer_elevation_mm"] == 112
    assert h00["diff_mm"] == 12
    assert h00["difference_mm"] == 12 and h00["abs_diff_mm"] == 12
    assert h00["reference_elevation_mm"] == 100
    assert h00["comparison_elevation_mm"] == 112
    assert h00["round_nos"] == ["SEAM-A", "SEAM-B"]
    assert h00["elevations_mm"] == [100, 112]
    assert h00["status"] == "suspect" and h00["is_suspect"] is True

    h01 = suspects["H:0:1"]
    assert h01["compare_point"] == {"x": 1, "y": 1}
    assert h01["earlier_elevation_mm"] == 100
    assert h01["newer_elevation_mm"] == 118
    assert h01["diff_mm"] == 18

    no_ref = by_id(b["uncompared_edges"])
    assert set(no_ref) == {"H:1:0", "V:1:-1"}

    h10 = no_ref["H:1:0"]
    assert (h10["x1"], h10["y1"], h10["x2"], h10["y2"]) == (1, 0, 2, 0)
    assert h10["round_no_1"] == "SEAM-B" and h10["round_no_2"] == "SEAM-C"
    assert h10["earlier_round_no"] == "SEAM-B"
    assert h10["newer_round_no"] == "SEAM-C"
    assert h10["compare_point"] == {"x": 2, "y": 0}  # 较新来源 C 的端点
    assert h10["earlier_elevation_mm"] is None
    assert h10["newer_elevation_mm"] == 300
    assert h10["diff_mm"] is None
    assert h10["status"] == "uncompared"

    v1m1 = no_ref["V:1:-1"]
    # 规范顺序下下端点 (1,-1) 是 C（较新），上端点 (1,0) 是 B（较早）
    assert (v1m1["x1"], v1m1["y1"], v1m1["x2"], v1m1["y2"]) == (1, -1, 1, 0)
    assert v1m1["round_no_1"] == "SEAM-C" and v1m1["round_no_2"] == "SEAM-B"
    assert v1m1["earlier_round_no"] == "SEAM-B"
    assert v1m1["newer_round_no"] == "SEAM-C"
    assert v1m1["compare_point"] == {"x": 1, "y": -1}
    assert v1m1["endpoints"][0]["elevation_mm"] == 200
    assert v1m1["endpoints"][1]["elevation_mm"] == 112

    # 全量边清单与两个分桶一致
    assert len(b["edges"]) == 4
    assert {e["edge_id"]: e["status"] for e in b["edges"]} == {
        "H:0:0": "suspect",
        "H:0:1": "suspect",
        "H:1:0": "uncompared",
        "V:1:-1": "uncompared",
    }


def test_limit_is_strict_and_paths_and_validation(client):
    ingest_seam_dataset(client)

    # 差值 12 恰好等于限值 12 -> 不报警（“超过”为严格大于）
    b = review(client, {**RECT, "limit_mm": 12}).json()
    assert b["suspect_count"] == 1
    assert set(by_id(b["suspect_edges"])) == {"H:0:1"}

    # 限值 18 覆盖两笔差值
    b = review(client, {**RECT, "limit_mm": 18}).json()
    assert b["suspect_count"] == 0
    assert b["compared_edge_count"] == 2  # 比对数据仍在
    assert b["within_limit_count"] == 2

    # 限值 0：任何正差都报警
    b = review(client, {**RECT, "limit_mm": 0}).json()
    assert b["suspect_count"] == 2

    # 差限别名 tolerance_mm + 兼容路径
    r = review(client, {**RECT, "tolerance_mm": 10}, path="/maps/seam-reviews")
    assert r.status_code == 200 and r.json()["suspect_count"] == 2
    r = review(client, {**RECT, "limit_mm": 0}, path="/seam-reviews")
    assert r.status_code == 200 and r.json()["suspect_count"] == 2

    # GET 查询参数形式
    r = client.get("/reviews/seams", params={**RECT, "limit_mm": 10})
    assert r.status_code == 200 and r.json()["suspect_count"] == 2

    # 校验：负差限 / 缺差限 / 非法矩形 / 超格数上限
    assert review(client, {**RECT, "limit_mm": -1}).status_code == 422
    assert review(client, RECT).status_code == 422
    assert review(client, {"x_min": 1, "x_max": 0, "y_min": 0, "y_max": 1,
                           "limit_mm": 0}).status_code == 422
    assert review(client, {"x_min": 0, "x_max": 10, "y_min": 0, "y_max": 10,
                           "limit_mm": 0}).status_code == 422  # 121 > MAX_CELLS=100
    assert client.get("/reviews/seams", params={**RECT, "limit_mm": -1}).status_code == 422


def test_empty_database_review_and_cache_row(client):
    r = review(client, {**RECT, "limit_mm": 50})
    assert r.status_code == 200
    b = r.json()
    assert b["cache_hit"] is False
    assert b["candidate_edge_count"] == 0
    assert b["suspect_count"] == 0 and b["uncompared_count"] == 0
    assert b["suspect_edges"] == [] and b["uncompared_edges"] == [] and b["edges"] == []

    r2 = review(client, {**RECT, "limit_mm": 0})
    assert r2.status_code == 200 and r2.json()["cache_hit"] is True

    conn = sqlite3.connect(os.environ["ELEVATION_DB"])
    try:
        n = conn.execute("SELECT COUNT(*) FROM seam_review_cache").fetchone()[0]
        assert n == 1
        row = conn.execute(
            "SELECT built_touch_id, record_count FROM seam_review_cache "
            "WHERE cache_key = ?", ("0|1|0|1",),
        ).fetchone()
        assert row == (0, 0)
    finally:
        conn.close()


# ---------------------------------------------------------------- 缓存复用

def test_same_rectangle_limit_change_reuses_comparison_data(client, monkeypatch):
    from app import storage as storage_mod

    ingest_seam_dataset(client)

    calls = {"n": 0}
    original = storage_mod.compute_seam_comparisons

    def counting_compute(conn, x_min, x_max, y_min, y_max):
        calls["n"] += 1
        return original(conn, x_min, x_max, y_min, y_max)

    monkeypatch.setattr(storage_mod, "compute_seam_comparisons", counting_compute)

    r1 = review(client, {**RECT, "limit_mm": 5})
    assert r1.status_code == 200
    assert r1.json()["cache_hit"] is False
    assert calls["n"] == 1  # 首次必须重读原始格点计算

    # 同一矩形改差限：直接用已有比对数据，不再调原始格点计算
    r2 = review(client, {**RECT, "limit_mm": 10})
    b2 = r2.json()
    assert b2["cache_hit"] is True and calls["n"] == 1
    # limit=10 时 diff 12/18 均严格大于 10 -> 2 条
    assert b2["suspect_count"] == 2

    r3 = review(client, {**RECT, "limit_mm": 12})
    b3 = r3.json()
    assert b3["cache_hit"] is True and calls["n"] == 1
    assert b3["suspect_count"] == 1  # 仅 diff 18

    r4 = review(client, {**RECT, "limit_mm": 100})
    assert r4.json()["cache_hit"] is True and calls["n"] == 1
    assert r4.json()["suspect_count"] == 0

    # 不同矩形是另一个缓存键，需要重新计算
    r5 = review(client, {"x_min": 0, "x_max": 0, "y_min": 0, "y_max": 0,
                         "limit_mm": 0})
    assert r5.status_code == 200
    assert r5.json()["cache_hit"] is False and calls["n"] == 2

    conn = sqlite3.connect(os.environ["ELEVATION_DB"])
    try:
        keys = {r[0] for r in conn.execute("SELECT cache_key FROM seam_review_cache")}
        assert keys == {"0|1|0|1", "0|0|0|0"}
    finally:
        conn.close()


def test_touch_outside_footprint_keeps_cache(client, monkeypatch):
    from app import storage as storage_mod

    ingest_seam_dataset(client)
    first = review(client, {**RECT, "limit_mm": 10}).json()
    assert first["suspect_count"] == 2

    calls = {"n": 0}
    original = storage_mod.compute_seam_comparisons

    def counting_compute(conn, x_min, x_max, y_min, y_max):
        calls["n"] += 1
        return original(conn, x_min, x_max, y_min, y_max)

    monkeypatch.setattr(storage_mod, "compute_seam_comparisons", counting_compute)

    # 远处格点入库：与本矩形相关格域无关
    assert ingest(client, "SEAM-FAR", [{"x": 50, "y": 50, "elevation_mm": 1}]).status_code == 201
    # 对角外角点 (-1,-1) 不与框内格共边（只连到 halo 格），也不在 F(R) 内
    assert ingest(client, "SEAM-DIAG", [{"x": -1, "y": -1, "elevation_mm": 5}]).status_code == 201

    b = review(client, {**RECT, "limit_mm": 10}).json()
    assert b["cache_hit"] is True
    assert calls["n"] == 0
    assert b["suspect_count"] == 2  # 结果仍为原比对数据


# ---------------------------------------------------------------- 失效与交错

def test_equal_elevation_ingest_still_rechecks_round_pair(client):
    ingest_seam_dataset(client)
    assert review(client, {**RECT, "limit_mm": 0}).json()["suspect_count"] == 2

    # 新测次 D 在框内格 (0,0) 写与 A 完全相同的高程 100（高程没变）
    r = ingest(client, "SEAM-D", [{"x": 0, "y": 0, "elevation_mm": 100}])
    assert r.status_code == 201 and r.json()["seq"] == 4

    b = review(client, {**RECT, "limit_mm": 0}).json()
    assert b["cache_hit"] is False  # 触及框内格 -> 按当前来源复查
    assert b["candidate_edge_count"] == 7
    assert b["compared_edge_count"] == 4
    assert b["suspect_count"] == 1
    assert b["uncompared_count"] == 3

    assert set(by_id(b["suspect_edges"])) == {"H:0:1"}
    assert b["suspect_edges"][0]["diff_mm"] == 18

    no_ref = by_id(b["uncompared_edges"])
    assert set(no_ref) == {"H:0:0", "H:1:0", "V:1:-1"}
    # H:0:0 原 A/B 报警边因 (0,0) 来源换成 D 而变为 B/D 无对照边
    h00 = no_ref["H:0:0"]
    assert h00["earlier_round_no"] == "SEAM-B"
    assert h00["newer_round_no"] == "SEAM-D"
    assert h00["compare_point"] == {"x": 0, "y": 0}
    assert h00["diff_mm"] is None

    # (0,0) 换源还影响其另外三条邻边；A/D 同高程 diff=0，仍须核对测次
    all_edges = by_id(b["edges"])
    for edge_id in ("H:-1:0", "V:0:-1", "V:0:0"):
        e = all_edges[edge_id]
        assert e["status"] == "within_limit" and e["diff_mm"] == 0
        assert {e["earlier_round_no"], e["newer_round_no"]} == {"SEAM-A", "SEAM-D"}
        assert e["earlier_elevation_mm"] == 100 and e["newer_elevation_mm"] == 100


def test_halo_outside_cell_touch_triggers_recheck(client):
    ingest_seam_dataset(client)
    # 初始 H:-1:0 两端都是 A（(-1,0) halo 与框内 (0,0)），不构成跨测次边
    b0 = review(client, {**RECT, "limit_mm": 0}).json()
    assert "H:-1:0" not in by_id(b0["edges"])

    # 新测次 H 覆盖框外共边格 (-1,0)，高程 105（与 A 的 100 差 5）
    assert ingest(client, "SEAM-H", [{"x": -1, "y": 0, "elevation_mm": 105}]).status_code == 201

    b = review(client, {**RECT, "limit_mm": 0}).json()
    assert b["cache_hit"] is False
    e = by_id(b["edges"])["H:-1:0"]
    assert e["status"] == "suspect"
    assert e["orientation"] == "horizontal"
    assert e["round_no_1"] == "SEAM-H" and e["round_no_2"] == "SEAM-A"
    assert e["earlier_round_no"] == "SEAM-A" and e["newer_round_no"] == "SEAM-H"
    assert e["compare_point"] == {"x": -1, "y": 0}
    assert e["earlier_elevation_mm"] == 100   # A 在较新端点 (-1,0) 的对照读数
    assert e["newer_elevation_mm"] == 105
    assert e["diff_mm"] == 5

    # 限值 10 时该边不报警（复用/重算后的同一比对数据重新过滤）
    b2 = review(client, {**RECT, "limit_mm": 10}).json()
    assert b2["cache_hit"] is True
    assert by_id(b2["edges"])["H:-1:0"]["status"] == "within_limit"


def test_withdraw_invalidates_and_rechecks_current_sources(client):
    ingest_seam_dataset(client)
    assert review(client, {**RECT, "limit_mm": 0}).json()["suspect_count"] == 2

    r = client.post("/rounds/withdraw", json={"round_no": "SEAM-B"})
    assert r.status_code == 200 and r.json()["already_withdrawn"] is False

    b = review(client, {**RECT, "limit_mm": 0}).json()
    assert b["cache_hit"] is False
    # B 撤回后右列回退 A：原两条报警边变成 A/A 同测次而退出复核；
    # 只剩 C 与 A 在 (2,0)/(1,-1) 两处无对照边
    assert b["candidate_edge_count"] == 2
    assert b["compared_edge_count"] == 0
    assert b["suspect_count"] == 0
    assert b["uncompared_count"] == 2
    no_ref = by_id(b["uncompared_edges"])
    assert set(no_ref) == {"H:1:0", "V:1:-1"}
    for e in no_ref.values():
        assert e["earlier_round_no"] == "SEAM-A"
        assert e["newer_round_no"] == "SEAM-C"

    # 撤回不存在的测次 -> 404，不产生触及，缓存仍可复用
    assert client.post("/rounds/withdraw", json={"round_no": "NOPE"}).status_code == 404
    b2 = review(client, {**RECT, "limit_mm": 0}).json()
    assert b2["cache_hit"] is True
    assert b2["uncompared_count"] == 2

    # 重复撤回 B 幂等且不再产生新触及
    r = client.post("/rounds/withdraw", json={"round_no": "SEAM-B"})
    assert r.status_code == 200 and r.json()["already_withdrawn"] is True
    b3 = review(client, {**RECT, "limit_mm": 0}).json()
    assert b3["cache_hit"] is True


def test_failed_write_still_reviews_on_original_data(client):
    ingest_seam_dataset(client)
    b1 = review(client, {**RECT, "limit_mm": 10}).json()
    assert b1["cache_hit"] is False and b1["suspect_count"] == 2

    # 重复测次号入库失败：整批回滚，触及日志与缓存失效都不应发生
    r = ingest(client, "SEAM-A", [{"x": 0, "y": 0, "elevation_mm": 999}])
    assert r.status_code == 409
    assert client.get("/health").status_code == 200

    b2 = review(client, {**RECT, "limit_mm": 10}).json()
    assert b2["cache_hit"] is True  # 失败写入未触及缓存水位
    assert b2["suspect_count"] == 2
    assert by_id(b2["suspect_edges"])["H:0:0"]["newer_elevation_mm"] == 112

    # 失败事务不占用 seq：新测次仍取 seq=4
    r = ingest(client, "SEAM-E", [{"x": 7, "y": 7, "elevation_mm": 1}])
    assert r.status_code == 201 and r.json()["seq"] == 4
    # 远格写入不影响本矩形缓存
    b3 = review(client, {**RECT, "limit_mm": 10}).json()
    assert b3["cache_hit"] is True and b3["suspect_count"] == 2
