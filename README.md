# 绘图仪串稿排障 API（Plotter Cross-Draft Troubleshooting）

制版员把甲稿、乙稿同时发往**同一台绘图仪的两个队列**：甲稿还没画完，纸上就多出乙稿的一笔。
本项目实现一个排障 API，并内置**两台本地模拟绘图仪**，完整覆盖：

1. 按队列名提交图稿，每笔给出起止坐标；
2. 可在**指定一笔落纸后暂停**，再让设备续画（用于确定性复现）；
3. 接口只依据**实际落笔记录**，指出串稿的**机号、纸号、涉及图稿、首处串笔位置**；
4. **在线启用修复**：服务进程不重启、继续接单，另一台机照常出图；
   - 没串稿的图留在原纸上续画；
   - 串稿纸标废，画在上面的每个图稿各用**新纸按原笔序完整重画一次**；
   - 换纸时仍在排队的旧笔画被 **paper epoch 屏障**拦截，绝不混进新图；
   - 修复后同机并发来稿，每稿各出一张干净图；
5. **切回原模式**后，用全新稿可再次重现串笔（新纸号、新事件）。

服务为 **Python 3.11 标准库零依赖**实现，可通过 **Docker Compose** 一键启动。

---

## 一、快速开始（Docker Compose）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up -d --build          # 构建并后台启动 API + 两台模拟绘图仪
docker compose ps                     # 看到 plotter-troubleshoot-api 为 healthy
curl -s http://localhost:8080/health  # 健康检查
```

启动后：

- API 根目录（接口目录）：<http://localhost:8080/>
- 健康检查：`GET http://localhost:8080/health`
- 串稿诊断：`GET http://localhost:8080/api/diagnosis`

运行内置的**端到端故事线自检**（容器内跑完整任务剧本，148 项断言）：

```bash
docker compose --profile test run --rm selftest
# 或在宿主机直接跑（先启动服务）：
python3 scripts/selftest.py --base-url http://localhost:8080
```

查看日志 / 停止：

```bash
docker compose logs -f plotter-api
docker compose down
```

> Compose 只暴露 `8080` 端口；容器内服务监听 `0.0.0.0:8080`。
> 自检容器通过 compose 内网访问 `http://plotter-api:8080`，并等待 API 健康后才运行。

## 二、本地直接运行（无需 Docker、无需安装依赖）

```bash
cd /workspace          # 本仓库根目录
python3 -m app.server  # 默认 0.0.0.0:8080；可用 PORT=9000 或 PORTS=8080,8000 覆盖
```

一键验证（单元测试 + 启动服务 + 端到端自检）：

```bash
bash scripts/verify.sh          # 默认 8080，可传端口：bash scripts/verify.sh 9000
python3 -m unittest discover -s tests -v   # 仅引擎单元测试（6 项）
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | 监听地址 |
| `PORT` | `8080` | 监听端口（`PORTS` 可逗号分隔监听多个） |
| `PLOTTER_STROKE_DELAY_MS` | `20` | 每笔模拟运笔耗时；自检/压测可调 `0` |

---

## 三、预置拓扑（两台模拟绘图仪 + 三个命名队列）

| 机号 | 名称 | 角色 | 队列 | 绑定 |
| --- | --- | --- | --- | --- |
| `M1` | 一号绘图仪 `Plotter-01` | **串稿发生机**：两个队列共用同一张机器纸（原模式缺陷） | `jia`（甲稿队列）、`yi`（乙稿队列） | M1 |
| `M2` | 二号绘图仪 `Plotter-02` | 对照机：修复期间始终照常出图 | `bing`（丙稿队列） | M2 |

队列可通过 `POST /api/queues` 动态创建并绑定任意机号。

### 两种运行模式

- **`original`（原模式 / 串稿模式，默认）**：每台机持有一张“共享纸”，该机所有队列的所有作业都把笔画写到同一张纸上。两个队列并发时，甲稿未完成，乙稿的笔就会出现在同一张纸 → 串稿。
- **`repaired`（修复模式 / 隔离模式）**：每个图稿作业在首次落笔时绑定一张**专属新纸**（`kind=job`；修复重画为 `kind=redraw`），一纸一稿，从物理台账上杜绝串稿。

模式是**进程内热切换**，不重启服务、不断开接单；切换到 `original` 时会为每台机新装一张共享纸，因此“切回原模式用新稿重现”不会被历史纸张干扰。

### 执行与暂停模型

- 每台绘图仪一个调度线程，按**笔画粒度轮转**调度该机上所有作业；每笔执行（模拟运笔）后写一条 `PenRecord`（实际落笔记录，全局递增 `seq`）。
- 提交时可带 `pause_after: k`（**零基**笔画序号）：画完第 `k` 笔（即第 `k+1` 笔落纸）后，**该作业**进入 `paused`，调度器转而服务其它队列的作业——这正是“甲稿暂停后乙稿一笔落上同纸”的确定性来源。
- 也可事后武装：`POST /api/jobs/{job_id}/pause-after {"stroke_index": k}`；作业级 `pause/resume`，整机级 `POST /api/machines/M1/pause|resume`。

### 换纸屏障（旧排队笔画不混新图）

每张纸有 `epoch`，每个作业记录自己绑定的 `paper_id/paper_epoch`。修复时：

1. 串稿纸置 `scrapped`（记录与证据全部保留）；
2. 纸上每个图稿的旧在途作业置 `superseded`；其**尚未画的排队笔画**仍会被调度到，但在落笔前被屏障判定拦截（原因 `job-superseded-by-redraw` / `paper-scrapped` / `paper-epoch-barrier` 等），逐条写入 `GET /api/blocked`；
3. 同时为每个涉事图稿创建 `redraw` 作业，在**全新纸**上按原笔画顺序完整重画。

因此旧笔画既不会写到废纸上，更不会出现在新图上；新纸上只有重画稿自己的完整笔序。

---

## 四、API 参考

所有请求/响应均为 JSON（`Content-Type: application/json`）。错误形如
`{"ok": false, "error": {"code": "not_found", "message": "..."}}`，状态码：
`200/201` 成功，`400` 参数错误，`404` 路径/队列/机号/作业/纸不存在。

### 1. 健康与总览

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 接口目录与预置拓扑 |
| `GET /health` | `{status, mode, uptime_s, machines, queues, records}` |
| `GET /api/state` | 全量快照：机、队列、纸（含图稿集合/记录数）、作业、最近事件 |
| `GET /api/events?limit=100` | 引擎事件流（提交、落笔、暂停、修复、拦截等） |
| `POST /api/reset` | 重置为初始拓扑（测试/反复演练用） |

### 2. 绘图仪与队列

```bash
GET  /api/machines                 # 两台模拟绘图仪状态
GET  /api/machines/M1              # 单机详情（含其纸张、作业）
POST /api/machines/M1/pause        # 整机暂停调度（闸门）
POST /api/machines/M1/resume       # 整机续画

GET  /api/queues                   # 队列列表
POST /api/queues                    # 新建队列 {"name":"q-new","machine_id":"M1","label":"..."}
```

### 3. 按队列名提交图稿（核心）

```bash
curl -s -X POST http://localhost:8080/api/queues/jia/submit \
  -H 'Content-Type: application/json' \
  -d '{
    "artwork_id": "jia-001",
    "name": "甲稿",
    "pause_after": 1,
    "strokes": [
      {"x1": 0,   "y1": 0,  "x2": 100, "y2": 0},
      {"x1": 100, "y1": 0,  "x2": 100, "y2": 60},
      {"x1": 100, "y1": 60, "x2": 0,   "y2": 60},
      {"x1": 0,   "y1": 60, "x2": 0,   "y2": 0}
    ]
  }'
```

笔画坐标支持三种写法：

- 对象：`{"x1":0,"y1":0,"x2":10,"y2":0}`（也接受 `{"start":{"x":0,"y":0},"end":{"x":10,"y":0}}`）；
- 四元数组：`[0, 0, 10, 0]`。

字段：

- `strokes`：必填、非空；每笔是一条从 `(x1,y1)` 到 `(x2,y2)` 的线段（一笔 = 一次落笔记录）；
- `artwork_id`：可选，缺省自动生成（`art-00001`…）；重画复用同一图稿对象；
- `name`：可选图稿名；
- `pause_after`：可选，零基笔画序号；画完该笔后该作业暂停；
- `pause_after_stroke_id`：可选，如 `"st-01"`（默认笔画 id 为 `st-00…`）。

返回 `201`：

```json
{"ok": true, "job": {
  "job_id": "job-00001", "artwork_id": "jia-001", "queue_name": "jia",
  "machine_id": "M1", "state": "queued", "total_strokes": 4,
  "drawn_count": 0, "paper_id": "P-M1-0001", "paper_epoch": 1,
  "pause_after": 1, "kind": "normal"}}
```

别名提交：`POST /api/submit` 或 `POST /api/jobs`，body 中用 `"queue": "jia"` 指定队列。

### 4. 作业控制与查询

```bash
GET  /api/jobs                       # 作业列表（摘要）
GET  /api/jobs/job-00001             # 详情：笔画、落笔记录、屏障事件
POST /api/jobs/job-00001/pause-after  {"stroke_index": 2}   # 事后武装暂停点
POST /api/jobs/job-00001/pause      # 下一笔前暂停
POST /api/jobs/job-00001/resume      # 续画
POST /api/jobs/job-00001/cancel     # 取消（剩余笔画由屏障拦截留痕）
```

作业状态机：`queued → running → paused → running … → done`；修复时旧作业转为
`superseded`（其排队笔画被屏障拦截），手动取消为 `cancelled`。

### 5. 纸张与实际落笔台账

```bash
GET /api/papers                       # 全部纸号：id、机号、kind、status、artwork_ids、记录数
GET /api/papers/P-M1-0001            # 纸张详情 + 该纸全部落笔记录 + 拦截事件
GET /api/records?paper_id=P-M1-0001   # 落笔台账，可按 machine_id/paper_id/job_id/artwork_id 过滤、limit
GET /api/blocked                      # 换纸屏障拦截的旧笔画
GET /api/artworks                     # 图稿清单（含完整笔画定义）
```

一条落笔记录（诊断的事实来源）示例：

```json
{
  "seq": 3, "record_id": "rec-000003", "ts": "2026-12-09T17:30:00.123Z",
  "machine_id": "M1", "paper_id": "P-M1-0001", "paper_epoch": 1,
  "job_id": "job-00002", "artwork_id": "yi-001", "queue_name": "yi",
  "stroke_index": 0, "stroke_id": "st-00",
  "x1": 10.0, "y1": 10.0, "x2": 40.0, "y2": 10.0,
  "start": {"x": 10.0, "y": 10.0}, "end": {"x": 40.0, "y": 10.0},
  "location": {"x": 10.0, "y": 10.0}, "kind": "normal", "status": "drawn"
}
```

### 6. 串稿诊断（排障结论）

```bash
GET /api/diagnosis            # 别名：/api/diagnose、/api/diagnostics、/api/incidents
GET /api/diagnosis?machine_id=M1
```

诊断算法**只读取落笔台账**：按 `(machine_id, paper_id)` 分组，一张纸上出现 ≥2 个
`artwork_id` 即判定串稿；以该纸第一笔的图稿为“原画图稿”，第一条属于其它图稿的记录即
**首处串笔**。返回：

```json
{
  "ok": true, "mode": "original", "incident_count": 1,
  "latest": {
    "incident_id": "X-P-M1-0001",
    "machine_id": "M1", "machine_name": "一号绘图仪",
    "paper_id": "P-M1-0001", "paper_status": "active",
    "primary_artwork_id": "jia-001",
    "artworks": [
      {"artwork_id": "jia-001", "name": "甲稿", "queue_names": ["jia"],
       "job_ids": ["job-00001"], "stroke_count_on_paper": 2, "total_strokes": 4},
      {"artwork_id": "yi-001", "name": "乙稿", "queue_names": ["yi"],
       "job_ids": ["job-00002"], "stroke_count_on_paper": 1, "total_strokes": 3}
    ],
    "involved_artwork_ids": ["jia-001", "yi-001"],
    "first_cross_stroke": {"artwork_id": "yi-001", "stroke_index": 0,
                           "x1": 10, "y1": 10, "x2": 40, "y2": 10,
                           "location": {"x": 10, "y": 10}},
    "first_cross_position": {"x": 10.0, "y": 10.0},
    "primary_strokes_before_cross": 2, "primary_total_strokes": 4,
    "primary_unfinished_when_crossed": true,
    "intruder_stroke_count": 1
  },
  "summary": {"cross_paper_count": 1, "machine_ids": ["M1"],
              "artwork_ids": ["jia-001", "yi-001"]}
}
```

四个必答要素直接对应字段：**机号** `machine_id`、**纸号** `paper_id`、
**涉及图稿** `artworks / involved_artwork_ids`、**首处串笔位置**
`first_cross_position`（及完整 `first_cross_stroke`）。

### 7. 在线修复与模式切换

```bash
POST /api/repair/enable     # 热启用修复（别名 /api/repair/on、POST /api/repair）
POST /api/repair/disable    # 切回原模式并换新共享纸（别名 /api/repair/off）
POST /api/mode  {"mode": "repaired"}    # repaired 等价于启用修复
POST /api/mode  {"mode": "original"}
GET  /api/repair/status
```

`/api/repair/enable` 的处理与返回：

1. 进程内把模式切到 `repaired`（HTTP 服务与两台调度线程继续运行）；
2. 重新诊断所有串稿纸；未处置的串稿纸 → `scrapped`；
3. 纸上每个图稿的旧在途作业 → `superseded`（排队旧笔画交由屏障拦截并留痕）；
4. 每个涉事图稿创建 `redraw` 作业与全新 `redraw` 纸，按原笔序完整重画；接口会等待
   重画完成后返回每个重画作业的终态；
5. 其它纸张/机台（如 M2 的干净作业）完全不动。

#### 修复批次回执（制版员凭回执取图）

每次启用修复都会生成一个**修复批次**（`batch_id`，如 `rb-0001-0001`，前缀中的
`0001` 是演练代次——每调用一次 `/api/reset` 代次加一）。回执的所有结论只来自
**实际落笔台账**，不看作业自己声明的状态：

- **机台暂停时不谎报完成**：若调用时 M1 处于整机暂停、两张新纸一笔未落，回执
  `status="partial"`、`complete=false`、`timed_out=true`，每个重画作业
  `drawn_count=0`，并在 `pending_jobs` 中列出全部待完成作业（作业号、纸号、
  已落/总笔数、剩余笔数）。
- **同批重复调用幂等**：同一代内重画在途时再次调用（含并发调用），复用同一个
  批次，两份回执的 `batch_id` 与重画作业号完全一致，**全程只出一套图**（不会
  新建第二批 redraw 纸）；回执带 `reused_existing_batch=true`。
- **画全才算完成**：每张新纸都按原稿笔序画全（`drawn_count == total_strokes`
  且作业 `done`）批次才转为 `status="complete"`。
- **续画后凭原号查询**：机台恢复后续画，可直接 `GET /api/jobs/{job_id}` 凭原
  作业号查到该作业的实际落笔记录；再次调用 enable 取同批次最新回执即转 complete。
- **等待时限可配**：请求体可选 `"wait_timeout": 2.0`（秒，默认 20）。到时仍未
  出齐就返回 partial 而不是无限挂起；批次本身仍在后台推进，后续调用可取到完成态。
- **reset 中止旧批次**：等待期间调用 `POST /api/reset` 重开演练，在途批次立即
  置 `status="aborted"` 并唤醒等待中的请求（不会傻等超时），回执标明
  `aborted=true`、`abort_reason` 与新旧代次。
- **作业号复用隔离**：reset 后新一轮演练的作业号从 `job-00001` 重新计数。旧批次
  在 reset 清空前会**冻结自包含快照**（含总笔数、当时实际落笔数、纸号、笔画定义），
  因此即使新稿复用了同一作业号，旧回执/旧批次查询也只反映旧批次的笔数（快照带
  `stale=true` 标记），绝不引用新稿数据；新一轮的 `remediation_log` 只记本轮操作。

回执字段（节选）：

```json
{
  "ok": true,
  "status": "partial",                 // complete / partial / active / aborted
  "aborted": false, "complete": false, "timed_out": true,
  "batch_id": "rb-0001-0001",
  "generation": 1, "current_generation": 1,
  "reused_existing_batch": false,
  "pending_jobs": [
    {"job_id": "job-00003", "artwork_id": "jia-001", "paper_id": "P-M1-0002",
     "state": "queued", "drawn_count": 0, "total_strokes": 4,
     "pending_strokes": 4}
  ],
  "redraw_jobs": [ /* 同 pending_jobs 的完整快照，含 complete/paper_status 等 */ ],
  "redraw_summary": {"total_jobs": 2, "complete_jobs": 0,
                     "pending_jobs": 2, "one_set_of_papers": 2}
}
```

批次查询接口：

| 方法 路径 | 说明 |
| --- | --- |
| `GET /api/repair/batches` | 全部修复批次（含 reset 前已中止批次的冻结快照） |
| `GET /api/repair/batches/{batch_id}` | 凭批次号取单份回执（别名 `/api/repair/receipts/{id}`） |
| `GET /api/repair/status` | 当前代次、在途批次号、本轮修复日志条数 |

返回节选：

```json
{
  "ok": true, "mode": "repaired",
  "scrapped_papers": [{"paper_id": "P-M1-0001", "status": "scrapped",
                       "scrap_reason": "cross-draft: 2 个图稿共用该纸；首处串笔 seq=3"}],
  "cancelled_or_superseded_jobs": [
    {"job_id": "job-00001", "artwork_id": "jia-001", "remaining_queued": 2},
    {"job_id": "job-00002", "artwork_id": "yi-001", "remaining_queued": 2}],
  "redraw_jobs": [
    {"job_id": "job-00003", "artwork_id": "jia-001", "paper_id": "P-M1-0002",
     "state": "done", "drawn_count": 4, "total_strokes": 4},
    {"job_id": "job-00004", "artwork_id": "yi-001", "paper_id": "P-M1-0003",
     "state": "done", "drawn_count": 3, "total_strokes": 3}],
  "barrier": {"blocked_stroke_events": 4,
              "note": "旧作业换纸前仍在排队的笔画被 epoch/纸张状态屏障拦截，未写入任何新纸。"}
}
```

> 重复调用 `enable` 是幂等的：同一代内复用同一修复批次（同批作业号、只出一套图），
> 已 `remediated` 的废纸不会重复重画；需要干净演练请先 `POST /api/reset`
> （reset 会把在途批次置为 aborted，旧批次冻结快照仍可查询）。

---

## 五、完整复现剧本（curl，可直接照做）

```bash
B=http://localhost:8080
curl -s -X POST $B/api/reset >/dev/null

# ① 对照机 M2 的干净丙稿：画 1 笔后暂停（修复期间它留在原纸）
curl -s -X POST $B/api/queues/bing/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"C","pause_after":0,
  "strokes":[[0,0,50,0],[50,0,50,50],[50,50,0,50]]}'

# ② 甲稿 A 发往 M1 的 jia 队列，画完第 2 笔（index=1）后暂停
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"A","name":"甲稿","pause_after":1,
  "strokes":[[0,0,100,0],[100,0,100,60],[100,60,0,60],[0,60,0,0]]}'
# 轮询直到 A 的 state=paused：
curl -s $B/api/jobs | python3 -m json.tool

# ③ 乙稿 B 发往同一台 M1 的 yi 队列，第 1 笔落在同一张纸（串笔发生）
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"B","name":"乙稿","pause_after":0,
  "strokes":[{"x1":10,"y1":10,"x2":40,"y2":10},
             {"x1":40,"y1":10,"x2":40,"y2":40},
             {"x1":40,"y1":40,"x2":10,"y2":40}]}'

# ④ 排障结论：机号 M1 / 纸号 P-M1-0001 / 图稿 A,B / 首串位置 (10,10)
curl -s $B/api/diagnosis | python3 -m json.tool

# ⑤ 在线启用修复（标废 + 新纸原序重画 + 屏障拦截旧笔画）
curl -s -X POST $B/api/repair/enable | python3 -m json.tool
curl -s $B/api/blocked | python3 -m json.tool      # 旧排队笔画拦截记录
curl -s $B/api/papers | python3 -m json.tool        # P-M1-0001 scrapped；P-M1-0002/0003 redraw complete

# ⑥ 丙稿 C 在 M2 原纸续画完成（没串稿的图留在原纸）
JOB_C=$(curl -s $B/api/jobs | python3 -c "import sys,json;print([j['job_id'] for j in json.load(sys.stdin)['jobs'] if j['artwork_id']=='C'][0])")
curl -s -X POST $B/api/jobs/$JOB_C/resume

# ⑦ 修复后同机并发新稿 D/E：各得一张干净图
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"D","pause_after":1,
  "strokes":[[0,0,12,0],[12,0,12,8],[12,8,0,8]]}'
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"E",
  "strokes":[[20,20,30,20],[30,20,30,30],[30,30,20,30]]}'

# ⑧ 切回原模式，用新稿 A2/B2 重现串笔（新事件 X-P-M1-0006，首串 (5,5)）
curl -s -X POST $B/api/mode -H 'Content-Type: application/json' -d '{"mode":"original"}'
curl -s -X POST $B/api/queues/jia/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"A2","pause_after":0,
  "strokes":[[0,0,9,0],[9,0,9,9],[9,9,0,9]]}'
curl -s -X POST $B/api/queues/yi/submit -H 'Content-Type: application/json' -d '{
  "artwork_id":"B2","pause_after":0,
  "strokes":[[5,5,6,5],[6,5,6,6]]}'
curl -s $B/api/diagnosis | python3 -m json.tool
```

以上剧本已由 `scripts/selftest.py` 自动化（含轮询与 148 项断言，第 [8] 节为修复批次回执专项），
`docker compose --profile test run --rm selftest` 可在容器内一键核验。

---

## 六、任务条款 → 实现对照

| 任务要求 | 实现与验证 |
| --- | --- |
| 两台本地模拟绘图仪 | `app/engine.py` 中 `Machine M1/M2`，各带独立调度线程、笔位/起落笔状态；`GET /api/machines` |
| 同一台绘图仪的两个队列 | 预置 `jia`/`yi` 均绑定 `M1`，原模式共用 `M1` 共享纸 `P-M1-0001` |
| 按队列名提交、每笔起止坐标 | `POST /api/queues/{name}/submit`（兼容 `/api/submit`）；坐标三种写法均归一为 `x1/y1/x2/y2` |
| 指定一笔落纸后暂停、再续画 | 提交参数 `pause_after`（零基）/ `POST .../pause-after`；作业 `pause/resume`；整机 `pause/resume` |
| 按实际落笔记录指出机号/纸号/图稿/首串位置 | `GET /api/diagnosis` 仅从 `PenRecord` 台账推导；字段 `machine_id/paper_id/artworks/first_cross_position` |
| 在线启用修复、原进程继续接单 | 模式热切换在同一进程；`ThreadingHTTPServer` 多线程；自检在修复调用期间并发健康探测全部成功，修复后立即接单 |
| 另一台机照常出图 | M2 独立调度线程；丙稿 C 在修复后于**原纸** `P-M2-0001` 续画完成，C2 等新稿正常出图 |
| 没串稿的图留原纸续画 | 纸张按作业绑定，修复只处置诊断出的串稿纸；M2 共享纸/作业不受影响 |
| 串稿纸标废 | 纸状态 `scrapped` + `scrap_reason/scrapped_at`，记录证据保留 |
| 涉事图稿各用新纸按原笔序完整重画 | 每个涉事 `artwork` 生成 `kind=redraw` 作业 + 全新纸，笔画取自原稿完整序列；接口等待完成并逐笔校验坐标/顺序 |
| 换纸时排队旧笔画不混新图 | `paper_id+epoch+status` 屏障；旧作业 `superseded`，残留排队笔画被拦截并在 `/api/blocked` 留痕；新纸记录只含重画稿 |
| 修复后同机并发来稿各一张干净图 | 修复模式一纸一稿；自检 D（暂停在途）+ E 并发，分别得 `P-M1-0004/0005`，记录严格只含本稿；另有 8 作业并发压测通过 |
| 切回原模式新稿重现串笔 | `POST /api/mode original` 新装共享纸 `P-M1-0006`；A2/B2 产生新事件 `X-P-M1-0006`，首串 `(5,5)` |
| 暂停机台后启用修复不得谎报画完 | 回执只按实际落笔快照：M1 暂停、新纸 0 落笔时 `status=partial`，`pending_jobs` 列出待完成作业，绝不报 complete |
| 同批重画在途时重复调用只出一套图 | 修复批次 `batch_id` 幂等复用：并发/重复调用返回同批作业号、同一组 redraw 纸（12 线程并发压测仅 2 张重画纸、1 条修复日志） |
| 每张纸按原稿画全才能报完成 | 批次完成条件：每个重画作业 `drawn_count == total_strokes` 且 `done`；笔序坐标逐笔比对 |
| 到时未出齐标明待完成作业，续画凭原号可查 | `wait_timeout` 到时返回 partial + `pending_jobs`；续画后 `GET /api/jobs/{job_id}` 查实际落笔，再调 enable 同批次转 complete |
| 等待中 reset 旧请求报本批已中止 | reset 立即把在途批次置 `aborted` 并唤醒等待线程；回执 `aborted=true`、区分新旧代次，不傻等超时 |
| 新稿复用作业号不污染旧回执；修复记录只记本轮 | reset 前冻结批次自包含快照，旧批次查询带 `stale=true` 且不读新对象；`remediation_log` 每代清空、只记本轮批次 |
| M1 暂停期间 M2 照常接稿出图 | 两台机独立调度线程/闸门；M1 gate 关闭时 M2 的丙稿作业正常完成，M1 重画作业 0 落笔 |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，零 pip 依赖）+ `docker-compose.yml`（健康检查 + 可选 selftest profile） |

## 七、目录结构

```
/workspace
├── Dockerfile                  # 零依赖 Python 镜像
├── docker-compose.yml          # plotter-api 服务 + 可选 selftest 自检容器
├── .dockerignore
├── README.md                    # 本文件
├── app/
│   ├── __init__.py
│   ├── engine.py               # 领域模型、调度器、落笔台账、诊断、修复批次/屏障
│   ├── api.py                  # 标准库 HTTP 路由与 JSON 协议
│   └── server.py               # 入口（端口/信号/优雅停止）
├── scripts/
│   ├── selftest.py             # 端到端故事线自检（148 项断言，标准库）
│   └── verify.sh               # 单元测试 + 起服务 + 自检 一键脚本
└── tests/
    ├── __init__.py
    └── test_engine.py          # 引擎单元测试（13 项）
```

## 八、已执行的验证

- `python3 -m unittest discover -s tests`：**13/13 通过**（串稿诊断、修复重画、屏障拦截、M2 原纸续画、切回重现、重置、末笔暂停边界；新增暂停机台 partial 回执、并发同批幂等、reset 中止、作业号复用隔离、多次 reset 历史批次、M2 暂停期出图、画全才完成 7 项回归）。
- `python3 scripts/selftest.py`（对真实 HTTP 服务、`PLOTTER_STROKE_DELAY_MS=0`）：**148/148 断言通过**，第 [8] 节完整覆盖修复批次回执全部条款。
- 并发压测：12 线程同时调用 `/api/repair/enable` 只产生 1 个批次、2 个重画作业、2 张 redraw 纸、1 条修复日志，全部 complete；跨两次 reset 的历史批次均保持 `aborted + stale`。
- 修复模式下 8 个作业（6 个同打 M1 的 jia/yi、2 个 M2）同时提交并伴随诊断/状态轮询：8 张纸互不相同且各含本稿 5 笔、坐标顺序全对，0 拦截、0 串稿。
- 服务日志无 Traceback；`docker compose config` 所需 YAML 与 Dockerfile 按 Compose v2 规范编写（本沙箱无 docker CLI，未在本机执行构建；镜像构建不执行任何 pip 安装，仅复制源码）。

> 设计说明：服务状态为**进程内内存态**（模拟设备的合理选择）；`POST /api/reset` 可随时恢复初始拓扑。
> 若验证器需要固定时序，可设置 `PLOTTER_STROKE_DELAY_MS=0` 加快运笔，暂停钩子保证关键交错点确定性。
