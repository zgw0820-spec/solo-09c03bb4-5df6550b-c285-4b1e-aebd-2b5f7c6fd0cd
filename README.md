# PoE 交换机换电源 · 功率核验演练台

接入交换机要更换一只电源（PSU1 故障），网管需要先确认剩余电源（PSU2）带得动剩下的 PoE 设备。
本项目用 **FastAPI + 原生前端 + Docker Compose** 实现一个可交互演练页：

- 填写剩余电源的功率预算，勾选要断电的端口；
- 按每个端口的 **PoE 协商功率** 核算（不是 PoE 等级上限）；
- 选中门禁等关键端口，或断完仍超预算 → 方案退回，**保持原供电**；
- 样例交换机可模拟端口断电延迟与断电失败（超时 / 指令被拒，可指定故障端口）；
- 页面每 0.5s 轮询并显示每个端口的**实际供电状态**与事件日志；
- 所选端口全部确认断电后才提示「可以拆卸 PSU1」；
- 断电失败时，已断和延迟较晚才断的端口**全部回滚恢复**，回滚完成前重试被服务端锁定（HTTP 409），恢复后才可重试。
- **掉线复盘**：选端口、填一次离线告警的起止时刻与启动宽限秒数，按全机供电变化台账把告警时段切成
  「断电或启动等待 / 稳定供电仍离线 / 缺证」三类区间，辅助值班员决定何时转查网络或设备。
- 全机供电变化**最多留 64 条**（额度可调小演示淘汰）：未满留全、满后挤掉最旧；仅记实际供电翻转，
  演练重置造成的复电也记账，旧轮次记录在留存范围内仍可查。

---

## 一、需求与实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 演练页 | `app/main.py`、`app/static/` | 单页应用，`GET /` 返回页面，`/docs` 自动 API 文档 |
| 填写剩余电源功率预算 | `app/static/index.html`（`#budgetInput`）、`app/models.py` | 正数校验；快捷预算 45/60/75/100W；预算随请求提交、服务端复算 |
| 勾选要断电的端口 | `index.html` 端口勾选表 + `app/static/app.js` | 10 个样例端口，含协商功率、位置、设备类型、关键标记 |
| 按端口协商功率核算 | `app/engine.py::DrillEngine.evaluate` | `剩余负载 = Σ全部端口协商功率 − Σ所选端口协商功率`；报告含当前/所选/剩余/余量 |
| 选中门禁等关键端口 → 退回并保持原供电 | `evaluate` 关键端口规则；`POST /api/plan/validate`、`POST /api/execute` | 关键端口为 `Gi1/0/1`、`Gi1/0/2`（东门/西门门禁控制器）；校验为纯函数，不触碰端口状态；执行时再权威复算，拒绝返回 400 `PLAN_REJECTED` |
| 断完仍超预算 → 退回 | `evaluate` 预算规则（`after > budget`） | 拒绝原因含超出瓦数；任何失败都不改变供电状态 |
| 模拟端口断电延迟 | `engine.py::_shutdown_worker` | 每端口延迟在 `delay_min~delay_max` 内随机（默认 0.3~1.2s），状态经历 `shutting → off`，页面可见陆续断电 |
| 模拟断电失败 | `ExecuteIn.fault_port_id / fault_mode` | 可指定一个选中端口必然失败：`timeout`（确认超时）或 `rejected`（指令被拒）；失败端口状态 `error` 且实际仍供电 |
| 页面显示实际供电状态 | `GET /api/state` + `app.js` 轮询渲染 | 每端口 5 态：供电中 / 断电延迟中 / 已确认断电 / 断电失败·仍供电 / 恢复供电中；右侧状态卡片 + 左侧行内状态 + 汇总条 + 日志 |
| 所选端口都确认断电才提示可拆 | `engine.py::_supervisor` → `phase=ready_remove` | 仅当全部 worker 成功落定才进入 `ready_remove`，横幅出现「可以拆卸故障电源 PSU1」 |
| 失败后已断和晚些才断的端口都要恢复 | `engine.py::_rollback` | supervisor 先 `gather` 全部断电作业（含延迟最长、最晚生效的端口），再对所有 `off` 端口并发执行恢复；兜底 sweep 保证所选端口全部回到 `powered` |
| 恢复后才可重试 | 运行阶段机 + `start_execution` 守卫 | `executing/rolling_back/ready_remove` 期间执行返回 409 `RUN_BUSY`；回滚结束 `phase=restored` 后才接受新执行；前端按钮与横幅重试同样按阶段门控 |
| 掉线复盘：选端口+告警起止+启动宽限 | `app/engine.py::DrillEngine.review_offline`、`POST /api/offline-review`、前端「🔎 掉线复盘」卡 | 时刻支持 Unix 秒或 `YYYY-MM-DD HH:MM:SS` 字符串（服务端本地时区）；纯读，不改台账，同一时点多次复盘结果一致 |
| 告警时段三分类 | `review_offline` 切点分类 + `_boot_wait_deadlines` | 按窗口内留存变化时刻、启动宽限截止、服务启动基线切点，逐半开区间判为 `power_off`（断电 `power_cut`/启动等待 `boot_wait`）、`powered_on`（稳定供电仍离线 `stable_powered`/基线供电 `baseline_powered`）、`no_evidence`（启动前 `before_start`/淘汰 `evicted`） |
| 宽限从确认复电起算、期内再断电重算 | `_boot_wait_deadlines` | 每次 `on` 起算 `[on, on+grace)`；宽限内出现 `off` 则该等待截断到断电时刻，剩余宽限作废，从下一次 `on` 重新起算 |
| 仅记实际供电翻转 | `engine.py::_record_power` 三个挂点 | 成功断电记 `off`（shutdown）、回滚复电记 `on`（rollback_restore）、重置复电记 `on`（reset_restore）；失败 `error` 与在途 `shutting/restoring` 不记账——失败/恢复等待期间的实际电平按规则仍是有电/断电 |
| 服务启动视为已启动 | `DrillEngine.started_at` 基线 | 启动前无依据判缺证；启动后到首个变化之间按稳定供电（`baseline_powered`），不赠送宽限 |
| 全机最多 64 条、可调小演示淘汰 | `_record_power` / `set_power_cap` + `POST /api/power/cap` | 全局序号单调、淘汰不改序号；未满留全，满后新变化挤掉最旧；调小额度立即淘汰，并登记受影响端口，其无依据时段复盘判缺证 |
| 重置复电也记账、旧轮次可查 | `engine.py::reset`（取消前快照 `off/restoring`） | 取消在途作业后对实际断电端口补记 `reset_restore`；台账不随 reset 清空，事件带 `run_id` 区分轮次 |
| Docker Compose 启动网页 | `Dockerfile`、`docker-compose.yml` | `docker compose up --build`，宿主 8000 端口（可用 `HOST_PORT` 覆盖），带健康检查 |
| 交付前核对并自测 | `tests/`、`scripts/selftest.py`、`docs/selftest-run.txt` | 12 项 pytest + 32 项 live HTTP 端到端 + 20 项 jsdom 前端冒烟，全部通过（见第六节） |

---

## 二、目录结构

```
/workspace
├── Dockerfile                  # python:3.12-slim + 固定依赖，CMD 启动 uvicorn:8000
├── docker-compose.yml          # 一键启动（端口 ${HOST_PORT:-8000}:8000 + healthcheck）
├── requirements.txt            # 运行时依赖（已按实测版本固定）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由：/、/api/health、/api/state、/api/ports、
│   │                           #   /api/plan/validate、/api/execute、/api/reset、
│   │                           #   /api/power/events、/api/power/cap、/api/offline-review
│   ├── models.py               # Pydantic 入参（预算/延迟/故障、额度 1~64、复盘时刻与宽限校验）
│   ├── engine.py               # 台账 + 核算 + 演练状态机/回滚 + 有界供电变化台账 + 掉线复盘算法
│   └── static/
│       ├── index.html          # 演练页 + 掉线复盘卡（端口/告警时刻/宽限/额度/台账）
│       ├── styles.css          # 响应式深色日志/状态/复盘主题，无外部 CDN
│       └── app.js              # 轮询、勾选、校验/执行、场景、复盘渲染、台账与额度（原生 JS）
├── tests/
│   ├── test_drill.py           # 12 项演练规则与状态机 pytest
│   └── test_offline_review.py  # 15 项供电台账与掉线复盘 pytest
├── scripts/selftest.py         # 54 项标准库端到端自测（打运行中的服务）
├── scripts/run-dev.sh          # 无 Docker 时一键建 venv、装依赖并启动
└── docs/selftest-run.txt       # 最近一次 live 自测完整输出（54/54）
```

## 三、快速启动

### 方式 A：Docker Compose（交付约定方式）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
# 若 8000 被占用：HOST_PORT=8010 docker compose up --build
```

容器内服务：`uvicorn app.main:app --host 0.0.0.0 --port 8000`；
Compose 健康检查每 5s 访问 `/api/health`。API 交互文档：<http://localhost:8000/docs>。

### 方式 B：本地 Python 直接运行（无 Docker 时）

```bash
cd /workspace
./scripts/run-dev.sh                 # 自动创建 .venv、安装依赖并启动（默认 :8000）
# 或手动：
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本交付沙箱的系统 Python 为 3.11.2 且无 pip，自测时在 `/tmp` 建 venv 安装了
> `fastapi==0.165.0 / uvicorn[standard]==0.55.0 / pydantic==2.14.4`（与 `requirements.txt` 一致），
> 并以与 Dockerfile 完全相同的 uvicorn 命令实测通过。

## 四、页面操作与内置快速场景

1. **① 填预算**：默认 75W（样例交换机 10 个在线 PoE 端口协商总负载 82.25W）。
2. **② 勾端口**：默认勾选 `Gi1/0/3` 大厅高清球机（18.00W）。勾选行实时显示本地预估与实际状态。
3. **③ 模拟参数**：可调断电/恢复延迟区间，选择故障注入端口与故障类型。
4. 点 **校验方案**：服务端返回核算报告；通过后 **执行断电** 才会点亮。
5. 右侧实时状态卡 + 事件日志展示全过程；阶段横幅给出下一步动作。

四个一键场景：

- **✅ 成功路径**：预算 75W，仅断 `Gi1/0/3` → 剩余 64.25W ≤ 75W → 全断后提示可拆。
- **📉 超预算退回**：预算 40W，勾选 5 个小功率端口（合计 31.10W）→ 剩余 51.15W > 40W，拒绝。
- **🚫 选中门禁退回**：预算 90W，勾选 `Gi1/0/1` 东门门禁 → 关键端口规则拒绝（预算本身足够，专门验证关键端口闸门）。
- **⚠️ 失败回滚重试**：预算 75W，勾选 `Gi1/0/3/Gi1/0/4/Gi1/0/5`，注入 `Gi1/0/5` 超时失败
  → 其余端口陆续断电、失败端口报错 → 整体回滚恢复全部端口 → 徽标变「已恢复 · 可重试」
  → 横幅「以当前参数重新校验并执行」或把故障注入改为「无故障」后再走成功路径。

## 五、后端状态机与 API

### 阶段机（`GET /api/state` 的 `phase`）

```
idle ──execute(校验通过)──▶ executing ──全部成功──▶ ready_remove（提示可拆；需 reset 开下一轮）
                                │
                                └─任一端口失败─▶ rolling_back ──恢复完成──▶ restored
                                                                             │
                                            （restored 允许再次 execute；idle 同理）
任意阶段 POST /api/reset ──取消在途作业并把全部端口归一化为 powered──▶ idle
```

- 端口运行态：`powered / shutting / off / error / restoring`；其中 `error` 表示断电动作失败、
  端口实际仍供电，回滚收尾时归一化为 `powered`，失败事实保留在 `run.failures` 与日志。
- 回滚语义：失败由监督协程在**所有**断电作业落定后触发，因此 `off` 集合同时包含
  「先断的端口」和「延迟较长、晚些才断的端口」；恢复阶段对它们逐一执行带延迟的恢复。
- 并发闸门：`executing/rolling_back/ready_remove` 下 `POST /api/execute` 返回
  `409 {"detail":{"code":"RUN_BUSY", ...}}`；方案不通过返回 `400 {"detail":{"code":"PLAN_REJECTED","report":{...}}}`；
  参数非法由 Pydantic 返回 422。

### API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 `{status:"ok"}`（Compose healthcheck 使用） |
| GET | `/api/state` | 完整快照：阶段、当前 run、10 端口实际状态、汇总负载、最近 200 条日志、模拟默认值 |
| GET | `/api/ports` | 端口台账 + 实时状态 + 汇总（轻量） |
| POST | `/api/plan/validate` | 入参 `{budget_w, port_ids}`；纯核算，返回 `ok/reasons/warnings/各项功率/关键端口`，不改状态 |
| POST | `/api/execute` | 入参在 validate 基础上增加 `delay_min/delay_max/restore_delay/fault_port_id/fault_mode`；服务端复算并启动异步演练，立即返回 `{ok,run_id,phase}`；成功断电/回滚复电同步写入供电变化台账 |
| POST | `/api/reset` | 取消在途任务、全部端口恢复初始供电；对实际断电端口补记 `reset_restore` 复电变化（台账不清空，旧轮次可查），返回重置后快照 |
| GET | `/api/power/events` | 供电变化台账：留存的全机 `off/on` 翻转（含序号、端口、时刻、来源、轮次 id）+ 额度/累计淘汰/启动基线统计 |
| POST | `/api/power/cap` | 入参 `{cap:1~64}`，调整全机供电变化保留额度（默认 64）；调小立即淘汰最旧记录，返回最新台账统计；越界返回 422 |
| POST | `/api/offline-review` | 入参 `{port_id, alarm_start, alarm_end, grace_s}`；按实际供电记录把告警窗口切成三类区间，返回 `segments/totals/suggestion/warnings` 及判定所用留存变化与宽限区间；端口不存在/窗口颠倒返回 400 `REVIEW_INVALID`，时刻或宽限非法返回 422 |

### 掉线复盘与供电变化台账

**台账记账口径**（只记实际供电翻转，全机共享一条有界列表）：

| 触发动作 | 是否记账 | 记录 |
| --- | --- | --- |
| 断电指令在途（`shutting`） | 否 | 实际尚未断电 |
| 断电确认落定（`off`） | 是 | `off` / 来源 `shutdown` |
| 断电失败（`error`，超时或被拒） | 否 | 指令未生效，**实际仍有电** |
| 回滚恢复在途（`restoring`） | 否 | 实际仍断电，等待复电 |
| 回滚复电落定（`powered`） | 是 | `on` / 来源 `rollback_restore` |
| 演练重置（取消在途 + 归一化） | 仅实际断电端口 | `on` / 来源 `reset_restore` |

- **额度**：默认 64 条、可调 1~64。未满留全；满后每来一条新变化挤掉最旧一条，全局序号单调、淘汰不改序号。
  调小额度会立即按新额度淘汰。被淘汰过的端口登记在 `evicted_port_ids`，其无留存依据的时段复盘判缺证。
- **启动基线**：服务启动时样例设备视为已启动且稳定供电（`started_at`）。启动之前无任何依据→缺证；
  启动后到该端口首个变化之间按稳定供电处理，不赠送启动宽限。

**复盘三分类**（窗口按半开区间 `[start,end)` 切分，切点=窗口两端 + 窗口内变化时刻 + 宽限截止 + 启动基线）：

1. **断电或启动等待 `power_off`**
   - `power_cut`：最近留存变化是断电，实际无 PoE 输出；
   - `boot_wait`：落在某次确认复电后的启动宽限 `[on, on+grace)` 内。宽限期内再次断电，
     该次等待在断电时刻提前截断（截止前仍算启动等待），剩余宽限作废、从下一次复电重新起算。
2. **稳定供电仍离线 `powered_on`**：越过启动宽限后仍有稳定供电——供电侧可排除，建议转查网络链路/设备本身。
   - `stable_powered`（有复电变化且已过宽限）、`baseline_powered`（启动基线后无任何变化）。
3. **缺证 `no_evidence`**：`before_start`（早于服务启动）或 `evicted`（历史变化被额度淘汰、无留存）。

告警开始前的供电/复电时刻同样纳入判断（复盘读取该端口全部留存事件，不限于窗口内）。
每次复盘只读、不改台账，演练照常进行；同一时点重复复盘结果一致。响应含每段时长与三类累计秒数、
值班建议、警告，以及判定所用的该端口留存变化与启动宽限区间，便于人工核对。

### 样例台账（协商功率，合计 82.25W）

| 端口 | 设备 | 协商 W | 关键 |
| --- | --- | --- | --- |
| Gi1/0/1 | 东门门禁控制器 | 6.50 | 是（门禁） |
| Gi1/0/2 | 西门门禁控制器 | 6.50 | 是（门禁） |
| Gi1/0/3 | 大厅高清球机 | 18.00 | — |
| Gi1/0/4 | 走廊半球摄像机 | 7.20 | — |
| Gi1/0/5 | 办公区 Wi-Fi 6 AP | 12.95 | — |
| Gi1/0/6 | 前台 IP 话机 | 6.30 | — |
| Gi1/0/7 | 会议室视频终端 | 8.50 | — |
| Gi1/0/8 | 仓库半球摄像机 | 7.00 | — |
| Gi1/0/9 | 弱电间接入交换机 | 3.80 | — |
| Gi1/0/10 | 茶水间半球摄像机 | 5.50 | — |

## 六、实测结果（交付前已执行）

测试环境：Linux 7.0（x86_64），Python 3.11.2 独立 venv，FastAPI 0.165.0 / Uvicorn 0.55.0 /
Pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0；Node v22.23.4 + jsdom 24.x。

1. **静态检查**：`python -m compileall app tests scripts` 通过；`node --check app/static/app.js` 通过；
   `docker-compose.yml` 经 PyYAML 解析结构正确（服务 `poe-psu-drill`）；`/openapi.json` 注册 9 个 API 路径。
2. **pytest 单元/状态机测试**：`python -m pytest tests/ -q` → **27 passed**
   （原 12 项演练规则/状态机 + 新增 15 项台账与复盘：实际 off/on 记账、失败端口不记账、重置复电与
   在途取消不记账、三分类切分、宽限期内再断电重算、启动前/淘汰缺证、告警前供电纳入、同点重复复盘一致、
   HTTP 400/422、额度淘汰保留最新 N 条、端到端淘汰后缺证等）。
3. **Live HTTP 端到端自测**：以与 Dockerfile 相同的命令启动 uvicorn（`--host 0.0.0.0 --port 8000`），
   运行 `python scripts/selftest.py http://127.0.0.1:8000` → **54 通过 / 0 失败（同一服务连跑 3 次均通过，已做幂等）**，
   完整输出留存于 [`docs/selftest-run.txt`](docs/selftest-run.txt)。在原 32 项基础上新增覆盖：
   失败端口台账无变化/成功端口 off→on、两轮反复断复电台账累积与 `reset_restore` 来源、
   复盘三类区间与宽限子类、告警开始前供电时刻纳入判断、区间时长加总等于窗口、复盘参数 400/422、
   额度调小到 3 后挤掉最旧、淘汰计数与受影响端口、淘汰区间复盘为缺证、额度恢复 64。
   自测对单例台账的跨运行残留做增量断言，同一长驻服务连跑 3 次均 54/0。
4. **前端运行时冒烟（jsdom 真实加载 index.html + app.js，mock fetch 并点击控件）**：**31 项断言全部通过、
   无未捕获异常/console.error**。验证了原 10 行勾选表/10 张状态卡/11 项下拉/本地核算 82.25W 未被破坏，
   以及复盘卡片端口下拉与默认值、台账元信息与事件渲染、非法时刻前端报错、复盘 POST 与三类区间/统计 pill/
   值班建议/标准时刻回填/淘汰警告/判定明细、快捷填充、额度调整联动。
5. **真实 HTTP 复盘演示**：对同一告警窗口（跨越服务启动基线、多次断复电、宽限后稳定供电）实测同时切出
   `no_evidence(before_start/evicted)`、`power_off(power_cut/boot_wait)`、`powered_on(stable_powered)`，
   三类累计秒数相加等于窗口长度，警告与值班建议正确。
6. **服务日志**：整个测试过程 uvicorn 输出无 Traceback、无 500（400/409/422 为预期业务响应）；
   `/docs` 与 `/openapi.json` 均 200，9 个 API 路径全部注册。

复跑命令：

```bash
# 后端测试（无需先起服务）
/tmp/poe-venv/bin/python -m pytest tests/ -q          # 或 .venv/bin/python -m pytest tests/ -q

# 起服务后跑 live 自测
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
.venv/bin/python scripts/selftest.py http://127.0.0.1:8000
```

## 七、未完成项 / 已知限制

1. **未在本沙箱实跑 Docker Compose**：该环境没有 `docker`/`podman` 二进制、没有
   `/var/run/docker.sock`，且当前用户无 sudo/root，因此无法在此执行 `docker compose up --build`。
   已做到：Compose YAML 解析校验通过；Dockerfile 为标准 `python:3.12-slim` 写法；
   镜像内安装的三个依赖已在同版本号下于 Python 3.11 环境安装并完成全部实测；
   容器启动命令与实测命令逐字一致。**建议在具备 Docker 的验收环境执行一次
   `docker compose up --build` 做最终确认**（预期健康检查通过、`http://localhost:8000` 可打开）。
2. 演练状态保存在 **FastAPI 进程内存**中（单实例设计）：容器重启即回到初始样例；
   未做持久化、多副本共享与用户鉴权/操作审计。定位为内网教学/演练工具。
3. 交换机为**仿真模型**：延迟是随机计时、失败由页面显式注入，未对接真实交换机的
   SNMP/SSH/Netconf，也没有随机故障概率与真实 PoE 功率读取；协商功率为内置样例台账。
   供电变化台账与掉线复盘同样基于仿真事件，重启进程即回到「启动基线」，重启前的历史不可查（判缺证）。
4. 掉线复盘的时刻按**服务端本地时区**解析字符串；窗口结束晚于当前时间时，末端按当前已知记录判定，
   不会预测未来供电。复盘一次只针对一个端口的一次告警窗口。
5. 前端已通过 jsdom 级交互与控制台错误检查，但**未做真实浏览器（Chrome/Firefox）截图与
   跨浏览器/移动端真机验证**；CSS 已做响应式断点（1080px / 560px）。
6. 按仓库约定，**未自动创建 git commit**；全部交付文件目前为工作区未跟踪/未提交状态，
   如需提交可告知，我会按规范在分支上提交并附 Co-Authored-By 行。

## 八、验收建议路径（人工）

`docker compose up --build` → 打开页面 → 点「🚫 选中门禁退回」看红色退回且状态不变 →
点「📉 超预算退回」看核算差额 → 点「✅ 成功路径」看逐口断电与绿色「可以拆卸 PSU1」→
重置 → 点「⚠️ 失败回滚重试」观察失败端口、陆续断电、全量恢复与重试解锁 →
把故障注入改「无故障」后再执行一次成功路径 →
展开「🔎 掉线复盘」：执行一两轮断电/重置后，选端口、点「取该端口最近一次断电窗口」、
填启动宽限（如 10 秒）后「执行掉线复盘」，观察三类区间与值班建议 →
把「供电变化额度」调到 3 并继续断/复电几轮，看台账只留最新 3 条、出现淘汰告警，
再对较早时段复盘看到「缺证」，最后把额度恢复 64。
