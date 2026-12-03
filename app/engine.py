"""样例 PoE 交换机仿真引擎与演练状态机。

业务规则（服务端权威，前端只做展示与交互）：
1. 按每个端口的 **PoE 协商功率** 核算，而不是 PoE 等级上限。
2. 勾选端口中若包含门禁等关键端口 -> 方案退回，不改变任何供电状态。
3. 断开所选端口后，剩余协商负载仍大于剩余电源预算 -> 方案退回，保持原供电。
4. 方案通过后并发执行各端口端口断电，每个端口带可配置的模拟延迟；
   可注入一个端口断电失败（超时 / 被拒）。
5. 全部所选端口确认断电 -> 阶段 ``ready_remove``，页面提示可以拆卸电源。
6. 任一断电失败 -> 进入 ``rolling_back``：等待所有断电作业落定（包含延迟较晚、
   稍后才断电的端口），把所有处于 off 的端口逐一恢复供电；失败端口本就仍供电。
   回滚完成前禁止再次执行；完成后阶段 ``restored``，才允许重试。

状态字符串（端口实际供电状态）：
    powered     供电中（含断电失败但实际仍供电的端口）
    shutting    断电指令已下发，延迟等待中（实际尚未断电）
    off         已确认断电，无 PoE 输出
    error       断电失败，端口仍实际供电
    restoring   回滚恢复供电中（实际仍断电，恢复指令在途）

供电变化台账（用于掉线复盘）：
7. 仅记录**实际**供电翻转：成功断电记 off，回滚/重置复电记 on；
   断电指令未生效（error）或在途（shutting/restoring）不产生变化记录。
8. 全机最多保留 ``POWER_CAP_MAX``(64) 条变化，额度可调小演示淘汰：
   未满留全；满后新变化挤掉最旧变化。被淘汰过记录的端口，其无留存依据的
   早期时段在复盘中判为“缺证”。
9. 服务启动时样例设备视为已启动：启动时刻之前无依据（缺证），启动后到首个
   变化之间按稳定供电处理，不赠送启动宽限。
10. 掉线复盘按告警窗口把时间切成：断电或启动等待 / 稳定供电仍离线 / 缺证三类。
    启动宽限从每次确认复电（on 变化）起算；宽限内再次断电则按后一次复电重算。
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional


# 全机供电变化记录的额度上下限（默认 64，可调小演示淘汰）。
POWER_CAP_MIN = 1
POWER_CAP_DEFAULT = 64
POWER_CAP_MAX = 64
# 启动宽限秒数的入参上限，仅用于表单防护，不改变业务语义。
GRACE_MAX_S = 3600.0


def _now() -> float:
    return time.time()


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


def _clock_full(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + (
        f".{int((ts % 1) * 1000):03d}"
    )


@dataclass
class Port:
    """交换机端口台账 + 运行时实际状态。"""

    id: str
    name: str
    location: str
    device_type: str
    negotiated_w: float
    poe_class: str
    critical: bool = False
    critical_note: str = ""
    status: str = "powered"
    message: str = "供电正常"
    updated_at: float = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "location": self.location,
            "device_type": self.device_type,
            "negotiated_w": round(self.negotiated_w, 2),
            "poe_class": self.poe_class,
            "critical": self.critical,
            "critical_note": self.critical_note,
            "status": self.status,
            "message": self.message,
            "updated_at": round(self.updated_at, 3),
        }


@dataclass
class Run:
    """一次断电演练（含失败回滚）的运行态。"""

    run_id: str
    budget_w: float
    port_ids: list[str]
    delay_min: float
    delay_max: float
    restore_delay: float
    fault_port_id: Optional[str]
    fault_mode: str
    phase: str = "executing"  # executing | ready_remove | rolling_back | restored
    started_at: float = field(default_factory=_now)
    finished_at: Optional[float] = None
    off_confirmed: list[str] = field(default_factory=list)
    restored_ports: list[str] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    failure_summary: Optional[str] = None
    tasks: set[asyncio.Task] = field(default_factory=set)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "budget_w": round(self.budget_w, 2),
            "port_ids": self.port_ids,
            "delay_min": self.delay_min,
            "delay_max": self.delay_max,
            "restore_delay": self.restore_delay,
            "fault_port_id": self.fault_port_id,
            "fault_mode": self.fault_mode,
            "phase": self.phase,
            "started_at": round(self.started_at, 3),
            "finished_at": round(self.finished_at, 3) if self.finished_at else None,
            "off_confirmed": self.off_confirmed,
            "restored_ports": self.restored_ports,
            "failures": self.failures,
            "failure_summary": self.failure_summary,
        }


class PlanRejected(Exception):
    """方案核算未通过（关键端口 / 超预算 / 端口不存在等）。"""

    def __init__(self, report: dict[str, Any]):
        self.report = report
        super().__init__("plan rejected")


class ReviewError(ValueError):
    """掉线复盘入参非法（端口不存在、窗口颠倒、额度越界等）。"""


class BusyError(RuntimeError):
    """当前演练尚未到达可再次执行的阶段。"""


@dataclass
class PowerEvent:
    """一次端口**实际**供电翻转记录（断电 off / 复电 on）。

    seq 为全机供电变化的全局序号（自进程启动起单调递增，淘汰不改序号）；
    run_id 为触发该变化的演练轮次（重置复电记为该轮 id；进程启动基线不入表）。
    """

    seq: int
    port_id: str
    state: str  # off | on
    ts: float
    source: str  # shutdown | rollback_restore | reset_restore
    run_id: Optional[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "port_id": self.port_id,
            "state": self.state,
            "ts": round(self.ts, 3),
            "time": _clock(self.ts),
            "time_full": _clock_full(self.ts),
            "source": self.source,
            "run_id": self.run_id,
        }


class DrillEngine:
    """单例式仿真引擎：端口台账、演练运行态、事件日志。"""

    def __init__(self) -> None:
        self.ports: dict[str, Port] = {}
        for port in self._seed_ports():
            self.ports[port.id] = port
        self.run: Optional[Run] = None
        self.logs: list[dict[str, Any]] = []
        self._log_seq = 0
        # 供电变化台账：全机共享一条有界列表（默认最多 64 条，可调小演示淘汰）。
        self.started_at: float = _now()
        self.power_cap: int = POWER_CAP_DEFAULT
        self.power_events: list[PowerEvent] = []
        self._power_seq = 0
        self._power_dropped_total = 0
        self._power_evicted_ports: set[str] = set()
        self.sim_defaults: dict[str, Any] = {
            "delay_min": 0.3,
            "delay_max": 1.2,
            "restore_delay": 0.5,
            "fault_mode": "timeout",
        }
        self.switch: dict[str, Any] = {
            "name": "POE-SW-24P-G2",
            "vendor": "样例接入交换机（仿真）",
            "location": "一楼弱电间",
            "psu_a": {"id": "PSU1", "role": "故障电源模块 · 待更换", "state": "faulty"},
            "psu_b": {"id": "PSU2", "role": "剩余电源模块 · 本次承载 PoE", "state": "active"},
        }
        total = sum(p.negotiated_w for p in self.ports.values())
        self.add_log(
            "info",
            f"演练台已就绪：{len(self.ports)} 个 PoE 端口在线，按协商功率合计 {total:.2f}W。",
        )
        self.add_log("info", "操作流程：填写 PSU2 功率预算 → 勾选拟断电端口 → 校验方案 → 执行断电。")
        self.add_log(
            "info",
            f"服务启动基线：样例设备均视为已启动且稳定供电（启动时刻 {_clock_full(self.started_at)}），"
            f"供电变化台账额度 {self.power_cap} 条，启动之前的时段无依据、复盘判为缺证。",
        )

    # ---------------------------------------------------- 供电变化台账（有界）
    def _record_power(self, pid: str, state: str, source: str, run_id: Optional[str]) -> PowerEvent:
        """登记一次实际供电翻转并执行全局额度淘汰（满后挤掉最旧变化）。"""
        self._power_seq += 1
        event = PowerEvent(
            seq=self._power_seq, port_id=pid, state=state,
            ts=_now(), source=source, run_id=run_id,
        )
        self.power_events.append(event)
        overflow = len(self.power_events) - self.power_cap
        if overflow > 0:
            dropped = self.power_events[:overflow]
            self.power_events = self.power_events[overflow:]
            self._power_dropped_total += len(dropped)
            self._power_evicted_ports.update(ev.port_id for ev in dropped)
            old = dropped[-1]
            self.add_log(
                "warn",
                f"供电变化已达额度 {self.power_cap} 条：淘汰最旧 {len(dropped)} 条"
                f"（截至序号 {old.seq}、{old.port_id} {old.state}），累计淘汰 "
                f"{self._power_dropped_total} 条；被淘汰端口的早期时段复盘将判为缺证。",
            )
        return event

    def set_power_cap(self, cap: int) -> dict[str, Any]:
        """调小/恢复全机供电变化额度；立即按新额度淘汰最旧记录。"""
        cap = int(cap)
        if not POWER_CAP_MIN <= cap <= POWER_CAP_MAX:
            raise ReviewError(
                f"供电变化额度必须在 {POWER_CAP_MIN}~{POWER_CAP_MAX} 条之间，收到 {cap}。"
            )
        old_cap = self.power_cap
        self.power_cap = cap
        evicted = 0
        if len(self.power_events) > cap:
            dropped = self.power_events[: len(self.power_events) - cap]
            self.power_events = self.power_events[len(self.power_events) - cap:]
            evicted = len(dropped)
            self._power_dropped_total += evicted
            self._power_evicted_ports.update(ev.port_id for ev in dropped)
        self.add_log(
            "info",
            f"供电变化额度由 {old_cap} 调整为 {cap} 条"
            + (f"，并立即淘汰最旧 {evicted} 条变化。" if evicted else "，当前记录数未超限，无淘汰。"),
        )
        return self.power_summary()

    def power_summary(self) -> dict[str, Any]:
        return {
            "cap": self.power_cap,
            "cap_min": POWER_CAP_MIN,
            "cap_max": POWER_CAP_MAX,
            "retained": len(self.power_events),
            "total_recorded": self._power_seq,
            "dropped_total": self._power_dropped_total,
            "evicted_port_ids": sorted(self._power_evicted_ports),
            "started_at": round(self.started_at, 3),
        }

    def power_snapshot(self) -> dict[str, Any]:
        return {
            **self.power_summary(),
            "events": [ev.to_dict() for ev in self.power_events],
        }

    # ---------------------------------------------------------------- 台账
    @staticmethod
    def _seed_ports() -> list[Port]:
        return [
            Port("Gi1/0/1", "东门门禁控制器", "一楼东门", "门禁控制器", 6.5, "Class 3",
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/2", "西门门禁控制器", "一楼西门", "门禁控制器", 6.5, "Class 3",
                 critical=True, critical_note="门禁系统（安防关键设备，断电会导致出入口失控）"),
            Port("Gi1/0/3", "大厅高清球机", "一楼大厅", "PoE 球型摄像机", 18.0, "Class 4",
                 ),
            Port("Gi1/0/4", "走廊半球摄像机", "二层走廊", "PoE 半球摄像机", 7.2, "Class 3"),
            Port("Gi1/0/5", "办公区无线 AP", "二层办公区", "Wi-Fi 6 AP", 12.95, "Class 4"),
            Port("Gi1/0/6", "前台 IP 话机", "一层前台", "IP 电话", 6.3, "Class 2"),
            Port("Gi1/0/7", "会议室视频终端", "三层会议室", "视频会议终端", 8.5, "Class 3"),
            Port("Gi1/0/8", "仓库半球摄像机", "负一层仓库", "PoE 半球摄像机", 7.0, "Class 3"),
            Port("Gi1/0/9", "弱电间接入交换机", "一楼弱电间", "下级 PoE 交换机", 3.8, "Class 2"),
            Port("Gi1/0/10", "茶水间半球摄像机", "二层茶水间", "PoE 半球摄像机", 5.5, "Class 3"),
        ]

    # ---------------------------------------------------------------- 日志
    def add_log(self, level: str, msg: str) -> dict[str, Any]:
        self._log_seq += 1
        entry = {
            "id": self._log_seq,
            "ts": _now(),
            "time": _clock(_now()),
            "level": level,  # info | success | warn | error
            "msg": msg,
        }
        self.logs.append(entry)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]
        return entry

    # ------------------------------------------------------------- 方案核算
    def evaluate(
        self, budget_w: float, port_ids: list[str], *, require_selection: bool = False
    ) -> dict[str, Any]:
        """纯函数式核算（不改变任何运行状态），返回结构化报告。"""
        raw_ids = [str(x) for x in port_ids]
        unique_ids: list[str] = []
        duplicates: list[str] = []
        seen: set[str] = set()
        for pid in raw_ids:
            if pid in seen:
                duplicates.append(pid)
                continue
            seen.add(pid)
            unique_ids.append(pid)

        reasons: list[str] = []
        warnings: list[str] = []

        unknown = [pid for pid in unique_ids if pid not in self.ports]
        if unknown:
            reasons.append("以下端口不存在：" + "、".join(unknown))
        valid_ids = [pid for pid in unique_ids if pid in self.ports]

        if not valid_ids:
            warnings.append("未勾选任何端口：不会断开任何 PoE 设备。")
            if require_selection:
                reasons.append("请至少勾选一个拟断电端口。")
        if duplicates:
            warnings.append("重复勾选已自动去重：" + "、".join(duplicates))

        critical_selected = [
            {
                "id": pid,
                "name": self.ports[pid].name,
                "critical_note": self.ports[pid].critical_note,
            }
            for pid in valid_ids
            if self.ports[pid].critical
        ]
        for item in critical_selected:
            reasons.append(
                f"端口 {item['id']}（{item['name']}）是关键端口（{item['critical_note']}），"
                "按规程禁止断电；方案退回，交换机保持原供电。"
            )

        current_load = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        selected_load = round(sum(self.ports[pid].negotiated_w for pid in valid_ids), 2)
        after_load = round(current_load - selected_load, 2)
        budget = round(float(budget_w), 2)
        headroom = round(budget - after_load, 2)

        if after_load > budget + 1e-9:
            reasons.append(
                f"按端口协商功率核算：断开所选端口后剩余负载 {after_load:.2f}W，"
                f"仍超过剩余电源预算 {budget:.2f}W（超出 {after_load - budget:.2f}W）；"
                "方案退回并保持原供电，请增加断电端口或据实调整预算。"
            )

        ok = not reasons
        if ok and valid_ids:
            summary = (
                f"方案可行：断开 {len(valid_ids)} 个端口（合计 {selected_load:.2f}W）后，"
                f"剩余协商负载 {after_load:.2f}W ≤ 预算 {budget:.2f}W，余量 {headroom:.2f}W；"
                "且未选中关键端口。"
            )
        elif ok:
            summary = "空方案：当前总负载未超过预算，无需断电。"
        else:
            summary = "方案未通过核算，未对交换机做任何改动。"

        return {
            "ok": ok,
            "summary": summary,
            "reasons": reasons,
            "warnings": warnings,
            "unique_ids": unique_ids,
            "valid_ids": valid_ids,
            "critical_selected": critical_selected,
            "budget_w": budget,
            "current_load_w": current_load,
            "selected_load_w": selected_load,
            "after_load_w": after_load,
            "headroom_w": headroom,
        }

    # --------------------------------------------------------------- 快照
    def _totals(self) -> dict[str, int | float]:
        total = round(sum(p.negotiated_w for p in self.ports.values()), 2)
        # off 之外的状态都视为“实际仍在供电/恢复中”，用于页面实际负载展示。
        active = round(
            sum(p.negotiated_w for p in self.ports.values() if p.status != "off"), 2
        )
        return {
            "total_negotiated_w": total,
            "active_load_w": active,
            "off_load_w": round(total - active, 2),
            "port_count": len(self.ports),
            "powered_count": sum(1 for p in self.ports.values() if p.status == "powered"),
            "off_count": sum(1 for p in self.ports.values() if p.status == "off"),
            "busy_count": sum(
                1 for p in self.ports.values() if p.status in ("shutting", "restoring")
            ),
            "error_count": sum(1 for p in self.ports.values() if p.status == "error"),
        }

    def snapshot(self) -> dict[str, Any]:
        run = self.run
        return {
            "server_time": _now(),
            "switch": self.switch,
            "phase": run.phase if run is not None else "idle",
            "run": run.to_dict() if run is not None else None,
            "ports": [p.to_dict() for p in self.ports.values()],
            "totals": self._totals(),
            "logs": list(self.logs[-200:]),
            "sim_defaults": self.sim_defaults,
            "power": self.power_snapshot(),
        }

    # ------------------------------------------------------------- 执行断电
    async def start_execution(
        self,
        *,
        budget_w: float,
        port_ids: list[str],
        delay_min: float,
        delay_max: float,
        restore_delay: float,
        fault_port_id: Optional[str],
        fault_mode: str,
    ) -> Run:
        if self.run is not None and self.run.phase in ("executing", "rolling_back"):
            raise BusyError("当前演练正在执行（断电或回滚中），请等待本次流程结束后再操作。")
        if self.run is not None and self.run.phase == "ready_remove":
            raise BusyError(
                "所选端口已全部确认断电并满足拆卸条件；请先“重置演练”开始下一轮。"
            )

        report = self.evaluate(budget_w, port_ids, require_selection=True)
        if not report["ok"]:
            raise PlanRejected(report)

        ids: list[str] = report["valid_ids"]
        fault = fault_port_id or None
        if fault is not None and fault not in ids:
            self.add_log(
                "warn",
                f"故障注入端口 {fault} 不在本次勾选列表中，本次按无故障执行。",
            )
            fault = None

        run = Run(
            run_id=uuid.uuid4().hex[:12],
            budget_w=float(budget_w),
            port_ids=ids,
            delay_min=float(delay_min),
            delay_max=float(delay_max),
            restore_delay=float(restore_delay),
            fault_port_id=fault,
            fault_mode=fault_mode,
        )
        self.run = run

        self.add_log(
            "info",
            f"演练 {run.run_id} 开始：预算 {run.budget_w:.2f}W，拟断电 {len(ids)} 个端口"
            f"（{'、'.join(ids)}）。",
        )
        self.add_log(
            "success",
            f"服务端核算通过：断电后剩余 {report['after_load_w']:.2f}W ≤ 预算 "
            f"{run.budget_w:.2f}W，余量 {report['headroom_w']:.2f}W；未选中关键端口。",
        )

        worker_tasks: list[asyncio.Task] = []
        for pid in ids:
            delay = (
                random.uniform(run.delay_min, run.delay_max)
                if run.delay_max > run.delay_min
                else run.delay_min
            )
            will_fail = pid == fault
            port = self.ports[pid]
            port.status = "shutting"
            port.message = f"断电指令已下发，模拟 {delay:.2f}s 延迟后生效"
            port.updated_at = _now()
            task = asyncio.create_task(
                self._shutdown_worker(run, pid, delay, will_fail)
            )
            run.tasks.add(task)
            worker_tasks.append(task)

        supervisor = asyncio.create_task(self._supervisor(run, worker_tasks))
        run.tasks.add(supervisor)

        fault_desc = (
            f"；故障注入：{fault}（{'超时无响应' if fault_mode == 'timeout' else '指令被拒'}）"
            if fault
            else "；无故障注入"
        )
        self.add_log(
            "info",
            f"已并发下发 {len(ids)} 路断电指令，单口延迟区间 "
            f"[{run.delay_min:.2f}, {run.delay_max:.2f}]s{fault_desc}。",
        )
        return run

    async def _shutdown_worker(
        self, run: Run, pid: str, delay: float, will_fail: bool
    ) -> dict[str, Any]:
        port = self.ports[pid]
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            port.status = "powered"
            port.message = "断电作业随演练重置被取消，端口保持供电"
            port.updated_at = _now()
            raise

        if will_fail:
            if run.fault_mode == "rejected":
                detail = "交换机拒绝断电指令（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            else:
                detail = "断电确认超时无响应（模拟失败）"
                msg = f"端口 {pid}（{port.name}）断电失败：{detail}，端口仍实际供电。"
            port.status = "error"
            port.message = "断电失败，仍在供电"
            port.updated_at = _now()
            run.failures.append(
                {"port_id": pid, "name": port.name, "mode": run.fault_mode,
                 "detail": detail, "at": _now()}
            )
            run.failure_summary = f"{pid} {port.name}：{detail}"
            self.add_log("error", msg)
            return {"port_id": pid, "result": "failed"}

        port.status = "off"
        port.message = "已确认断电，PoE 输出关闭"
        port.updated_at = _now()
        if pid not in run.off_confirmed:
            run.off_confirmed.append(pid)
        # 仅实际断电落定才登记供电变化（在途 shutting 与失败 error 均不登记）。
        self._record_power(pid, "off", "shutdown", run.run_id)
        self.add_log(
            "success",
            f"端口 {pid}（{port.name}）已确认断电，协商功率 {port.negotiated_w:.2f}W "
            "已从实际负载中移除。",
        )
        return {"port_id": pid, "result": "off"}

    async def _supervisor(self, run: Run, worker_tasks: list[asyncio.Task]) -> None:
        results = await asyncio.gather(*worker_tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                self.add_log("error", f"断电作业发生未预期异常：{result!r}")
                run.failures.append(
                    {"port_id": "unknown", "name": "-", "mode": "exception",
                     "detail": repr(result), "at": _now()}
                )

        if run.failures:
            await self._rollback(run)
            return

        run.phase = "ready_remove"
        run.finished_at = _now()
        active = self._totals()["active_load_w"]
        self.add_log(
            "success",
            f"全部 {len(run.port_ids)} 个所选端口均已确认断电；页面实际在供负载 "
            f"{active:.2f}W ≤ 剩余电源预算 {run.budget_w:.2f}W。",
        )
        self.add_log(
            "success",
            "拆卸条件满足：所选端口全部确认断电，现在可以拆卸故障电源 PSU1。"
            "更换完成前请勿恢复这些端口。",
        )

    # ------------------------------------------------------------- 失败回滚
    async def _rollback(self, run: Run) -> None:
        run.phase = "rolling_back"
        failed_ids = [f["port_id"] for f in run.failures if f.get("port_id") in self.ports]
        self.add_log(
            "warn",
            f"检测到断电失败（{'、'.join(failed_ids) if failed_ids else '未知端口'}），"
            "启动整体回滚：已断电的端口、以及延迟较晚才断电的端口都要恢复供电；"
            "回滚完成前重试入口保持锁定。",
        )

        # 所有断电作业均已在 supervisor 中落定，off 集合同时包含“先断”和“晚断”的端口。
        off_ids = [pid for pid in run.port_ids if self.ports[pid].status == "off"]
        error_ids = [pid for pid in run.port_ids if self.ports[pid].status == "error"]
        if off_ids:
            self.add_log(
                "info",
                f"回滚清单：{len(off_ids)} 个端口已断电（{'、'.join(off_ids)}），"
                f"将逐口恢复；失败端口（{'、'.join(error_ids) if error_ids else '无'}）"
                "断电未生效，本就保持供电。",
            )
        else:
            self.add_log(
                "info",
                f"回滚清单：没有端口处于断电状态；失败端口"
                f"（{'、'.join(error_ids) if error_ids else '无'}）保持供电。",
            )

        restore_tasks: list[asyncio.Task] = []
        for pid in off_ids:
            delay = max(0.0, run.restore_delay) * (0.7 + 0.6 * random.random())
            task = asyncio.create_task(self._restore_worker(run, pid, delay))
            run.tasks.add(task)
            restore_tasks.append(task)

        if restore_tasks:
            await asyncio.gather(*restore_tasks, return_exceptions=True)

        # 兜底 sweep：回滚结束后所选端口都应处于“实际供电中”。
        # 断电失败的端口本就未断电（error 仅表示断电动作失败），这里归一化为 powered；
        # 失败事实保留在 run.failures 与事件日志中供页面展示。
        for pid in run.port_ids:
            port = self.ports[pid]
            if port.status == "error":
                port.status = "powered"
                port.message = "断电未生效，回滚后确认供电正常"
                port.updated_at = _now()
            elif port.status != "powered":
                port.status = "powered"
                port.message = "已恢复供电"
                port.updated_at = _now()
                if pid not in run.restored_ports:
                    run.restored_ports.append(pid)

        run.phase = "restored"
        run.finished_at = _now()
        active = self._totals()["active_load_w"]
        self.add_log(
            "success",
            f"回滚完成：{len(run.restored_ports)} 个断电端口已全部恢复，所选端口均为实际供电中"
            f"（当前在供负载 {active:.2f}W，回到演练前水平）。",
        )
        self.add_log(
            "info",
            "重试已解锁：可调整勾选/预算，或把故障注入改为“无故障”，重新校验后再次执行。",
        )

    async def _restore_worker(self, run: Run, pid: str, delay: float) -> None:
        port = self.ports[pid]
        port.status = "restoring"
        port.message = f"恢复供电指令已下发，模拟 {delay:.2f}s 后恢复"
        port.updated_at = _now()
        self.add_log(f"info", f"端口 {pid}（{port.name}）开始恢复供电（模拟延迟 {delay:.2f}s）。")
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            port.status = "powered"
            port.message = "恢复作业随演练重置被取消，端口保持供电"
            port.updated_at = _now()
            raise
        port.status = "powered"
        port.message = "供电正常（回滚恢复完成）"
        port.updated_at = _now()
        if pid not in run.restored_ports:
            run.restored_ports.append(pid)
        # 实际复电落定才登记 on 变化；恢复宽限从该时刻起算。
        self._record_power(pid, "on", "rollback_restore", run.run_id)
        self.add_log("success", f"端口 {pid}（{port.name}）已恢复供电，页面实际状态：供电中。")

    # ---------------------------------------------------------------- 重置
    async def reset(self) -> dict[str, Any]:
        """取消未完成作业并把全部端口恢复到初始供电状态（用于开始下一轮演练）。"""
        run = self.run
        run_id = run.run_id if run is not None else None
        # 取消前先快照实际断电端口：恢复在途（restoring）的端口此前确实处于断电，
        # 取消处理器会把状态直接置 powered，必须靠这份快照保证重置复电不被漏记。
        off_before = [
            pid for pid, port in self.ports.items() if port.status in ("off", "restoring")
        ]
        if run is not None:
            tasks = list(run.tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        for port in self.ports.values():
            # 取消在途断电（shutting）时供电从未中断，不产生变化记录。
            port.status = "powered"
            port.message = "供电正常（演练已重置）"
            port.updated_at = _now()
        for pid in off_before:
            self._record_power(pid, "on", "reset_restore", run_id)
        self.run = None
        self.add_log("info", "演练已重置：未完成作业已取消，全部端口恢复初始供电状态。")
        if off_before:
            self.add_log(
                "success",
                f"重置复电已计入供电变化台账：{len(off_before)} 个断电端口（{'、'.join(off_before)}）"
                "恢复供电，旧轮次记录在留存范围内仍可查。",
            )
        return self.snapshot()

    # ------------------------------------------------------------- 掉线复盘
    @staticmethod
    def _boot_wait_deadlines(events: list[PowerEvent], grace_s: float) -> list[tuple[float, float]]:
        """根据 on/off 变化求启动等待区间（半开 [start, end)）。

        宽限从每次确认复电（on）起算；宽限期内再次断电（off 落在宽限内）时，
        宽限在断电时刻被提前打断——截止前的时段仍属启动等待，之后按断电处理，
        并从下一次复电重新起算宽限。无打断时区间为 [on, on+grace)。
        """
        waits: list[tuple[float, float]] = []
        for i, ev in enumerate(events):
            if ev.state != "on":
                continue
            start = ev.ts
            deadline = start + max(0.0, grace_s)
            later_off = next(
                (e.ts for e in events[i + 1:] if e.ts > start and e.state == "off"),
                None,
            )
            if later_off is not None and later_off < deadline:
                # 宽限期间再断电：等待区间截断到断电时刻，剩余宽限作废、按下次复电重算。
                end = later_off
            else:
                end = deadline
            waits.append((start, end))
        return waits

    def review_offline(
        self,
        *,
        port_id: str,
        alarm_start: float,
        alarm_end: float,
        grace_s: float,
    ) -> dict[str, Any]:
        """对单个端口的一次离线告警窗口做供电复盘（纯读，不改任何台账）。

        划分口径（半开区间，切点取窗口内全部留存变化时刻）：
        * power_off   断电或启动等待：实际断电，或确认复电后的启动宽限内；
        * powered_on  稳定供电仍离线：越过启动宽限后仍有稳定供电（该查网络/设备）；
        * no_evidence 缺证：进程启动前，或该端口历史变化被额度淘汰、无留存依据。
        """
        port_id = str(port_id)
        if port_id not in self.ports:
            raise ReviewError(f"端口 {port_id} 不存在，无法复盘。")
        if not alarm_end > alarm_start:
            raise ReviewError("告警结束时刻必须晚于开始时刻。")
        grace_s = float(grace_s)
        if not 0.0 <= grace_s <= GRACE_MAX_S:
            raise ReviewError(f"启动宽限秒数必须在 0~{GRACE_MAX_S:g} 之间。")

        port = self.ports[port_id]
        retained = [ev for ev in self.power_events if ev.port_id == port_id]
        in_window = [ev for ev in retained if alarm_start < ev.ts < alarm_end]
        waits = self._boot_wait_deadlines(retained, grace_s)
        evicted = port_id in self._power_evicted_ports

        # 切点：窗口两端 + 窗口内全部变化时刻 + 落在窗口内的启动宽限截止时刻
        # + 服务启动基线时刻（跨基线区间必须在此切开，否则会被整段误判为缺证）。
        cut_set = {alarm_start, alarm_end}
        if alarm_start < self.started_at < alarm_end:
            cut_set.add(self.started_at)
        for ev in in_window:
            cut_set.add(ev.ts)
        for _, deadline in waits:
            if alarm_start < deadline < alarm_end:
                cut_set.add(deadline)
        cuts = sorted(cut_set)

        def classify(t: float) -> tuple[str, str, str]:
            """返回 (大类, 子类, 依据说明)。t 为所属半开区间的内部时刻。"""
            # 1) 进程启动之前没有任何依据。
            if t < self.started_at:
                return ("no_evidence", "before_start",
                        f"早于服务启动基线 {_clock_full(self.started_at)}，进程启动前无供电记录。")
            # 2) 启动等待：落在某次确认复电后的宽限区间内。
            for start, deadline in waits:
                if start <= t < deadline:
                    return ("power_off", "boot_wait",
                            f"已确认复电（{_clock_full(start)}），处于 {grace_s:g}s 启动宽限内"
                            f"（等待至 {_clock_full(deadline)}）。")
            # 3) 依据留存变化确定实际供电电平。
            prior = [ev for ev in retained if ev.ts <= t]
            if prior:
                state = prior[-1].state
                if state == "off":
                    return ("power_off", "power_cut",
                            f"最近一次留存变化为 {_clock_full(prior[-1].ts)} 断电，实际无 PoE 输出。")
                return ("powered_on", "stable_powered",
                        f"最近一次留存变化为 {_clock_full(prior[-1].ts)} 复电，且已越过启动宽限，"
                        "供电稳定但设备仍离线。")
            # 4) 启动后无该端口的任何留存变化。
            if evicted:
                return ("no_evidence", "evicted",
                        "该端口的历史变化已被台账额度淘汰，留存范围内无依据。")
            return ("powered_on", "baseline_powered",
                    f"服务启动基线（{_clock_full(self.started_at)}）即视为已启动并稳定供电，"
                    "之后无供电变化。")

        raw: list[dict[str, Any]] = []
        for left, right in zip(cuts, cuts[1:]):
            if right <= left:
                continue
            category, kind, reason = classify((left + right) / 2.0)
            raw.append({
                "start_ts": round(left, 3), "end_ts": round(right, 3),
                "start": _clock_full(left), "end": _clock_full(right),
                "duration_s": round(right - left, 3),
                "category": category, "kind": kind, "reason": reason,
            })

        # 合并相邻同类同子类区间（正常不会出现，防御性保持区间可读）。
        merged: list[dict[str, Any]] = []
        for seg in raw:
            if (merged and merged[-1]["category"] == seg["category"]
                    and merged[-1]["kind"] == seg["kind"]
                    and abs(merged[-1]["end_ts"] - seg["start_ts"]) < 1e-6):
                merged[-1]["end_ts"] = seg["end_ts"]
                merged[-1]["end"] = seg["end"]
                merged[-1]["duration_s"] = round(
                    merged[-1]["end_ts"] - merged[-1]["start_ts"], 3
                )
            else:
                merged.append(dict(seg))

        totals = {
            "window_s": round(alarm_end - alarm_start, 3),
            "power_off_s": round(sum(s["duration_s"] for s in merged if s["category"] == "power_off"), 3),
            "powered_on_s": round(sum(s["duration_s"] for s in merged if s["category"] == "powered_on"), 3),
            "no_evidence_s": round(sum(s["duration_s"] for s in merged if s["category"] == "no_evidence"), 3),
        }

        cats = {s["category"] for s in merged}
        if "no_evidence" in cats and "powered_on" in cats:
            suggestion = (
                "先补齐缺证时段的供电依据（交换机/PDU 历史），再对“稳定供电仍离线”区间转查网络链路"
                "与设备本身；断电或启动等待区间继续观察复电与启动。"
            )
        elif "powered_on" in cats:
            suggestion = (
                "存在稳定供电但设备仍离线的区间：供电侧可排除，应转查网络链路（交换机端口/VLAN/上联）"
                "与设备本身（系统挂死、配置、硬件故障）。"
            )
        elif "no_evidence" in cats:
            suggestion = "窗口依据不足：先补齐供电历史，暂不具备转查网络/设备的供电侧结论。"
        else:
            suggestion = (
                "整个告警窗口都能由断电或启动等待解释：先观察复电与设备启动，暂不转查网络/设备。"
            )

        warnings: list[str] = []
        if evicted:
            warnings.append(
                f"端口 {port_id} 的部分历史变化已被额度淘汰（全机额度 {self.power_cap} 条、"
                f"累计淘汰 {self._power_dropped_total} 条），相关时段判为缺证。"
            )
        if alarm_start < self.started_at:
            warnings.append(
                f"告警开始早于服务启动基线 {_clock_full(self.started_at)}，"
                "启动之前的时段无供电依据，判为缺证。"
            )
        if alarm_end > _now():
            warnings.append("告警结束时刻晚于当前时间，窗口末端按当前已知记录判定。")
        if not retained:
            warnings.append(
                "留存范围内没有该端口的供电变化记录：未被淘汰时按启动基线稳定供电处理，"
                "被淘汰过则全部判为缺证。"
            )

        return {
            "port_id": port_id,
            "port_name": port.name,
            "alarm_start": _clock_full(alarm_start),
            "alarm_end": _clock_full(alarm_end),
            "alarm_start_ts": round(alarm_start, 3),
            "alarm_end_ts": round(alarm_end, 3),
            "grace_s": grace_s,
            "generated_at_ts": round(_now(), 3),
            "segments": merged,
            "totals": totals,
            "suggestion": suggestion,
            "warnings": warnings,
            "power": {
                "summary": self.power_summary(),
                "retained_port_events": [ev.to_dict() for ev in retained],
                "boot_waits": [
                    {"start": _clock_full(a), "end": _clock_full(b),
                     "start_ts": round(a, 3), "end_ts": round(b, 3)}
                    for a, b in waits
                ],
                "evicted": evicted,
            },
        }
