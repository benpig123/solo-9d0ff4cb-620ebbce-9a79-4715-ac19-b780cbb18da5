"""HashKV 跨成员核对测试。

覆盖：
- 真实 HTTP 回包样例（sim/hashkv_sim.py，进程内随机端口）下的 happy path、
  追平收敛、压缩错开收敛、摘要分歧、身份门禁失败、到期列出最后错误；
- 核对中确认移除所选成员 -> 轮次作废，以及在途迟到回包不得改判（脚本化客户端）；
- 所查修订被压缩 -> 重新探测/改选 -> 最终可比（确定性脚本客户端）；
- 启动参数校验、手动停止、预设地址生成、会话视图集成。
"""

from __future__ import annotations

import copy
import json
import socket
import threading
import time

import pytest

from app import server as server_mod
from app.hashcheck import (
    HashRoundManager,
    choose_candidate,
    resolve_start,
)
from app.hashkv import HashKVError
from app.planner import example_configs
from app.server import create_app
from sim.hashkv_sim import MEMBER_IDS, create_server


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

@pytest.fixture()
def sim_server():
    httpd, sim = create_server("127.0.0.1", 0, scenario="aligned", auto=False)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield {"base": base, "sim": sim, "httpd": httpd}
    finally:
        httpd.shutdown()
        httpd.server_close()
        sim.close()
        thread.join(timeout=2)


@pytest.fixture()
def harness(sim_server, monkeypatch):
    monkeypatch.setenv("HASHKV_SIM_BASE", sim_server["base"])
    app = create_app()
    app.config["TESTING"] = True
    manager = HashRoundManager()
    manager.set_log_hook(lambda sid, entry: server_mod._hash_log_hook(sid, entry))
    monkeypatch.setattr(server_mod, "HASH_MANAGER", manager)
    with app.test_client() as client:
        yield {"client": client, "mgr": manager, "sim": sim_server["sim"],
               "sim_base": sim_server["base"]}


def post_json(client, path, payload):
    return client.post(path, data=json.dumps(payload), content_type="application/json")


def create_standard(h):
    cfg = copy.deepcopy(example_configs()["standard"])
    r = post_json(h["client"], "/api/sessions", cfg)
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["session"]


def sample_selections(mids=("old-a1", "old-b1", "old-c1")):
    return [{"machine_id": m, "endpoint_id": "sample"} for m in mids]


def start_round(h, sid, mids=("old-a1", "old-b1", "old-c1"), *,
                 min_revision=100, deadline=6, tick_ms=60, extra=None):
    payload = {
        "selections": sample_selections(mids),
        "min_revision": min_revision,
        "deadline_seconds": deadline,
        "tick_ms": tick_ms,
    }
    if extra:
        payload.update(extra)
    r = post_json(h["client"], f"/api/sessions/{sid}/hash-checks", payload)
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()["round"]


def get_round(h, rid):
    r = h["client"].get(f"/api/hash-checks/{rid}")
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()["round"]


def wait_terminal(h, rid, timeout=10):
    deadline = time.time() + timeout
    rd = None
    while time.time() < deadline:
        rd = get_round(h, rid)
        if rd["status"] != "running":
            return rd
        time.sleep(0.03)
    raise AssertionError(f"轮次 {rid} 未到期：{json.dumps(rd, ensure_ascii=False)[:1200]}")


def wait_until(h, rid, predicate, timeout=8):
    deadline = time.time() + timeout
    rd = None
    while time.time() < deadline:
        rd = get_round(h, rid)
        if predicate(rd):
            return rd
        time.sleep(0.03)
    raise AssertionError(f"等待条件未满足；最后轮次：{json.dumps(rd, ensure_ascii=False)[:1200]}")


def drive_active_confirms(h, sid, n):
    """按顺序确认当前活动步骤成功 n 次，返回最后一次响应的会话视图。"""
    s = None
    for _ in range(n):
        r = h["client"].get(f"/api/sessions/{sid}")
        s = r.get_json()["session"]
        active_id = s["steps"][0]["id"]
        rr = post_json(h["client"], f"/api/sessions/{sid}/confirm",
                       {"step_id": active_id, "outcome": "success", "detail": "hash 测试推进"})
        assert rr.status_code == 200, rr.get_data(as_text=True)
        s = rr.get_json()["session"]
    return s


# ---------------------------------------------------------------------------
# 预设地址 / 会话视图
# ---------------------------------------------------------------------------

def test_session_view_exposes_hash_presets(harness):
    s = create_standard(harness)
    presets = s["hash_presets"]["old-a1"]
    assert presets[0]["id"] == "sample"
    assert presets[0]["url"] == f"{harness['sim_base']}/m/old-a1"
    configured = [p for p in presets if p["id"] == "configured"]
    assert len(configured) == 1
    assert configured[0]["url"] == "http://10.10.1.11:2379"
    # 无地址的机器只有样例预设
    cfg = copy.deepcopy(example_configs()["standard"])
    for m in cfg["machines"]:
        m["address"] = ""
    r = post_json(harness["client"], "/api/sessions", cfg)
    s2 = r.get_json()["session"]
    assert [p["id"] for p in s2["hash_presets"]["old-a1"]] == ["sample"]
    assert s["hash_rounds"] == []


# ---------------------------------------------------------------------------
# Happy path：aligned 立即一致
# ---------------------------------------------------------------------------

def test_aligned_round_matches_consistent(harness):
    s = create_standard(harness)
    rd = start_round(harness, s["id"])
    assert rd["status"] == "running"
    rd = wait_terminal(harness, rd["id"])

    assert rd["status"] == "matched", rd.get("wait_message")
    result = rd["result"]
    assert result["conclusion"] == "consistent"
    assert result["hashes_equal"] is True
    assert result["revision"] == 120          # 所有成员头修订一致，取最慢公共头
    assert result["compact_revision"] == 40
    assert result["cluster_id"] == "4995691847394872625"
    assert all(ch["ok"] is True for ch in rd["checks"].values())
    assert [d["machine_id"] for d in result["digests"]] == ["old-a1", "old-b1", "old-c1"]
    assert {d["member_id"] for d in result["digests"]} == {"101", "102", "103"}
    assert all(d["hash"] == result["digests"][0]["hash"] for d in result["digests"])
    # 端点表保留最后回报
    assert all(ep["status"] == "ok" and ep["last"]["revision"] == 120 for ep in rd["endpoints"])
    # 会话视图带历史轮次
    s2 = harness["client"].get(f"/api/sessions/{s['id']}").get_json()["session"]
    assert any(r["id"] == rd["id"] and r["status"] == "matched" for r in s2["hash_rounds"])


# ---------------------------------------------------------------------------
# 自测场景 1：成员落后 -> 追平后找到共同修订
# ---------------------------------------------------------------------------

def test_catchup_lag_then_converges(harness):
    harness["sim"].control({"action": "reset", "scenario": "catchup_lag"})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], min_revision=100, deadline=8)

    seen = wait_until(
        harness, rd["id"],
        lambda r: r["tick"] >= 2 and any(
            ep["machine_id"] == "old-b1" and ep["last"] and ep["last"]["revision"] == 80
            for ep in r["endpoints"]
        ),
    )
    assert seen["wait_reason"] == "member_behind_floor"
    assert "80" in seen["wait_message"] and "100" in seen["wait_message"]

    # 值班员/样例驱动落后成员追平
    harness["sim"].control({"action": "catch_up", "member": "old-b1"})
    rd = wait_terminal(harness, rd["id"], timeout=8)

    assert rd["status"] == "matched", rd.get("wait_message")
    assert rd["result"]["conclusion"] == "consistent"
    assert rd["result"]["revision"] == 120
    assert all(ch["ok"] for ch in rd["checks"].values())
    # old-b1 的历史轨迹里留下过修订 80 的探测记录
    b1 = next(ep for ep in rd["endpoints"] if ep["machine_id"] == "old-b1")
    assert any(h["phase"] == "probe" and h.get("revision") == 80 for h in b1["history"])


def test_low_floor_can_use_older_common_revision_while_member_lagging(harness):
    """下限低于最慢头修订时，第一轮即可在旧公共修订 R=80 上比较（不必等追平）。"""
    harness["sim"].control({"action": "reset", "scenario": "catchup_lag"})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], min_revision=50, deadline=5)
    rd = wait_terminal(harness, rd["id"])
    assert rd["status"] == "matched", rd.get("wait_message")
    assert rd["result"]["revision"] == 80
    assert rd["result"]["conclusion"] == "consistent"


# ---------------------------------------------------------------------------
# 自测场景 2：压缩进度错开 -> 对齐后可比
# ---------------------------------------------------------------------------

def test_compact_stagger_then_converge(harness):
    harness["sim"].control({"action": "reset", "scenario": "compact_stagger"})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], deadline=8)

    seen = wait_until(harness, rd["id"], lambda r: r["wait_reason"] == "compact_staggered")
    assert seen["checks"]["compact_equal"]["ok"] is False
    assert seen["candidate_revision"] == 120
    detail = seen["checks"]["compact_equal"]["detail"]
    assert "100" in detail and "90" in detail and "95" in detail

    harness["sim"].control({"action": "compact_converge"})
    rd = wait_terminal(harness, rd["id"], timeout=8)
    assert rd["status"] == "matched", rd.get("wait_message")
    assert rd["result"]["compact_revision"] == 100
    assert rd["result"]["revision"] == 120
    assert all(ch["ok"] is True for ch in rd["checks"].values())


# ---------------------------------------------------------------------------
# 摘要分歧结论
# ---------------------------------------------------------------------------

def test_divergent_hashes_produce_divergent_conclusion(harness):
    harness["sim"].control({"action": "reset", "scenario": "divergent"})
    s = create_standard(harness)
    rd = wait_terminal(harness, start_round(harness, s["id"], deadline=5)["id"])
    assert rd["status"] == "matched"
    assert rd["result"]["conclusion"] == "divergent"
    assert rd["result"]["hashes_equal"] is False
    hashes = {d["machine_id"]: d["hash"] for d in rd["result"]["digests"]}
    assert hashes["old-a1"] == hashes["old-c1"]
    assert hashes["old-b1"] != hashes["old-a1"]
    assert "分歧" in rd["result"]["conclusion_text"]


# ---------------------------------------------------------------------------
# 身份门禁失败 -> 到期列出错误/最后修订
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("scenario,bad_gate", [
    ("cluster_mismatch", "same_cluster"),
    ("member_dup", "distinct_members"),
])
def test_identity_gate_failure_expires(harness, scenario, bad_gate):
    harness["sim"].control({"action": "reset", "scenario": scenario})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], deadline=1, tick_ms=50)
    rd = wait_terminal(harness, rd["id"], timeout=6)
    assert rd["status"] == "expired"
    assert rd["checks"][bad_gate]["ok"] is False
    assert rd["last_reports"], "到期应列出各端点最后回报"


def test_unreachable_endpoint_expires_with_errors(harness, monkeypatch):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()
    monkeypatch.setenv("HASHKV_SIM_BASE", f"http://127.0.0.1:{closed_port}")
    s = create_standard(harness)
    rd = start_round(harness, s["id"], deadline=1, tick_ms=50)
    rd = wait_terminal(harness, rd["id"], timeout=6)
    assert rd["status"] == "expired"
    assert len(rd["last_reports"]) == 3
    assert all(it["kind"] == "error" and it["code"] == "ENDPOINT_UNREACHABLE"
               for it in rd["last_reports"])
    assert all(ep["status"] == "error" and ep["last_error"]["code"] == "ENDPOINT_UNREACHABLE"
               for ep in rd["endpoints"])


def test_sim_503_error_recorded_and_round_expires(harness):
    harness["sim"].control({"action": "fault", "mode": "http503", "member": "old-b1"})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], deadline=1, tick_ms=50)
    rd = wait_terminal(harness, rd["id"], timeout=6)
    assert rd["status"] == "expired"
    b1 = next(ep for ep in rd["endpoints"] if ep["machine_id"] == "old-b1")
    assert b1["last_error"]["code"] == "SIM_FAULT"


# ---------------------------------------------------------------------------
# 自测场景 3：核对中确认移除所选成员 -> 作废；迟到回包不改判
# ---------------------------------------------------------------------------

def test_removal_during_round_voids_round(harness):
    harness["sim"].control({"action": "reset", "scenario": "compact_stagger"})
    s = create_standard(harness)
    sid = s["id"]
    # 推进 A 单元前三步：add_learner / wait_catchup / promote，活动步变为 remove_old(old-a1)
    s = drive_active_confirms(harness, sid, 3)
    assert s["steps"][0]["kind"] == "remove_old"
    assert s["steps"][0]["old_id"] == "old-a1"
    remove_step_id = s["steps"][0]["id"]

    rd = start_round(harness, sid, deadline=30, tick_ms=60)
    wait_until(harness, rd["id"], lambda r: r["status"] == "running" and r["tick"] >= 1)

    r = post_json(harness["client"], f"/api/sessions/{sid}/confirm",
                  {"step_id": remove_step_id, "outcome": "success", "detail": "确认下架 A1"})
    assert r.status_code == 200, r.get_data(as_text=True)

    rd = wait_until(harness, rd["id"], lambda r: r["status"] == "voided", timeout=5)
    assert rd["void"]["machine_id"] == "old-a1"
    assert rd["void"]["step_id"] == remove_step_id
    assert rd["result"] is None
    assert "作废" in rd["wait_message"]

    # 再等若干轮询周期，状态不得被迟到回包改写
    time.sleep(0.4)
    rd2 = get_round(harness, rd["id"])
    assert rd2["status"] == "voided"
    assert rd2["result"] is None

    # 会话状态确实应用了移除
    s2 = harness["client"].get(f"/api/sessions/{sid}").get_json()["session"]
    a1 = next(m for m in s2["machines"] if m["id"] == "old-a1")
    assert a1["runtime"]["role"] == "removed"
    ra = next(r for r in s2["occupancy"] if r["rack_id"] == "ra")
    assert ra["used"] == 1  # 旧 A1 释放，只剩已提升的新 A2


def test_late_inflight_response_after_void_cannot_change_verdict(harness):
    s = create_standard(harness)
    sid = s["id"]
    s = drive_active_confirms(harness, sid, 3)
    remove_step_id = s["steps"][0]["id"]
    assert s["steps"][0]["old_id"] == "old-a1"

    entered = threading.Event()
    release = threading.Event()
    ids = {"old-a1": "101", "old-b1": "102", "old-c1": "103"}

    def blocking_client(url, revision, timeout=2.0):
        mid = url.split("/m/")[1].split("/")[0]
        if revision == 0:
            return {"cluster_id": "4995691847394872625", "member_id": ids[mid],
                    "revision": 120, "raft_term": 7, "hash": 111,
                    "compact_revision": 40}
        entered.set()  # 候选查询已在途并阻塞
        assert release.wait(3), "测试放行事件超时"
        return {"cluster_id": "4995691847394872625", "member_id": ids[mid],
                "revision": 120, "raft_term": 7, "hash": 222,
                "compact_revision": 40}

    harness["mgr"]._client = blocking_client
    rd = start_round(harness, sid, deadline=20, tick_ms=50)
    assert entered.wait(3), "候选回包未在预期时间发出"

    # 在回包仍在途时确认移除 -> 轮次同步作废
    r = post_json(harness["client"], f"/api/sessions/{sid}/confirm",
                  {"step_id": remove_step_id, "outcome": "success"})
    assert r.status_code == 200, r.get_data(as_text=True)
    rd_now = get_round(harness, rd["id"])
    assert rd_now["status"] == "voided"
    assert rd_now["result"] is None

    # 放行迟到回包，等待后台线程收尾
    release.set()
    time.sleep(0.5)
    rd_after = get_round(harness, rd["id"])
    assert rd_after["status"] == "voided"
    assert rd_after["result"] is None
    assert rd_after["void"]["machine_id"] == "old-a1"


# ---------------------------------------------------------------------------
# 所查修订被压缩 -> 重新探测/改选 -> 恢复可比（确定性脚本客户端）
# ---------------------------------------------------------------------------

class ScriptedCompactClient:
    """按测试节拍返回探测/候选回包，模拟一次 COMPACTED 后压缩对齐。"""

    def __init__(self):
        self.candidate_batch = 0
        self.compacted_raised = False
        self.calls = []
        self.batch_compacts = [
            {"old-a1": 115, "old-b1": 40, "old-c1": 40},   # 第二批：压缩错开
            {"old-a1": 115, "old-b1": 115, "old-c1": 115},  # 第三批：对齐
        ]

    def __call__(self, url, revision, timeout=2.0):
        mid = url.split("/m/")[1].split("/")[0]
        self.calls.append((mid, revision))
        ids = MEMBER_IDS
        if revision == 0:
            return {"cluster_id": str(4995691847394872625), "member_id": str(ids[mid]),
                    "revision": 120, "raft_term": 7, "hash": 0xAAAA0001,
                    "compact_revision": 40}
        # 第一轮候选（R=120）：old-a1 刚被压缩到 115，查询 120 与压缩点竞速失败一次
        if not self.compacted_raised and mid == "old-a1":
            self.compacted_raised = True
            raise HashKVError("HASH_COMPACTED",
                              "etcdserver: mvcc: required revision has been compacted",
                              http_status=409, compact_revision=115)
        comp = self.batch_compacts[min(self.candidate_batch, len(self.batch_compacts) - 1)][mid]
        return {"cluster_id": str(4995691847394872625), "member_id": str(ids[mid]),
                "revision": revision, "raft_term": 7, "hash": 0xBBBB0001,
                "compact_revision": comp}


def test_compacted_error_then_reselect_and_match(harness):
    s = create_standard(harness)
    sess = server_mod.STORE[s["id"]]
    scripted = ScriptedCompactClient()
    mgr = HashRoundManager(client=scripted)

    body = {
        "selections": sample_selections(),
        "min_revision": 100,
        "deadline_seconds": 30,
        "tick_ms": 60,
    }
    spec = resolve_start(sess, body)
    r = mgr._build_round(spec)
    mgr._rounds[r["id"]] = r

    # 第 1 tick：候选 R=120，old-a1 回 COMPACTED
    mgr._tick(r, 1)
    assert r["status"] == "running"
    assert r["wait_reason"] == "endpoint_error"
    a1 = r["endpoints"]["old-a1"]
    assert a1["last_error"]["code"] == "HASH_COMPACTED"
    assert any(h.get("error_code") == "HASH_COMPACTED" for h in a1["history"])

    # 第 2 tick：候选全部成功，但压缩修订 115/40/40 错开
    scripted.candidate_batch = 0
    mgr._tick(r, 2)
    assert r["wait_reason"] == "compact_staggered"
    assert r["checks"]["compact_equal"]["ok"] is False

    # 第 3 tick：压缩对齐到 115，五项门禁全过 -> matched（R 仍为公共头 120）
    scripted.candidate_batch = 1
    mgr._tick(r, 3)
    assert r["status"] == "matched", r["wait_message"]
    assert r["result"]["conclusion"] == "consistent"
    assert r["result"]["revision"] == 120
    assert r["result"]["compact_revision"] == 115
    assert all(ch["ok"] is True for ch in r["checks"].values())


def test_choose_candidate_unit_cases():
    ok = lambda rev, comp: {"revision": rev, "compact_revision": comp}
    # 正常：所有头一致、压缩均低于头 -> 取最新公共头
    plan = choose_candidate({"a": ok(120, 40), "b": ok(120, 40)}, 100)
    assert plan["candidate"] == 120 and plan["reason"] == "ready"
    # 落后于下限
    plan = choose_candidate({"a": ok(120, 20), "b": ok(80, 20)}, 100)
    assert plan["candidate"] is None and plan["reason"] == "member_behind_floor"
    # 压缩错开但最大压缩仍低于最慢头（compact_stagger 场景）-> 仍查公共头 120，
    # 压缩一致性交由门禁处理并继续等待
    plan = choose_candidate({"a": ok(120, 100), "b": ok(120, 90), "c": ok(120, 95)}, 100)
    assert plan["candidate"] == 120 and plan["reason"] == "ready"
    # 压缩已推进到最慢头之上 -> 公共区间为空
    plan = choose_candidate({"a": ok(120, 115), "b": ok(100, 95)}, 100)
    assert plan["candidate"] is None and plan["reason"] == "no_common_revision"
    # 端点错误
    plan = choose_candidate({"a": HashKVError("ENDPOINT_UNREACHABLE", "x"),
                              "b": ok(120, 40)}, 100)
    assert plan["candidate"] is None and plan["reason"] == "endpoint_error"


# ---------------------------------------------------------------------------
# 取消与参数校验
# ---------------------------------------------------------------------------

def test_cancel_running_round(harness):
    harness["sim"].control({"action": "reset", "scenario": "compact_stagger"})
    s = create_standard(harness)
    rd = start_round(harness, s["id"], deadline=10)
    wait_until(harness, rd["id"], lambda r: r["tick"] >= 1)
    r = harness["client"].post(f"/api/hash-checks/{rd['id']}/cancel")
    assert r.status_code == 200
    assert r.get_json()["round"]["status"] == "cancelled"
    assert get_round(harness, rd["id"])["status"] == "cancelled"
    assert harness["client"].get("/api/hash-checks/hash-does-not-exist").status_code == 404


def test_start_validation_errors(harness):
    s = create_standard(harness)
    sid = s["id"]

    def start(payload):
        return post_json(harness["client"], f"/api/sessions/{sid}/hash-checks", payload)

    two = sample_selections()[:2]
    r = start({"selections": sample_selections()[:1], "min_revision": 1,
                "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "HASH_SELECTION_COUNT"

    four = [{"machine_id": m, "endpoint_id": "sample"}
            for m in ("old-a1", "old-b1", "old-c1", "new-a2")]
    r = start({"selections": four, "min_revision": 1, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "HASH_SELECTION_COUNT"

    dup = [{"machine_id": "old-a1", "endpoint_id": "sample"},
           {"machine_id": "old-a1", "endpoint_id": "sample"}]
    r = start({"selections": dup, "min_revision": 1, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "DUPLICATE_SELECTION"

    ghost = [{"machine_id": "ghost", "endpoint_id": "sample"},
             {"machine_id": "old-b1", "endpoint_id": "sample"}]
    r = start({"selections": ghost, "min_revision": 1, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "MACHINE_NOT_FOUND"

    # new-a2 初始 role=none、未加入
    not_joined = [{"machine_id": "new-a2", "endpoint_id": "sample"},
                  {"machine_id": "old-b1", "endpoint_id": "sample"}]
    r = start({"selections": not_joined, "min_revision": 1, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "MEMBER_NOT_JOINED"

    r = start({"selections": two, "min_revision": -3, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "INVALID_MIN_REVISION"

    r = start({"selections": two, "min_revision": "abc", "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "INVALID_MIN_REVISION"

    r = start({"selections": two, "min_revision": 1, "deadline_seconds": 0})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "INVALID_DEADLINE"

    r = start({"selections": two, "min_revision": 1, "deadline_seconds": 601})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "INVALID_DEADLINE"

    bad_preset = [{"machine_id": "old-a1", "endpoint_id": "bogus"},
                  {"machine_id": "old-b1", "endpoint_id": "sample"}]
    r = start({"selections": bad_preset, "min_revision": 1, "deadline_seconds": 5})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "ENDPOINT_PRESET_NOT_FOUND"

    r = post_json(harness["client"], "/api/sessions/no-such-session/hash-checks",
                  {"selections": two})
    assert r.status_code == 404 and r.get_json()["error"]["code"] == "SESSION_NOT_FOUND"


def test_custom_endpoint_url_accepted(harness):
    s = create_standard(harness)
    sid = s["id"]
    # 显式 URL（冒烟/自测脚本使用），两台都指向样例中不同成员路由
    payload = {
        "selections": [
            {"machine_id": "old-a1", "endpoint_url": f"{harness['sim_base']}/m/old-a1"},
            {"machine_id": "old-b1", "endpoint_url": f"{harness['sim_base']}/m/old-b1"},
        ],
        "min_revision": 100, "deadline_seconds": 5, "tick_ms": 60,
    }
    r = post_json(harness["client"], f"/api/sessions/{sid}/hash-checks", payload)
    assert r.status_code == 201, r.get_data(as_text=True)
    rd = wait_terminal(harness, r.get_json()["round"]["id"])
    assert rd["status"] == "matched"
    assert rd["result"]["conclusion"] == "consistent"

    bad = post_json(harness["client"], f"/api/sessions/{sid}/hash-checks", {
        "selections": [
            {"machine_id": "old-a1", "endpoint_url": "ftp://x"},
            {"machine_id": "old-b1", "endpoint_id": "sample"},
        ],
        "min_revision": 1, "deadline_seconds": 5,
    })
    assert bad.status_code == 400 and bad.get_json()["error"]["code"] == "BAD_ENDPOINT_URL"
