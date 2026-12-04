# 纽约 01:30 CronJob 补跑演练（FastAPI + SQLite + Docker Compose）

控制器恢复后，值班员需要补跑**纽约当地每天 01:30** 的 Kubernetes 巡检。
本仓库用 FastAPI + SQLite 在本地做了一个可反复演练的 CronJob 补跑台：

- 在 `/docs` 填写**停摆区间**与**补跑时限**，然后**推进虚拟时钟**；
- 正确处理 2026 年纽约秋季拨回日（**2026-11-01**）的**两个 01:30**，它们对应
  两个不同的 UTC 瞬间，分别建一个 Job；
- 每个计划时刻**最多建一个 Job**（确定性命名 + 数据库唯一键 + 先查后建对账）；
- 超过补跑时限仍未建成的计划点**跳过**；
- 可注入两类故障并重启控制器：
  1. 创建请求**未落库就断开**；
  2. Job **建成后丢失回执**；
- 恢复按**轮（round）**进行，每轮可设 **API Server 调用额度**，查询与创建都扣额度，
  用尽即停、下一轮继续；
- **额度一直设为 1 也能建完两个 Job**：查询为空的结果会作为跨轮检查点落 SQLite，
  下一轮（含控制器重启后）直接续发创建，不再每轮重复查第一个计划点而卡死；
- 查询接口展示**各计划点是否实际建成**以及**每一轮的逐次调用台账**
  （含每次调用所在轮次与各 Job 的建成轮次）。

---

## 一、做成了什么（交付内容）

### 1. 双 01:30 的时区建模（本题核心）

美国夏令时在 11 月第一个周日 02:00（EDT, UTC-4）拨回 01:00（EST, UTC-5）。
2026-11-01 当天纽约挂钟 `01:30` 出现两次，`app/timeplan.py` 用标准库 `zoneinfo`
（PEP 495 `fold`）把它们映射为两个不同的 UTC 瞬间：

| 纽约本地 01:30 | 时区 | UTC 偏移 | fold | 对应 UTC 瞬间 | 稳定 Job 名 |
|---|---|---|---|---|---|
| 第一次（拨回前） | EDT | UTC-4（-240 分钟） | 0 | **2026-11-01 05:30:00Z** | `inspect-ny-20261101t0530z` |
| 第二次（拨回后） | EST | UTC-5（-300 分钟） | 1 | **2026-11-01 06:30:00Z** | `inspect-ny-20261101t0630z` |

每个瞬间生成稳定的 `slot_uid`（如 `0130-20261101T0530Z`）与 Job 名；
多日计划（如 `2026-10-31 / 11-01 / 11-02`）共 4 个时刻，相邻日偏移也正确
（10-31 仍 EDT 05:30Z，11-02 已是 EST 06:30Z）。

### 2. 两个 FastAPI 服务、两个 SQLite 库（对应“控制器 ↔ API Server”）

| 服务 | 入口 | 端口 | 数据库 | 职责 |
|---|---|---|---|---|
| `api`（模拟 Kubernetes API Server） | `app/api_server.py` | 8001 | `/data/k8s_api.db` | 实现 Batch/v1 Job 的 `GET 列表（labelSelector）/ POST 创建 / GET 单个`；Job 表 `name` 主键 + `drill/slot-uid` 唯一；记录 API 请求日志；提供 `/sim/jobs`、`/sim/requests`、`/sim/reset` |
| `controller`（演练控制器） | `app/main.py` | 8000 | `/data/controller.db` | `/docs` 操作面；场景配置、虚拟时钟、故障注入、轮次执行、重启、全部查询与 Markdown 报告 |

控制器通过真实 HTTP（`httpx`）调用 API 服务，Compose 内地址为
`http://api:8001`，本地双进程为 `http://127.0.0.1:8001`。
**控制器重启不触碰 API 库**——这是“建成后丢回执，重启后靠查询对账去重”的基础。

控制器 SQLite 表：`config`（场景参数）、`clock_state`（虚拟时钟）、
`schedule_slots`（计划点与状态，含跨轮检查点列 `reconcile_phase` /
`query_round_id`，旧版 v1 库启动时自动 `ALTER TABLE` 迁移到 schema v2）、
`rounds`（轮次与额度用量）、
`api_calls`（逐次调用台账：查询/创建、HTTP 状态、结果、是否实际发出、扣费）、
`fault_state`（故障武装状态）、`controller_events`（启动/重启/配置/时钟事件）。
所有状态落盘，进程重启后完整恢复。

### 3. 轮次、额度与过期规则（`app/reconcile.py`）

每轮 `POST /api/controller/round {"quota": N}`：

1. **过期清扫（本地决策，不扣 API 额度）**：已到点但未建成、且当前虚拟时钟
   `now > catchup_deadline` 的计划点标记 `skipped_expired`；尚未到点的不处理。
   清扫在取候选与任何调用**之前**执行，所以“上一轮查空、检查点待创建”的点
   一旦在本轮开始时已过截止，也会先被跳过，**绝不会再创建**。
2. 按 UTC 顺序取到点且可重试（`scheduled/failed/uncertain`）的计划点。
3. 每个计划点**先查询**（按 `drill/slot-uid` 标签）：
   - 查到 Job → 直接对账为 `created`（`reconciled_by_query`），不再创建；
   - 查不到 → **再创建**；
   - 每次查询/创建尝试都扣 1 额度（失败调用也记录、也扣费）；
   - 每次调用前检查额度，用尽立即结束本轮，轮次状态 `quota_exhausted`，
     未完成动作下一轮（可设新额度）继续。
4. **跨轮查询检查点（额度恒为 1 不卡死的关键，本次修复）**：查询得到
   `ok_empty` 后立即把 `schedule_slots.reconcile_phase='query_empty_pending_create'`
   与 `query_round_id` 落盘。若额度恰好在查询后用尽（quota=1 时必然如此），
   下一轮对该点**跳过重复查询、直接续发创建**（仍扣 1 次额度，台账记为
   `created_resumed` 并带 `resumed_from_round`）；控制器进程重启后检查点依旧。
   检查点在创建成功 / 409 / 失败置 `failed` / 丢回执置 `uncertain` / 过期时清除。
   安全兜底不变：`uncertain` 永远先查询核实；检查点续建若撞已存在 Job 会收 409
   并对账；模拟 API 的 Job `name` 与 `slot-uid` 双唯一约束保证每点最多一个 Job。

### 4. 两类故障注入与重启恢复（`app/k8s_client.py`）

| 故障模式 | 精确语义 | 控制器状态流转 | 重启后行为 |
|---|---|---|---|
| `disconnect_before_write` | 下一次创建在**发出请求之前**模拟连接断开（台账 `request_sent=0`）；API 收不到请求、无 Job、无 POST 日志 | 该点 `failed` | 重启后下轮查询为空 → 重新创建成功；API 中最终只有 2 个 Job，无重复 |
| `drop_response_after_commit` | 下一次创建的 POST **真实到达 API 并 201 落库**，但成功回执被丢弃，客户端抛“回执丢失”（台账保留 `http_status=201`） | 该点 `uncertain` | 重启后下轮只发 1 次查询即 `ok_found` → 对账 `created`；**不再 POST**，每时刻仍只有 1 个 Job |

重启方式有两种，状态都在 SQLite：

- `/docs` 调 `POST /api/controller/restart`（进程内重载运行时并写事件）；
- 真实进程重启：`docker compose restart controller`（或自测脚本在本地
  kill 并重新拉起控制器 uvicorn 进程，已实测）。

### 5. 查询视图

- `GET /api/overview`：配置 + 时钟/停摆状态 + 各状态计数 + 全部计划点 + 轮次 + 故障 + 事件；
- `GET /api/slots`：每个计划点的 UTC 瞬间、时区缩写/fold、Job 名、状态、实际 Job、所属轮次；
- `GET /api/rounds` 与 `GET /api/rounds/{id}`：每轮额度、已用调用数、查询/创建分项、逐次台账；
- `GET /api/calls?round_id=&slot_uid=`：全部 API 调用明细；
- `GET /api/report`：直接返回中文 Markdown 演练报告（计划点表 + 每轮调用表）；
- 模拟 API 侧 `GET http://localhost:8001/sim/jobs`、`/sim/requests` 可独立核对“是否真的建成/请求是否到达”。

---

## 二、用 Docker Compose 启动（推荐交付方式）

前置：安装 Docker Engine 与 Compose v2（`docker compose` 子命令）。

```bash
# 在仓库根目录 /workspace
docker compose up --build          # 首次构建并启动 api(:8001) + controller(:8000)
```

启动后：

- 控制器演练台（**值班员操作入口**）：<http://localhost:8000/docs>
- 模拟 Kubernetes API 的 Swagger：<http://localhost:8001/docs>
- 健康检查：`curl http://localhost:8000/api/health`（控制器会顺带检查 api 可达性）

常用运维命令：

```bash
docker compose logs -f controller   # 看控制器日志
docker compose restart controller  # 真实重启控制器（SQLite 卷 drill-data 保留状态）
docker compose down                # 停止；数据卷保留
docker compose down -v             # 停止并删除演练数据库（彻底重置）
```

两个服务共用同一个镜像（`Dockerfile`，基于 `python:3.11-slim` + 锁版本依赖），
仅启动命令不同；两个 SQLite 文件都在命名卷 `drill-data` 的 `/data` 下
（`controller.db` 与 `k8s_api.db` 分离）。`api` 配置了 healthcheck，
`controller` 通过 `depends_on: condition: service_healthy` 等待 API 就绪。

---

## 三、没有 Docker 时的本地运行（本仓库自测采用的方式）

需要 Python 3.11+（系统自带 3.11 即可，时区数据用系统 `zoneinfo`）。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**方式 A：一键端到端自测（推荐先跑这个）**——脚本会自动用当前 Python 拉起
模拟 API 与控制器两个 uvicorn 进程（临时 SQLite 目录、随机端口），
并在故障场景中**真实 kill/重启控制器进程**：

```bash
.venv/bin/python scripts/self_test.py
# 可选：--docker 改用 docker compose；--base-url/--api-base 对接已运行的栈
```

**方式 B：手动起双进程，再按第四节在 /docs 操作**：

```bash
PYTHON=.venv/bin/python ./scripts/run_local.sh
# 控制器 http://127.0.0.1:8000/docs ，模拟 API http://127.0.0.1:8001
```

随后可对常驻栈跑远程模式自测（重启走 `/api/controller/restart` 端点）：

```bash
.venv/bin/python scripts/self_test.py --base-url http://127.0.0.1:8000 \
    --api-base http://127.0.0.1:8001 --report /tmp/selftest-remote.md
```

单元/逻辑测试（不依赖网络与 Docker，用临时 SQLite + 内存 Fake API）：

```bash
PYTHONPATH=. .venv/bin/python -m pytest tests/ -q
```

---

## 四、在 `/docs` 里的值班操作剧本（逐步）

打开 <http://localhost:8000/docs>（本地方式为对应端口的 `/docs`）。
`POST /api/drill/config` 的请求体已内置两个 Swagger 示例，默认示例就是
2026-11-01 拨回双时刻场景，可直接 Execute，也可改停摆区间与补跑时限。

### 步骤 1：填停摆区间与补跑时限，生成计划

`POST /api/drill/config`（默认值如下，等价于 Swagger 预填示例）：

```json
{
  "timezone": "America/New_York",
  "local_time": "01:30",
  "dates": ["2026-11-01"],
  "initial_clock": "2026-11-01T04:00:00Z",
  "outage_start": "2026-11-01T05:00:00Z",
  "outage_end": "2026-11-01T07:30:00Z",
  "catchup_deadline": "2026-11-01T12:00:00Z",
  "namespace": "inspection"
}
```

- `outage_start/outage_end`：控制器停摆区间（UTC），覆盖两个计划点
  （05:30Z、06:30Z）；
- `catchup_deadline`：补跑时限（UTC 绝对截止时刻）；
- 提交后返回两个 `slots`，含各自 UTC、`tz_abbr`、`fold` 与 Job 名；
  同时会清空上一轮演练在模拟 API 中的残留 Job。

> 若要演示“过期未建跳过”，把 `catchup_deadline` 改成早于恢复时刻，
> 例如 `2026-11-01T06:00:00Z`（Swagger 第二个示例）。

### 步骤 2：推进时钟到恢复时刻

`POST /api/clock/advance`：

```json
{ "to": "2026-11-01T07:30:00Z" }
```

也可用 `{"minutes": 120}` 相对推进。返回会提示是否跨过 `outage_end`、
哪些计划点变为到点。**时钟未到 `outage_end` 时跑轮次会被 409 拒绝**
（控制器仍在停摆区间）。

### 步骤 3（可选）：注入故障

- 模拟“创建请求未落库就断开”：`POST /api/fault`
  `{"mode": "disconnect_before_write", "one_shot": true}`
- 模拟“建成后丢回执”：`{"mode": "drop_response_after_commit", "one_shot": true}`
- 关闭：`{"mode": "off"}`

故障是一次性的，只作用于下一次创建；`GET /api/fault` 可查武装状态。

### 步骤 4：按额度跑恢复轮次

`POST /api/controller/round`，例如 `{"quota": 2, "note": "恢复第一轮"}`。
在 `/docs` 中该接口已内置 `quota_one_step`（额度 1）与 `quota_two`（额度 2）
两个请求示例，可直接 Execute。响应包含 `round`（状态、`calls_used`、摘要）、
`calls`（逐次调用）、`outcomes`（每个计划点的动作与结果，续建时带
`resumed_from_round`）。

#### 4a. 额度恒为 1 的修复剧本（本题点名演示，与自测 S7 一致）

时钟停在步骤 2 的 `2026-11-01T07:30:00Z`（恢复后、`12:00Z` 截止前），
**每轮只给 1 次调用**，连续 4 轮即可建完两个 Job；轮间随时可以重启控制器：

| 轮次 | 请求 | 本轮唯一调用 | 落库状态变化 | 建成轮次 |
|---|---|---|---|---|
| R1 | `{"quota":1}` | `GET .../jobs?labelSelector=drill/slot-uid=...0530Z` → `ok_empty` | 第一点 `scheduled` + 检查点 `query_empty_pending_create`（`query_round_id=R1`） | — |
| — | **重启控制器**（`POST /api/controller/restart` 或 `docker compose restart controller`） | — | 检查点/轮次/台账从 SQLite 恢复 | — |
| R2 | `{"quota":1}` | `POST .../jobs`（凭检查点**直接续建，不再查询**）→ `ok 201` | 第一点 `created`，`created_round_id=R2` | **R2** |
| R3 | `{"quota":1}` | `GET ...?slot-uid=...0630Z` → `ok_empty` | 第二点检查点落盘 | — |
| — | **再重启一次**（可选，演示第二点检查点跨重启） | — | 检查点仍在 | — |
| R4 | `{"quota":1}` | `POST .../jobs` → `ok 201` | 第二点 `created`，`created_round_id=R4`，轮次 `completed` | **R4** |

核对（台账能查到每次调用与各 Job 建成轮次）：

```bash
curl -s http://localhost:8000/api/rounds | python -m json.tool   # 4 轮，每轮 used=1
curl -s 'http://localhost:8000/api/calls' | python -m json.tool  # 4 条：query/create/query/create，均 charged=1
curl -s http://localhost:8000/api/slots | python -m json.tool    # 两点 created，created_round_id=2 / 4
curl -s http://localhost:8000/api/report                        # Markdown 报告含每轮台账与建成轮次
curl -s http://localhost:8001/sim/jobs                           # 模拟 API 恰有 2 个 Job
```

本仓库已用 Compose 等价双进程栈（相同 uvicorn 命令/环境变量/端口，真实 kill
并重启控制器进程）完整实录该剧本，证据见
[`docs/quota-one-demo.log`](docs/quota-one-demo.log) 与
[`docs/quota-one-report.md`](docs/quota-one-report.md)。

**过截止变体（与自测 S8 一致）**：R1 额度 1 查第一点得到空检查点后，
`POST /api/clock/advance {"to":"2026-11-01T12:01:00Z"}`（已过 `12:00Z` 截止），
再跑 `{"quota":1}`：本轮过期清扫把两个点都置 `skipped_expired`、**0 次 API
调用、没有任何创建**——即使上轮查空也不能创建。

**丢回执变体（与自测 S9/S5 一致）**：武装 `drop_response_after_commit` 后按
额度 1 跑：R1 查空 → R2 续建 POST 真实 201 但回执丢失（点置 `uncertain`，
台账保留 HTTP 201）→ 重启 → R3 额度 1 只发 1 次查询即 `ok_found` 对账，
**不再 POST**；随后 R4 查第二点、R5 续建。每点全程仅 1 次创建。

#### 4b. 额度 2 的推荐节奏（旧剧本，与自测 S1 一致）

1. 先 `quota=2` 跑第一轮：第一个时刻的“查询 + 创建”恰好用满 2 次，
   轮次 `quota_exhausted`，第二个时刻未开始；
2. 再 `quota=2` 跑第二轮：第二个时刻建成；
3. `GET /api/slots` 确认两个 `created`；`GET /api/overview` 看全貌；
   或直接 `GET /api/report` 看 Markdown 报告。

> 说明：修复后即使上一轮额度 1 只完成了查询，下一轮用 `quota=2` 也会先
> 续建被打断的点（1 次调用），再开始下一个点的查询（1 次），推进只会更快、
> 不会重复查询已检查过的点。

### 步骤 5：故障演练中的重启与补跑

- **断开场景**：武装 `disconnect_before_write` → 跑 `quota=4`
  （第一个点查询成功、创建断开记 `failed`；第二个点正常建成）→
  `POST /api/controller/restart`（或 `docker compose restart controller`）→
  再跑 `quota=2`：查询发现第一个点无 Job → 创建补跑成功。
- **丢回执场景**：武装 `drop_response_after_commit` → 跑 `quota=4`
  （第一个点 `uncertain`，但 API 侧 Job 已存在）→ 重启控制器 →
  跑 `quota=3`：只发 1 次查询即对账命中，不重复创建。

### 步骤 6：核对

```bash
curl -s http://localhost:8000/api/slots | python -m json.tool
curl -s http://localhost:8000/api/rounds | python -m json.tool
curl -s http://localhost:8000/api/rounds/1 | python -m json.tool
curl -s http://localhost:8000/api/report        # Markdown
curl -s http://localhost:8001/sim/jobs         # 模拟 API 中实际建成的 Job
curl -s http://localhost:8001/sim/requests     # API 收到的请求日志（佐证断开的 POST 未到达）
```

---

## 五、实测结果（本环境真实执行）

实测环境：Linux 7.0（x86_64）、Python 3.11.2、FastAPI 0.115.6、
Uvicorn 0.34.0、httpx 0.28.1、Pydantic 2.10.4、pytest 8.3.4；
系统带 `America/New_York` 时区数据。

### 1. 自动化测试

- `pytest tests/ -q`：**16 passed**
  - `tests/test_timeplan.py`（7 项）：拨回日双瞬间/偏移/fold、Job 名稳定、
    相邻日偏移、多日排序、2025 年拨回同样双时刻、ISO 解析；
  - `tests/test_reconcile.py`（9 项）：双时刻额度跨轮、额度 1 查询/创建跨轮
    检查点续建、**额度恒 1 四轮建完双 Job + 关库重开模拟重启接续**、
    **查空检查点后过截止只过期不创建**、**额度 1 丢回执先查询核实不重复创建**、
    断开+重启+补跑、丢回执+重启对账去重、过期跳过、分阶段时钟部分过期；
  - 其中“重启”用关闭并重新打开同一 SQLite 文件模拟进程重启，
    内存 Fake API 跨重启保留 Job；另用旧版 v1 表结构验证了 schema v2 自动迁移。

### 2. 端到端自测（真实 HTTP + 真实进程重启）

`scripts/self_test.py` 默认 `spawn-local` 模式自动拉起两个 uvicorn 进程，
**85/85 项检查全部通过**（退出码 0），覆盖 S0–S9（本轮新增 S7–S9 共 33 项）：

| 场景 | 验证点 | 结果 |
|---|---|---|
| S0 | `/docs` 200 且含 Swagger；`/openapi.json` 含全部端点与额度 1 示例 | ✅ |
| S1 | 双 01:30 = 05:30Z(EDT,-240,f0)/06:30Z(EST,-300,f1)；额度 2 两轮续跑；API 恰 2 Job；重复轮次 0 调用不重建 | ✅ 14 项 |
| S2 | 截止 06:00、07:30 恢复：两点均 `skipped_expired`，0 调用、0 Job | ✅ |
| S3 | 截止 06:15/06:20 恢复：05:30 点过期跳过、06:30 点未到点保持 scheduled；推进后第二个也过期 | ✅ |
| S4 | **断开未落库**：台账 `request_sent=0`、API 仅 1 Job、POST 日志仅 1 条；**真实 kill 控制器进程并重启**；重启后状态恢复；补跑先 `ok_empty` 再 `ok`；最终 2 Job 无重复 | ✅ 12 项 |
| S5 | **建成丢回执**：失败调用保留 HTTP 201；API 侧已有 2 Job、2 条 POST；**真实重启**；对账轮仅 1 次 `query/ok_found`；第一点全程仅 1 次创建调用 | ✅ 9 项 |
| S6 | 三日 4 时刻；每轮额度 3 经 4 轮（3/3/3/2 次调用）全部建成；Job 名含 `20261031t0530z / 20261101t0530z / 20261101t0630z / 20261102t0630z`；每轮不超额度 | ✅ |
| S7 | **本题修复回归**：默认双场景、时钟停 07:30；额度恒 1 共 4 轮，调用序列严格为 `query(0530)→create(0530,R2)→query(0630)→create(0630,R4)`，每轮 seq=1 且扣费；**两次真实 kill/重启控制器**（分别在两个查空检查点之后）检查点从 SQLite 恢复；两点 `created_round_id=2/4`；台账 4 条、每点 1 查询+1 创建；API 恰 2 Job；幂等轮 0 调用 | ✅ 16 项 |
| S8 | **截止规则**：R1 额度 1 查空留检查点 → 时钟推到 12:01（过 12:00 截止）→ R2 额度 1 零调用、两点 `skipped_expired`、检查点清除、全程无 create、API 0 Job | ✅ 6 项 |
| S9 | **额度 1 + 丢回执**：R2 续建 POST 真实 201 后回执丢失（`uncertain`）→ 真实重启 → R3 仅 1 次 `query/ok_found` 对账、不补 POST；R4 查第二点、R5 续建；第二点台账同样 1 查询+1 创建；最终 2 Job、API POST 日志恰 2 条 | ✅ 11 项 |

证据文件：

- 逐项结果表（脚本生成，85/85）：[`docs/selftest-report.md`](docs/selftest-report.md)
- 完整控制台输出（含 S4/S5/S7×2/S9 共 5 次真实重启的 PID 与全部 PASS 明细）：
  [`docs/selftest-console.log`](docs/selftest-console.log)
- **额度 1 `/docs` 剧本专项实录**（Compose 等价双进程栈、8000/8001 端口、
  两次真实进程重启，含 Part B 过截止）：[`docs/quota-one-demo.log`](docs/quota-one-demo.log)
- 该剧本生成的中文 Markdown 报告（可见两点建成轮次 R2/R4 与逐轮台账）：
  [`docs/quota-one-report.md`](docs/quota-one-report.md)
- 另以 `scripts/run_local.sh` 起常驻栈、用 `--base-url/--api-base` 远程模式
  跑同一套脚本：**85/85 通过**（该模式重启走 `POST /api/controller/restart`
  进程内重载，事件表记录 5 次 `controller_restart`）。
- Docker Compose 校验：本机无 docker 守护进程且非 root/无 user namespace，
  无法 `compose up`；已用官方 Compose v2 二进制执行
  `docker compose -f docker-compose.yml config`（等价 `compose config`）
  **退出码 0**，服务/命令/环境/健康检查/依赖/卷渲染正确；随后用与 Compose
  完全相同的 uvicorn 命令、环境变量语义和端口拉起双进程完成上述全部实测。
- 手工边界检查：错误停摆顺序/空推进/`quota=0`/非法故障模式均 422，
  未到恢复时刻跑轮次 409，未知轮次 404，`GET /api/report` 返回中文 Markdown；
  `python -m compileall` 通过；旧版 v1 控制器库可自动迁移到 schema v2。

---

## 六、交付文件清单与改动核对

```
/workspace
├── Dockerfile                  # python:3.11-slim + requirements；两服务共用镜像
├── docker-compose.yml          # api + controller 两服务、健康检查、depends_on、命名卷
├── requirements.txt            # fastapi/uvicorn[standard]/httpx/pydantic（实测版本锁定）
├── requirements-dev.txt        # pytest
├── .dockerignore / .gitignore
├── README.md                   # 本说明（做成 / 修复 / 实测 / 待补）
├── app/
│   ├── settings.py             # 环境变量与默认演练场景
│   ├── timeplan.py             # 纽约 DST 双 01:30 -> UTC 瞬间（含往返校验）
│   ├── schemas.py              # /docs 请求模型与校验
│   ├── controller_db.py        # 控制器 SQLite（config/clock/slots 含跨轮检查点迁移/rounds/calls/fault/events）
│   ├── k8s_store.py            # 模拟 API SQLite（k8s_jobs + 请求日志，唯一约束）
│   ├── k8s_client.py           # httpx 客户端、两类故障注入、Job 清单构造
│   ├── reconcile.py            # 轮次引擎：过期清扫/额度/查空检查点续建/先查后建/状态流转
│   ├── api_server.py           # 模拟 K8s API FastAPI（:8001）
│   └── main.py                 # 控制器 FastAPI（:8000，/docs 与全部查询端点、额度1示例）
├── scripts/
│   ├── self_test.py            # 85 项 E2E（S0–S9；spawn 自动双进程+真实重启 / remote / --docker）
│   └── run_local.sh            # 本地双进程一键启动
├── tests/
│   ├── test_timeplan.py        # 7 项时区测试
│   └── test_reconcile.py       # 9 项轮次/检查点/故障/重启/过期测试
└── docs/
    ├── selftest-report.md      # 最近一次 E2E 逐项报告（85 项）
    ├── selftest-console.log    # 最近一次 E2E 完整控制台日志（含 5 次真实重启）
    ├── quota-one-demo.log      # 额度 1 四轮建完双 Job + 两次重启的 /docs 实操实录
    └── quota-one-report.md     # 该额度 1 剧本生成的中文 Markdown 报告（建成轮次 R2/R4）
```

交付前已核对：`python -m compileall` 与两应用导入、OpenAPI 生成均通过；
`pytest` 16/16；E2E（spawn 真实进程重启）85/85；远程常驻栈模式同样 85/85；
额度 1 专项实录退出码 0；工作区无残留测试进程与端口占用
（自测数据在 `/tmp/cron-drill-selftest-*` 与 `/tmp/demo-stack/`，仓库内不产生 `data/`）。

---

## 七、待补事项与已知限制（如实说明）

1. **Docker Compose 栈未在本沙箱真正 `up`**：该环境没有 `docker` 守护进程/CLI、
   当前用户非 root 且无 sudo，`unshare -Ur` 被内核拒绝（无法 rootless Docker），
   因此 `docker compose up --build` 无法在此机器实跑。已完成的替代验证：
   ① 下载官方 Compose v2.29.7 二进制执行 `docker compose -f docker-compose.yml config`
   **退出码 0**，渲染出的两个服务的 uvicorn 命令、`/data` 卷、环境变量
   （控制器 `K8S_API_BASE_URL=http://api:8001`）、健康检查与
   `depends_on: service_healthy` 均正确；② 用与 Compose 完全相同的 uvicorn
   启动命令、相同环境变量语义（仅 API 地址由容器名 `api:8001` 换为
   `127.0.0.1:8001`，端口仍是 8000/8001，两个 SQLite 同放一个数据目录，
   等价命名卷 `/data`）拉起双进程，跑通 S0–S9 全套（最终 85/85）与额度 1 专项实录，
   并在实录中用真实 kill/重拉控制器进程等价 `docker compose restart controller`。
   在有 Docker 的环境请执行 `docker compose up --build` 后运行
   `.venv/bin/python scripts/self_test.py --docker`（Docker 模式会自动
   `compose up --build -d` 并用 `docker compose restart controller` 做重启；
   新版 S7/S9 的两次重启同样走该路径；旧卷中的 v1 控制器库会在启动时自动
   迁移到 schema v2）。该 `--docker` 路径本身在本机未能验证。
2. **故障是确定性的传输层模拟**：`disconnect_before_write` 采用“不发出请求 +
   抛出模拟断连”的方式（台账与 API 请求日志可证明未到达/未落库），
   没有制造真实 TCP RST、半开连接或网络分区；`drop_response_after_commit`
   则是真实 HTTP 提交成功后丢弃客户端回执。若需要更强保真，可在模拟 API 侧
   加断连中间件或引入 toxiproxy。
3. **虚拟时钟手动推进、轮次显式触发**：这是题目“推进时钟 + 每轮设额度”的
   演练形态，没有后台定时 worker 自动跑轮；接入真实 CronJob 控制器时，
   `run_round` 的对账逻辑可直接复用，时钟换成真实时间与 `startingDeadlineSeconds`。
4. **模拟 K8s API 只覆盖 Job 最小表面**（list/create/get + 等值标签选择器、
   K8s 风格 409/404 响应），不执行容器、不涉及 RBAC/etcd/真实 CronJob 控制器；
   Job 清单中的 `bitnami/kubectl` 巡检命令不会真正拉取执行。
5. 未配置 ruff/mypy/CI；未做浏览器级 Swagger 点击自动化（已校验 `/docs`
   返回 200、OpenAPI 含端点与预填示例）。
6. 默认剧本固定在 **2026-11-01**（2026 年拨回日）；`timezone/local_time/dates`
   均已参数化，其他年份/时区可在配置中直接改；春季跳变日 01:30 等边界由
   `timeplan` 的 UTC 往返校验处理（01:30 本身在春令跳变 02:00 之前，不受缺失小时影响）。
7. 本次改动按惯例保留在工作区未自动提交 git；如需落库可在确认后提交。
