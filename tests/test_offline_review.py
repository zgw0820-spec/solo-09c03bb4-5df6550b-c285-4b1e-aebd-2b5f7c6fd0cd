"""掉线复盘与供电变化台账测试（FastAPI TestClient + 受控时刻）。

运行：.venv/bin/python -m pytest tests/test_offline_review.py -v
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.engine import POWER_CAP_DEFAULT, DrillEngine, PowerEvent, ReviewError
from app.main import app


def wait_phase(client: TestClient, expected: set[str], timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        state = client.get("/api/state").json()
        last = state["phase"]
        if last in expected:
            return state
        time.sleep(0.05)
    raise AssertionError(f"未在 {timeout}s 内到达阶段 {expected}，最后阶段={last}")


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.post("/api/reset")
        # 引擎为模块级单例：每个用例从空台账、默认额度开始（reset 本身按业务要求保留旧轮次）。
        engine = app_state_engine()
        engine.power_events.clear()
        engine._power_seq = 0
        engine._power_dropped_total = 0
        engine._power_evicted_ports.clear()
        engine.power_cap = POWER_CAP_DEFAULT
        yield c
        c.post("/api/reset")


def app_state_engine() -> DrillEngine:
    from app.main import engine as singleton
    return singleton


def fresh_engine() -> DrillEngine:
    """构造一台带固定启动基线、空台账的引擎用于确定性时刻测试。"""
    eng = DrillEngine()
    base = 2_000_000.0
    eng.started_at = base
    eng.power_events = []
    eng._power_seq = 0
    return eng, base


def push(eng: DrillEngine, seq: int, state: str, dt: float,
         source: str = "shutdown", run_id: str = "run-1") -> None:
    eng.power_events.append(PowerEvent(seq, "Gi1/0/3", state, eng.started_at + dt, source, run_id))


def test_power_events_recorded_on_real_off_and_restore(client: TestClient):
    """成功断电记 off、回滚复电记 on；失败端口（仍有电）不记变化。"""
    payload = {
        "budget_w": 75,
        "port_ids": ["Gi1/0/3", "Gi1/0/4", "Gi1/0/5"],
        "delay_min": 0.02, "delay_max": 0.06, "restore_delay": 0.02,
        "fault_port_id": "Gi1/0/5", "fault_mode": "timeout",
    }
    r = client.post("/api/execute", json=payload)
    assert r.status_code == 200, r.text
    state = wait_phase(client, {"restored"})

    events = state["power"]["events"]
    by_port = {}
    for ev in events:
        by_port.setdefault(ev["port_id"], []).append(ev["state"])
    # 成功断电再回滚复电的端口：off -> on
    assert by_port["Gi1/0/3"] == ["off", "on"]
    assert by_port["Gi1/0/4"] == ["off", "on"]
    # 失败端口实际未断电：没有任何供电变化
    assert "Gi1/0/5" not in by_port
    assert all(ev["source"] in ("shutdown", "rollback_restore") for ev in events)
    assert state["power"]["dropped_total"] == 0


def test_reset_restore_is_recorded_and_old_run_kept(client: TestClient):
    """演练重置造成的复电也要记账，旧轮次记录仍在留存范围内可查。"""
    payload = {"budget_w": 75, "port_ids": ["Gi1/0/3", "Gi1/0/4"],
               "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    client.post("/api/execute", json=payload)
    wait_phase(client, {"ready_remove"})
    state = client.post("/api/reset").json()

    states = [(ev["port_id"], ev["state"], ev["source"]) for ev in state["power"]["events"]]
    assert ("Gi1/0/3", "off", "shutdown") in states
    assert ("Gi1/0/3", "on", "reset_restore") in states
    assert ("Gi1/0/4", "on", "reset_restore") in states
    # 同一端口同一轮次的 off/on 都留存
    p3 = [ev for ev in state["power"]["events"] if ev["port_id"] == "Gi1/0/3"]
    assert [ev["state"] for ev in p3] == ["off", "on"]
    assert all(ev["run_id"] for ev in p3)


def test_reset_during_shutting_records_no_power_change(client: TestClient):
    """在途断电（shutting，供电从未中断）被重置取消时不产生变化记录。"""
    payload = {"budget_w": 75, "port_ids": ["Gi1/0/3"],
               "delay_min": 2.0, "delay_max": 2.5, "restore_delay": 0.1}
    client.post("/api/execute", json=payload)
    time.sleep(0.3)
    state = client.post("/api/reset").json()
    assert state["power"]["events"] == []
    assert all(p["status"] == "powered" for p in state["ports"])


def test_review_classifies_three_categories_with_grace_restart():
    eng, base = fresh_engine()
    # 10 off；20 on（宽限30）；35 宽限内再 off；40 on（再复电，宽限重算）；70 off
    push(eng, 1, "off", 10)
    push(eng, 2, "on", 20)
    push(eng, 3, "off", 35)
    push(eng, 4, "on", 40)
    push(eng, 5, "off", 70)

    r = eng.review_offline(port_id="Gi1/0/3", alarm_start=base,
                           alarm_end=base + 100, grace_s=30)
    kinds = [(s["category"], s["kind"]) for s in r["segments"]]
    assert kinds == [
        ("powered_on", "baseline_powered"),   # 0-10 基线稳定供电
        ("power_off", "power_cut"),           # 10-20 断电
        ("power_off", "boot_wait"),           # 20-35 首次宽限（被35的off截断）
        ("power_off", "power_cut"),           # 35-40 再次断电
        ("power_off", "boot_wait"),           # 40-70 第二次复电宽限重算
        ("power_off", "power_cut"),           # 70-100 断电
    ]
    assert r["totals"]["powered_on_s"] == pytest.approx(10.0)
    assert r["totals"]["power_off_s"] == pytest.approx(90.0)
    assert r["totals"]["no_evidence_s"] == 0.0


def test_review_stable_powered_after_grace_window():
    eng, base = fresh_engine()
    push(eng, 1, "off", 10)
    push(eng, 2, "on", 20)
    r = eng.review_offline(port_id="Gi1/0/3", alarm_start=base,
                           alarm_end=base + 60, grace_s=10)
    kinds = [(s["category"], s["kind"]) for s in r["segments"]]
    assert kinds == [
        ("powered_on", "baseline_powered"),  # 0-10
        ("power_off", "power_cut"),          # 10-20
        ("power_off", "boot_wait"),          # 20-30 宽限
        ("powered_on", "stable_powered"),    # 30-60 稳定供电仍离线
    ]
    assert "转查网络" in r["suggestion"]


def test_review_before_start_is_no_evidence():
    eng, base = fresh_engine()
    r = eng.review_offline(port_id="Gi1/0/3", alarm_start=base - 30,
                           alarm_end=base + 10, grace_s=5)
    cats = [(s["category"], s["kind"]) for s in r["segments"]]
    assert cats[0] == ("no_evidence", "before_start")
    assert cats[-1][0] == "powered_on"  # 启动基线后无变化 -> 基线稳定供电
    assert any("服务启动基线" in w for w in r["warnings"])
    # 时长加总等于窗口长度
    assert sum(s["duration_s"] for s in r["segments"]) == pytest.approx(40.0)


def test_review_evicted_port_is_no_evidence():
    eng, base = fresh_engine()
    eng._power_evicted_ports.add("Gi1/0/3")  # 历史被淘汰且无留存
    r = eng.review_offline(port_id="Gi1/0/3", alarm_start=base + 1,
                           alarm_end=base + 9, grace_s=10)
    assert len(r["segments"]) == 1
    assert r["segments"][0]["category"] == "no_evidence"
    assert r["segments"][0]["kind"] == "evicted"
    assert r["power"]["evicted"] is True


def test_review_alarm_start_earlier_power_included():
    """告警开始前的复电/断电也要纳入判断：窗口开始即落在宽限/断电内。"""
    eng, base = fresh_engine()
    push(eng, 1, "off", 5)    # 告警开始前断电
    push(eng, 2, "on", 8)     # 告警开始前复电，宽限 30s -> 截止 38
    r = eng.review_offline(port_id="Gi1/0/3", alarm_start=base + 10,
                           alarm_end=base + 50, grace_s=30)
    kinds = [(s["category"], s["kind"]) for s in r["segments"]]
    assert kinds[0] == ("power_off", "boot_wait")       # 10-38 宽限内
    assert kinds[-1] == ("powered_on", "stable_powered")  # 38-50 稳定供电


def test_review_repeated_calls_use_same_records(client: TestClient):
    """演练照常进行；同一时点多次复盘结果一致（只读、不改变台账）。"""
    state0 = client.get("/api/state").json()
    # 窗口完全落在服务启动基线之后，才能对“无变化=基线稳定供电”做断言。
    body = {
        "port_id": "Gi1/0/3",
        "alarm_start": state0["power"]["started_at"] + 0.5,
        "alarm_end": state0["server_time"] + 5,
        "grace_s": 15,
    }
    r1 = client.post("/api/offline-review", json=body).json()
    r2 = client.post("/api/offline-review", json=body).json()
    assert r1["segments"] == r2["segments"]
    # 无任何变化、未被淘汰：整个窗口按基线稳定供电（当前时间之后部分同样如此）
    assert all(s["category"] == "powered_on" for s in r1["segments"])
    state1 = client.get("/api/state").json()
    assert state1["power"]["events"] == []


def test_review_http_validation_errors(client: TestClient):
    now = client.get("/api/state").json()["server_time"]
    # 未知端口
    r = client.post("/api/offline-review", json={
        "port_id": "Gi9/9/99", "alarm_start": now - 10, "alarm_end": now, "grace_s": 5})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "REVIEW_INVALID"
    # 窗口颠倒
    r = client.post("/api/offline-review", json={
        "port_id": "Gi1/0/3", "alarm_start": now, "alarm_end": now - 10, "grace_s": 5})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "REVIEW_INVALID"
    # 非法时刻字符串 -> 422（Pydantic 解析失败）
    r = client.post("/api/offline-review", json={
        "port_id": "Gi1/0/3", "alarm_start": "not-a-time", "alarm_end": now, "grace_s": 5})
    assert r.status_code == 422
    # 宽限越界 -> 422
    r = client.post("/api/offline-review", json={
        "port_id": "Gi1/0/3", "alarm_start": now - 10, "alarm_end": now, "grace_s": 99999})
    assert r.status_code == 422


def test_review_accepts_datetime_string(client: TestClient):
    import datetime
    end = datetime.datetime.now()
    start = end - datetime.timedelta(minutes=5)
    fmt = "%Y-%m-%d %H:%M:%S"
    r = client.post("/api/offline-review", json={
        "port_id": "Gi1/0/3",
        "alarm_start": start.strftime(fmt),
        "alarm_end": end.strftime(fmt),
        "grace_s": 20,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["port_id"] == "Gi1/0/3"
    assert abs(data["alarm_end_ts"] - data["alarm_start_ts"] - 300) < 2.0


def test_power_cap_eviction_keeps_newest_and_marks_ports(client: TestClient):
    """额度调小后立即淘汰最旧记录；满后继续记录新变化，只留最新 cap 条。"""
    # 调小额度到 3
    r = client.post("/api/power/cap", json={"cap": 3})
    assert r.status_code == 200 and r.json()["power"]["cap"] == 3

    payload = {"budget_w": 75, "port_ids": ["Gi1/0/3", "Gi1/0/4"],
               "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    client.post("/api/execute", json=payload)
    wait_phase(client, {"ready_remove"})
    state = client.get("/api/state").json()
    events = state["power"]["events"]
    # 两个端口各产生 1 条 off = 2 条，尚未超限
    assert len(events) == 2
    assert state["power"]["dropped_total"] == 0

    # 重置产生 2 条 on：共 4 条，超出额度 3 -> 最旧 1 条被挤掉
    state = client.post("/api/reset").json()
    events = state["power"]["events"]
    assert len(events) == 3
    assert state["power"]["cap"] == 3
    assert state["power"]["dropped_total"] == 1
    # 留存的是序号最大的三条（全局序号单调、淘汰不改序号）
    seqs = [ev["seq"] for ev in events]
    assert seqs == sorted(seqs)
    assert max(seqs) - min(seqs) <= 3
    # 被淘汰端口被登记
    assert state["power"]["evicted_port_ids"]


def test_power_cap_invalid_and_restore_to_default(client: TestClient):
    r = client.post("/api/power/cap", json={"cap": 0})
    assert r.status_code == 422
    r = client.post("/api/power/cap", json={"cap": 65})
    assert r.status_code == 422

    r = client.post("/api/power/cap", json={"cap": POWER_CAP_DEFAULT})
    assert r.status_code == 200
    assert r.json()["power"]["cap"] == 64
    assert r.json()["power"]["retained"] == 0


def test_review_uses_evicted_history_after_cap_shrink(client: TestClient):
    """端到端：制造断电→调小额度淘汰→复盘时被淘汰端口的无依据时段判缺证。"""
    payload = {"budget_w": 75, "port_ids": ["Gi1/0/3"],
               "delay_min": 0.02, "delay_max": 0.05, "restore_delay": 0.02}
    client.post("/api/execute", json=payload)
    wait_phase(client, {"ready_remove"})
    # 额度调到 1 并重置：off 被淘汰，只留 reset 的 on
    client.post("/api/power/cap", json={"cap": 1})
    state = client.post("/api/reset").json()
    assert state["power"]["dropped_total"] >= 1
    assert "Gi1/0/3" in state["power"]["evicted_port_ids"]

    now = state["server_time"]
    r = client.post("/api/offline-review", json={
        "port_id": "Gi1/0/3",
        "alarm_start": now - 120, "alarm_end": now - 60,  # 落在淘汰区间、无留存
        "grace_s": 10,
    })
    assert r.status_code == 200
    assert all(s["category"] == "no_evidence" for s in r.json()["segments"])


def test_engine_review_error_messages():
    eng, base = fresh_engine()
    with pytest.raises(ReviewError):
        eng.review_offline(port_id="nope", alarm_start=base, alarm_end=base + 1, grace_s=1)
    with pytest.raises(ReviewError):
        eng.review_offline(port_id="Gi1/0/3", alarm_start=base + 2, alarm_end=base + 1, grace_s=1)
    with pytest.raises(ReviewError):
        eng.review_offline(port_id="Gi1/0/3", alarm_start=base, alarm_end=base + 1, grace_s=-1)
