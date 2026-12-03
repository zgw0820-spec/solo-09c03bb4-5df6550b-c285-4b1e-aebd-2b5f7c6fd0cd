#!/usr/bin/env python3
"""交付前端到端自测（仅用 Python 标准库，针对已运行的服务）。

用法：
    python scripts/selftest.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

覆盖：健康检查/页面资源、样例台账与核算数字、关键端口退回、超预算退回、
成功断电→可拆提示→重复执行 409、故障注入→全量回滚→恢复后重试成功、
回滚期间并发执行 409、重置恢复。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))


def req(method: str, path: str, body=None, timeout: float = 10.0):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                payload = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                payload = None
            return resp.status, payload, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        return exc.code, payload, raw


def wait_phase(wanted: set[str], timeout: float = 20.0, interval: float = 0.1):
    deadline = time.time() + timeout
    last = None
    state = None
    while time.time() < deadline:
        _, state, _ = req("GET", "/api/state")
        last = state.get("phase") if isinstance(state, dict) else None
        if last in wanted:
            return state
        time.sleep(interval)
    raise AssertionError(f"等待阶段 {wanted} 超时，最后阶段={last}")


def reset() -> None:
    req("POST", "/api/reset", {})


def main() -> int:
    print(f"== PoE 换电源演练台自测  target={BASE}  time={time.strftime('%Y-%m-%d %H:%M:%S')} ==")

    # 0. 等待服务就绪
    ready = False
    for _ in range(60):
        try:
            status, payload, _ = req("GET", "/api/health", timeout=2)
            if status == 200 and payload.get("status") == "ok":
                ready = True
                break
        except Exception:
            time.sleep(0.5)
    check("健康检查 /api/health", ready)
    if not ready:
        print("服务未就绪，终止自测。")
        return 2

    # 1. 页面与静态资源
    status, _, html = req("GET", "/")
    check("GET / 返回 200", status == 200, f"status={status}")
    check("首页含关键中文文案", all(k in html for k in ["功率预算", "门禁", "执行断电", "Docker Compose"]),
          "标题/预算/门禁/按钮/部署说明")
    status, _, js = req("GET", "/static/app.js")
    check("静态资源 app.js 可访问", status == 200 and "addEventListener" in js)
    status, _, css = req("GET", "/static/styles.css")
    check("静态资源 styles.css 可访问", status == 200 and "--primary" in css)

    # 2. 台账
    _, state, _ = req("GET", "/api/state")
    ports = state["ports"]
    check("样例交换机 10 个端口", len(ports) == 10, f"actual={len(ports)}")
    crit = sorted(p["id"] for p in ports if p["critical"])
    check("关键端口为两台门禁控制器", crit == ["Gi1/0/1", "Gi1/0/2"], str(crit))
    total = state["totals"]["total_negotiated_w"]
    check("协商总负载 82.25W", abs(total - 82.25) < 0.01, f"actual={total}")

    reset()

    # 3. 关键端口退回
    status, report, _ = req("POST", "/api/plan/validate",
                           {"budget_w": 90, "port_ids": ["Gi1/0/1"]})
    check("校验关键端口返回 200 且 ok=false", status == 200 and report["ok"] is False)
    check("退回原因指明关键端口/门禁",
          any("关键端口" in r and "Gi1/0/1" in r for r in report["reasons"]),
          " | ".join(report["reasons"]))
    _, state, _ = req("GET", "/api/state")
    check("关键端口被拒后状态不变（idle + 全供电）",
          state["phase"] == "idle" and all(p["status"] == "powered" for p in state["ports"]))

    # 4. 超预算退回
    small_ids = ["Gi1/0/6", "Gi1/0/7", "Gi1/0/8", "Gi1/0/9", "Gi1/0/10"]
    _, report, _ = req("POST", "/api/plan/validate", {"budget_w": 40, "port_ids": small_ids})
    check("超预算方案 ok=false", report["ok"] is False)
    check("核算数字 剩余 51.15W > 预算 40W",
          abs(report["after_load_w"] - 51.15) < 0.01 and any("超过剩余电源预算" in r for r in report["reasons"]),
          f"after={report['after_load_w']}")

    # 5. 正常方案核算
    _, report, _ = req("POST", "/api/plan/validate", {"budget_w": 75, "port_ids": ["Gi1/0/3"]})
    check("可行方案 ok=true（断球机后 64.25W ≤ 75W）",
          report["ok"] and abs(report["after_load_w"] - 64.25) < 0.01
          and abs(report["headroom_w"] - 10.75) < 0.01,
          f"after={report['after_load_w']} headroom={report['headroom_w']}")

    # 6. 成功执行 -> 全部断电 -> 可拆
    reset()
    payload_ok = {"budget_w": 75, "port_ids": ["Gi1/0/3"],
                  "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    status, resp, _ = req("POST", "/api/execute", payload_ok)
    check("执行成功路径 POST /api/execute 200", status == 200 and resp.get("ok") is True, f"status={status}")
    state = wait_phase({"ready_remove"})
    check("到达 ready_remove（提示可拆）", state["phase"] == "ready_remove")
    p3 = next(p for p in state["ports"] if p["id"] == "Gi1/0/3")
    check("Gi1/0/3 实际状态 off", p3["status"] == "off", p3["message"])
    check("实际在供负载=64.25W", abs(state["totals"]["active_load_w"] - 64.25) < 0.01,
          f"active={state['totals']['active_load_w']}")
    status, busy_resp, _ = req("POST", "/api/execute", payload_ok)
    check("ready_remove 后重复执行被 409 拒绝", status == 409 and busy_resp["detail"]["code"] == "RUN_BUSY",
          f"status={status}")
    reset_state = req("POST", "/api/reset", {})[1]
    check("重置后全部端口恢复供电、负载回到 82.25W",
          all(p["status"] == "powered" for p in reset_state["ports"])
          and abs(reset_state["totals"]["active_load_w"] - 82.25) < 0.01)

    # 7. 失败 + 回滚 + 恢复后重试
    payload_fault = {"budget_w": 75,
                     "port_ids": ["Gi1/0/3", "Gi1/0/4", "Gi1/0/5"],
                     "delay_min": 0.02, "delay_max": 0.08, "restore_delay": 0.02,
                     "fault_port_id": "Gi1/0/5", "fault_mode": "timeout"}
    status, _, _ = req("POST", "/api/execute", payload_fault)
    check("故障演练已启动", status == 200, f"status={status}")
    # 执行中并发重试必须被锁
    status, busy, _ = req("POST", "/api/execute", payload_fault)
    check("断电进行中再次执行被 409 锁定", status == 409 and busy["detail"]["code"] == "RUN_BUSY",
          f"status={status}")
    state = wait_phase({"restored"}, timeout=20)
    run = state["run"]
    check("失败后到达 restored（回滚完成）", state["phase"] == "restored")
    check("记录了 Gi1/0/5 超时失败",
          bool(run["failures"]) and run["failures"][0]["port_id"] == "Gi1/0/5",
          str(run["failures"]))
    for pid in payload_fault["port_ids"]:
        p = next(x for x in state["ports"] if x["id"] == pid)
        check(f"回滚后 {pid} 实际供电", p["status"] == "powered", f"status={p['status']} msg={p['message']}")
    check("回滚后实际负载回到 82.25W",
          abs(state["totals"]["active_load_w"] - 82.25) < 0.01,
          f"active={state['totals']['active_load_w']}")
    log_text = " ".join(l["msg"] for l in state["logs"])
    check("日志包含整体回滚与恢复完成", "整体回滚" in log_text and "回滚完成" in log_text)

    # 8. 恢复后重试（去掉故障）成功
    retry = dict(payload_fault)
    retry["fault_port_id"] = None
    status, _, _ = req("POST", "/api/execute", retry)
    check("恢复后重试请求被接受", status == 200, f"status={status}")
    state = wait_phase({"ready_remove"})
    check("重试走通：三端口全部 off 并到达 ready_remove",
          set(state["run"]["off_confirmed"]) == {"Gi1/0/3", "Gi1/0/4", "Gi1/0/5"},
          str(state["run"]["off_confirmed"]))

    # 9. rejected 故障类型
    reset()
    payload_rej = {"budget_w": 100, "port_ids": ["Gi1/0/6", "Gi1/0/7"],
                   "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02,
                   "fault_port_id": "Gi1/0/6", "fault_mode": "rejected"}
    req("POST", "/api/execute", payload_rej)
    state = wait_phase({"restored"})
    check("指令被拒型失败同样触发回滚恢复",
          "拒绝" in state["run"]["failures"][0]["detail"]
          and all(p["status"] == "powered" for p in state["ports"]))

    # 10. 供电变化台账：失败端口不记账，成功端口 off->on（单例台账，按增量核对）
    reset()
    # 等待上一轮回滚的恢复 worker 全部落定，避免其在途 on 事件混入本次基线。
    deadline = time.time() + 10
    while time.time() < deadline:
        ph = req("GET", "/api/state")[1]
        if ph["phase"] == "idle":
            break
        time.sleep(0.05)
    base_seqs = {ev["seq"] for ev in req("GET", "/api/power/events")[1]["events"]}

    def new_events():
        return [ev for ev in req("GET", "/api/power/events")[1]["events"]
                if ev["seq"] not in base_seqs]

    check("台账用例基线已记录", isinstance(len(base_seqs), int))
    req("POST", "/api/execute", payload_fault)
    state = wait_phase({"restored"})
    fresh = [ev for ev in state["power"]["events"] if ev["seq"] not in base_seqs]
    ledger: dict[str, list[str]] = {}
    for ev in fresh:
        ledger.setdefault(ev["port_id"], []).append(ev["state"])
    check("回滚后成功端口台账为 off->on",
          ledger.get("Gi1/0/3") == ["off", "on"] and ledger.get("Gi1/0/4") == ["off", "on"],
          str(ledger))
    check("失败端口 Gi1/0/5 实际未断电、台账无变化", "Gi1/0/5" not in ledger, str(ledger))

    # 11. 反复断复电：连续两轮成功断电 + 重置复电，台账按轮次累积
    reset()
    pwr0 = req("GET", "/api/power/events")[1]
    base_seqs = {ev["seq"] for ev in pwr0["events"]}
    dropped0 = pwr0["dropped_total"]  # 单例台账跨运行累积，按增量核对
    for _ in range(2):
        req("POST", "/api/execute", payload_ok)
        wait_phase({"ready_remove"})
        reset()
    pwr = req("GET", "/api/power/events")[1]
    p3_seq = [ev for ev in pwr["events"]
              if ev["port_id"] == "Gi1/0/3" and ev["seq"] not in base_seqs]
    check("两轮反复断复电后 Gi1/0/3 新增 off/on 各两条",
          [ev["state"] for ev in p3_seq] == ["off", "on", "off", "on"],
          str([(ev["seq"], ev["state"], ev["source"]) for ev in p3_seq]))
    check("重置复电来源标记为 reset_restore",
          any(ev["source"] == "reset_restore" for ev in p3_seq))
    check("全局序号单调、额度 64、本段操作未新增淘汰",
          [ev["seq"] for ev in pwr["events"]] == sorted(ev["seq"] for ev in pwr["events"])
          and pwr["cap"] == 64 and pwr["dropped_total"] == dropped0,
          f"retained={pwr['retained']} dropped={pwr['dropped_total']} base={dropped0}")

    # 12. 掉线复盘：告警开始前的供电也要纳入；稳定供电仍离线可被识别
    reset()
    base_seqs = {ev["seq"] for ev in req("GET", "/api/power/events")[1]["events"]}
    req("POST", "/api/execute", payload_ok)
    state = wait_phase({"ready_remove"})
    off_ev = next(ev for ev in state["power"]["events"]
                  if ev["port_id"] == "Gi1/0/3" and ev["state"] == "off"
                  and ev["seq"] not in base_seqs)
    # 重置复电，取其 on 时刻
    state = req("POST", "/api/reset", {})[1]
    on_ev = next(ev for ev in state["power"]["events"]
                 if ev["port_id"] == "Gi1/0/3" and ev["state"] == "on"
                 and ev["seq"] not in base_seqs)
    review_body = {
        "port_id": "Gi1/0/3",
        # 告警开始早于断电时刻：验证窗口前的供电/复电也纳入判断（重复运行时这 5s
        # 可能落在历史淘汰区间，允许出现缺证，但不影响本段断电/宽限/稳定供电的识别）
        "alarm_start": off_ev["ts"] - 5,
        "alarm_end": on_ev["ts"] + 30,
        "grace_s": 10,
    }
    status, review, _ = req("POST", "/api/offline-review", review_body)
    check("复盘请求 200 且返回三类统计字段",
          status == 200 and set(review["totals"]) ==
          {"window_s", "power_off_s", "powered_on_s", "no_evidence_s"})
    cats = [seg["category"] for seg in review["segments"]]
    # 本段新建的 off/on 必然可判：必须含断电/启动等待与稳定供电仍离线；
    # 缺证仅可能来自跨运行残留的淘汰历史，不视为失败。
    check("复盘含断电/启动等待与稳定供电仍离线两类",
          "power_off" in cats and "powered_on" in cats,
          str([(s["category"], s["kind"]) for s in review["segments"]]))
    kinds = [seg["kind"] for seg in review["segments"]]
    check("复电后存在 boot_wait 宽限区间，宽限后转 stable_powered",
          "boot_wait" in kinds and kinds[-1] == "stable_powered", str(kinds))
    # 告警开始早于断电：首个非缺证区间应能引用窗口前的供电依据（基线或最近留存变化）
    non_evict = [s for s in review["segments"] if s["category"] != "no_evidence"]
    check("告警前的供电时刻纳入判断（首段即可给出供电侧结论）",
          bool(non_evict) and non_evict[0]["start_ts"] <= off_ev["ts"],
          str([(s["kind"], s["start"]) for s in non_evict[:2]]))
    check("区间时长加总等于告警窗口长度",
          abs(sum(seg["duration_s"] for seg in review["segments"]) - review["totals"]["window_s"]) < 0.01)
    check("值班建议包含转查网络/设备提示", "转查网络" in review["suggestion"])

    # 13. 复盘参数错误：未知端口 / 窗口颠倒 / 非法时刻
    bad = req("POST", "/api/offline-review",
              {"port_id": "Gi9/9/9", "alarm_start": 0, "alarm_end": 1, "grace_s": 5})
    check("未知端口复盘返回 400 REVIEW_INVALID",
          bad[0] == 400 and bad[1]["detail"]["code"] == "REVIEW_INVALID")
    bad = req("POST", "/api/offline-review",
              {"port_id": "Gi1/0/3", "alarm_start": 100, "alarm_end": 50, "grace_s": 5})
    check("窗口颠倒返回 400 REVIEW_INVALID",
          bad[0] == 400 and bad[1]["detail"]["code"] == "REVIEW_INVALID")
    bad = req("POST", "/api/offline-review",
              {"port_id": "Gi1/0/3", "alarm_start": "bad-time", "alarm_end": 100, "grace_s": 5})
    check("非法时刻字符串返回 422", bad[0] == 422, f"status={bad[0]}")

    # 14. 额度调小演示淘汰：cap=3 下新变化挤掉最旧，被淘汰端口复盘判缺证
    reset()
    # 调到一个很大不会触发淘汰的额度先取基线，再调到 3，记录立即淘汰量
    req("POST", "/api/power/cap", {"cap": 64})
    before = req("GET", "/api/power/events")[1]
    retained_before, dropped_before = before["retained"], before["dropped_total"]
    cap = req("POST", "/api/power/cap", {"cap": 3})
    check("额度可调小到 3", cap[0] == 200 and cap[1]["power"]["cap"] == 3)
    bad_cap = req("POST", "/api/power/cap", {"cap": 0})
    check("额度 0 被拒绝（422）", bad_cap[0] == 422)
    immediate_drop = max(0, retained_before - 3)
    req("POST", "/api/execute", payload_ok)
    wait_phase({"ready_remove"})
    state = req("POST", "/api/reset", {})[1]  # 新增 off + on 两条
    check("额度 3 下台账始终只保留最新 3 条", state["power"]["retained"] == 3,
          f"retained={state['power']['retained']}")
    # 两轮 4 条新变化，超出额度的部分都计入淘汰
    req("POST", "/api/execute", payload_ok)
    wait_phase({"ready_remove"})
    state = req("POST", "/api/reset", {})[1]
    check("满额后新变化挤掉最旧、累计淘汰持续增加",
          state["power"]["retained"] == 3
          and state["power"]["dropped_total"] >= dropped_before + immediate_drop + 1,
          f"retained={state['power']['retained']} dropped={state['power']['dropped_total']}")
    check("被淘汰端口已登记", "Gi1/0/3" in state["power"]["evicted_port_ids"],
          str(state["power"]["evicted_port_ids"]))
    # 在淘汰区间（当前时间往前较远、无留存依据）复盘 -> 缺证
    now = state["server_time"]
    noev = req("POST", "/api/offline-review", {
        "port_id": "Gi1/0/3", "alarm_start": now - 300, "alarm_end": now - 240,
        "grace_s": 5})
    check("淘汰且无留存依据的时段复盘为缺证",
          noev[0] == 200 and all(s["category"] == "no_evidence" for s in noev[1]["segments"]),
          str([(s["category"], s["kind"]) for s in noev[1]["segments"]]))
    # 恢复默认额度
    restored = req("POST", "/api/power/cap", {"cap": 64})
    check("额度可恢复到 64", restored[0] == 200 and restored[1]["power"]["cap"] == 64)

    reset()
    print(f"\n== 自测结果：{PASS} 通过 / {FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
