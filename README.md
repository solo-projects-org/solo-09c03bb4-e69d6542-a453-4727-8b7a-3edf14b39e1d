# 洪水模型分区高程底图服务

FastAPI + SQLite 实现。测次按收件顺序入库网格坐标与毫米高程，支持测次撤回、
按矩形领图（每格取最新未撤回读数，无读数标缺测，随图返回领取号）、
凭领取号查订正（只看领图时已入库、查询时仍未撤回的测次），以及
**拼图接边复核**（提交矩形与非负毫米差限，检查至少一端在框内的横竖邻边，
按不同测次的同格对照找疑似错台；比对数据按矩形缓存，随入库/撤回触及失效）。

## 目录结构

```
app/            FastAPI 应用
  config.py     环境变量配置（DB 路径、矩形格数上限）
  db.py         SQLite 连接、WAL/事务封装、建表（含触及日志与复核缓存表）
  storage.py    业务逻辑：入库、撤回、领图、查订正、接边复核与缓存
  schemas.py    Pydantic 请求/响应模型与校验
  main.py       路由入口
tests/          pytest 端到端自测（基线 11 项 + 接边复核 9 项，共 20 项）
demo/           curl 与纯标准库 Python 两套演示请求
  demo.sh / demo_requests.py            领图、撤回、查订正流程
  demo_seam.sh / demo_seam_requests.py   接边复核流程（错台/无对照/缓存/失效）
Dockerfile
docker-compose.yml
requirements.txt
DELIVERY.md     本次接边复核扩展的实现说明与实测记录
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
| POST | `/reviews/seams` | **接边复核**：矩形 + 非负 `limit_mm`，返回疑似错台边与无对照边（别名路径 `/maps/seam-reviews`、`/seam-reviews`；差限别名 `tolerance_mm` 等；另有 `GET /reviews/seams?...` 查询参数形式） |
| GET | `/health` | 健康检查 |

## 接边复核口径（`POST /reviews/seams`）

请求体（矩形字段与领图一致，均为闭区间整数格坐标）：

```json
{"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1, "limit_mm": 10}
```

判定规则（与任务要求逐条对应）：

1. **受检边范围**：全部单位横边 `(x,y)-(x+1,y)` 与竖边 `(x,y)-(x,y+1)` 中，
   **至少一个端点落在矩形内**（含边界）。横边枚举 `y∈[y_min,y_max]、
   x∈[x_min-1,x_max]`；竖边枚举 `x∈[x_min,x_max]、y∈[y_min-1,y_max]`，
   因此矩形四周一圈与框内格共边的框外格也作为端点纳入。
2. **沿用领图取数规则**：每个端点格取未撤回测次中收件序号 `seq` 最大的一笔
   读数作为当前来源（撤回测次不参与；无读数即缺测）。
3. **只复核跨测次边**：两端都有当前读数，且两端来源测次号不同；
   任一端缺读数、或两端同属一个测次的边不进入复核。
4. **同格对照**：设两端来源测次按 `seq` 分出较早 `E` 与较新 `N`，
   较新来源所在端点记为 `cN`。取**较早测次 E 在 `cN` 格点上的高程**
   与较新测次 N 在同一格的高程作差 `diff_mm = |N@cN − E@cN|`。
   - `diff_mm` 存在且 **严格超过** `limit_mm`（等于限值不报警）→
     列入 `suspect_edges`，每条含边的两端坐标（`x1,y1,x2,y2` 与
     `endpoints`）、两端来源测次号（`round_no_1/2`）、较早/较新测次号
     （`earlier_round_no/newer_round_no`）、对照格点 `compare_point`
     与两笔高程（`earlier_elevation_mm/newer_elevation_mm`）及 `diff_mm`。
   - 较早测次在 `cN` 没有读数 → 没有对照，列入 `uncompared_edges`，
     仅含两端坐标与测次号（对照高程为 `null`、`diff_mm=null`）。
   - 有对照但未超限的边可在全量 `edges` 清单中按 `status=within_limit`
     查看；`edges` 覆盖全部候选边并带 `status`
     （`suspect/within_limit/uncompared`）。
5. **一次复核一份快照**：复核在单个 `BEGIN IMMEDIATE` 事务内完成全部
   读取与缓存写入，入库/撤回可与复核任意交错，单次响应只对应一份已提交数据。

响应还回显 `cache_hit`（是否复用缓存比对数据）、`snapshot_touch_id`
（数据触及水位）以及 `candidate_edge_count/compared_edge_count/
within_limit_count/suspect_count/uncompared_count` 计数。

### 比对缓存与失效（交错写入语义）

* `seam_review_cache` 按**精确矩形**保存与差限无关的全量比对记录（JSON）；
  `grid_touches` 是格点触及日志：每次**生效的**入库把本测次全部格点、
  每次**生效的**撤回把该测次曾有的全部格点，与写操作放在同一事务内记一行
  （`touch_id` 单调递增）。重复撤回不生效、写入冲突/锁失败整批回滚，
  都不会留下触及记录。
* 矩形的相关格域 `F(R)` = 框内格 ∪ 与框内格共边的一圈框外 halo
  （对角外角点不属于 `F(R)`）。同一矩形再次复核时，若缓存水位之后
  `F(R)` 内没有任何触及，就**直接反序列化已有比对数据并按新差限过滤**，
  不再查询 `grids` 原始格点（测试用计数包装器验证计算函数只在未命中时调用）。
* 一旦入库/撤回触及 `F(R)` 内格点，下次复核按当前来源重算并刷新缓存。
  失效只看“格点被触及”这一事实，**不看高程是否变化**：新测次写入相同
  高程、或撤回后回退到同高程读数，测次配对仍会重新核对
  （`tests/test_seam_review.py` 有专测）。
* 触及 `F(R)` 之外（远处格、对角外角）不使该矩形缓存失效；改差限永远
  不需要重读原始格点。写入失败（如重复测次号 409）后复核仍基于原数据，
  缓存继续可用。

## 演示请求

```bash
# 领图 / 撤回 / 查订正流程（原有）
bash demo/demo.sh
# 或 python3 demo/demo_requests.py

# 接边复核流程（新增；建议对全新库/全新卷运行）
bash demo/demo_seam.sh
# 或 python3 demo/demo_seam_requests.py [BASE_URL]
```

接边复核演示剧情：入库 A（早期 100mm 框架）/ B（较新右列，同格差 12、18mm）
/ C（框外新格，形成无对照边）→ 限 10mm 复核出两条疑似错台与两条无对照 →
改限 20/0 验证缓存复用与重新过滤 → 入库与 A 同高程的 D（验证高程相同仍
重核测次）→ 撤回 B（错台消失、按当前来源复查）→ 重复测次号 409
（失败写入不影响复核）。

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
- **接边复核缓存**：比对记录按矩形缓存、与差限解耦；`grid_touches`
  与生效写同事务记录格点触及，缓存凭 `built_touch_id` 水位 + 精确
  相关格域 `F(R)` 判定复用/失效；失效依据是触及事件而非高程变化，
  故“高程相同也要核对测次”。复核本身在单个 IMMEDIATE 事务内完成，
  与入库/撤回交错时每次响应仍是一份已提交快照。

## 自测

```bash
pip install -r requirements.txt httpx pytest
python -m pytest tests/ -v
```

当前共 20 项端到端测试：基线 11 项（入库唯一性、事务回滚、领图最新值/缺测、
撤回与订正、cutoff 边界、并发 seq、矩形校验、失败照旧供数），
接边复核 9 项（核心口径与字段、严格限值/别名路径/校验、空库缓存、
改限复用计数、无关格域不失效、同高程入库重核测次、halo 触及复查、
撤回失效、失败写入保留缓存）。

另含一次手工交错实测：长读事务进行中另一连接提交撤回+入库，
长事务内保持旧快照（0 变化），新事务才看到订正（见 `DELIVERY.md`）。

接边复核的关键实现与实测记录见 `DELIVERY.md`。
