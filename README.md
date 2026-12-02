# 抱石馆换线与开闭查询 API

抱石馆换线作业 + 前台开闭查询的 FastAPI 服务。SQLite 持久化线路与作业单，
用 Docker Compose 一键启动，打开 `http://localhost:8000/docs` 即可在 Swagger UI
里完成「两单共用落地区」与「旧验收被退回」的完整演示。

## 一、实现的功能（对照需求）

| 需求 | 实现 |
| --- | --- |
| FastAPI 做换线和开闭查询 API | `app/main.py`，11 个操作、9 个路径，全部带中文 summary/Tag，`/docs` 可直接交互 |
| SQLite 存线路与作业 | `app/db.py` 建 5 张表；WAL 模式、外键开启、`busy_timeout`；每请求一条连接 |
| 按线路登记落地区编号 | `POST /routes`：`{name, zones:[int...]}`，编号去重、必须为正整数、非空校验（422） |
| 每条线只开一张在办单 | 业务层 `BEGIN IMMEDIATE` 内检查 + 数据库**部分唯一索引** `uq_open_order_per_route`（仅约束 `status='OPEN'`）双重兜底；重复开工返回 409。并发 10 连开实测仅 1 单成功 |
| 开工时填新线落地区，可改填 | `POST /routes/{id}/work-orders` 开工填 `zones`；`PATCH /work-orders/{id}` 整体改填，版号 `version + 1` |
| 旧线落地区和本单填过的全部区域都封到验收通过 | 封闭范围**实时派生**：`本线路当前落地区 ∪ order_zones（本单历次填过的全部区域，改填只增不丢）`。工单 `OPEN` 期间这些区域一律计入封闭 |
| 验收按所见单据版号提交，单据已改就退回 | `POST /work-orders/{id}/accept`  body 带 `version`；与当前版号不符返回 **409**，detail 写明「提交版号 X，当前版号 Y」；版号一致才通过 |
| 验收通过后换用新线落地区 | 验收事务内把 `route_zones` 整体替换为本单当前 `new_zones`，工单置 `ACCEPTED` 并记 `accepted_at` |
| 同时只解除本单的封闭 | 封闭由 OPEN 工单派生：本单验收后不再参与计算，它的封闭全部消失；**其他在办单对同一区域的封闭保留**（演示中工单1 验收后，共用区 5 仍被工单2 封闭，线路 D 仍不可开放） |
| 前台随时查询，按同一已提交状态列出可开放线路 | `GET /front-desk/board` 在**单个 `BEGIN` 读事务**（WAL 快照）内用**固定 4 条 SELECT** 一次性取数并算出全部线路与封闭来源，不存在跨请求/跨语句的状态撕裂 |
| 看板查询在稀疏共用下可扩展（本次优化） | 旧实现每条线路都与全部在办单两两比对、且按单回查区域（2n+2 条语句、n² 次比对）；新实现 4 条固定语句 + 内存 `zone → 在办单` 倒排索引，读库语句数与线路/在办单规模无关，匹配工作只随区域记录数和实际命中数增长。**响应字段、排序与旧实现完全一致**（160 组随机场景差分一致） |
| 注明其余线路被哪些在办单封闭 | `blocked_routes[].sealed_by[]` 给出 `order_id / route_id / route_name / overlap_zones`（具体封到该线的哪些区） |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim，非 root 用户）+ `docker-compose.yml`（端口 8000、命名卷持久化 `/data/app.db`、healthcheck） |
| /docs 演示两单共用落地区及旧验收退回 | 启动即种入演示数据；按本文第四节或 `scripts/demo.sh` 走 10 步剧情 |
| 交付前核对改动并自测 | 16 个 pytest 用例全过 + 本地 uvicorn 端到端实测 + 并发实测 + 新旧实现差分，结果见第三节 |

### 数据模型

```
routes(id, name UNIQUE, created_at)                 线路
route_zones(route_id, zone)                         线路【当前】落地区（验收后切换）
work_orders(id, route_id, status, version,          作业单；version=单据版号
            created_at, accepted_at)                status: OPEN / ACCEPTED
  └─ 部分唯一索引 (route_id) WHERE status='OPEN'    每条线至多一张在办单
order_current_zones(order_id, zone)                 本单【当前有效】新线落地区
order_zones(order_id, zone)                         本单【填过的全部】区域（改填历史，封闭用）
```

关键不变量：

- **封闭集合** = ⋃ over OPEN 工单 O of `(O 线路的当前落地区 ∪ O.order_zones)`。
- 看板中线路 R 可开放 ⇔ `R 的当前落地区 ∩ 所有在办单封闭集合 = ∅`。
- 验收是一个事务：校验版号 → 切换线路落地区 → 工单置 ACCEPTED。任一步失败回滚。

## 二、快速开始

### 方式 A：Docker Compose（交付的标准启动方式）

```bash
# 在 /workspace（本目录）下
docker compose up --build
# 或后台运行：docker compose up -d --build
```

- API 文档（Swagger UI）：http://localhost:8000/docs
- 健康检查：http://localhost:8000/health → `{"status":"ok"}`
- SQLite 数据保存在命名卷 `gym_data`（容器内 `/data/app.db`），`docker compose down`
  不删卷；要清空演示状态可调用 `POST /admin/reset`，或 `docker compose down -v`。
- 首次启动自动种入四条演示线路（环境变量 `SEED_DEMO=1`，空库才种）。

### 方式 B：本机直接运行（自测用）

```bash
python3 -m pip install -r requirements.txt          # 若受 PEP 668 限制可加 --break-system-packages
APP_DB=./data/app.db SEED_DEMO=1 \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 跑自动化测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -v
```

### 一键命令行演示（需要服务已在 8000 端口）

```bash
./scripts/demo.sh                 # 等价于 ./scripts/demo.sh http://localhost:8000
```

脚本会先 `POST /admin/reset` 恢复初始数据，再按完整剧情逐步请求并打印 HTTP 状态码与 JSON。

## 三、/docs 演示脚本（两单共用落地区 + 旧验收退回）

启动后打开 http://localhost:8000/docs ，按以下顺序在 Swagger UI 里点「Try it out」：

初始种子数据：

| 线路 | 当前落地区 | 说明 |
| --- | --- | --- |
| 线路A (id=1) | 1, 2 | 与 B 共用旧区 **2** |
| 线路B (id=2) | 2, 3 | 与 A 共用旧区 2 |
| 线路C (id=3) | 7, 8 | 无任何共用 |
| 线路D (id=4) | **5** | 用来让「共用区 5 仍被封」在看板上可见 |

1. `GET /front-desk/board` → 四条线全部在 `openable_routes`，`blocked_routes: []`。
2. `POST /routes/1/work-orders`，body `{"zones":[4,5]}` → 工单 1，`version=1`；
   响应里 `sealed_zones=[1,2,4,5]`（旧区 1,2 + 新填 4,5）。
3. 再对线路 1 `POST /routes/1/work-orders`，body `{"zones":[9]}` → **409**
   「线路 1 已有在办单，每条线只开一张在办单」。
4. `POST /routes/2/work-orders`，body `{"zones":[5,6]}` → 工单 2，`version=1`；
   两单新填区域**共用落地区 5**。工单 2 的 `sealed_zones=[2,3,5,6]`。
5. `GET /front-desk/board` → 只有**线路C 可开放**；
   - 线路A：被工单1（重叠 `[1,2]`）和工单2（经共用旧区 `[2]`）封闭；
   - 线路B：被工单1（`[2]`）和工单2（`[2,3]`）封闭；
   - 线路D：被工单1、工单2 同时经共用区 `[5]` 封闭。
6. `PATCH /work-orders/1`，body `{"zones":[4,9]}` → 工单1 `version` 变 **2**，
   `new_zones=[4,9]`，`ever_filled_zones=[4,5,9]`（改填前的 5 仍留痕、仍封闭），
   `sealed_zones=[1,2,4,5,9]`。
7. 验收人手里还是第 2 步看到的单据：`POST /work-orders/1/accept`，
   body `{"version":1}` → **409 退回**：
   `单据已改，验收退回：提交版号 1，当前版号 2，请按最新单据重新验收`。
8. 用最新版号重试：`POST /work-orders/1/accept`，body `{"version":2}` → **200**，
   工单1 `status=ACCEPTED`；`GET /routes/1` 显示线路A 落地区已换为 `[4,9]`。
9. 再 `GET /front-desk/board` → **线路A、线路C 可开放**；
   线路B 只剩工单2 封闭（`overlap_zones=[2,3]`），线路D 只剩工单2（`overlap_zones=[5]`）
   ——工单1 的封闭已全部解除，但工单2 对共用区 5 的封闭仍然有效，即「只解除本单的封闭」。
10. `POST /work-orders/2/accept` body `{"version":1}` → 200；再查看板 →
    四条线全部可开放，线路B 当前落地区已换为 `[5,6]`。

> 想重复演示：随时 `POST /admin/reset`（或重跑 `scripts/demo.sh`）。

## 四、API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/routes` | 登记线路 + 初始落地区 |
| GET | `/routes` | 线路列表（含当前 zones、`open_order_id`） |
| GET | `/routes/{id}` | 单条线路 |
| POST | `/routes/{id}/work-orders` | 开工：开在办单并填新线落地区（重复开单 409） |
| GET | `/work-orders` | 全部工单 |
| GET | `/work-orders/{id}` | 单据详情：version、当前新区、填过全部区、封闭区 |
| PATCH | `/work-orders/{id}` | 改填落地区（版号 +1；已验收单 409） |
| POST | `/work-orders/{id}/accept` | 验收 `{"version":n}`；版号不符 409 退回 |
| GET | `/front-desk/board` | 前台开闭看板（单快照事务 + 封闭来源） |
| POST | `/admin/reset` | 清空并恢复演示数据（演示辅助） |
| GET | `/health` | 健康检查 |

错误约定：404 资源不存在；409 业务冲突（重复开单 / 版号不符 / 重复验收 / 已验收改填 /
重名）；422 请求体校验失败。错误体统一为 `{"detail": "..."}`。

## 五、实测结果（交付前自测）

测试环境：本机 Linux + Python 3.11.2，依赖 FastAPI 0.165.0 / Pydantic 2.14.4 /
Starlette TestClient + httpx；服务以 `python3 -m uvicorn app.main:app` 实跑在
`127.0.0.1:8000`，SQLite 文件库（WAL）。

### 1. 自动化测试：16 passed

`python3 -m pytest tests/ -v` 全部通过（原 13 例 + 本次新增 3 例），新增覆盖：

- `test_board_read_statement_count_fixed_when_sparse_sample_doubles[50/100]`：
  稀疏样本（每条线一张单、私有落地区互不共用）从 50 翻到 100，用 sqlite
  `set_trace_callback` 实测每次看板的 SELECT 数恒为 **4**，并断言字段/排序/
  封闭来源与旧语义一致、旁观线路保持可开放；
- `test_board_is_one_snapshot_while_writes_commit_during_read`：看板事务建立
  WAL 快照后，由另一条连接并发完成「开工 + 改填 + 验收」整组提交，看板仍只
  反映快照点的已提交状态；重新查询才看到提交后的新状态。

```
................                                                         [100%]
16 passed, 1 warning in 3.68s
```
（唯一 warning 是 Starlette 提示 TestClient 未来改用 httpx2，与本项目代码无关。）

#### 看板优化实测（稀疏样本翻倍，n = 线路数 = 在办单数）

每条线一个私有落地区、一张在办单（几乎无共用，即题目所述稀疏场景），
20 次取数计时取均值：

| n | 旧实现 SELECT 数 | 新实现 SELECT 数 | 旧实现 线路×单 比对次数 | 旧耗时 (ms) | 新耗时 (ms) |
| --- | --- | --- | --- | --- | --- |
| 50 | 102 | **4** | 2,500 | 0.77 | 0.30 |
| 100 | 202 | **4** | 10,000 | 1.87 | 1.55 |
| 200 | 402 | **4** | 40,000 | 6.21 | 1.30 |
| 400 | 802 | **4** | 160,000 | 21.19 | 2.39 |

- 旧实现语句数 `2n+2`、两两比对 `n²`；新实现语句数恒定 **4**，内存倒排索引的
  工作量只随区域记录（线路区 + 填区）与实际命中数线性增长。
- **输出等价性**：160 组随机场景（含共用区、改填历史、部分线路有单）下，
  新旧实现的 `openable_routes / blocked_routes / sealed_by / overlap_zones`
  逐字段一致（仅 `generated_at` 时间戳天然不同）。
- **重启后首次查询**：全新进程打开同一 SQLite 卷，第一次看板即给出正确封闭
  结果且两次重启可复现——实现无任何进程内缓存，全部状态来自数据库卷。
- **取数期间并发写**：实跑 uvicorn，4 个看板读线程持续采样（共 721 份看板），
  同时两个写线程完成 30 轮「开工→改填→验收」，无 5xx、无 `database is locked`，
  每份看板都通过自洽断言（线路不重复出现在两侧、封闭来源按工单号升序、
  overlap 升序去重），服务日志无 traceback。

### 2. 端到端剧情脚本：exit 0，关键实测响应

`bash scripts/demo.sh` 对实跑服务执行 10 步，结果与设计逐一吻合，摘录：

- 第 3 步重复开工：`HTTP 409` `{"detail":"线路 1 已有在办单，每条线只开一张在办单"}`
- 第 5 步看板（两单在办）：`openable_routes` 仅 `线路C [7,8]`；
  `线路D [5]` 的 `sealed_by` 为
  `[{order_id:1, overlap_zones:[5]},{order_id:2, overlap_zones:[5]}]`。
- 第 6 步改填工单1：`HTTP 200`，`version: 2`，
  `ever_filled_zones: [4,5,9]`，`sealed_zones: [1,2,4,5,9]`。
- 第 7 步旧版验收：`HTTP 409`
  `单据已改，验收退回：提交版号 1，当前版号 2，请按最新单据重新验收`。
- 第 8 步新版验收：`HTTP 200`，工单1 `status: ACCEPTED`、`sealed_zones: []`。
- 第 9 步看板：`openable_routes = [线路A zones[4,9], 线路C [7,8]]`；
  `blocked_routes` 中线路B 的 `sealed_by` 仅剩 `order_id:2 overlap[2,3]`，
  线路D 仅剩 `order_id:2 overlap[5]`。
- 第 10 步工单2 验收后：四条线全部 `openable_routes`，线路B zones 变为 `[5,6]`，
  `blocked_routes: []`。

完整 transcript 保存在自测机 `/tmp/gymdata/demo-output.txt`（未入库）。

### 3. 并发兜底实测

服务运行中先 reset，再对线路 1 **并发发起 10 个开工请求**：

```
1 个 201  order#1 v1
9 个 409  线路 1 已有在办单，每条线只开一张在办单
```

证明 `BEGIN IMMEDIATE` + 部分唯一索引在竞态下仍保证「每条线一张在办单」。

### 4. 文档与启动探测

- `GET /docs` → `HTTP 200 text/html`（Swagger UI 可打开）；
- `GET /health` → `{"status":"ok"}`；
- `GET /openapi.json` 含全部 11 个操作；
- 服务日志无 traceback / error。

### 5. Docker Compose 说明（如实记录）

本交付沙箱内**没有 docker / docker compose 可执行文件与 daemon socket**，
因此 `docker compose up --build` 未在本机实际执行；Dockerfile 与 compose 按
标准写法编写（基于 `python:3.12-slim`、依赖版本区间与本机已验证的
FastAPI/Pydantic v2 组合兼容），应用逻辑已在同版本依赖的宿主 Python 上完整实测。
在装有 Docker 的环境按第二节方式 A 启动即可；若构建遇到问题，优先检查网络拉取
基础镜像与 pip 源。

## 六、待补项 / 已知限制

1. **鉴权与角色**：当前 API 无认证，`POST /admin/reset` 是演示用危险接口。
   生产化需加登录/角色（前台只读看板、定线员开工改填、验收人验收），并下线或
   保护 reset；可加 API Key / OAuth2。
2. **区域编码空间**：目前落地区编号按整数全局唯一处理。若场馆有多个馆/楼层/
   区域分区且编号会重复，需要把 zone 改成 `(场馆, 分区, 编号)` 复合维度，
   表结构与看板 overlap 逻辑相应扩展。
3. **验收流程**：版号乐观锁已满足「所见单据被改即退回」，但尚无验收人签名、
   照片、验收备注、驳回后重做等审批流；`ACCEPTED` 后不可改，如需「验收不通过」
   状态（REJECTED）与重新开工流程，需要再加状态机。
4. **封闭为实时派生计算**：看板已优化为固定 4 条 SELECT + 倒排索引（见第三节），
   读库语句数不随规模增长；若未来线路/在办单达到数万级，仍可考虑物化封闭表并在
   工单事务内维护，或把看板计算进一步下推为单条 SQL。
5. **并发写**：已用 `BEGIN IMMEDIATE` + 唯一索引保证正确性；高并发下
   `busy_timeout=5000` 内仍可能抛 `database is locked`（目前未对该错误做
   重试/503 包装），需要时加中间件重试或换 PostgreSQL。
6. **运维**：未提供数据库迁移工具（当前 `init_db` 幂等建表，适合首版）；
   生产可引入 Alembic；建议加 compose 之外的 CI（pytest + 构建镜像）、
   日志/指标、SQLite 备份策略（WAL 模式下用 `sqlite3 .backup` 或 Litestream）。
7. **前端**：本次交付的交互界面是 FastAPI 自带 Swagger `/docs`；如需前台专用
   看板页面（颜色区分可开放/封闭、点击看封单），可再加一个静态前端或
   简单的服务端渲染页消费 `/front-desk/board`。
8. **时间**：时间戳为 UTC ISO8601 字符串；若场馆按本地时区排班，展示层需转换。

## 七、目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── db.py          # SQLite 连接、事务、建表 schema
│   ├── schemas.py     # Pydantic 请求/响应模型（含区域校验）
│   ├── service.py     # 全部业务规则：登记/开工/改填/验收/看板/种子/重置
│   └── main.py        # FastAPI 路由、lifespan、依赖注入
├── tests/
│   └── test_api.py    # 16 个规则自测（TestClient + 临时 SQLite，含看板优化专项）
├── scripts/
│   └── demo.sh        # 10 步端到端剧情演示（curl + jq/python）
├── conftest.py        # 保证 pytest 可 import app
├── requirements.txt       # 运行依赖
├── requirements-dev.txt   # 测试依赖
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .gitignore
└── README.md
```
