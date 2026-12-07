"""HashKV 跨成员核对：预设地址、搜索状态机与五项可比性门禁。

一轮核对（:class:`HashRoundManager`）的生命周期::

    running ──五项门禁全过──▶ matched（result.conclusion = consistent|divergent）
       │
       ├── 到达等待时限 ─────▶ expired（保留每个端点最后回报的修订或错误）
       ├── 所选成员的 remove_old 被确认 ──▶ voided（迟到回包不得改判）
       └── 值班员手动停止 ────▶ cancelled

每个 tick 的搜索策略（对应题目中的三类等待情形）：

1. 先对所有端点发 ``HashKV(revision=0)`` 探测当前头修订与压缩修订；
2. 选候选修订 ``R``：
   - 最慢成员头修订 ``H=min(head)``；若 ``H < 最低修订号`` → 成员落后，等待追平；
   - 若 ``H`` 已被某成员压缩（``H <= max(compact)``），改选
     ``R=max(最低修订, max(compact)+1)``（若区间为空则等待压缩/追平收敛）；
   - 否则 ``R=H``（所有成员都已应用的最新公共修订）；
3. 对所有端点显式发 ``HashKV(R)``；若个别端点回 ``COMPACTED/FUTURE`` 等错误，
   记录后下一 tick 重新探测、重新选 R；
4. 五项门禁全部满足才比较 hash：
   ``same_cluster``（cluster_id 相同且非空）、
   ``distinct_members``（member_id 两两不同）、
   ``revision_equal``（哈希修订相同）、
   ``revision_ge_min``（哈希修订 ≥ 最低修订号）、
   ``compact_equal``（压缩修订相同）。

状态保存在进程内存（与换机会话一致，单 worker + 线程部署）。
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from .hashkv import HashKVError, hashkv_request

MIN_SELECTIONS = 2
MAX_SELECTIONS = 3
DEFAULT_DEADLINE_SECONDS = 30
MAX_DEADLINE_SECONDS = 600
DEFAULT_TICK_MS = 1000
MIN_TICK_MS = 50
MAX_TICK_MS = 5000
MAX_ENDPOINT_HISTORY = 24
MAX_ROUNDS_PER_SESSION = 20
HTTP_TIMEOUT = 2.0

# 等待原因 -> 中文说明（前端也可直接用 wait_message）
WAIT_REASONS = {
    "starting": "正在发起首轮 HashKV 探测…",
    "endpoint_error": "部分端点本轮回报错误，将在时限内重试…",
    "member_behind_floor": "有成员修订进度落后于最低修订号，等待追平…",
    "candidate_advanced_past_compact": "公共头修订已被压缩，改查更靠前的未压缩公共修订…",
    "no_common_revision": "当前没有所有成员都能核对的修订区间，等待进度收敛…",
    "revision_mismatch": "各端点哈希修订不一致，继续寻找共同修订…",
    "below_min_revision": "共同修订未达到最低修订号，继续等待…",
    "compact_staggered": "各成员压缩修订错开，等待压缩进度对齐…",
    "cluster_mismatch": "回包来自不同集群，继续核对…",
    "member_not_distinct": "回包的成员 ID 存在重复，继续核对…",
    "not_comparable": "回包暂不满足全部可比性条件，继续寻找可比修订…",
    "matched": "已找到可比修订并完成摘要比较。",
    "deadline": "等待时限到期，仍未找到全部条件满足的修订。",
    "voided": "所选成员已确认移除，本轮作废。",
    "cancelled": "值班员手动停止本轮核对。",
}


class HashCheckError(ValueError):
    """核对请求参数/状态不合法。"""

    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _deadline_iso(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def hex_id(value: Any, width: int = 16) -> str:
    """把 etcd uint64 ID 格式化为十六进制串；无法解析时返回空串。"""
    if value in (None, ""):
        return ""
    try:
        n = int(str(value), 0) if isinstance(value, str) and str(value).startswith(("0x", "0X")) else int(value)
    except (TypeError, ValueError):
        return ""
    return "0x" + format(n & 0xFFFFFFFFFFFFFFFF, f"0{width}x")


def hash_hex(value: Any) -> str:
    try:
        return "0x" + format(int(value) & 0xFFFFFFFF, "08x")
    except (TypeError, ValueError):
        return ""


def sim_base_url() -> str:
    """本地 HashKV 样例的基地址（Compose 内为服务名，本机自测用 127.0.0.1）。"""
    return os.environ.get("HASHKV_SIM_BASE", "http://hashkv-sim:2379").strip().rstrip("/")


def endpoint_presets(machine: Dict[str, Any]) -> List[Dict[str, str]]:
    """为一台会话机器生成「预设客户端地址」列表。

    始终提供本地样例端点（按机器 id 路径路由到模拟集群中的对应成员）；
    若录入了机器地址，再提供 ``http://<address>:2379`` 的录入地址预设。
    """
    presets: List[Dict[str, str]] = [
        {
            "id": "sample",
            "label": f"本地 HashKV 样例（模拟 etcd 3.6 回包）· {sim_base_url().replace('http://', '').replace('https://', '')}/m/{machine['id']}",
            "url": f"{sim_base_url()}/m/{machine['id']}",
            "kind": "sim",
        }
    ]
    addr = str(machine.get("address") or "").strip()
    if addr:
        host = addr.split(":", 1)[0].split("/", 1)[0]
        if host:
            presets.append(
                {
                    "id": "configured",
                    "label": f"录入客户端地址 · http://{host}:2379",
                    "url": f"http://{host}:2379",
                    "kind": "configured",
                }
            )
    return presets


def _as_int(value: Any, *, minimum: Optional[int] = None, maximum: Optional[int] = None,
            default: Optional[int] = None) -> Optional[int]:
    if value is None:
        return default
    if isinstance(value, bool):
        return None if default is None else default
    try:
        n = int(value)
    except (TypeError, ValueError):
        try:
            n = int(float(value))
        except (TypeError, ValueError):
            return None if default is None else default
    if minimum is not None and n < minimum:
        return None if default is None else default
    if maximum is not None and n > maximum:
        return None if default is None else default
    return n


# ---------------------------------------------------------------------------
# 请求校验
# ---------------------------------------------------------------------------

def resolve_start(sess: Dict[str, Any], body: Any) -> Dict[str, Any]:
    """校验启动请求并解析出确定性的选择快照。"""
    if not isinstance(body, dict):
        raise HashCheckError("INVALID_BODY", "请求体必须是 JSON 对象")

    raw_selections = body.get("selections")
    if not isinstance(raw_selections, list):
        raise HashCheckError("MISSING_SELECTIONS", "缺少 selections：请选择 2–3 台已加入成员")
    if not (MIN_SELECTIONS <= len(raw_selections) <= MAX_SELECTIONS):
        raise HashCheckError(
            "HASH_SELECTION_COUNT",
            f"需要选择 {MIN_SELECTIONS}–{MAX_SELECTIONS} 台成员，当前选择了 {len(raw_selections)} 台",
        )

    min_rev = _as_int(body.get("min_revision", body.get("min_rev")), minimum=0,
                      maximum=9_223_372_036_854_775_807)
    if min_rev is None:
        raise HashCheckError("INVALID_MIN_REVISION", "最低修订号必须是 ≥ 0 的整数")

    deadline_raw = body.get("deadline_seconds", body.get("wait_seconds"))
    if deadline_raw is None:
        deadline = DEFAULT_DEADLINE_SECONDS
    else:
        deadline = _as_int(deadline_raw, minimum=1, maximum=MAX_DEADLINE_SECONDS)
        if deadline is None:
            raise HashCheckError(
                "INVALID_DEADLINE",
                f"等待时限必须是 1–{MAX_DEADLINE_SECONDS} 秒的整数",
            )

    tick_ms = _as_int(body.get("tick_ms"), minimum=MIN_TICK_MS, maximum=MAX_TICK_MS,
                      default=DEFAULT_TICK_MS)
    if tick_ms is None:
        tick_ms = DEFAULT_TICK_MS

    machines = {m["id"]: m for m in sess["config"]["machines"]}
    state = sess.get("state", {})
    selections: List[Dict[str, str]] = []
    seen: set = set()

    for item in raw_selections:
        if isinstance(item, str):
            item = {"machine_id": item}
        if not isinstance(item, dict):
            raise HashCheckError("INVALID_SELECTION", "selections 每项必须是对象")
        mid = str(item.get("machine_id") or "").strip()
        if not mid:
            raise HashCheckError("MISSING_MACHINE_ID", "选择项缺少 machine_id")
        if mid in seen:
            raise HashCheckError("DUPLICATE_SELECTION", f"同一成员不能重复选择：{mid}")
        seen.add(mid)

        machine = machines.get(mid)
        if machine is None:
            raise HashCheckError("MACHINE_NOT_FOUND", f"会话中不存在机器：{mid}")
        rt = state.get(mid) or {}
        if not rt.get("joined") or rt.get("role") == "removed":
            raise HashCheckError(
                "MEMBER_NOT_JOINED",
                f"成员「{machine['name']}」尚未加入集群或已确认移除，不能参与 HashKV 核对；"
                "请选择会话中已加入（Learner/投票）的成员。",
            )

        endpoint_id = item.get("endpoint_id")
        endpoint_url = item.get("endpoint_url")
        if endpoint_id:
            presets = endpoint_presets(machine)
            preset = next((p for p in presets if p["id"] == str(endpoint_id)), None)
            if preset is None:
                raise HashCheckError(
                    "ENDPOINT_PRESET_NOT_FOUND",
                    f"成员「{machine['name']}」没有预设客户端地址：{endpoint_id}",
                )
            url = preset["url"]
            chosen_id = preset["id"]
        elif endpoint_url:
            url = str(endpoint_url).strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                raise HashCheckError("BAD_ENDPOINT_URL", "客户端地址必须以 http:// 或 https:// 开头")
            if len(url) > 300:
                raise HashCheckError("BAD_ENDPOINT_URL", "客户端地址过长")
            chosen_id = "custom"
        else:
            preset = endpoint_presets(machine)[0]
            url = preset["url"]
            chosen_id = preset["id"]

        selections.append(
            {
                "machine_id": mid,
                "machine_name": machine["name"],
                "endpoint_id": chosen_id,
                "endpoint_url": url,
            }
        )

    return {
        "session_id": sess["id"],
        "selections": selections,
        "min_revision": min_rev,
        "deadline_seconds": deadline,
        "tick_interval_ms": tick_ms,
    }


# ---------------------------------------------------------------------------
# 候选修订选择与门禁评估（纯函数，便于单测）
# ---------------------------------------------------------------------------

def choose_candidate(
    probes: Dict[str, Any], min_revision: int
) -> Dict[str, Any]:
    """根据 revision=0 探测结果选择本轮显式查询的候选修订。

    所有成员都能成功 HashKV(R) 的区间是
    ``max(最低修订号, max(compact)+1) <= R <= min(head)``：
    R 必须不超过每个成员的头修订（已应用），且大于每个成员的压缩修订
    （历史未被压缩）。区间非空时取最新公共头 ``H=min(head)``
    （此时必有 H > max(compact)）；区间为空时按原因等待。

    返回 ``{"candidate": int|None, "reason": str, "message": str}``。
    ``probes[mid]`` 为规范化摘要 dict 或 :class:`HashKVError`。
    """
    errors = {mid: e for mid, e in probes.items() if isinstance(e, HashKVError)}
    if errors:
        codes = sorted({e.code for e in errors.values()})
        detail = "、".join(
            f"{mid}:{e.code}" for mid, e in list(errors.items())[:4]
        )
        return {
            "candidate": None,
            "reason": "endpoint_error",
            "message": f"部分端点探测失败（{detail}），将在时限内重试；错误码 {', '.join(codes)}",
        }

    heads = {mid: int(p["revision"]) for mid, p in probes.items()}
    compacts = {mid: int(p["compact_revision"]) for mid, p in probes.items()}
    head_min = min(heads.values())
    compact_max = max(compacts.values())

    # 情形 A：最慢成员的头修订仍低于值班员设定的下限 -> 成员落后，等待追平。
    if head_min < min_revision:
        lag = "、".join(f"{mid} 修订 {heads[mid]}" for mid in sorted(heads, key=lambda m: heads[m]))
        return {
            "candidate": None,
            "reason": "member_behind_floor",
            "message": (
                f"最慢成员当前修订 {head_min} 低于最低修订号 {min_revision}（{lag}）；"
                "等待落后成员追平后再找共同修订。"
            ),
        }

    # 情形 B：压缩进度最快的成员已把公共头修订压缩掉（compact >= 最慢头），
    # 此时不存在“所有成员均保留”的公共修订区间，等待进度收敛。
    if compact_max >= head_min:
        return {
            "candidate": None,
            "reason": "no_common_revision",
            "message": (
                f"暂不存在所有成员都能核对的修订区间：最慢头修订 {head_min}，"
                f"最大压缩修订 {compact_max}（该修订已被压缩）；"
                "等待落后成员追平或压缩进度收敛后重试。"
            ),
        }

    # 可行：H=head_min 同时满足 H >= 下限 且 H > 所有成员的 compact。
    return {"candidate": head_min, "reason": "ready", "message": ""}


def _gate(ok: Optional[bool], label: str, detail: str) -> Dict[str, Any]:
    return {"ok": ok, "label": label, "detail": detail}


def evaluate_gates(
    requested_revision: int,
    selections: List[Dict[str, str]],
    results: Dict[str, Any],
    min_revision: int,
) -> Dict[str, Any]:
    """评估五项可比性门禁，并给出等待原因与（可比时的）摘要比较数据。"""
    reports: Dict[str, Dict[str, Any]] = {}
    errors: Dict[str, HashKVError] = {}
    for sel in selections:
        mid = sel["machine_id"]
        outcome = results.get(mid)
        if isinstance(outcome, HashKVError):
            errors[mid] = outcome
        elif isinstance(outcome, dict):
            reports[mid] = outcome

    n = len(selections)
    checks: Dict[str, Dict[str, Any]] = {}

    # 1) 同一集群
    cluster_ids = {p["cluster_id"] for p in reports.values() if p.get("cluster_id")}
    if errors:
        checks["same_cluster"] = _gate(False, "同一集群", "存在端点调用失败，无法确认集群归属")
    elif len(reports) == n and len(cluster_ids) == 1:
        cid = next(iter(cluster_ids))
        checks["same_cluster"] = _gate(True, "同一集群", f"所有回包 cluster_id = {hex_id(cid) or cid}")
    else:
        shown = "、".join(
            f"{sel['machine_id']}={hex_id(reports[sel['machine_id']]['cluster_id']) or reports[sel['machine_id']]['cluster_id'] or '?'}"
            for sel in selections if sel["machine_id"] in reports
        )
        checks["same_cluster"] = _gate(False, "同一集群", f"集群 ID 不一致或缺失：{shown}")

    # 2) 不同成员
    member_ids = [p["member_id"] for p in reports.values() if p.get("member_id")]
    if errors:
        checks["distinct_members"] = _gate(False, "不同成员", "存在端点调用失败，无法确认成员身份")
    elif len(member_ids) == n and len(set(member_ids)) == n:
        checks["distinct_members"] = _gate(
            True, "不同成员", f"{n} 个回包的 member_id 两两不同："
            + "、".join(hex_id(m) or m for m in member_ids)
        )
    else:
        dup = [m for m in set(member_ids) if member_ids.count(m) > 1]
        checks["distinct_members"] = _gate(
            False, "不同成员",
            f"member_id 重复或缺失（重复：{ '、'.join(hex_id(m) or m for m in dup) or '无'}）",
        )

    # 3) 哈希修订相同
    revs = {p["revision"] for p in reports.values()}
    rev_value: Optional[int] = None
    if errors:
        checks["revision_equal"] = _gate(False, "哈希修订相同", "存在端点调用失败")
    elif len(revs) == 1 and len(reports) == n:
        rev_value = next(iter(revs))
        checks["revision_equal"] = _gate(True, "哈希修订相同", f"所有摘要均取自修订 R={rev_value}")
    else:
        shown = "、".join(
            f"{sel['machine_id']}→{reports[sel['machine_id']]['revision']}"
            for sel in selections if sel["machine_id"] in reports
        )
        checks["revision_equal"] = _gate(False, "哈希修订相同", f"各端点哈希修订不一致：{shown}")

    # 4) 修订达到下限
    if rev_value is not None:
        ok = rev_value >= min_revision
        checks["revision_ge_min"] = _gate(
            ok, "修订达到下限",
            f"核对修订 {rev_value} {'>=' if ok else '<'} 最低修订号 {min_revision}",
        )
    else:
        checks["revision_ge_min"] = _gate(None, "修订达到下限", "尚无统一哈希修订")

    # 5) 压缩修订相同
    compacts = {p["compact_revision"] for p in reports.values()}
    compact_value: Optional[int] = None
    if errors:
        checks["compact_equal"] = _gate(False, "压缩修订相同", "存在端点调用失败")
    elif len(compacts) == 1 and len(reports) == n:
        compact_value = next(iter(compacts))
        checks["compact_equal"] = _gate(True, "压缩修订相同", f"所有端点 compact_revision = {compact_value}")
    else:
        shown = "、".join(
            f"{sel['machine_id']}→compact {reports[sel['machine_id']]['compact_revision']}"
            for sel in selections if sel["machine_id"] in reports
        )
        checks["compact_equal"] = _gate(False, "压缩修订相同", f"压缩进度错开：{shown}")

    comparable = all(c["ok"] is True for c in checks.values())

    # 等待原因优先级（与题述三类情形对应）
    if errors:
        codes = sorted({e.code for e in errors.values()})
        reason = "endpoint_error"
        message = "部分端点本轮回报错误：" + "、".join(
            f"{mid} {errors[mid].code}（{errors[mid].message[:80]}）" for mid in errors
        )
    elif not checks["same_cluster"]["ok"]:
        reason, message = "cluster_mismatch", checks["same_cluster"]["detail"]
    elif not checks["distinct_members"]["ok"]:
        reason, message = "member_not_distinct", checks["distinct_members"]["detail"]
    elif not checks["revision_equal"]["ok"]:
        reason, message = "revision_mismatch", checks["revision_equal"]["detail"]
    elif checks["revision_ge_min"]["ok"] is False:
        reason, message = "below_min_revision", checks["revision_ge_min"]["detail"]
    elif not checks["compact_equal"]["ok"]:
        reason, message = "compact_staggered", checks["compact_equal"]["detail"]
    elif comparable:
        reason, message = "matched", WAIT_REASONS["matched"]
    else:
        reason, message = "not_comparable", WAIT_REASONS["not_comparable"]

    return {
        "comparable": comparable,
        "checks": checks,
        "wait_reason": reason,
        "wait_message": message,
        "requested_revision": requested_revision,
        "revision": rev_value,
        "compact_revision": compact_value,
        "reports": reports,
        "errors": errors,
    }


def _empty_checks() -> Dict[str, Dict[str, Any]]:
    return {
        key: _gate(None, label, "尚未取得回包")
        for key, label in (
            ("same_cluster", "同一集群"),
            ("distinct_members", "不同成员"),
            ("revision_equal", "哈希修订相同"),
            ("revision_ge_min", "修订达到下限"),
            ("compact_equal", "压缩修订相同"),
        )
    }


# ---------------------------------------------------------------------------
# 轮次存储与后台循环
# ---------------------------------------------------------------------------

def _new_endpoint_state(sel: Dict[str, str]) -> Dict[str, Any]:
    return {
        "machine_id": sel["machine_id"],
        "machine_name": sel["machine_name"],
        "endpoint_id": sel["endpoint_id"],
        "endpoint_url": sel["endpoint_url"],
        "status": "pending",  # pending | ok | error
        "attempts": 0,
        "last_at": None,
        "last_ok": None,
        "last_error": None,
        "history": [],
    }


class HashRoundManager:
    """进程内 HashKV 核对轮次管理器（线程安全；单 worker 部署）。"""

    def __init__(self, client: Callable[..., Dict[str, Any]] = hashkv_request) -> None:
        self._rounds: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._client = client
        self._log_hook: Optional[Callable[[str, Dict[str, Any]], None]] = None

    def set_log_hook(self, hook: Callable[[str, Dict[str, Any]], None]) -> None:
        self._log_hook = hook

    # ---------- 视图 ----------

    def get_view(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._rounds.get(rid)
            return _serialize_round(r) if r is not None else None

    def list_for_session(self, session_id: str, limit: int = MAX_ROUNDS_PER_SESSION) -> List[Dict[str, Any]]:
        with self._lock:
            rounds = [r for r in self._rounds.values() if r["session_id"] == session_id]
            rounds.sort(key=lambda r: r["created_at"], reverse=True)
            return [_serialize_round(r, brief=True) for r in rounds[:limit]]

    # ---------- 创建 / 停止 / 作废 ----------

    def create_round(self, sess: Dict[str, Any], body: Any) -> Dict[str, Any]:
        spec = resolve_start(sess, body)
        r = self._build_round(spec)
        with self._lock:
            self._rounds[r["id"]] = r
            self._prune_session_locked(sess["id"])
        self._append_event(r, "started",
                           f"开始 HashKV 核对：{len(r['selections'])} 台成员，"
                           f"最低修订 {r['min_revision']}，时限 {r['deadline_seconds']}s，"
                           f"轮询间隔 {r['tick_interval_ms']}ms")
        thread = threading.Thread(target=self._run_safely, args=(r["id"],),
                                  name=f"hash-round-{r['id'][-8:]}", daemon=True)
        r["_thread"] = thread
        thread.start()
        return _serialize_round(r)

    def _build_round(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        rid = "hash-" + secrets.token_hex(8)
        return {
            "id": rid,
            "session_id": spec.get("session_id", ""),
            "created_at": _now(),
            "deadline_at": _deadline_iso(spec["deadline_seconds"]),
            "deadline_seconds": spec["deadline_seconds"],
            "min_revision": spec["min_revision"],
            "tick_interval_ms": spec["tick_interval_ms"],
            "status": "running",  # running | matched | expired | voided | cancelled | failed
            "tick": 0,
            "candidate_revision": None,
            "wait_reason": "starting",
            "wait_message": WAIT_REASONS["starting"],
            "checks": _empty_checks(),
            "selections": spec["selections"],
            "endpoints": {sel["machine_id"]: _new_endpoint_state(sel) for sel in spec["selections"]},
            "result": None,
            "void": None,
            "cancel": None,
            "error": None,
            "events": [],
            "last_reports": [],
            "_cancel": threading.Event(),
            "_deadline_mono": time.monotonic() + spec["deadline_seconds"],
        }

    def cancel(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._rounds.get(rid)
            if r is None:
                return None
            if r["status"] == "running":
                r["status"] = "cancelled"
                r["terminal_at"] = _now()
                r["cancel"] = {"at": _now(), "reason": "operator_cancel"}
                r["wait_reason"] = "cancelled"
                r["wait_message"] = WAIT_REASONS["cancelled"]
                r["_cancel"].set()
                event = ("cancelled", "值班员手动停止本轮核对")
            else:
                event = None
        if event:
            self._append_event(r, *event)
            self._emit_log(r, {"type": "hash_round_cancelled", "round_id": rid, "message": event[1]})
        return self.get_view(rid)

    def void_member_rounds(self, session_id: str, machine_id: str, info: Dict[str, Any]) -> List[str]:
        """换机步骤确认移除某成员时，作废该会话下所有仍在运行且选了该成员的轮次。"""
        voided_ids: List[str] = []
        with self._lock:
            for r in self._rounds.values():
                if r["session_id"] != session_id or r["status"] != "running":
                    continue
                if not any(s["machine_id"] == machine_id for s in r["selections"]):
                    continue
                name = info.get("machine_name") or machine_id
                r["status"] = "voided"
                r["terminal_at"] = _now()
                r["void"] = {
                    "machine_id": machine_id,
                    "machine_name": name,
                    "step_id": info.get("step_id"),
                    "title": info.get("title"),
                    "at": info.get("at") or _now(),
                }
                r["wait_reason"] = "voided"
                r["wait_message"] = (
                    f"所选成员「{name}」的移除步骤已确认（{info.get('title') or info.get('step_id') or 'remove_old'}），"
                    "本轮核对作废；此后到达的迟到回包不再改判。"
                )
                r["_cancel"].set()
                voided_ids.append(r["id"])
                self._append_event(r, "voided", r["wait_message"])
        for rid in voided_ids:
            r = self._rounds[rid]
            self._emit_log(r, {
                "type": "hash_round_voided",
                "round_id": rid,
                "message": r["wait_message"],
                "machine_id": machine_id,
            })
        return voided_ids

    # ---------- 内部：清理 / 事件 / 日志 ----------

    def _prune_session_locked(self, session_id: str) -> None:
        """每个会话最多保留最近 MAX_ROUNDS_PER_SESSION 个轮次（运行中的不删）。"""
        rounds = [r for r in self._rounds.values() if r["session_id"] == session_id]
        terminals = [r for r in rounds if r["status"] != "running"]
        terminals.sort(key=lambda r: r["created_at"])
        for old in terminals[: max(0, len(terminals) - MAX_ROUNDS_PER_SESSION + 1)]:
            self._rounds.pop(old["id"], None)

    def _append_event(self, r: Dict[str, Any], etype: str, message: str) -> None:
        r.setdefault("events", []).append({"at": _now(), "type": etype, "message": message})
        if len(r["events"]) > 50:
            del r["events"][: len(r["events"]) - 50]

    def _emit_log(self, r: Dict[str, Any], entry: Dict[str, Any]) -> None:
        if self._log_hook is None:
            return
        try:
            self._log_hook(r["session_id"], entry)
        except Exception:  # pragma: no cover - 日志失败不影响核对
            pass

    # ---------- 后台循环 ----------

    def _run_safely(self, rid: str) -> None:
        try:
            self._run(rid)
        except Exception as exc:  # pragma: no cover - 防御性兜底
            with self._lock:
                r = self._rounds.get(rid)
                if r is not None and r["status"] == "running":
                    r["status"] = "failed"
                    r["terminal_at"] = _now()
                    r["error"] = f"{type(exc).__name__}: {exc}"
                    r["wait_message"] = f"核对引擎异常：{r['error']}"
                    r["_cancel"].set()

    def _run(self, rid: str) -> None:
        r = self._rounds[rid]
        cancel = r["_cancel"]
        interval = max(MIN_TICK_MS / 1000.0, r["tick_interval_ms"] / 1000.0)

        while not cancel.is_set():
            if time.monotonic() >= r["_deadline_mono"]:
                self._finalize_expired(r)
                return
            with self._lock:
                if r["status"] != "running":
                    return
                r["tick"] += 1
                tick_no = r["tick"]
            self._tick(r, tick_no)
            with self._lock:
                status = r["status"]
            if status != "running":
                return
            if cancel.wait(interval):
                return

    def _run_calls(
        self, r: Dict[str, Any], calls: List[tuple]
    ) -> Dict[str, Any]:
        """并发执行一组 HashKV 调用；每个结果是报告 dict 或 HashKVError。"""
        out: Dict[str, Any] = {}
        if not calls:
            return out
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futures = {
                pool.submit(self._client, sel["endpoint_url"], rev, HTTP_TIMEOUT): (
                    sel["machine_id"], phase, requested
                )
                for sel, rev, phase, requested in calls
            }
            for fut in as_completed(futures):
                mid, phase, requested = futures[fut]
                try:
                    out[mid] = fut.result()
                except HashKVError as exc:
                    out[mid] = exc
                except Exception as exc:  # pragma: no cover - 客户端防御
                    out[mid] = HashKVError("CLIENT_ERROR", f"{type(exc).__name__}: {exc}")
        return out

    def _record(
        self,
        r: Dict[str, Any],
        sel: Dict[str, str],
        phase: str,
        requested_revision: int,
        outcome: Any,
    ) -> None:
        ep = r["endpoints"][sel["machine_id"]]
        ep["attempts"] += 1
        ep["last_at"] = _now()
        entry: Dict[str, Any] = {
            "at": _now(),
            "phase": phase,
            "requested_revision": requested_revision,
        }
        if isinstance(outcome, HashKVError):
            ep["status"] = "error"
            ep["last_ok"] = None
            ep["last_error"] = outcome.to_dict()
            entry.update(ok=False, error_code=outcome.code, error_message=outcome.message,
                         compact_revision=outcome.compact_revision)
        else:
            ep["status"] = "ok"
            ep["last_error"] = None
            ep["last_ok"] = outcome
            entry.update(
                ok=True,
                cluster_id=outcome.get("cluster_id"),
                member_id=outcome.get("member_id"),
                revision=outcome.get("revision"),
                hash=outcome.get("hash"),
                compact_revision=outcome.get("compact_revision"),
            )
        ep["history"].append(entry)
        if len(ep["history"]) > MAX_ENDPOINT_HISTORY:
            del ep["history"][: len(ep["history"]) - MAX_ENDPOINT_HISTORY]

    def _tick(self, r: Dict[str, Any], tick_no: int) -> None:
        sels = r["selections"]

        # 阶段 1：revision=0 探测各成员当前进度
        probe_calls = [(sel, 0, "probe", 0) for sel in sels]
        probes = self._run_calls(r, probe_calls)
        for sel in sels:
            self._record(r, sel, "probe", 0, probes.get(sel["machine_id"]))

        plan = choose_candidate(probes, r["min_revision"])
        r["candidate_revision"] = plan["candidate"]
        r["wait_reason"] = plan["reason"]
        r["wait_message"] = plan["message"]
        if plan["candidate"] is None:
            return

        # 作废可能发生在探测在途期间；进入显式查询前再确认一次。
        with self._lock:
            if r["status"] != "running":
                return

        candidate = plan["candidate"]
        candidate_calls = [(sel, candidate, "candidate", candidate) for sel in sels]
        results = self._run_calls(r, candidate_calls)

        # 关键：若在 HTTP 在途期间轮次被作废（移除确认），迟到回包一律不入判。
        with self._lock:
            if r["status"] != "running":
                return

        for sel in sels:
            self._record(r, sel, "candidate", candidate, results.get(sel["machine_id"]))

        evaluation = evaluate_gates(candidate, sels, results, r["min_revision"])
        r["checks"] = evaluation["checks"]
        r["wait_reason"] = evaluation["wait_reason"]
        r["wait_message"] = evaluation["wait_message"]

        if evaluation["comparable"]:
            self._finalize_matched(r, candidate, evaluation, results, tick_no)

    def _finalize_matched(
        self, r: Dict[str, Any], revision: int, evaluation: Dict[str, Any],
        results: Dict[str, Any], tick_no: int,
    ) -> None:
        with self._lock:
            if r["status"] != "running":
                return
            digests: List[Dict[str, Any]] = []
            hashes: List[int] = []
            for sel in r["selections"]:
                p = evaluation["reports"][sel["machine_id"]]
                digests.append(
                    {
                        "machine_id": sel["machine_id"],
                        "machine_name": sel["machine_name"],
                        "endpoint_id": sel["endpoint_id"],
                        "endpoint_url": sel["endpoint_url"],
                        "cluster_id": p["cluster_id"],
                        "cluster_id_hex": hex_id(p["cluster_id"]),
                        "member_id": p["member_id"],
                        "member_id_hex": hex_id(p["member_id"]),
                        "revision": p["revision"],
                        "raft_term": p.get("raft_term"),
                        "hash": p["hash"],
                        "hash_hex": hash_hex(p["hash"]),
                        "compact_revision": p["compact_revision"],
                    }
                )
                hashes.append(p["hash"])
            hashes_equal = len(set(hashes)) == 1
            compact = evaluation["compact_revision"]
            cluster_id = digests[0]["cluster_id"] if digests else ""
            r["status"] = "matched"
            r["terminal_at"] = _now()
            r["wait_reason"] = "matched"
            r["wait_message"] = WAIT_REASONS["matched"]
            r["result"] = {
                "revision": revision,
                "compact_revision": compact,
                "cluster_id": cluster_id,
                "cluster_id_hex": hex_id(cluster_id),
                "digests": digests,
                "hashes_equal": hashes_equal,
                "conclusion": "consistent" if hashes_equal else "divergent",
                "conclusion_text": (
                    "各成员在同一修订上的 HashKV 摘要完全一致，未发现键值分歧。"
                    if hashes_equal
                    else "各成员在同一修订上的 HashKV 摘要不一致，键值可能存在分歧，"
                         "请按成员比对 KV 后再继续换机。"
                ),
                "matched_at": _now(),
                "tick": tick_no,
            }
            r["_cancel"].set()
            message = (
                f"核对完成（第 {tick_no} 轮）：R={revision}，compact={compact}，"
                f"结论={'一致' if hashes_equal else '分歧'}；摘要 "
                + "、".join(f"{d['machine_id']}={d['hash_hex']}" for d in digests)
            )
            self._append_event(r, "matched", message)
        self._emit_log(r, {"type": "hash_round_matched", "round_id": r["id"],
                           "message": message, "conclusion": r["result"]["conclusion"],
                           "revision": revision})

    def _finalize_expired(self, r: Dict[str, Any]) -> None:
        with self._lock:
            if r["status"] != "running":
                return
            r["status"] = "expired"
            r["terminal_at"] = _now()
            r["wait_reason"] = "deadline"
            r["wait_message"] = (
                f"已等待 {r['deadline_seconds']}s，仍未找到同时满足五项条件的可比修订；"
                "以下为各端点最后回报的修订或错误。"
            )
            last_reports: List[Dict[str, Any]] = []
            for sel in r["selections"]:
                ep = r["endpoints"][sel["machine_id"]]
                item: Dict[str, Any] = {
                    "machine_id": sel["machine_id"],
                    "machine_name": sel["machine_name"],
                    "endpoint_url": sel["endpoint_url"],
                    "last_at": ep["last_at"],
                    "attempts": ep["attempts"],
                }
                if ep["last_ok"] is not None:
                    p = ep["last_ok"]
                    item.update(
                        kind="revision",
                        revision=p["revision"],
                        compact_revision=p["compact_revision"],
                        hash=p["hash"],
                        hash_hex=hash_hex(p["hash"]),
                        cluster_id=p["cluster_id"],
                        cluster_id_hex=hex_id(p["cluster_id"]),
                        member_id=p["member_id"],
                        member_id_hex=hex_id(p["member_id"]),
                    )
                elif ep["last_error"] is not None:
                    item.update(kind="error", **ep["last_error"])
                else:
                    item.update(kind="none", message="本轮尚未取得任何回包")
                last_reports.append(item)
            r["last_reports"] = last_reports
            r["_cancel"].set()
            message = r["wait_message"]
            self._append_event(r, "expired", message)
        self._emit_log(r, {"type": "hash_round_expired", "round_id": r["id"], "message": message})


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def _serialize_endpoint(ep: Dict[str, Any]) -> Dict[str, Any]:
    last_ok = ep.get("last_ok")
    last = None
    if isinstance(last_ok, dict):
        last = {
            **last_ok,
            "cluster_id_hex": hex_id(last_ok.get("cluster_id")),
            "member_id_hex": hex_id(last_ok.get("member_id")),
            "hash_hex": hash_hex(last_ok.get("hash")),
        }
    return {
        "machine_id": ep["machine_id"],
        "machine_name": ep["machine_name"],
        "endpoint_id": ep["endpoint_id"],
        "endpoint_url": ep["endpoint_url"],
        "status": ep["status"],
        "attempts": ep["attempts"],
        "last_at": ep["last_at"],
        "last": last,
        "last_error": ep.get("last_error"),
        "history": list(ep.get("history", [])),
    }


def _serialize_round(r: Dict[str, Any], brief: bool = False) -> Dict[str, Any]:
    view: Dict[str, Any] = {
        "id": r["id"],
        "session_id": r["session_id"],
        "created_at": r["created_at"],
        "deadline_at": r["deadline_at"],
        "terminal_at": r.get("terminal_at"),
        "deadline_seconds": r["deadline_seconds"],
        "min_revision": r["min_revision"],
        "tick_interval_ms": r["tick_interval_ms"],
        "status": r["status"],
        "tick": r["tick"],
        "candidate_revision": r.get("candidate_revision"),
        "wait_reason": r.get("wait_reason"),
        "wait_message": r.get("wait_message"),
        "checks": r.get("checks", {}),
        "selections": r["selections"],
        "result": r.get("result"),
        "void": r.get("void"),
        "cancel": r.get("cancel"),
        "error": r.get("error"),
        "events": list(r.get("events", [])[-20:]),
        "last_reports": r.get("last_reports", []),
    }
    if not brief:
        view["endpoints"] = [
            _serialize_endpoint(r["endpoints"][sel["machine_id"]]) for sel in r["selections"]
        ]
    else:
        view["endpoint_summary"] = [
            {
                "machine_id": sel["machine_id"],
                "status": r["endpoints"][sel["machine_id"]]["status"],
                "last_revision": (
                    r["endpoints"][sel["machine_id"]]["last_ok"].get("revision")
                    if r["endpoints"][sel["machine_id"]]["last_ok"]
                    else None
                ),
                "last_error_code": (
                    r["endpoints"][sel["machine_id"]]["last_error"].get("code")
                    if r["endpoints"][sel["machine_id"]]["last_error"]
                    else None
                ),
            }
            for sel in r["selections"]
        ]
    return view


# 进程级单例（与 app.server.STORE 同样的内存态假设）
HASH_MANAGER = HashRoundManager()
