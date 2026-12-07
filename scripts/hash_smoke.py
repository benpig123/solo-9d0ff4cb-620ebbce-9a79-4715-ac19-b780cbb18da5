#!/usr/bin/env python3
"""HashKV 核对端到端 HTTP 冒烟（仅标准库）。

对运行中的「换机工作台」与「HashKV 本地回包样例」执行题目要求的三项自测：

  1. 追平：catchup_lag 场景中 old-b1 头修订停在 80（低于下限 100），
     轮次持续等待；调用样例控制让其追平后，找到 R=120 的公共修订且摘要一致。
  2. 压缩错开：compact_stagger 场景压缩修订 100/90/95 不一致，轮次等待；
     压缩对齐到 100 后命中，结果 compact_revision=100、五项门禁全过。
  3. 核对中移除：compact_stagger 下发起长时限轮次，把 A 单元推进到 remove_old
     并确认移除 old-a1；轮次立即 voided，等待 1.2s 后状态不变、无结果
     （迟到回包不改判）。

另含：分歧结论、不可达端点到期列错、页面/样例控制台可达。

用法：python3 scripts/hash_smoke.py [APP_BASE] [SIM_BASE]
默认 http://127.0.0.1:18000 与 http://127.0.0.1:12379（与 selftest_hash.sh 一致）。
"""

import json
import socket
import sys
import time
import urllib.error
import urllib.request

APP_BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18000"
SIM_BASE = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:12379"
FAILURES = []


def call(base, method, path, payload=None, timeout=10):
    url = base + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read().decode("utf-8")
    try:
        parsed = json.loads(body) if body else None
    except json.JSONDecodeError:
        parsed = None
    return status, parsed, body


def check(name, condition, detail=""):
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(name + (f": {detail}" if detail else ""))


def sim_control(action, **kw):
    payload = {"action": action, **kw}
    status, data, body = call(SIM_BASE, "POST", "/sim/control", payload)
    if status != 200 or not (data and data.get("ok")):
        raise RuntimeError(f"sim control {action} failed: HTTP {status} {body[:200]}")
    return data


def create_session():
    _, cfg, _ = call(APP_BASE, "GET", "/api/examples/standard")
    status, created, body = call(APP_BASE, "POST", "/api/sessions", cfg)
    assert status == 201, f"create session failed {status}: {body[:300]}"
    return created["session"]


def start_round(sid, mids=("old-a1", "old-b1", "old-c1"), *, min_rev=100, deadline=20,
                tick_ms=100, selections=None):
    if selections is None:
        selections = [{"machine_id": m, "endpoint_id": "sample"} for m in mids]
    payload = {"selections": selections, "min_revision": min_rev,
               "deadline_seconds": deadline, "tick_ms": tick_ms}
    status, data, body = call(APP_BASE, "POST", f"/api/sessions/{sid}/hash-checks", payload)
    assert status == 201, f"start round failed {status}: {body[:300]}"
    return data["round"]


def get_round(rid):
    status, data, body = call(APP_BASE, "GET", f"/api/hash-checks/{rid}")
    assert status == 200, f"get round failed {status}: {body[:200]}"
    return data["round"]


def wait_round(rid, pred, timeout=12, interval=0.1):
    end = time.time() + timeout
    rd = None
    while time.time() < end:
        rd = get_round(rid)
        if pred(rd):
            return rd
        time.sleep(interval)
    raise AssertionError(f"等待轮次条件超时；最后状态={json.dumps(rd, ensure_ascii=False)[:900]}")


def wait_terminal(rid, timeout=25):
    return wait_round(rid, lambda r: r["status"] != "running", timeout=timeout)


def confirm_active(sid, outcome="success"):
    _, data, _ = call(APP_BASE, "GET", f"/api/sessions/{sid}")
    active_id = data["session"]["steps"][0]["id"]
    status, resp, body = call(APP_BASE, "POST", f"/api/sessions/{sid}/confirm",
                               {"step_id": active_id, "outcome": outcome,
                                "detail": "hash_smoke 推进"})
    assert status == 200, f"confirm failed {status}: {body[:300]}"
    return resp["session"]


def main():
    print(f"APP_BASE={APP_BASE}  SIM_BASE={SIM_BASE}")

    # 0) 服务与页面可达
    st, h, _ = call(APP_BASE, "GET", "/api/health")
    check("工作台 /api/health 200", st == 200 and h.get("ok"), str(h))
    st, sh, _ = call(SIM_BASE, "GET", "/sim/health")
    check("样例 /sim/health 200", st == 200 and sh.get("ok"), str(sh))
    st, page, body = call(APP_BASE, "GET", "/")
    check("工作台首页含 HashKV 核对区块", st == 200 and "HashKV 跨成员摘要核对" in body
          and "btn-hash-start" in body, f"status={st}")
    st, _, sim_page = call(SIM_BASE, "GET", "/")
    check("样例控制台首页可达", st == 200 and "HashKV 本地回包样例" in sim_page, f"status={st}")

    # 1) 追平场景
    print("\n== 场景 1：成员落后 -> 追平 ==")
    sim_control("reset", scenario="catchup_lag")
    s1 = create_session()
    rd = start_round(s1["id"], min_rev=100, deadline=20)
    try:
        lag = wait_round(rd["id"], lambda r: r["wait_reason"] == "member_behind_floor"
                                 and any(ep["machine_id"] == "old-b1" and ep["last"]
                                         and ep["last"]["revision"] == 80
                                         for ep in r["endpoints"]), timeout=8)
        check("落后成员 old-b1 最后修订=80 且原因=等待追平",
              lag["wait_reason"] == "member_behind_floor", lag.get("wait_message"))
    except AssertionError as exc:
        check("落后成员观察", False, str(exc))
    sim_control("catch_up", member="old-b1")
    try:
        rd = wait_terminal(rd["id"], timeout=12)
        check("追平后轮次 matched", rd["status"] == "matched",
              f"{rd['status']} {rd.get('wait_message')}")
        check("追平后核对修订 R=120 且一致",
              rd.get("result") and rd["result"]["revision"] == 120
              and rd["result"]["conclusion"] == "consistent",
              json.dumps(rd.get("result"), ensure_ascii=False)[:400])
        check("五项门禁全部通过", all(c["ok"] is True for c in rd["checks"].values()),
              json.dumps(rd["checks"], ensure_ascii=False)[:500])
    except AssertionError as exc:
        check("追平后命中", False, str(exc))

    # 2) 压缩错开场景
    print("\n== 场景 2：压缩进度错开 -> 对齐 ==")
    sim_control("reset", scenario="compact_stagger")
    s2 = create_session()
    rd = start_round(s2["id"], min_rev=100, deadline=20)
    try:
        stagger = wait_round(rd["id"], lambda r: r["wait_reason"] == "compact_staggered", timeout=8)
        check("压缩错开时门禁 compact_equal=false",
              stagger["checks"]["compact_equal"]["ok"] is False,
              stagger["checks"]["compact_equal"]["detail"])
        check("错开明细含 100/90/95",
              all(x in stagger["checks"]["compact_equal"]["detail"] for x in ("100", "90", "95")),
              stagger["checks"]["compact_equal"]["detail"])
    except AssertionError as exc:
        check("压缩错开观察", False, str(exc))
    sim_control("compact_converge")
    try:
        rd = wait_terminal(rd["id"], timeout=12)
        check("压缩对齐后轮次 matched", rd["status"] == "matched",
              f"{rd['status']} {rd.get('wait_message')}")
        check("结果压缩修订 C=100、R=120、摘要一致",
              rd.get("result") and rd["result"]["compact_revision"] == 100
              and rd["result"]["revision"] == 120
              and rd["result"]["conclusion"] == "consistent",
              json.dumps(rd.get("result"), ensure_ascii=False)[:400])
    except AssertionError as exc:
        check("压缩对齐后命中", False, str(exc))

    # 3) 核对中移除所选成员 -> 作废 + 迟到不改判
    print("\n== 场景 3：核对中确认移除所选成员 ==")
    sim_control("reset", scenario="compact_stagger")
    s3 = create_session()
    sid3 = s3["id"]
    for _ in range(3):  # add_learner / wait_catchup / promote（A 单元前三步）
        s3 = confirm_active(sid3)
    check("推进后活动步骤为 remove_old(old-a1)",
          s3["steps"][0]["kind"] == "remove_old" and s3["steps"][0]["old_id"] == "old-a1",
          f"{s3['steps'][0]['kind']}/{s3['steps'][0].get('old_id')}")
    remove_id = s3["steps"][0]["id"]
    rd = start_round(sid3, deadline=30)
    wait_round(rd["id"], lambda r: r["status"] == "running" and r["tick"] >= 1, timeout=5)
    s3_after = confirm_active(sid3)  # 确认移除 old-a1
    check("移除确认成功且 old-a1 状态 removed",
          any(m["id"] == "old-a1" and m["runtime"]["role"] == "removed" for m in s3_after["machines"]),
          "session 中未找到 removed 状态")
    try:
        voided = wait_round(rd["id"], lambda r: r["status"] == "voided", timeout=6)
        check("轮次被作废且记录移除成员/步骤",
              voided["void"] and voided["void"]["machine_id"] == "old-a1"
              and voided["void"]["step_id"] == remove_id and voided["result"] is None,
              json.dumps(voided.get("void"), ensure_ascii=False))
    except AssertionError as exc:
        check("轮次作废", False, str(exc))
    time.sleep(1.2)  # 等待可能在途的迟到回包与轮询周期
    rd_late = get_round(rd["id"])
    check("作废后迟到回包不改判（仍 voided、无结果）",
          rd_late["status"] == "voided" and rd_late["result"] is None,
          f"status={rd_late['status']} result={rd_late.get('result')}")

    # 4) 分歧结论
    print("\n== 附加：摘要分歧结论 ==")
    sim_control("reset", scenario="divergent")
    s4 = create_session()
    rd = wait_terminal(start_round(s4["id"], deadline=8)["id"], timeout=12)
    check("分歧场景 matched 且结论 divergent",
          rd["status"] == "matched" and rd["result"]["conclusion"] == "divergent"
          and rd["result"]["hashes_equal"] is False,
          f"{rd['status']} {json.dumps(rd.get('result'), ensure_ascii=False)[:300]}")

    # 5) 不可达端点 -> 到期列出错误
    print("\n== 附加：端点不可达到期列错 ==")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    s5 = create_session()
    selections = [
        {"machine_id": "old-a1", "endpoint_url": f"http://127.0.0.1:{dead_port}/m/old-a1"},
        {"machine_id": "old-b1", "endpoint_id": "sample"},
        {"machine_id": "old-c1", "endpoint_id": "sample"},
    ]
    rd = start_round(s5["id"], min_rev=100, deadline=2, tick_ms=80, selections=selections)
    rd = wait_terminal(rd["id"], timeout=8)
    a1 = next(ep for ep in rd["endpoints"] if ep["machine_id"] == "old-a1")
    check("不可达轮次 expired 且 old-a1 记录 ENDPOINT_UNREACHABLE",
          rd["status"] == "expired" and a1["last_error"]
          and a1["last_error"]["code"] == "ENDPOINT_UNREACHABLE"
          and any(it["machine_id"] == "old-a1" and it["kind"] == "error"
                  for it in rd["last_reports"]),
          json.dumps(a1.get("last_error"), ensure_ascii=False))

    print()
    if FAILURES:
        print(f"HASH SMOKE FAILED: {len(FAILURES)} 项")
        for f in FAILURES:
            print(" -", f)
        sys.exit(1)
    print("HASH SMOKE ALL PASSED")


if __name__ == "__main__":
    main()
