"""端到端自测：通过 FastAPI TestClient 覆盖全部需求点。"""
from __future__ import annotations

import importlib
import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    monkeypatch.setenv("ELEVATION_DB", os.path.join(tmpdir, "test.db"))
    monkeypatch.setenv("MAX_CELLS", "100")
    # 配置在导入时读取，需重载模块链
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


def test_ingest_unique_round_no_and_cells(client):
    r = ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 10}])
    assert r.status_code == 201 and r.json()["seq"] == 1

    # 测次号唯一
    r = ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 11}])
    assert r.status_code == 409

    # 同测次内格坐标唯一（请求体层面）
    r = client.post("/rounds", json={
        "round_no": "R2",
        "cells": [{"x": 1, "y": 1, "elevation_mm": 1},
                  {"x": 1, "y": 1, "elevation_mm": 2}],
    })
    assert r.status_code == 422


def test_ingest_failure_leaves_no_partial_data(client):
    # R1 先入库成功
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 10}])
    # R2 含重复测次号 -> 整批失败
    r = ingest(client, "R2-DUP", [])  # 空 cells 先被模型挡下
    assert r.status_code == 422
    r = ingest(client, "R1", [{"x": 9, "y": 9, "elevation_mm": 1}])
    assert r.status_code == 409
    # 失败后服务照常供数，且 seq 未被失败事务占用
    r = ingest(client, "R3", [{"x": 9, "y": 9, "elevation_mm": 5}])
    assert r.status_code == 201 and r.json()["seq"] == 2


def test_claim_latest_unwithdrawn_and_missing(client):
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 100},
                          {"x": 0, "y": 1, "elevation_mm": 200}])
    ingest(client, "R2", [{"x": 0, "y": 0, "elevation_mm": 110},
                          {"x": 1, "y": 0, "elevation_mm": 300}])
    r = client.post("/maps/claims",
                    json={"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1})
    assert r.status_code == 201
    body = r.json()
    assert body["claim_id"] == 1 and body["cutoff_seq"] == 2
    assert body["cell_count"] == 4
    by_xy = {(c["x"], c["y"]): c for c in body["cells"]}
    # 每格取最新未撤回读数
    assert by_xy[(0, 0)]["elevation_mm"] == 110
    assert by_xy[(0, 1)]["elevation_mm"] == 200
    assert by_xy[(1, 0)]["elevation_mm"] == 300
    # 无读数标缺测
    assert by_xy[(1, 1)]["elevation_mm"] is None
    assert by_xy[(1, 1)]["is_missing"] is True


def test_withdraw_and_corrections(client):
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 100},
                          {"x": 0, "y": 1, "elevation_mm": 200}])
    ingest(client, "R2", [{"x": 0, "y": 0, "elevation_mm": 110},
                          {"x": 1, "y": 0, "elevation_mm": 300}])
    claim = client.post("/maps/claims",
                        json={"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}).json()
    cid = claim["claim_id"]

    # 撤回前无订正
    r = client.get(f"/maps/claims/{cid}/corrections")
    assert r.json()["change_count"] == 0

    # 撤回不存在的测次 -> 404
    assert client.post("/rounds/withdraw", json={"round_no": "NOPE"}).status_code == 404

    # 撤回 R2
    r = client.post("/rounds/withdraw", json={"round_no": "R2"})
    assert r.status_code == 200
    assert r.json()["withdrawn"] is True and r.json()["already_withdrawn"] is False

    # 重复撤回只生效一次
    r = client.post("/rounds/withdraw", json={"round_no": "R2"})
    assert r.json()["already_withdrawn"] is True

    r = client.get(f"/maps/claims/{cid}/corrections").json()
    changes = {(c["x"], c["y"]): c for c in r["changes"]}
    assert r["change_count"] == 2
    # (0,0) 回退到 R1 的值
    assert changes[(0, 0)]["old_elevation_mm"] == 110
    assert changes[(0, 0)]["new_elevation_mm"] == 100
    # (1,0) 变为缺测 —— 缺测参与比较
    assert changes[(1, 0)]["old_elevation_mm"] == 300
    assert changes[(1, 0)]["new_elevation_mm"] is None
    assert changes[(1, 0)]["new_is_missing"] is True
    # 未变化的格不出现在订正里
    assert (0, 1) not in changes and (1, 1) not in changes


def test_rounds_ingested_after_claim_are_excluded(client):
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 100}])
    cid = client.post("/maps/claims",
                      json={"x_min": 0, "x_max": 0, "y_min": 0, "y_max": 0}).json()["claim_id"]
    # 领图后入库的新测次
    ingest(client, "R2", [{"x": 0, "y": 0, "elevation_mm": 200}])
    r = client.get(f"/maps/claims/{cid}/corrections").json()
    assert r["change_count"] == 0  # R2 不参与该领取号的订正

    # 撤回 R1：仍只看 cutoff 内的测次，(0,0) 变缺测
    client.post("/rounds/withdraw", json={"round_no": "R1"})
    r = client.get(f"/maps/claims/{cid}/corrections").json()
    assert r["change_count"] == 1
    ch = r["changes"][0]
    assert ch["old_elevation_mm"] == 100 and ch["new_is_missing"] is True


def test_withdraw_falls_back_to_earlier_reading(client):
    # R1 先给 (0,0) 读数；R2 是该格最新读数；领图后撤回 R2，
    # 订正应回退到 R1 的值（而非缺测）。
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 77}])
    ingest(client, "R2", [{"x": 0, "y": 0, "elevation_mm": 88}])
    cid = client.post("/maps/claims",
                      json={"x_min": 0, "x_max": 0, "y_min": 0, "y_max": 0}).json()["claim_id"]
    client.post("/rounds/withdraw", json={"round_no": "R2"})
    r = client.get(f"/maps/claims/{cid}/corrections").json()
    assert r["change_count"] == 1
    ch = r["changes"][0]
    assert ch["old_elevation_mm"] == 88 and ch["old_is_missing"] is False
    assert ch["new_elevation_mm"] == 77 and ch["new_is_missing"] is False


def test_corrections_with_many_interleaved_rounds(client):
    # 回归：NOT EXISTS 子查询也必须受 cutoff 约束
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 10}])
    ingest(client, "R2", [{"x": 0, "y": 0, "elevation_mm": 20}])
    cid = client.post("/maps/claims",
                      json={"x_min": 0, "x_max": 0, "y_min": 0, "y_max": 0}).json()["claim_id"]
    # 领图后连续入库两个更新读数，均不得参与订正
    ingest(client, "R3", [{"x": 0, "y": 0, "elevation_mm": 30}])
    ingest(client, "R4", [{"x": 0, "y": 0, "elevation_mm": 40}])
    assert client.get(f"/maps/claims/{cid}/corrections").json()["change_count"] == 0
    # 撤回 cutoff 内的最新测次 R2，应回退到 R1，而不是被 R3/R4 干扰
    client.post("/rounds/withdraw", json={"round_no": "R2"})
    r = client.get(f"/maps/claims/{cid}/corrections").json()
    assert r["change_count"] == 1
    assert r["changes"][0]["new_elevation_mm"] == 10


def test_concurrent_ingests_keep_distinct_seqs(client):
    import threading
    from app import db as db_mod
    from app import storage

    errors = []

    def worker(idx):
        conn = db_mod.get_conn()
        try:
            with db_mod.transaction(conn, write=True):
                storage.insert_round(conn, f"T{idx}", [(0, 0, idx)])
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # 8 个测次全部落库，seq 严格为 1..8 且无重号
    import sqlite3
    conn = sqlite3.connect(os.environ["ELEVATION_DB"])
    seqs = sorted(r[0] for r in conn.execute("SELECT seq FROM rounds").fetchall())
    conn.close()
    assert seqs == list(range(1, 9))


def test_unknown_claim_returns_404(client):
    assert client.get("/maps/claims/999/corrections").status_code == 404


def test_rectangle_validation_and_size_limit(client):
    r = client.post("/maps/claims",
                    json={"x_min": 1, "x_max": 0, "y_min": 0, "y_max": 1})
    assert r.status_code == 422
    r = client.post("/maps/claims",
                    json={"x_min": 0, "x_max": 10, "y_min": 0, "y_max": 10})
    assert r.status_code == 422  # 121 > MAX_CELLS=100


def test_write_failure_still_serves_reads(client):
    ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 100}])
    # 制造一次失败写入（重复主键），随后读接口与新写入均正常
    assert ingest(client, "R1", [{"x": 0, "y": 0, "elevation_mm": 1}]).status_code == 409
    assert client.get("/health").status_code == 200
    r = ingest(client, "R9", [{"x": 0, "y": 0, "elevation_mm": 2}])
    assert r.status_code == 201
    claim = client.post("/maps/claims",
                        json={"x_min": 0, "x_max": 0, "y_min": 0, "y_max": 0}).json()
    assert claim["cells"][0]["elevation_mm"] == 2
