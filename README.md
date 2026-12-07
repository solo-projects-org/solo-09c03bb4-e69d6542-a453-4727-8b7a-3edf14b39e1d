# 洪水模型分区高程底图服务

FastAPI + SQLite 实现。测次按收件顺序入库网格坐标与毫米高程，支持测次撤回、
按矩形领图（每格取最新未撤回读数，无读数标缺测，随图返回领取号），
以及凭领取号查订正（只看领图时已入库、查询时仍未撤回的测次）。

## 目录结构

```
app/            FastAPI 应用
  config.py     环境变量配置（DB 路径、矩形格数上限）
  db.py         SQLite 连接、WAL/事务封装、建表
  storage.py    业务逻辑：入库、撤回、领图、查订正
  schemas.py    Pydantic 请求/响应模型与校验
  main.py       路由入口
tests/          pytest 端到端自测（11 项）
demo/           curl 与纯标准库 Python 两套演示请求
Dockerfile
docker-compose.yml
requirements.txt
```

## 启动（Docker Compose）

```bash
docker compose up -d --build
docker compose ps
# 文档：http://localhost:8000/docs
```

数据持久化在命名卷 `elevation-data`（容器内 `/data/elevation.db`）。
可用环境变量：`ELEVATION_DB`（库文件路径）、`MAX_CELLS`（单次矩形最大格数，默认 10000）。

本地无 Docker 时：`pip install -r requirements.txt` 后
`ELEVATION_DB=./elevation.db uvicorn app.main:app --host 0.0.0.0 --port 8000`。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/rounds` | 入库一个测次（测次号唯一；同测次内格坐标唯一；整批事务） |
| POST | `/rounds/withdraw` | 撤回测次，重复撤回只生效一次（返回 `already_withdrawn`） |
| POST | `/maps/claims` | 按矩形领图，返回领取号与逐格底图（缺测 `is_missing=true`） |
| GET | `/maps/claims/{claim_id}/corrections` | 凭号查订正，列出值变化的格及新旧值 |
| GET | `/health` | 健康检查 |

## 演示请求

```bash
bash demo/demo.sh
# 或
python3 demo/demo_requests.py
```

演示流程：入库两个测次 → 2×2 矩形领图 → 撤回偏差测次 → 查订正 →
重复撤回（幂等）→ 领图后再入库新测次（验证不参与旧领取号订正）→ 重复测次号 409。

## 关键设计

- **收件顺序 / 最新读数**：`rounds.seq` 为应用内严格递增收件序号
  （`max(seq)+1` 加唯一约束，写事务 `BEGIN IMMEDIATE` 串行化取号），
  “最新”即同格未撤回测次中 `seq` 最大者。
- **唯一性**：`rounds.round_no` 主键、`grids` 主键 `(round_no,x,y)`，
  另在请求模型层提前拦截同批重复坐标；冲突返回 409 且整批回滚。
- **领图快照**：领取号、cutoff（领图时最大 seq）与全量格点底图
  （含缺测 NULL）在同一 IMMEDIATE 事务写入 `claims`/`claim_cells`。
- **订正口径**：合格测次 = `seq <= cutoff_seq` 且查询时 `withdrawn=0`，
  SQL 外层与 `NOT EXISTS` 子查询施加同一 cutoff 边界（本仓库测试覆盖的回归点）；
  逐格与冻结底图比较，缺测（NULL/`is_missing`）同样参与比较，仅返回变化格。
- **同一份已提交数据**：WAL 模式下读事务在 `BEGIN` 时取得快照，
  领取/订正全程单事务，故领取号与底图、订正与撤回状态分别对应同一份已提交数据；
  入库/撤回可与查询任意交错。
- **重复撤回**：以 `rounds.withdrawn` 为权威标志，已撤回则直接返回
  `already_withdrawn=true`，不重复写留痕表。
- **写入失败照旧供数**：写操作均为单事务，冲突/锁等待失败即回滚，
  不留半成品且不影响读服务；锁忙返回 503 可安全重试。

## 自测

```bash
pip install -r requirements.txt httpx pytest
python -m pytest tests/ -v
```

另含一次手工交错实测：长读事务进行中另一连接提交撤回+入库，
长事务内保持旧快照（0 变化），新事务才看到订正（见交付说明）。
