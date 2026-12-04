"""轮次调和逻辑测试：额度、双时刻、两类故障 + 控制器重启后的补跑/对账/去重。

这里用内存 FakeK8sAPI 模拟独立 API Server（Job 状态跨“控制器重启”保留），
控制器侧用真实 ControllerStore（SQLite 临时文件）；重启通过关闭并重新打开
同一个 SQLite 文件来模拟进程重启后的状态恢复。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.controller_db import (
    PHASE_QUERY_EMPTY_PENDING_CREATE,
    ControllerStore,
)
from app.k8s_client import ReceiptLostAfterCommit, SimulatedDisconnect, build_job_manifest
from app.reconcile import run_round
from app.timeplan import build_plan

CANONICAL_CFG = {
    "timezone": "America/New_York",
    "local_time": "01:30",
    "dates": ["2026-11-01"],
    "namespace": "inspection",
    "initial_clock_utc": "2026-11-01T04:00:00+00:00",
    "outage_start_utc": "2026-11-01T05:00:00+00:00",
    "outage_end_utc": "2026-11-01T07:30:00+00:00",
    "catchup_deadline_utc": "2026-11-01T12:00:00+00:00",
}
RECOVERY_NOW = "2026-11-01T07:30:00+00:00"


class FakeK8sAPI:
    """模拟独立的 K8s API Server：Job 与 slot 索引在控制器重启后仍保留。"""

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.slot_index: dict[str, str] = {}
        self.query_count = 0
        self.create_count_by_slot: dict[str, int] = {}
        self.fault: str | None = None  # 'disconnect' | 'receipt_lost'
        self.fault_armed = False

    def arm(self, mode: str) -> None:
        self.fault = mode
        self.fault_armed = True

    def find_slot_job(self, slot: dict, namespace: str) -> dict | None:
        self.query_count += 1
        name = self.slot_index.get(slot["slot_uid"])
        return self.jobs[name] if name else None

    def create_job(self, slot: dict, namespace: str, manifest: dict | None = None) -> dict:
        uid = slot["slot_uid"]
        self.create_count_by_slot[uid] = self.create_count_by_slot.get(uid, 0) + 1
        if self.fault_armed and self.fault == "disconnect":
            # 请求未落库：不写任何 Job
            self.fault_armed = False
            raise SimulatedDisconnect("fake: disconnect before persist")
        manifest = manifest or build_job_manifest(slot, CANONICAL_CFG)
        name = slot["job_name"]
        self.jobs[name] = manifest
        self.slot_index[uid] = name
        if self.fault_armed and self.fault == "receipt_lost":
            # 已提交落库，但回执丢失
            self.fault_armed = False
            raise ReceiptLostAfterCommit("fake: receipt lost after commit")
        return manifest


@pytest.fixture()
def store(tmp_path: Path):
    db = ControllerStore(tmp_path / "controller.db")
    cfg = dict(CANONICAL_CFG)
    plan = build_plan(cfg["timezone"], cfg["local_time"], cfg["dates"])
    db.save_config(cfg, cfg["initial_clock_utc"])
    db.set_clock(RECOVERY_NOW)
    db.replace_slots(plan)
    yield db
    db.close()


def restart_controller(db: ControllerStore, tmp_path: Path) -> ControllerStore:
    """模拟控制器进程重启：关闭旧连接，用同一 DB 文件新建 store。"""
    db.close()
    return ControllerStore(tmp_path / "controller.db")


def test_dual_moments_created_with_quota_continuation(store: ControllerStore):
    api = FakeK8sAPI()
    plan = store.list_slots()
    assert [s["utc_scheduled"] for s in plan] == [
        "2026-11-01T05:30:00+00:00",
        "2026-11-01T06:30:00+00:00",
    ]

    # 第一轮额度 2：只够第一个时刻的 查询+创建
    r1 = run_round(store, api, quota=2, now=RECOVERY_NOW)
    assert r1["round"]["status"] == "quota_exhausted"
    assert r1["round"]["calls_used"] == 2
    assert [c["kind"] for c in r1["calls"]] == ["query", "create"]
    slots = {s["slot_uid"]: s for s in store.list_slots()}
    first_uid = plan[0]["slot_uid"]
    second_uid = plan[1]["slot_uid"]
    assert slots[first_uid]["status"] == "created"
    assert slots[first_uid]["job_name_actual"] == "inspect-ny-20261101t0530z"
    assert slots[second_uid]["status"] == "scheduled"
    assert set(api.jobs) == {"inspect-ny-20261101t0530z"}

    # 第二轮额度 2：第二个时刻建成
    r2 = run_round(store, api, quota=2, now=RECOVERY_NOW)
    assert r2["round"]["status"] == "completed"
    assert r2["round"]["calls_used"] == 2
    slots = {s["slot_uid"]: s for s in store.list_slots()}
    assert slots[second_uid]["status"] == "created"
    assert slots[second_uid]["job_name_actual"] == "inspect-ny-20261101t0630z"

    # 两个 UTC 时刻各一个 Job，名字不同
    assert len(api.jobs) == 2
    assert api.slot_index[first_uid] != api.slot_index[second_uid]

    # 再跑一轮：全部已建成，0 调用、不重复创建
    r3 = run_round(store, api, quota=5, now=RECOVERY_NOW)
    assert r3["round"]["calls_used"] == 0
    assert r3["round"]["status"] == "completed"
    assert len(api.jobs) == 2
    assert api.create_count_by_slot[first_uid] == 1
    assert api.create_count_by_slot[second_uid] == 1


def test_quota_one_stops_between_query_and_create(store: ControllerStore):
    """额度 1：第一轮只够查询；查空检查点落盘后，下一轮直接续建（不再重复查询）。"""
    api = FakeK8sAPI()
    r1 = run_round(store, api, quota=1, now=RECOVERY_NOW)
    assert r1["round"]["status"] == "quota_exhausted"
    assert r1["round"]["calls_used"] == 1
    assert r1["calls"][0]["kind"] == "query"
    assert r1["calls"][0]["result"] == "ok_empty"
    # 查询花光额度，创建留到下轮；计划点状态仍 scheduled，但跨轮检查点已持久化
    slot = store.list_slots()[0]
    assert slot["status"] == "scheduled"
    assert slot["reconcile_phase"] == PHASE_QUERY_EMPTY_PENDING_CREATE
    assert slot["query_round_id"] == r1["round"]["id"]
    assert api.jobs == {}

    # 下一轮额度仍为 1：复用检查点，只发 1 次创建即建成（旧实现会在这里再次查询并永久卡死）
    r2 = run_round(store, api, quota=1, now=RECOVERY_NOW)
    assert r2["round"]["calls_used"] == 1
    assert [c["kind"] for c in r2["calls"]] == ["create"]
    assert r2["calls"][0]["result"] == "ok"
    assert r2["outcomes"][0]["outcome"] == "created_resumed"
    assert r2["outcomes"][0]["resumed_from_round"] == r1["round"]["id"]
    slot = store.list_slots()[0]
    assert slot["status"] == "created"
    assert slot["created_round_id"] == r2["round"]["id"]
    assert slot["reconcile_phase"] == "none"
    assert len(api.jobs) == 1


def test_quota_one_forever_builds_both_with_restart(
    store: ControllerStore, tmp_path: Path
):
    """本题核心回归：额度一直为 1，4 轮（每轮 1 次调用）建完双 Job；
    第一轮查空检查点后真实关闭/重开 SQLite 模拟控制器重启，仍可接续。"""
    api = FakeK8sAPI()
    plan = store.list_slots()
    first_uid, second_uid = plan[0]["slot_uid"], plan[1]["slot_uid"]

    # R1（额度1）：第一个计划点查询为空 -> 检查点落盘，额度用尽
    r1 = run_round(store, api, quota=1, now=RECOVERY_NOW, note="q1 R1 查询第一点")
    assert r1["round"]["calls_used"] == 1
    assert [(c["kind"], c["result"]) for c in r1["calls"]] == [("query", "ok_empty")]
    assert store.list_slots()[0]["reconcile_phase"] == PHASE_QUERY_EMPTY_PENDING_CREATE

    # 控制器进程重启：关闭旧连接，用同一 SQLite 文件与保留 Job 的 Fake API 重新打开
    store2 = restart_controller(store, tmp_path)
    try:
        persisted = {s["slot_uid"]: s for s in store2.list_slots()}
        assert persisted[first_uid]["status"] == "scheduled"
        assert persisted[first_uid]["reconcile_phase"] == PHASE_QUERY_EMPTY_PENDING_CREATE
        assert persisted[first_uid]["query_round_id"] == r1["round"]["id"]
        assert len(store2.list_rounds()) == 1

        # R2（额度1）：重启后凭检查点直接创建第一个 Job，建成轮次 = R2
        r2 = run_round(store2, api, quota=1, now=RECOVERY_NOW, note="q1 R2 续建第一点")
        assert r2["round"]["status"] == "quota_exhausted"  # 第二个点尚未开始
        assert [(c["kind"], c["result"]) for c in r2["calls"]] == [("create", "ok")]
        s1 = {s["slot_uid"]: s for s in store2.list_slots()}[first_uid]
        assert s1["status"] == "created"
        assert s1["job_name_actual"] == "inspect-ny-20261101t0530z"
        assert s1["created_round_id"] == r2["round"]["id"]
        assert s1["reconcile_phase"] == "none"

        # R3（额度1）：第二个计划点查询为空 -> 检查点
        r3 = run_round(store2, api, quota=1, now=RECOVERY_NOW, note="q1 R3 查询第二点")
        assert [(c["kind"], c["result"]) for c in r3["calls"]] == [("query", "ok_empty")]
        s2_row = {s["slot_uid"]: s for s in store2.list_slots()}[second_uid]
        assert s2_row["status"] == "scheduled"
        assert s2_row["reconcile_phase"] == PHASE_QUERY_EMPTY_PENDING_CREATE

        # R4（额度1）：续建第二个 Job，本轮无等待动作 -> completed
        r4 = run_round(store2, api, quota=1, now=RECOVERY_NOW, note="q1 R4 续建第二点")
        assert r4["round"]["status"] == "completed"
        assert r4["round"]["calls_used"] == 1
        assert [(c["kind"], c["result"]) for c in r4["calls"]] == [("create", "ok")]
        final = {s["slot_uid"]: s for s in store2.list_slots()}
        assert final[second_uid]["status"] == "created"
        assert final[second_uid]["job_name_actual"] == "inspect-ny-20261101t0630z"
        assert final[second_uid]["created_round_id"] == r4["round"]["id"]

        # 两个 UTC 时刻各一个 Job；每个计划点全程恰有 1 次查询 + 1 次创建
        assert len(api.jobs) == 2
        assert api.create_count_by_slot[first_uid] == 1
        assert api.create_count_by_slot[second_uid] == 1
        all_calls = store2.list_calls(limit=100)
        assert [(c["round_id"], c["kind"]) for c in all_calls] == [
            (r1["round"]["id"], "query"),
            (r2["round"]["id"], "create"),
            (r3["round"]["id"], "query"),
            (r4["round"]["id"], "create"),
        ]
        assert all(c["charged"] == 1 and c["seq"] == 1 for c in all_calls)
        # 台账能按计划点查到每次调用与建成轮次
        u1_calls = [c for c in all_calls if c["slot_uid"] == first_uid]
        assert [c["kind"] for c in u1_calls] == ["query", "create"]

        # 全部建成后再跑额度 1：0 调用、不重复创建
        r5 = run_round(store2, api, quota=1, now=RECOVERY_NOW)
        assert r5["round"]["calls_used"] == 0
        assert len(api.jobs) == 2
    finally:
        store2.close()


def test_pending_empty_query_expires_when_deadline_passes(store: ControllerStore):
    """上一轮查空留下检查点后，下轮开始时虚拟时钟已过截止：只过期、不创建。"""
    api = FakeK8sAPI()
    r1 = run_round(store, api, quota=1, now=RECOVERY_NOW)  # 07:30，第一点查空
    assert r1["round"]["calls_used"] == 1
    assert store.list_slots()[0]["reconcile_phase"] == PHASE_QUERY_EMPTY_PENDING_CREATE

    past_deadline = "2026-11-01T12:01:00+00:00"  # 晚于 12:00 补跑截止
    r2 = run_round(store, api, quota=1, now=past_deadline)
    # 过期清扫是本地决策：本轮 0 次 API 调用，检查点不得触发创建
    assert r2["round"]["calls_used"] == 0
    slots = store.list_slots()
    assert all(s["status"] == "skipped_expired" for s in slots)
    assert all(s["reconcile_phase"] == "none" for s in slots)
    assert any("超过补跑截止" in (s["last_error"] or "") for s in slots)
    assert [c for c in store.list_calls() if c["kind"] == "create"] == []
    assert api.jobs == {}


def test_quota_one_receipt_lost_verifies_before_create(store: ControllerStore):
    """额度 1 下创建已发出但丢回执：置 uncertain；下轮先查询核实命中，绝不重复创建。"""
    api = FakeK8sAPI()
    api.arm("receipt_lost")
    first_uid = store.list_slots()[0]["slot_uid"]

    r1 = run_round(store, api, quota=1, now=RECOVERY_NOW)  # 查询第一点空 -> 检查点
    assert [c["kind"] for c in r1["calls"]] == ["query"]

    r2 = run_round(store, api, quota=1, now=RECOVERY_NOW)  # 续建：POST 落库但回执丢失
    assert [(c["kind"], c["result"], c["http_status"]) for c in r2["calls"]] == [
        ("create", "error_receipt_lost_after_commit", 201)
    ]
    slot = store.list_slots()[0]
    assert slot["status"] == "uncertain"
    assert slot["reconcile_phase"] == "none"  # uncertain 走查询核实，不沿用空检查点
    assert api.create_count_by_slot[first_uid] == 1
    assert "inspect-ny-20261101t0530z" in api.jobs

    r3 = run_round(store, api, quota=1, now=RECOVERY_NOW)  # 先核实结果
    assert [(c["kind"], c["result"]) for c in r3["calls"]] == [("query", "ok_found")]
    slot = store.list_slots()[0]
    assert slot["status"] == "created"
    assert slot["last_result"] == "reconciled_by_query"
    # 同一计划点全程只有 1 次创建调用（丢回执那次），没有补 POST
    assert api.create_count_by_slot[first_uid] == 1
    assert len(api.jobs) == 1


def test_disconnect_before_persist_then_restart_catchup(store: ControllerStore, tmp_path: Path):
    api = FakeK8sAPI()
    api.arm("disconnect")

    # 额度 4：第一个时刻 查询成功 -> 创建时断开（未落库）；第二个时刻正常建成
    r1 = run_round(store, api, quota=4, now=RECOVERY_NOW)
    assert r1["round"]["status"] == "completed"
    calls = store.list_calls(r1["round"]["id"])
    failed_create = [c for c in calls if c["result"] == "error_disconnect_before_persist"]
    assert len(failed_create) == 1
    assert failed_create[0]["request_sent"] == 0

    slots = {s["slot_uid"]: s for s in store.list_slots()}
    first_uid = store.list_slots()[0]["slot_uid"]
    second_uid = store.list_slots()[1]["slot_uid"]
    assert slots[first_uid]["status"] == "failed"
    assert slots[second_uid]["status"] == "created"
    # 断开发生在落库前：API 里只有第二个 Job
    assert set(api.jobs) == {"inspect-ny-20261101t0630z"}
    assert api.create_count_by_slot[first_uid] == 1

    # 模拟控制器重启：状态从 SQLite 恢复，API Server 原样保留
    store2 = restart_controller(store, tmp_path)
    try:
        persisted = {s["slot_uid"]: s for s in store2.list_slots()}
        assert persisted[first_uid]["status"] == "failed"
        assert persisted[second_uid]["status"] == "created"
        assert len(store2.list_rounds()) == 1

        # 重启后下一轮：查询发现第一个时刻仍无 Job -> 创建成功（补跑）
        r2 = run_round(store2, api, quota=2, now=RECOVERY_NOW)
        assert r2["round"]["calls_used"] == 2
        kinds = [(c["kind"], c["result"]) for c in r2["calls"]]
        assert kinds[0] == ("query", "ok_empty")
        assert kinds[1] == ("create", "ok")

        final = {s["slot_uid"]: s for s in store2.list_slots()}
        assert final[first_uid]["status"] == "created"
        assert final[first_uid]["job_name_actual"] == "inspect-ny-20261101t0530z"
        # 每个时刻最多一个 Job：第一个时刻总共只创建成功一次
        assert len(api.jobs) == 2
        assert api.create_count_by_slot[first_uid] == 2  # 第一次失败尝试 + 补跑成功
        assert api.slot_index[first_uid] == "inspect-ny-20261101t0530z"

        # 再来一轮不重复
        r3 = run_round(store2, api, quota=5, now=RECOVERY_NOW)
        assert r3["round"]["calls_used"] == 0
        assert len(api.jobs) == 2
    finally:
        store2.close()


def test_receipt_lost_after_commit_then_restart_reconciles(store: ControllerStore, tmp_path: Path):
    api = FakeK8sAPI()
    api.arm("receipt_lost")

    # 第一轮：第一个时刻 POST 真实落库但回执丢失 -> uncertain；第二个正常
    r1 = run_round(store, api, quota=4, now=RECOVERY_NOW)
    lost = [c for c in store.list_calls(r1["round"]["id"])
            if c["result"] == "error_receipt_lost_after_commit"]
    assert len(lost) == 1
    assert lost[0]["http_status"] == 201  # 服务端确实建成

    first_uid = store.list_slots()[0]["slot_uid"]
    second_uid = store.list_slots()[1]["slot_uid"]
    slots = {s["slot_uid"]: s for s in store.list_slots()}
    assert slots[first_uid]["status"] == "uncertain"
    assert slots[second_uid]["status"] == "created"
    # 关键：丢回执时 Job 已经在 API Server 中
    assert "inspect-ny-20261101t0530z" in api.jobs
    assert len(api.jobs) == 2

    # 重启控制器
    store2 = restart_controller(store, tmp_path)
    try:
        # 恢复轮次：uncertain 的第一个时刻先查询 -> 找到已建成 Job -> 对账，不再创建
        r2 = run_round(store2, api, quota=3, now=RECOVERY_NOW)
        assert r2["round"]["calls_used"] == 1
        assert r2["calls"][0]["kind"] == "query"
        assert r2["calls"][0]["result"] == "ok_found"
        slot = {s["slot_uid"]: s for s in store2.list_slots()}[first_uid]
        assert slot["status"] == "created"
        assert slot["last_result"] == "reconciled_by_query"

        # 没有重复 POST：第一个时刻只发生过 1 次 create 调用（丢回执那次）
        assert api.create_count_by_slot[first_uid] == 1
        assert len(api.jobs) == 2
        assert {j["metadata"]["name"] for j in api.jobs.values()} == {
            "inspect-ny-20261101t0530z",
            "inspect-ny-20261101t0630z",
        }
    finally:
        store2.close()


def test_expired_uncreated_slots_are_skipped(store: ControllerStore):
    cfg = dict(CANONICAL_CFG)
    cfg["catchup_deadline_utc"] = "2026-11-01T06:00:00+00:00"
    store.save_config(cfg, cfg["initial_clock_utc"])
    store.set_clock(RECOVERY_NOW)  # 07:30 已过 06:00 截止

    api = FakeK8sAPI()
    r = run_round(store, api, quota=10, now=RECOVERY_NOW)
    assert r["round"]["calls_used"] == 0  # 过期清扫是本地决策，不扣 API 额度
    for s in store.list_slots():
        assert s["status"] == "skipped_expired"
        assert "超过补跑截止" in (s["last_error"] or "")
    assert api.jobs == {}


def test_partial_expiry_by_staged_clock(store: ControllerStore):
    """截止 06:15、06:20 恢复：05:30 的第一次 01:30 过期；06:30 的第二次尚未到点。"""
    cfg = dict(CANONICAL_CFG)
    cfg["outage_end_utc"] = "2026-11-01T06:20:00+00:00"
    cfg["catchup_deadline_utc"] = "2026-11-01T06:15:00+00:00"
    store.save_config(cfg, cfg["initial_clock_utc"])
    store.set_clock("2026-11-01T06:20:00+00:00")

    api = FakeK8sAPI()
    r1 = run_round(store, api, quota=5, now="2026-11-01T06:20:00+00:00")
    slots = store.list_slots()
    assert slots[0]["utc_scheduled"] == "2026-11-01T05:30:00+00:00"
    assert slots[0]["status"] == "skipped_expired"
    assert slots[1]["utc_scheduled"] == "2026-11-01T06:30:00+00:00"
    assert slots[1]["status"] == "scheduled"  # 还没到点，本轮不处理
    assert r1["round"]["calls_used"] == 0

    # 时钟推进到 07:30 后，第二个时刻到点但已过全局截止 -> 也跳过
    r2 = run_round(store, api, quota=5, now=RECOVERY_NOW)
    assert store.list_slots()[1]["status"] == "skipped_expired"
    assert api.jobs == {}
