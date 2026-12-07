"""FastAPI 入口：入库、撤回、矩形领图、凭号查订正。"""
from __future__ import annotations

import sqlite3

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from . import config, db, storage
from .schemas import (
    ClaimOut,
    CellOut,
    CorrectionOut,
    RectangleIn,
    RoundIn,
    RoundOut,
    WithdrawIn,
    WithdrawOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="洪水模型分区高程底图服务",
    description=(
        "测次网格高程按收件顺序入库；支持测次撤回、矩形领图（每格取最新"
        "未撤回读数，无读数标缺测，返回领取号）以及凭领取号查订正。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


def _rectangle_cell_count(body: RectangleIn) -> int:
    count = (body.x_max - body.x_min + 1) * (body.y_max - body.y_min + 1)
    if count > config.MAX_CELLS:
        raise HTTPException(
            status_code=422,
            detail=f"矩形格数 {count} 超过上限 {config.MAX_CELLS}",
        )
    return count


@app.post("/rounds", response_model=RoundOut, status_code=201)
def ingest_round(body: RoundIn) -> RoundOut:
    """入库一个测次（整批事务，冲突整体失败、不留半成品）。"""
    cells = [(c.x, c.y, c.elevation_mm) for c in body.cells]
    conn = db.get_conn()
    try:
        with db.transaction(conn, write=True):
            seq = storage.insert_round(conn, body.round_no, cells)
            row = conn.execute(
                "SELECT received_at FROM rounds WHERE round_no = ?", (body.round_no,)
            ).fetchone()
        return RoundOut(
            round_no=body.round_no, seq=seq,
            cell_count=len(cells), received_at=row["received_at"],
        )
    except storage.ConflictError as exc:
        raise HTTPException(status_code=409, detail=f"唯一性冲突: {exc}") from exc
    except sqlite3.OperationalError as exc:
        # 写锁等失败：事务已回滚，读服务与既有数据不受影响
        raise HTTPException(status_code=503, detail=f"写入失败，请重试: {exc}") from exc
    finally:
        conn.close()


@app.post("/rounds/withdraw", response_model=WithdrawOut)
def withdraw_round(body: WithdrawIn) -> WithdrawOut:
    """撤回测次；重复撤回同一测次只生效一次。"""
    conn = db.get_conn()
    try:
        with db.transaction(conn, write=True):
            first_time = storage.withdraw_round(conn, body.round_no)
            row = conn.execute(
                "SELECT withdrawn_at FROM withdrawals WHERE round_no = ?",
                (body.round_no,),
            ).fetchone()
        return WithdrawOut(
            round_no=body.round_no,
            withdrawn=True,
            already_withdrawn=not first_time,
            withdrawn_at=row["withdrawn_at"] if row is not None else None,
        )
    except storage.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"写入失败，请重试: {exc}") from exc
    finally:
        conn.close()


@app.post("/maps/claims", response_model=ClaimOut, status_code=201)
def claim_map(body: RectangleIn) -> ClaimOut:
    """按矩形领图：每格取最新未撤回读数，无读数标缺测，返回领取号。"""
    _rectangle_cell_count(body)
    conn = db.get_conn()
    try:
        # 写事务：领取号与底图在同一 IMMEDIATE 事务/同一份已提交数据内生成
        with db.transaction(conn, write=True):
            result = storage.create_claim(
                conn, body.x_min, body.x_max, body.y_min, body.y_max
            )
            claim_row = conn.execute(
                "SELECT claimed_at FROM claims WHERE claim_id = ?",
                (result["claim_id"],),
            ).fetchone()
        return ClaimOut(
            claim_id=result["claim_id"],
            x_min=result["x_min"], x_max=result["x_max"],
            y_min=result["y_min"], y_max=result["y_max"],
            cutoff_seq=result["cutoff_seq"],
            claimed_at=claim_row["claimed_at"],
            cell_count=len(result["cells"]),
            cells=[CellOut(**c) for c in result["cells"]],
        )
    except sqlite3.OperationalError as exc:
        raise HTTPException(status_code=503, detail=f"服务繁忙，请重试: {exc}") from exc
    finally:
        conn.close()


@app.get("/maps/claims/{claim_id}/corrections", response_model=CorrectionOut)
def corrections(claim_id: int) -> CorrectionOut:
    """凭号查订正：只看领图时已入库、查询时仍未撤回的测次。"""
    conn = db.get_conn()
    try:
        # 读事务：BEGIN 取得 WAL 快照，全程使用同一份已提交撤回状态
        with db.transaction(conn, write=False):
            result = storage.get_corrections(conn, claim_id)
        return CorrectionOut(**result)
    except storage.NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        conn.close()
