# etcd 成员换机助手（Flask · 离线 · Docker Compose · HashKV 跨成员核对）

面向 Kubernetes 控制面维护场景的**离线换机 Runbook 工作台**：值班员录入新旧机器
（合计最多 8 台）的机架、在线状态、换机目标与各机架机位上限，系统自动搜索一条
全程满足「机位上限 + 法定人数 + 单机架故障容错」的逐台替换步骤；网页上逐步确认
实际结果；追平失败或成员掉线时保留真实成员关系与机位占位、自动重排；无解时给出
结构化阻断原因。

在此基础上，本次新增 **etcd 3.6 `HashKV` 跨成员摘要核对**：换机过程中各成员修订
进度可能不同，值班员在工作台选择会话中已加入的 2–3 台成员、为每台选择预设
客户端地址、设定最低修订号与等待时限；服务端在时限内自动寻找「所有成员都能
核对」的公共修订，校验**同一集群、不同成员、哈希修订相同且达到下限、压缩修订
相同**五项条件后才比较摘要，给出一致/分歧结论；成员落后、所查修订被压缩、
压缩进度错开时持续找可比修订；到期仍不可比则列出各端点最后回报的修订或错误；
核对期间换机步骤照常确认，结果出来前若确认移除任一所选成员，本轮立即作废，
迟到回包不得改判。

> 换机规划与逐步确认不执行任何 etcd 变更：生成的 `etcdctl` 命令是给值班员执行的
> Runbook。HashKV 核对由服务端向所选地址发起**只读**请求；离线演练由 Compose
> 自带的 `hashkv-sim` 本地回包样例（可脚本化追平/压缩错开/分歧/身份异常）提供。

---

## 1. 需求与实现对照

### 1.1 换机 Runbook（基线能力，保持不变）

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 录入新旧机器合计 ≤ 8 台的机架/在线/换机目标/机位上限 | `app/planner.py::normalize_config`、`templates/index.html` 表单 | 机架带 `capacity`；机器含类型 old/new、所属机架、`online`、新机 `target_id`、可选地址；前端实时计数 `n/8` |
| 给出能完成换机的步骤 | `planner.plan_remaining` + `app/server.py` 会话 | 每个替换单元固定四阶段：`add_learner → wait_catchup → promote → remove_old`；枚举全部单元排列（≤4 单元，24 种），按安全裕度选最优 |
| 全程不超过机位上限 | `planner._capacity_check` / `analyze` | 旧机录入即占位；新机**加入确认后**才占位；旧机移除确认后释放；页面机架条实时显示 `used/cap` |
| 新机加入后占机位，追平并提升为投票成员后才计票 | 运行期角色 `none→learner→voting` | `learner` 不计入 V；只有 `promote` 成功后进入投票集合；`wait_catchup` 是独立人工核对门禁 |
| 变更前在线投票须超过全体投票成员一半 | `planner.majority_need = V//2+1`、`_quorum_check` | 每个成员变更门禁前校验 `2×online > V` |
| 变更后即使再失去任一机架也须过半 | `planner._rack_fault_check`、`analyze` | 每完成一台替换后逐机架计算 `剩余在线票 = 在线总数 − 该机架在线票`，要求 `剩余 ≥ ⌊V/2⌋+1` |
| 网页逐步确认实际结果 | `app/static/app.js` + `/confirm` | 路线图只有第 1 步可确认；支持「确认成功」与「上报失败 + 备注」；成功才推进并应用状态 |
| 显示机位占用、多数门槛、最坏机架故障剩余票 | 5 张指标卡 + 机架机位面板 + 机架故障表 | 实时渲染；最危险机架高亮，不达标红色 |
| 追平失败/成员掉线时保留真实关系与占位并重排 | `/confirm outcome=failed`、`/events`、`_rebuild` | 状态以服务端 `session.state` 为准；旧路线全部归档，按当前进度重新搜索；半完成单元尾链保留 |
| 失效步骤不可继续确认 | 步骤 id 每版重生成 + 服务端校验 | 非当前活动 id 返回 `409 STEP_NOT_ACTIVE / STEP_SUPERSEDED / SESSION_BLOCKED` |
| 无解时指出阻断原因 | `planner._aggregate_blockers` + 红色阻断面板 | 阻断码 `quorum`/`capacity`/`rack_fault`，每条带中文原因与建议 |

### 1.2 HashKV 跨成员核对（本次新增）

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| 选择会话中**已加入**的 2–3 台成员 | `app/hashcheck.py::resolve_start`、`app.js::renderHashPicker` | 选择器只列 `runtime.joined && role != removed` 的机器；服务端强制 2–3 台、去重、存在性与加入状态校验（`HASH_SELECTION_COUNT/DUPLICATE_SELECTION/MEMBER_NOT_JOINED`） |
| 为每台选一个**预设客户端地址** | `hashcheck.endpoint_presets`；会话视图 `hash_presets`；页面每行下拉 | 每台机器两个预设：① `sample` 本地样例 `{HASHKV_SIM_BASE}/m/<machine_id>`（Compose 内默认 `http://hashkv-sim:2379`）；② `configured` 录入地址 `http://<address>:2379`（无地址则只有样例）。也接受显式 `endpoint_url` 供脚本使用 |
| 设最低修订号与等待时限 | 页面参数框 + `resolve_start` | `min_revision ≥ 0` 整数；`deadline_seconds` 1–600；内部轮询节拍 `tick_ms` 50–5000（仅自测/脚本使用，页面不暴露） |
| 用 etcd 3.6 的 **HashKV** 取摘要 | `app/hashkv.py` | 复刻 3.6 `HashKVRequest{revision}` 与 `HashKVResponse{header(cluster_id,member_id,revision,raft_term), hash uint32, compact_revision}` 字段；`revision=0` 取当前，`R>0` 取历史；错误分类 `HASH_COMPACTED/HASH_FUTURE_REV/ENDPOINT_UNREACHABLE/...`。传输为 HTTP+JSON 形态对接自带样例，传输层可替换为真实 gRPC |
| 回包来自**同一集群的不同成员** | `hashcheck.evaluate_gates` 门禁 1/2 | `cluster_id` 全部相同且非空；`member_id` 两两不同（uint64 统一转字符串/十六进制展示，避免 JS 精度问题） |
| 哈希修订相同且**达到下限** | 门禁 3/4 | 各回包 `header.revision` 一致且 `R ≥ min_revision` |
| **压缩修订也相同** | 门禁 5 | 各回包 `compact_revision` 一致；错开即判 `compact_staggered` 继续等待 |
| 条件满足才比较摘要，显示所用修订/各成员摘要/结论 | `HashRoundManager._finalize_matched` + 页面结果区 | 命中后展示 `R`、`C`、集群 ID、每成员 `member_id/修订/压缩/hash(十进制+0x)` 表；`hashes_equal` → 绿色「摘要一致，未发现键值分歧」，否则红色「摘要不一致，键值可能存在分歧」 |
| 成员落后 / 所查修订被压缩 / 压缩错开时**时限内继续找** | `_run/_tick/choose_candidate` 后台状态机 | 每 tick 先 `revision=0` 探测头修订与压缩修订，在公共可核对区间 `max(下限,max compact+1) ≤ R ≤ min head` 内取最新公共头；落后下限→`member_behind_floor`；压缩越过最慢头→`no_common_revision`；候选回 `COMPACTED` 等错误→记录后下轮重新探测选 R；压缩不一致→`compact_staggered`。并发调用各端点，单端点超时 2s |
| 到期仍无法比较，列出各端点**最后回报的修订或错误** | `_finalize_expired`、轮次视图 `last_reports` 与端点表 | `expired` 轮次含每端点最后一次成功回报（revision/compact/hash/ID）或 `last_error`（码/消息/时间/调用次数/历史轨迹） |
| 核对期间照常确认换机步骤 | Hash 面板与路线图独立；`/confirm` 不依赖轮次状态 | 后台线程只做只读 HTTP；页面轮询渲染不重绘时间线；UI 冒烟实测核对中点击移除成功 |
| 结果前确认移除任一所选成员 → **本轮作废，迟到回包不改判** | `server.confirm_step` 在 `remove_old` 成功后调 `HASH_MANAGER.void_member_rounds`；`_tick` 在 HTTP 在途前后双重检查状态 | 轮次置 `voided`、记录移除成员/步骤/时间、置取消事件；后台循环退出；在途回包返回后若状态已非 running 一律不入判；pytest 用阻塞式假客户端证明「放行迟到回包后仍为 voided、无 result」，jsdom 走网页点击同样验证 |
| Docker Compose 启动工作台 + 可模拟回包的本地样例，网页操作 | `docker-compose.yml`（两服务）、`sim/Dockerfile`、`sim/hashkv_sim.py`、页面 | `hashkv-sim` 带 healthcheck，工作台 `depends_on: service_healthy` 并注入 `HASHKV_SIM_BASE`；样例自带中文控制台 `http://localhost:2379/` 可切换场景/驱动收敛 |
| 收尾自测追平、压缩错开、核对中移除 | `tests/test_hashcheck.py`（17 用例）、`scripts/hash_smoke.py`（18 项 HTTP 检查）、`scripts/ui_hash_smoke.mjs`（18 项 jsdom 检查）、`scripts/selftest.sh` 一键 | 全部实测通过（见第 8 节） |

---

## 2. 架构与目录

```
/workspace
├── Dockerfile                # 工作台镜像（python:3.12-slim + Flask + gunicorn）
├── docker-compose.yml        # 两服务：etcd-replacement-assistant(:8000) + hashkv-sim(:2379)
├── requirements.txt          # Flask、gunicorn
├── requirements-dev.txt      # pytest
├── run.py                    # 本地开发入口 python run.py（:8000，PORT/HOST 可覆盖）
├── app/
│   ├── __init__.py
│   ├── planner.py            # 纯标准库规划内核：校验/指标/门禁/排列搜索/重排/示例
│   ├── server.py             # Flask 应用、内存会话状态机、JSON API、页面路由、
│   │                         #   remove_old 确认 -> Hash 轮次作废钩子、审计日志桥接
│   ├── hashkv.py             # etcd 3.6 HashKV 客户端（标准库 urllib；字段/错误契约）
│   ├── hashcheck.py          # 预设地址、参数校验、候选修订搜索、五项门禁、
│   │                         #   HashRoundManager 后台轮次状态机（running/matched/
│   │                         #   expired/voided/cancelled/failed）与序列化
│   ├── templates/index.html  # 单页工作台（中文），含 HashKV 核对卡片
│   └── static/{styles.css,app.js}  # 原生 JS，无 CDN/构建，离线可用
├── sim/
│   ├── __init__.py
│   ├── hashkv_sim.py         # 本地 HashKV 回包样例：HTTP+JSON 复刻 3.6 契约、
│   │                         #   7 个脚本场景、/sim/control 控制 API、中文控制台
│   └── Dockerfile            # 样例镜像（纯标准库，python:3.12-slim）
├── tests/
│   ├── test_planner.py       # 规划内核 26 用例
│   ├── test_api.py           # Flask 测试客户端 16 用例
│   └── test_hashcheck.py     # HashKV 17 用例（进程内样例 + 脚本客户端 + API 校验）
└── scripts/
    ├── http_smoke.py         # 换机 Runbook 22 项端到端 HTTP 冒烟（仅标准库）
    ├── hash_smoke.py         # HashKV 18 项 HTTP 冒烟：追平/压缩错开/移除作废/分歧/到期
    ├── ui_hash_smoke.mjs     # jsdom 网页 UI 冒烟 18 项（可选，需 jsdom）
    └── selftest.sh           # 一键：pytest + 起样例 + 起工作台 + 两套 HTTP 冒烟
```

**分层**：`planner.py` 与 `hashkv.py` 不依赖 Flask；`hashcheck.py` 只依赖
`hashkv.py` 的传输函数与标准库，搜索/门禁为纯函数（`choose_candidate`、
`evaluate_gates`），可用脚本化客户端做确定性单测；`server.py` 负责会话存储、
步骤 id 生命周期、确认/事件状态机、Hash 轮次路由与作废联动；前端只做采集与
渲染，所有安全判定在服务端重新执行。

### 2.1 HashKV 核对状态模型

每轮核对（round）保存在 `HashRoundManager` 的进程内存字典中：

```
round = {
  id, session_id, created_at, deadline_at, deadline_seconds, min_revision,
  tick_interval_ms, status, tick, candidate_revision, wait_reason, wait_message,
  checks: {same_cluster, distinct_members, revision_equal,
           revision_ge_min, compact_equal}  # 每项 {ok: true|false|null, label, detail}
  selections: [{machine_id, machine_name, endpoint_id, endpoint_url}],
  endpoints: {<machine_id>: {status, attempts, last_at, last_ok, last_error, history[]}},
  result: null | {revision, compact_revision, cluster_id, cluster_id_hex,
                  digests[{machine_id, member_id, member_id_hex, revision, hash,
                           hash_hex, compact_revision}],
                  hashes_equal, conclusion: consistent|divergent,
                  conclusion_text, matched_at, tick},
  void: null | {machine_id, machine_name, step_id, title, at},
  cancel: null | {at, reason}, events[], last_reports[]
}
```

状态迁移：`running → matched`（五项门禁全过，hash 相同为 `consistent`、
不同为 `divergent`——分歧是一次**成功的比较**，不是轮次失败）；
`running → expired`（单调时钟到达时限）；`running → voided`（所选成员
`remove_old` 确认成功）；`running → cancelled`（页面/API 手动停止）；
引擎兜底异常 → `failed`。

### 2.2 候选修订搜索算法（每个 tick）

1. 并发对每个所选端点发 `HashKV(revision=0)`，得到各成员当前头修订 `h_i`、
   压缩修订 `c_i` 与当前摘要；任一调用失败则本轮不选候选，记录错误并等待下一 tick。
2. 令 `H = min(h_i)`（最慢成员的头）、`C = max(c_i)`（最快压缩点）。
   - `H < min_revision` → `member_behind_floor`：成员落后于下限，等待追平；
   - `C >= H` → `no_common_revision`：公共头已被某成员压缩、无可核对区间；
   - 否则候选 `R = H`：它同时满足 `R ≥ 下限` 与 `R > c_i`（所有成员均未压缩）。
3. 并发发 `HashKV(R)`；若某端点回 `HASH_COMPACTED/HASH_FUTURE_REV` 等，
   写入该端点历史，下一轮重新探测、重新选 R（压缩/追平进度变化后自然恢复）。
4. 用显式查询结果计算五项门禁；全过则终局并比较 hash；否则按优先级给出
   `cluster_mismatch / member_not_distinct / revision_mismatch /
   below_min_revision / compact_staggered / endpoint_error` 等待原因，
   `cancel.wait(tick)` 节流（作废/停止事件可立即唤醒）。

### 2.3 本地样例 `hashkv-sim`

- 单文件标准库 HTTP 服务（`sim/hashkv_sim.py`），线程化 HTTP server，状态带锁；
- 路由 `POST /m/<member_key>/v3/maintenance/hashkv`（也支持
  `POST /v3/maintenance/hashkv?member=<key>`），成员 key 为标准示例的
  `old-a1/old-b1/old-c1/new-a2/new-b2/new-c2`，稳定 member_id 101/102/103/201/202/203，
  共享 cluster_id（ASCII `ETCDSIM1` 的 uint64）；
- 120 个修订的确定性写历史，按请求修订回放 KV 快照，摘要用 CRC32 生成稳定
  uint32（仅作占位；真实 etcd 返回其自研 hash，工作台只做相等性比较）；
- 错误语义：`R > head` → 400 `HASH_FUTURE_REV`；`R <= compact` →
  409 `HASH_COMPACTED`（带 `compact_revision`）；未知成员 404；可注入 503；
- 控制面：`GET /sim/health`、`GET /sim/state`、`POST /sim/control`
  （`reset/scenario`、`catch_up`、`catch_up_all`、`compact_converge`、
  `compact_set`、`divergence`、`identity`、`fault`、`advance`）；
- 场景：`aligned`（120/40 全一致）、`catchup_lag`（old-b1 头 80）、
  `compact_stagger`（压缩 100/90/95）、`divergent`（old-b1 摘要不同）、
  `cluster_mismatch`、`member_dup`、`compacted`（自动压缩推进）；
  `SIM_AUTO=1` 时部分场景带时间线自动收敛；
- `GET /` 是中文控制台：场景按钮、过程驱动按钮、成员状态表、控制记录，每秒刷新。

---

## 3. 快速开始

### 方式 A：Docker Compose（推荐，题目要求）

```bash
cd /workspace
docker compose up --build -d
docker compose logs -f          # 或 docker compose ps
```

启动后：

- 换机工作台：<http://localhost:8000>（健康检查 `/api/health`）
- HashKV 样例控制台：<http://localhost:2379/>（健康检查 `/sim/health`）

Compose 拓扑：`hashkv-sim`（:2379，带 healthcheck）先就绪；
`etcd-replacement-assistant`（:8000）通过环境变量
`HASHKV_SIM_BASE=http://hashkv-sim:2379` 访问样例，页面里每台机器的
「本地 HashKV 样例」预设地址即 `http://hashkv-sim:2379/m/<机器id>`。
样例场景可用环境变量 `SIM_SCENARIO=catchup_lag docker compose up -d hashkv-sim`
切换，或直接在 :2379 控制台/`/sim/control` 运行时切换。

停止：`docker compose down`。

> 本开发沙箱**没有 Docker 二进制与 daemon**，因此未在此实际构建镜像；
> Compose YAML、两个 Dockerfile、构建上下文路径、healthcheck、环境变量与
> `depends_on` 均已静态校验，且容器使用的 gunicorn 入口与样例模块入口已在本机
> 用等价进程完整跑通（见第 8 节）。在有 Docker 的环境执行上述命令即可。

### 方式 B：本地直接运行（已在本机验证）

```bash
# 终端 1：HashKV 样例（默认 :2379）
python3 sim/hashkv_sim.py --host 127.0.0.1 --port 2379 --scenario aligned

# 终端 2：工作台，指向本机样例
python3 -m pip install -r requirements.txt
HASHKV_SIM_BASE=http://127.0.0.1:2379 python3 run.py     # http://127.0.0.1:8000
```

不跑样例时，HashKV 核对也可选择/填写指向真实 etcd 3.6 端点的地址
（注意当前客户端实现为 HTTP+JSON 契约，对接真实 gRPC etcd 需按第 9 节替换传输层）。

### 一键自测

```bash
bash scripts/selftest.sh                 # 默认工作台 18000 / 样例 12379
# 或自定义端口： bash scripts/selftest.sh 18000 12379
```

该脚本依次执行：`pytest tests/ -q`（59 用例）→ 启动样例 → 启动工作台 →
`scripts/http_smoke.py`（22 项换机冒烟）→ `scripts/hash_smoke.py`
（18 项 HashKV 三场景冒烟），结束自动清理子进程。

可选的 jsdom 网页 UI 冒烟（需 Node 与 jsdom）：

```bash
mkdir -p /tmp/uitest && cd /tmp/uitest && npm init -y && npm i jsdom@24
# 先按方式 B 或 selftest 的端口起好两个服务，然后：
JSDOM_PATH=/tmp/uitest/node_modules/jsdom \
  node /workspace/scripts/ui_hash_smoke.mjs http://127.0.0.1:18000 http://127.0.0.1:12379
```

---

## 4. 页面操作流程（HashKV 核对）

1. 打开 <http://localhost:8000>，页面自动载入「标准三机架替换」示例
   （3 旧 3 新、每机架上限 2、全在线）；点「生成换机方案」创建会话。
2. 找到工作台中的 **「🔐 HashKV 跨成员摘要核对（etcd 3.6）」** 卡片
   （位于成员在线状态面板与换机路线之间）。选择器默认勾选配置顺序中前三台
   已加入成员（标准场景即 old-a1/old-b1/old-c1 三台旧投票成员）；
   勾选 2–3 台（已移除/未加入的机器不出现在列表，已选成员被移除后会自动剔除）。
3. 每台成员一行，右侧下拉选择**预设客户端地址**：
   - `本地 HashKV 样例（模拟 etcd 3.6 回包）· .../m/<机器id>`（Compose 下开箱即用）；
   - `录入客户端地址 · http://<录入IP>:2379`（使用配置表单里的 Peer/地址）。
4. 设置**最低修订号**（默认 100，应不高于你期望核对的修订）与
   **等待时限秒数**（默认 30，1–600），点「开始 HashKV 核对」。
5. 面板实时显示：状态横幅（进行中带旋转图标与剩余秒数）、五项门禁 chips
   （✓/✗/… 与明细）、候选修订、等待原因、每端点最后回报表（地址、集群/成员
   ID 十六进制、修订、压缩、hash、错误、调用次数与时间）。
6. 命中可比修订后：绿色（一致）或红色（分歧）横幅给出**核对所用修订 R、
   压缩修订 C、集群 ID、命中轮次与时间**；下方「核对结果」表列出各成员
   `member_id / 哈希修订 / 压缩修订 / hash`，相同摘要行绿色、不同行红色；
   端点表保留最终回包。
7. 等待期间可照常滚动到换机路线，对当前步骤点「✓ 确认实际结果成功」/
   「✗ 上报失败」，或上报成员掉线/恢复——Hash 轮次在后台独立推进。
8. 若在出结果前确认移除了某所选成员（即路线走到并确认 `remove_old`），
   核对面板立即变为灰色「本轮核对已作废」，记录是哪个成员/哪一步触发；
   之后无论多晚到达的回包都不会再改变结论。
9. 到期仍不可比：琥珀色横幅 + 「各端点最后回报（修订或错误）」清单，
   端点表逐行给出最后修订/压缩/摘要或错误码与消息；可调整下限/时限后再次发起，
   或点历史轮次回看。
10. 卡片底部「本会话历史核对轮次」保留最近 20 轮（状态、成员、下限、时限、
    结论/原因），点击任意一条可在面板重新载入完整轮次。

### 推荐的课堂/自测演示路径（配合 :2379 样例控制台）

| 演示 | 样例操作 | 工作台表现 |
| --- | --- | --- |
| Happy path | 初始 `aligned` | 首轮即 matched：R=120、C=40、三 hash 相同 → 绿色一致 |
| 追平 | 控制台选 `catchup_lag 成员落后`，用下限 100 发起 | old-b1 最后修订 80，门禁等待原因「低于最低修订号」；点「让 old-b1 追平到 120」→ 下一轮 R=120 一致 |
| 压缩错开 | 选 `compact_stagger 压缩错开` 发起 | compact 门禁红，明细 100/90/95；点「压缩修订对齐」→ C=100 命中一致 |
| 键值分歧 | 选 `divergent 摘要分歧` | 五项门禁全过但 hash 不同 → 红色 divergent 结论与摘要对比表 |
| 核对中移除 | `compact_stagger` 下发起长时限轮次；在路线确认 A 单元前三步后确认 `remove_old(old-a1)` | 轮次即时 voided；等待后仍为作废、无结果（UI 冒烟自动验证） |
| 到期列错 | 选择不可达地址（或样例注入 503 / 异集群 / 重复 member） | 时限到 → expired，清单与端点表列出 ENDPOINT_UNREACHABLE/SIM_FAULT/身份门禁失败 |

---

## 5. HTTP API

所有请求/响应均为 JSON，中文不转义。基线接口不变，新增如下：

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/sessions/{sid}/hash-checks` | 创建并启动一轮核对（201）。body：`{selections:[{machine_id, endpoint_id? | endpoint_url?}], min_revision:int≥0, deadline_seconds:int 1..600, tick_ms?:int}`；返回 `{ok, round}`。参数/状态错误 400：`HASH_SELECTION_COUNT/DUPLICATE_SELECTION/MACHINE_NOT_FOUND/MEMBER_NOT_JOINED/INVALID_MIN_REVISION/INVALID_DEADLINE/ENDPOINT_PRESET_NOT_FOUND/BAD_ENDPOINT_URL`；会话不存在 404 |
| GET | `/api/hash-checks/{rid}` | 取轮次完整视图（含 endpoints 历史/门禁/结果/作废信息）；不存在 404 `HASH_ROUND_NOT_FOUND` |
| POST | `/api/hash-checks/{rid}/cancel` | 手动停止运行中轮次 → `cancelled`（终态轮次原样返回） |

`GET /api/sessions/{sid}` 与创建会话响应的 `session` 视图新增：

- `hash_presets`: `{<machine_id>: [{id,label,url,kind}, ...]}`，每台机器的预设客户端地址；
- `hash_rounds`: 本会话最近 20 轮的**简要视图**（`brief`，含 `endpoint_summary`
  每端点状态/最后修订/最后错误码；完整数据走 `GET /api/hash-checks/{rid}`）。

样例服务（`hashkv-sim`，独立端口）接口：

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 中文场景控制台（HTML） |
| GET | `/sim/health` | 健康检查 |
| GET | `/sim/state` | 场景、cluster_id、每成员 head/compact/分歧/故障/身份覆盖、控制记录 |
| POST | `/sim/control` | 场景与过程控制（见 2.3） |
| POST | `/m/<key>/v3/maintenance/hashkv` | HashKV 契约回包；body `{"revision":R}` |

基线接口（详见旧版契约，保持兼容）：`GET /api/health`、`GET /api/examples[/{key}]`、
`POST /api/plan/preview`、`POST /api/sessions`、`GET /api/sessions/{id}`、
`POST /api/sessions/{id}/confirm`、`POST /api/sessions/{id}/events`、
`POST /api/sessions/{id}/replan`、`GET /` 与静态资源。

---

## 6. 内置示例场景（换机规划）

| key | 配置 | 规划结果 | 教学/自测点 |
| --- | --- | --- | --- |
| `standard` | 3 机架×上限 2；3 旧 3 新，同机架 1:1，全在线 | 可行，12 步，顺序 A→B→C | 完整 happy path；也是 HashKV 默认选择的三台旧成员来源 |
| `capacity_blocked` | 机架 A 上限 1 | 阻断 `capacity` | 机位峰值冲突 |
| `quorum_blocked` | B1/C1 离线，在线投票 1/3 | 阻断 `quorum`；事件恢复后可完成 | 事件恢复→重排 |
| `rack_concentration` | 4 旧投票中 2 票在机架 A | 阻断 `rack_fault` | 机架拓扑集中 |

HashKV 样例场景独立于上述规划示例，由 `hashkv-sim` 的 `SIM_SCENARIO` 或
`/sim/control` 控制（见 2.3 与第 4 节演示表）。

---

## 7. 部署与运行说明

- **进程模型**：工作台与 Hash 轮次均为进程内存态，刻意使用 gunicorn
  `1 worker + 8 gthread`（`Dockerfile` CMD）；多 worker 会割裂会话与轮次。
  重启容器即清空，对一次性换机会话可接受。Hash 后台线程为 daemon，随进程退出。
- **网络**：Compose 默认 bridge 网络内，工作台用服务名 `hashkv-sim:2379`
  访问样例；宿主映射 `2379` 便于 `curl` 与控制台。工作台自身映射 `8000`。
- **无新增依赖**：HashKV 客户端与样例均只用 Python 标准库；`requirements.txt`
  仍只有 Flask/gunicorn。
- **真实 etcd 接入**：真实 etcd 3.6 的 HashKV 是 gRPC `Maintenance/HashKV`
  （字段与本实现的 JSON 契约一致）。接入时在 `app/hashkv.py` 增加 gRPC 传输
  （`grpcio` + etcd proto 或等价 stub），保持 `hashkv_request(endpoint, revision,
  timeout)` 的返回结构与 `HashKVError(code,...)` 契约；`hashcheck` 的搜索、
  门禁、作废语义与前端无需改动。若真实集群启用 TLS/自签证书，需在传输层配置
  CA/证书并把预设地址改为 `https://`。
- **安全**：工具面向内网值班终端，无鉴权/HTTPS/审计落盘；跨网络暴露前应在
  反向代理加认证与 TLS。HashKV 为只读调用，不产生任何集群变更。

---

## 8. 实测结果（本次完工前在本环境实际执行）

环境：Linux x86_64（容器沙箱），Python 3.11.2（用户级隔离安装 Flask 3.1.3 /
pytest 9.2.0 / gunicorn 27.0.1 / PyYAML），Node.js v22.23.4 + jsdom 24.1.3；
**无 docker 二进制与 daemon**。

1. **单元 + 接口测试**：`python3 -m pytest tests/ -q` →
   **`59 passed`**（基线 42：规划 26 + API 16；新增 `tests/test_hashcheck.py`
   17：对齐一致、追平收敛、低下限用旧公共修订、压缩错开收敛、分歧结论、
   两类身份门禁到期、不可达到期列错、503 记录、核对中移除作废、阻塞在途回包
   放行后不改判、COMPACTED→重选→命中的确定性脚本客户端、候选算法 5 个边界、
   手动取消、9 类参数校验、自定义 URL、预设生成）。
2. **一键自测**：`HOME=... bash scripts/selftest.sh` →
   pytest 59 通过 + 换机 HTTP 冒烟 **22/22 PASS** + HashKV HTTP 冒烟
   **18/18 PASS**，结尾打印 `SELFTEST ALL PASSED`，临时进程由 trap 清理、
   端口释放。
3. **HashKV HTTP 冒烟（真实 HTTP + 真实后台轮次线程 + 进程内/独立样例）**
   `scripts/hash_smoke.py` 对 `python run.py` 与对 **gunicorn 容器入口**
   `app.server:app`（`-w 1 -k gthread --threads 8`）两种启动方式各跑一遍 →
   均 **18 项全部 PASS**，覆盖题目要求的追平（80→120）、压缩错开
   （100/90/95→对齐 100）、核对中移除（voided + 1.2s 后仍无结果）以及
   分歧、不可达到期。
4. **网页 UI 冒烟（jsdom 加载真实首页与 app.js 并点击）**：
   `scripts/ui_hash_smoke.mjs` → **18 项断言全部 PASS，页面无未捕获 JS 错误**；
   覆盖自动示例、默认勾选 3 成员、预设下拉与路由 URL、点击开始后绿色一致横幅、
   5 门禁全 ✓、摘要表 3 行、R=120/C=40 展示、历史计数；第二条流程在网页上
   逐按钮确认前三步→压缩错开门禁变红→核对中点击移除→灰色作废横幅→
   延迟 1.8s 不翻案。
5. **容器交付物静态校验**：`docker-compose.yml` 经 YAML 解析，两服务、
   构建上下文/Dockerfile 路径均存在、端口/healthcheck/环境变量/
   `depends_on: service_healthy` 正确；`sim/Dockerfile` 的
   `python -m sim.hashkv_sim` 入口本机实测 `--help` 正常；根 Dockerfile 的
   gunicorn CMD 入口已用 gunicorn 27 本机起服并通过全套 HashKV 冒烟。

**复查中由自测拦截并修复的问题**：

- 五项门禁中 `same_cluster` 误把「去重集群数 == 回包数」作为成功条件
  （集合长度 1 与回包数 3 比较恒假），导致所有一致回包被判 `cluster_mismatch`
  并到期——新增 API 测试首轮即拦截，已改为 `len(reports)==n and len(cluster_ids)==1`；
- 时限参数经带默认值的整数转换时，`deadline_seconds=0` 被静默回退为默认 30，
  校验测试发现返回 201 而非 400——已改为缺失才用默认、越界/非法一律
  `INVALID_DEADLINE`；
- 候选修订初版对「头修订被压缩」设计了不可达的改选分支（区间数学上矛盾），
  已重写为清晰的公共区间 `[max(下限,C+1), H]` 判定与两类等待原因，并补
  `choose_candidate` 边界单测；
- jsdom UI 脚本第二次「生成方案」时等待 12 条时间线会命中旧会话（新会话
  尚未渲染），导致一次确认点到旧会话——修正测试同步条件为会话 id 文案切换 +
  完成步骤数 +1（产品本身的会话隔离与 409 校验经此意外再次验证）。

---

## 9. 余项与限制

1. **未在本机实际 `docker compose build/up`**：沙箱无 Docker CLI/daemon
   （也无 root）。Compose/Dockerfile 已静态校验，且工作台 gunicorn 入口与
   样例模块均以等价进程在本机完整验证；在带 Docker 的环境执行
   `docker compose up --build` 预期无需改动。
2. **样例是 HTTP+JSON 契约模拟器，不是真实 etcd 进程**：它精确复刻 etcd 3.6
   HashKV 的响应字段（含 `compact_revision`）与压缩/未来修订错误语义，用于
   离线演练与自测；对接真实 etcd 3.6 时需把 `app/hashkv.py` 的 urllib 传输
   换成 gRPC（编排/门禁/UI 不变）。本环境同样无法下载/运行 etcd 集群与
   Docker，故未做真实 etcd 对拍。
3. **会话与轮次为进程内存态**：单 gunicorn worker 是刻意设计；容器重启或
   多副本部署会丢失。需要持久化时可把 `STORE`/`HASH_MANAGER._rounds`
   换成 SQLite/Redis（规划内核 `planner.py` 与门禁纯函数已无状态化）。
4. **Hash 摘要算法占位**：样例用 CRC32 生成稳定摘要，仅用于验证「同修订下
   各成员摘要相等性比较」的链路；真实 etcd 的 hash 值由其 MVCC 哈希算法
   产生，工作台只比较相等、不解释算法。
5. **门禁口径即题目口径**：五项条件（同集群、不同成员、修订相同且达下限、
   压缩修订相同）全部满足才比较 hash；`divergent` 表示在该公共修订上摘要
   不一致，提示键值可能分歧，仍需值班员按 KV 明细人工复核（工具不直接拉取
   KV 内容）。
6. **未做鉴权/审计落盘/浏览器真机视觉回归**：面向内网值班终端；建议目标
   浏览器（Chrome/Edge）按第 4 节流程人工走查并截图。jsdom 验证了逻辑与
   渲染无 JS 错误，但不替代真机视觉。
7. 可选的 `scripts/ui_hash_smoke.mjs` 依赖 jsdom（未加入
   `requirements-dev.txt` 与 `selftest.sh`，避免给无 Node 环境的一键自测
   增加依赖）；Python 侧 59 个 pytest 与两套 HTTP 冒烟已覆盖全部核心语义。
