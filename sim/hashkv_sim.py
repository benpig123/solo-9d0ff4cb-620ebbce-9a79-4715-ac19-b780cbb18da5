"""etcd 3.6 HashKV 本地回包样例（纯标准库 HTTP 服务）。

用途
----
换机工作台的 HashKV 核对功能在离线/演练环境中需要一个「能模拟回包」的本地
样例。本服务复刻 etcd 3.6 ``Maintenance/HashKV`` 的响应字段与关键错误语义：

- ``POST /m/<member_key>/v3/maintenance/hashkv``，body ``{"revision": R}``；
  R=0 取当前修订，R>0 取历史修订。
- 成功响应 ``{"header": {cluster_id, member_id, revision, raft_term},
  "hash": uint32, "compact_revision": int64}``，与 etcd 3.6 gRPC
  ``HashKVResponse`` 字段一一对应（传输为 HTTP+JSON 形态）。
- 修订未来 -> 400 ``HASH_FUTURE_REV``；修订已压缩 -> 409 ``HASH_COMPACTED``；
  未知成员 -> 404 ``UNKNOWN_MEMBER``；可注入 503 故障。

内置可脚本化场景（也可用 ``POST /sim/control`` 随时切换/驱动）：

- ``aligned``：三成员头修订 120、压缩修订 40、KV 内容一致（happy path）；
- ``catchup_lag``：old-b1 头修订停在 80（低于默认下限 100），可调用
  ``catch_up`` 让其追平到 120 —— 自测「追平」；
- ``compact_stagger``：三成员压缩修订 100/90/95 错开，可调用
  ``compact_converge`` 对齐到 100 —— 自测「压缩错开」；
- ``divergent``：old-b1 的 KV 摘要与其他成员不同 —— 自测「键值分歧」结论；
- ``cluster_mismatch`` / ``member_dup``：身份门禁失败；
- ``compacted``：自动把 old-a1 压缩推进到 115，制造「所查修订已压缩」。

``GET /`` 是样例自带的中文控制台，可在网页上切换场景、驱动追平/压缩对齐、
注入分歧与故障，并实时查看各成员修订进度。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

# 标准场景配置中的 6 台机器 -> 模拟 etcd member_id（确定性小整数，便于阅读；
# 真实 etcd 的 member_id 是随机 uint64，工作台只做两两不同判断）。
MEMBER_IDS: Dict[str, int] = {
    "old-a1": 101,
    "old-b1": 102,
    "old-c1": 103,
    "new-a2": 201,
    "new-b2": 202,
    "new-c2": 203,
}
# "ETCDSIM1" 的 ASCII uint64，作为模拟集群的 cluster_id。
CLUSTER_ID = int("4554434453494d31", 16)
HIST_REV = 120
DEFAULT_COMPACT = 40

SCENARIOS = (
    "aligned",
    "catchup_lag",
    "compact_stagger",
    "divergent",
    "cluster_mismatch",
    "member_dup",
    "compacted",
)


def build_writes() -> List[Tuple[int, str, str]]:
    """生成 1..HIST_REV 的确定性写历史（同一逻辑日志，所有正常成员共享）。"""
    writes: List[Tuple[int, str, str]] = []
    for rev in range(1, HIST_REV + 1):
        key = f"/registry/k{(rev * 7) % 24:02d}"
        value = f"v{rev}-{(rev * 13) % 97:02d}"
        writes.append((rev, key, value))
    return writes


def digest_for(snapshot: Dict[str, str]) -> int:
    """对 KV 快照计算稳定 uint32 摘要（用 CRC32 占位 etcd 的自研 hash）。"""
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False)
    return zlib.crc32(canonical.encode("utf-8")) & 0xFFFFFFFF


class Simulator:
    """模拟集群状态 + 场景脚本 + 控制动作；所有方法线程安全。"""

    def __init__(self, scenario: str = "aligned", auto: bool = False) -> None:
        self.lock = threading.RLock()
        self.auto = auto
        self.control_log: List[Dict[str, Any]] = []
        self.state = self._fresh_state(scenario)
        self._stop = threading.Event()
        self._auto_thread: Optional[threading.Thread] = None
        if auto:
            self._auto_thread = threading.Thread(target=self._auto_loop, daemon=True,
                                                 name="hashsim-auto")
            self._auto_thread.start()

    # ---------- 状态初始化 ----------

    def _fresh_state(self, scenario: str) -> Dict[str, Any]:
        members: Dict[str, Dict[str, Any]] = {}
        for key, mid in MEMBER_IDS.items():
            members[key] = {
                "member_id": mid,
                "head": HIST_REV,
                "compact": DEFAULT_COMPACT,
                "divergent": False,
                "diverge_rev": HIST_REV,
                "fault": "none",  # none | http503
                "cluster_override": None,
                "id_override": None,
            }
        state: Dict[str, Any] = {
            "scenario": scenario if scenario in SCENARIOS else "aligned",
            "cluster_id": CLUSTER_ID,
            "writes": build_writes(),
            "members": members,
            "started_mono": time.monotonic(),
            "auto_script": [],
        }
        self._apply_scenario_locked(state, state["scenario"])
        return state

    def _apply_scenario_locked(self, state: Dict[str, Any], scenario: str) -> None:
        m = state["members"]
        # 先重置为基线
        for mem in m.values():
            mem.update(head=HIST_REV, compact=DEFAULT_COMPACT, divergent=False,
                       diverge_rev=HIST_REV, fault="none",
                       cluster_override=None, id_override=None)
        state["auto_script"] = []
        if scenario == "catchup_lag":
            m["old-b1"]["head"] = 80
            for mem in m.values():
                mem["compact"] = 20
            state["auto_script"] = [
                {"at": 2.5, "action": "catch_up", "member": "old-b1", "done": False},
            ]
        elif scenario == "compact_stagger":
            m["old-a1"]["compact"] = 100
            m["old-b1"]["compact"] = 90
            m["old-c1"]["compact"] = 95
            state["auto_script"] = [
                {"at": 3.5, "action": "compact_converge", "done": False},
            ]
        elif scenario == "divergent":
            m["old-b1"]["divergent"] = True
        elif scenario == "cluster_mismatch":
            m["old-b1"]["cluster_override"] = CLUSTER_ID ^ 0xFFFF
        elif scenario == "member_dup":
            m["old-b1"]["id_override"] = MEMBER_IDS["old-a1"]
        elif scenario == "compacted":
            state["auto_script"] = [
                {"at": 1.5, "action": "compact_set", "member": "old-a1",
                 "revision": 115, "done": False},
            ]

    # ---------- 自动脚本 ----------

    def _auto_loop(self) -> None:
        while not self._stop.wait(0.25):
            with self.lock:
                elapsed = time.monotonic() - self.state["started_mono"]
                for step in self.state["auto_script"]:
                    if not step.get("done") and elapsed >= float(step["at"]):
                        step["done"] = True
                        self._apply_control_locked({k: v for k, v in step.items() if k != "done"})

    def close(self) -> None:
        self._stop.set()

    # ---------- 控制动作 ----------

    def control(self, body: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            result = self._apply_control_locked(body)
            self.control_log.append({"at": time.strftime("%H:%M:%S"), **body})
            if len(self.control_log) > 50:
                del self.control_log[: len(self.control_log) - 50]
            return result

    def _apply_control_locked(self, body: Dict[str, Any]) -> Dict[str, Any]:
        action = str(body.get("action") or "")
        if action == "reset" or action == "scenario":
            scenario = str(body.get("scenario") or "aligned")
            self.state = self._fresh_state(scenario)
            return {"ok": True, "action": "reset", "scenario": scenario}

        state = self.state
        members = state["members"]
        if action == "catch_up":
            key = str(body.get("member") or "old-b1")
            if key not in members:
                raise ControlError(404, "UNKNOWN_MEMBER", f"未知成员：{key}")
            target = int(body.get("revision") or HIST_REV)
            members[key]["head"] = max(members[key]["head"], target)
            return {"ok": True, "action": "catch_up", "member": key,
                    "head": members[key]["head"]}
        if action == "catch_up_all":
            for mem in members.values():
                mem["head"] = HIST_REV
            return {"ok": True, "action": "catch_up_all"}
        if action == "compact_converge":
            target = max(mem["compact"] for mem in members.values())
            for mem in members.values():
                mem["compact"] = target
            return {"ok": True, "action": "compact_converge", "compact": target}
        if action == "compact_set":
            key = str(body.get("member") or "old-a1")
            if key not in members:
                raise ControlError(404, "UNKNOWN_MEMBER", f"未知成员：{key}")
            rev = int(body.get("revision") or 0)
            if not (0 <= rev <= members[key]["head"]):
                raise ControlError(400, "BAD_REVISION",
                                    f"压缩修订必须在 0..head({members[key]['head']}) 之间")
            members[key]["compact"] = rev
            return {"ok": True, "action": "compact_set", "member": key, "compact": rev}
        if action == "divergence":
            key = str(body.get("member") or "old-b1")
            if key not in members:
                raise ControlError(404, "UNKNOWN_MEMBER", f"未知成员：{key}")
            members[key]["divergent"] = bool(body.get("on", True))
            return {"ok": True, "action": "divergence", "member": key,
                    "divergent": members[key]["divergent"]}
        if action == "identity":
            mode = str(body.get("mode") or "normal")
            for key in ("old-a1", "old-b1", "old-c1"):
                members[key]["cluster_override"] = None
                members[key]["id_override"] = None
            if mode == "cluster_mismatch":
                members["old-b1"]["cluster_override"] = CLUSTER_ID ^ 0xFFFF
            elif mode == "member_dup":
                members["old-b1"]["id_override"] = MEMBER_IDS["old-a1"]
            elif mode != "normal":
                raise ControlError(400, "BAD_MODE", f"未知身份模式：{mode}")
            return {"ok": True, "action": "identity", "mode": mode}
        if action == "fault":
            mode = str(body.get("mode") or "none")
            key = body.get("member")
            targets = [str(key)] if key else list(members.keys())
            for k in targets:
                if k not in members:
                    raise ControlError(404, "UNKNOWN_MEMBER", f"未知成员：{k}")
                members[k]["fault"] = "http503" if mode == "http503" else "none"
            return {"ok": True, "action": "fault", "mode": mode, "members": targets}
        if action == "advance":
            n = max(1, min(100, int(body.get("n") or 1)))
            for _ in range(n):
                rev = state["writes"][-1][0] + 1 if state["writes"] else 1
                state["writes"].append((rev, f"/registry/k{(rev * 7) % 24:02d}",
                                        f"v{rev}-{(rev * 13) % 97:02d}"))
            for mem in members.values():
                mem["head"] = state["writes"][-1][0]
            return {"ok": True, "action": "advance", "head": state["writes"][-1][0]}
        raise ControlError(400, "UNKNOWN_ACTION", f"未知控制动作：{action}")

    # ---------- HashKV 语义 ----------

    def hashkv(self, key: str, revision: int) -> Tuple[int, Dict[str, Any]]:
        """返回 (http_status, response_json_or_error)。"""
        with self.lock:
            state = self.state
            members = state["members"]
            if key not in members:
                return 404, {"ok": False, "error_code": "UNKNOWN_MEMBER",
                             "message": f"模拟样例中没有成员路由 /m/{key}（可选：{', '.join(MEMBER_IDS)}）"}
            mem = members[key]
            if mem["fault"] == "http503":
                return 503, {"ok": False, "error_code": "SIM_FAULT",
                             "message": f"模拟成员 {key} 被注入 503 故障"}

            requested = int(revision or 0)
            effective = requested if requested > 0 else int(mem["head"])
            head = int(mem["head"])
            compact = int(mem["compact"])

            if effective > head:
                return 400, {
                    "ok": False,
                    "error_code": "HASH_FUTURE_REV",
                    "message": (f"etcdserver: requested revision {effective} is future; "
                                f"member {key} head revision is {head}"),
                    "requested_revision": requested,
                    "head_revision": head,
                }
            if effective <= compact:
                return 409, {
                    "ok": False,
                    "error_code": "HASH_COMPACTED",
                    "message": (f"etcdserver: mvcc: required revision has been compacted "
                                f"(requested={effective}, compact_revision={compact})"),
                    "compact_revision": compact,
                }

            snapshot: Dict[str, str] = {}
            for rev, k, v in state["writes"]:
                if rev <= effective:
                    snapshot[k] = v
            if mem["divergent"] and int(mem["diverge_rev"]) <= effective:
                snapshot["/registry/diverge"] = f"DIFF-{key}@{effective}"
            h = digest_for(snapshot)
            resp = {
                "header": {
                    "cluster_id": mem["cluster_override"] if mem["cluster_override"] is not None
                    else state["cluster_id"],
                    "member_id": mem["id_override"] if mem["id_override"] is not None
                    else mem["member_id"],
                    "revision": effective,
                    "raft_term": 7,
                },
                "hash": h,
                "compact_revision": compact,
                # 以下两个字段仅为样例控制台/自测提供便利，真实 etcd 响应没有：
                "_sim_member": key,
                "_sim_snapshot_keys": len(snapshot),
            }
            return 200, resp

    def state_view(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "ok": True,
                "service": "etcd-hashkv-sim",
                "scenario": self.state["scenario"],
                "auto": self.auto,
                "cluster_id": self.state["cluster_id"],
                "cluster_id_hex": hex(self.state["cluster_id"]),
                "history_revision": self.state["writes"][-1][0] if self.state["writes"] else 0,
                "members": [
                    {
                        "key": key,
                        "member_id": mem["member_id"],
                        "member_id_hex": hex(mem["member_id"]),
                        "head_revision": mem["head"],
                        "compact_revision": mem["compact"],
                        "divergent": mem["divergent"],
                        "fault": mem["fault"],
                        "cluster_override": mem["cluster_override"],
                        "id_override": mem["id_override"],
                    }
                    for key, mem in self.state["members"].items()
                ],
                "control_log": list(self.control_log[-15:]),
            }


class ControlError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


HASHKV_PATH_RE = re.compile(r"^/m/(?P<key>[^/]+)/v3/maintenance/hashkv/?$")
CONSOLE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>etcd 3.6 HashKV 本地回包样例 · 控制台</title>
<style>
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       background:#0f172a;color:#e2e8f0;margin:0;padding:24px;}
  h1{font-size:20px;margin:0 0 4px;} .sub{color:#93c5fd;font-size:13px;margin-bottom:18px;}
  .card{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:16px 18px;margin-bottom:16px;}
  h2{font-size:15px;margin:0 0 12px;color:#bfdbfe;}
  button{border:1px solid #475569;background:#334155;color:#f1f5f9;border-radius:8px;
         padding:7px 13px;font-size:13px;cursor:pointer;margin:0 8px 8px 0;}
  button:hover{border-color:#60a5fa;background:#3b4a63;}
  button.primary{background:#1d4ed8;border-color:#1d4ed8;} button.primary:hover{background:#1e40af;}
  button.warn{background:#b45309;border-color:#b45309;} button.danger{background:#b91c1c;border-color:#b91c1c;}
  table{width:100%;border-collapse:collapse;font-size:13px;}
  th,td{border-bottom:1px solid #334155;padding:7px 8px;text-align:left;white-space:nowrap;}
  th{color:#94a3b8;font-size:12px;} code{color:#86efac;}
  .pill{border-radius:999px;padding:1px 9px;font-size:11px;font-weight:700;}
  .pill.ok{background:#14532d;color:#86efac;} .pill.bad{background:#7f1d1d;color:#fca5a5;}
  .pill.warn{background:#78350f;color:#fcd34d;}
  #log{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:#cbd5e1;max-height:160px;overflow:auto;}
  .muted{color:#94a3b8;font-size:12px;}
</style></head>
<body>
  <h1>🧪 etcd 3.6 HashKV 本地回包样例</h1>
  <div class="sub">模拟 3–6 成员集群的 <code>POST /m/&lt;member_key&gt;/v3/maintenance/hashkv</code>；
  工作台通过 Compose 服务名 <code>http://hashkv-sim:2379</code> 访问。本控制台用于编排自测场景。</div>

  <div class="card">
    <h2>场景（重置全部成员状态）</h2>
    <button class="primary" onclick="ctrl({action:'reset',scenario:'aligned'})">aligned 全部一致</button>
    <button onclick="ctrl({action:'reset',scenario:'catchup_lag'})">catchup_lag 成员落后</button>
    <button onclick="ctrl({action:'reset',scenario:'compact_stagger'})">compact_stagger 压缩错开</button>
    <button class="warn" onclick="ctrl({action:'reset',scenario:'divergent'})">divergent 摘要分歧</button>
    <button onclick="ctrl({action:'reset',scenario:'cluster_mismatch'})">cluster_mismatch 异集群</button>
    <button onclick="ctrl({action:'reset',scenario:'member_dup'})">member_dup 成员重复</button>
    <button onclick="ctrl({action:'reset',scenario:'compacted'})">compacted 修订被压缩</button>
  </div>

  <div class="card">
    <h2>过程驱动（配合工作台核对轮次）</h2>
    <button class="primary" onclick="ctrl({action:'catch_up',member:'old-b1'})">让 old-b1 追平到 120</button>
    <button class="primary" onclick="ctrl({action:'catch_up_all'})">全部追平</button>
    <button class="primary" onclick="ctrl({action:'compact_converge'})">压缩修订对齐</button>
    <button onclick="ctrl({action:'compact_set',member:'old-a1',revision:115})">把 old-a1 压缩到 115</button>
    <button class="warn" onclick="ctrl({action:'divergence',member:'old-b1',on:true})">注入 old-b1 分歧</button>
    <button onclick="ctrl({action:'divergence',member:'old-b1',on:false})">解除分歧</button>
    <button class="danger" onclick="ctrl({action:'fault',mode:'http503'})">全部注入 503</button>
    <button onclick="ctrl({action:'fault',mode:'none'})">清除故障</button>
  </div>

  <div class="card">
    <h2>集群状态 <span class="muted" id="scenario"></span></h2>
    <div style="overflow-x:auto"><table>
      <thead><tr><th>成员 key</th><th>member_id</th><th>头修订 head</th><th>压缩修订 compact</th>
      <th>分歧</th><th>故障</th><th>身份覆盖</th></tr></thead>
      <tbody id="members"></tbody>
    </table></div>
    <p class="muted" style="margin-bottom:0">HashKV 示例：
      <code>curl -s -X POST http://localhost:2379/m/old-a1/v3/maintenance/hashkv -d '{"revision":0}'</code></p>
  </div>

  <div class="card">
    <h2>控制记录</h2><div id="log"></div>
  </div>

<script>
async function ctrl(body){
  try{
    const r = await fetch('/sim/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const d = await r.json();
    if(!r.ok){ alert('控制失败：'+(d.message||r.status)); }
  }catch(e){ alert('请求失败：'+e); }
  refresh();
}
function pill(ok,text,cls){ return '<span class="pill '+cls+'">'+text+'</span>'; }
async function refresh(){
  try{
    const s = await (await fetch('/sim/state')).json();
    document.getElementById('scenario').textContent = '· 当前场景 '+s.scenario+' · cluster '+s.cluster_id_hex+' · 历史修订 '+s.history_revision;
    document.getElementById('members').innerHTML = s.members.map(m=>{
      const idov = m.cluster_override?('cluster='+m.cluster_override.toString(16)):(m.id_override?('member='+m.id_override):'—');
      return '<tr><td><code>'+m.key+'</code></td><td>'+m.member_id+' <span class="muted">'+m.member_id_hex+'</span></td>'+
        '<td>'+m.head_revision+'</td><td>'+m.compact_revision+'</td>'+
        '<td>'+(m.divergent?pill(false,'分歧','bad'):pill(true,'一致','ok'))+'</td>'+
        '<td>'+(m.fault!=='none'?pill(false,m.fault,'bad'):'<span class="muted">none</span>')+'</td>'+
        '<td class="muted">'+idov+'</td></tr>';
    }).join('');
    document.getElementById('log').innerHTML = (s.control_log||[]).slice().reverse()
      .map(e=>'<div>'+e.at+' · '+JSON.stringify(e)+'</div>').join('');
  }catch(e){ /* 服务未就绪时静默 */ }
}
refresh(); setInterval(refresh, 1000);
</script>
</body></html>"""


def make_handler(sim: Simulator) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version = "HashKVSim/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
            return

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str, status: int = 200) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path in ("/", "/console", "/sim/console"):
                self._send_html(CONSOLE_HTML)
                return
            if path == "/sim/health":
                self._send_json(200, {"ok": True, "service": "etcd-hashkv-sim",
                                       "scenario": sim.state_view()["scenario"]})
                return
            if path == "/sim/state":
                self._send_json(200, sim.state_view())
                return
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self._send_json(404, {"ok": False, "error_code": "NOT_FOUND",
                                   "message": f"未知路径：{path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/sim/control":
                try:
                    result = sim.control(self._read_json())
                    self._send_json(200, {"ok": True, **result})
                except ControlError as exc:
                    self._send_json(exc.status, {"ok": False, "error_code": exc.code,
                                                 "message": exc.message})
                except Exception as exc:  # pragma: no cover
                    self._send_json(500, {"ok": False, "error_code": "INTERNAL",
                                           "message": str(exc)})
                return

            match = HASHKV_PATH_RE.match(path)
            key: Optional[str] = match.group("key") if match else None
            if key is None and path == "/v3/maintenance/hashkv":
                qs = parse_qs(parsed.query)
                key = (qs.get("member") or ["old-a1"])[0]
            if key is None:
                self._send_json(404, {"ok": False, "error_code": "NOT_FOUND",
                                      "message": f"未知 HashKV 路径：{path}；"
                                                 "请使用 /m/<member_key>/v3/maintenance/hashkv"})
                return
            body = self._read_json()
            revision = body.get("revision", 0)
            try:
                revision = int(revision or 0)
            except (TypeError, ValueError):
                self._send_json(400, {"ok": False, "error_code": "BAD_REVISION",
                                      "message": f"revision 必须是整数：{revision!r}"})
                return
            status, payload = sim.hashkv(key, revision)
            self._send_json(status, payload)

    return Handler


def create_server(host: str = "0.0.0.0", port: int = 2379,
                  scenario: str = "aligned", auto: bool = False
                  ) -> Tuple[ThreadingHTTPServer, Simulator]:
    sim = Simulator(scenario=scenario, auto=auto)
    httpd = ThreadingHTTPServer((host, port), make_handler(sim))
    httpd.daemon_threads = True
    return httpd, sim


def main() -> None:
    parser = argparse.ArgumentParser(description="etcd 3.6 HashKV 本地回包样例")
    parser.add_argument("--host", default=os.environ.get("SIM_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SIM_PORT", "2379")))
    parser.add_argument("--scenario", default=os.environ.get("SIM_SCENARIO", "aligned"),
                        choices=SCENARIOS)
    parser.add_argument("--auto", type=int, default=int(os.environ.get("SIM_AUTO", "1")),
                        help="是否启用场景自动时间线（1/0）")
    args = parser.parse_args()

    httpd, sim = create_server(args.host, args.port, args.scenario, bool(args.auto))
    print(f"[hashkv-sim] etcd 3.6 HashKV 回包样例监听 http://{args.host}:{args.port}",
          flush=True)
    print(f"[hashkv-sim] 初始场景={args.scenario} 自动时间线={bool(args.auto)}；"
          f"控制台 http://{args.host}:{args.port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sim.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
