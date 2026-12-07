"""etcd 3.6 ``HashKV`` 摘要客户端（只读）。

etcd 3.6 的 ``Maintenance/HashKV`` 是 gRPC 接口，请求/响应契约为::

    message HashKVRequest { int64 revision = 1; }
    message HashKVResponse {
      ResponseHeader header = 1;   // cluster_id / member_id / revision / raft_term
      uint32 hash = 2;             // 该成员在指定修订上的 KV 摘要
      int64 compact_revision = 3;  // 发起哈希时该成员的压缩修订
    }

    // revision=0 表示取各成员当前修订；revision>0 时对历史修订求哈希，
    // 若该修订已被压缩，etcd 返回 mvcc: required revision has been compacted。

本工作台在离线演练中不直接连真实 etcd，而是通过 Compose 启动
``sim/hashkv_sim.py`` —— 一个用 HTTP+JSON 复刻同一组字段与错误语义的本地样例，
路径为 ``POST {endpoint}/v3/maintenance/hashkv``。对真实 etcd 接入时，只需把
:func:`hashkv_request` 的传输替换为 gRPC 调用（字段映射保持不变），上层
``app.hashcheck`` 的搜索与门禁逻辑无需改动。

仅使用标准库，便于在精简镜像与离线环境运行。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

HASHKV_PATH = "/v3/maintenance/hashkv"
DEFAULT_TIMEOUT = 2.0
USER_AGENT = "etcd-replacement-assistant/1.1 (hashkv-client)"


class HashKVError(Exception):
    """一次 HashKV 调用失败（网络、HTTP 错误或 etcd 语义错误）。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: Optional[int] = None,
        compact_revision: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.compact_revision = compact_revision

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "http_status": self.http_status,
            "compact_revision": self.compact_revision,
        }


def _classify_http_error(status: int, payload: Any, body_text: str) -> HashKVError:
    """把样例/网关返回的错误体归类为稳定错误码。"""
    code = None
    message = body_text[:300] or f"HashKV 请求失败（HTTP {status}）"
    compact_rev = None
    if isinstance(payload, dict):
        err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        code = err.get("error_code") or err.get("code")
        message = err.get("message") or payload.get("message") or message
        compact_rev = err.get("compact_revision")
        if compact_rev is None:
            compact_rev = payload.get("compact_revision")
    text = str(message)
    if not code:
        if "compacted" in text.lower():
            code = "HASH_COMPACTED"
        elif "future" in text.lower():
            code = "HASH_FUTURE_REV"
        elif status == 404:
            code = "HASH_NOT_FOUND"
        elif status == 503:
            code = "HASH_UNAVAILABLE"
        else:
            code = f"HTTP_{status}"
    try:
        compact_rev = int(compact_rev) if compact_rev is not None else None
    except (TypeError, ValueError):
        compact_rev = None
    return HashKVError(str(code), text, http_status=status, compact_revision=compact_rev)


def hashkv_request(endpoint: str, revision: int, timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """向一个客户端地址发起 ``HashKV(revision)``。

    ``endpoint`` 是成员的预设客户端基地址（例如
    ``http://hashkv-sim:2379/m/old-a1`` 或 ``http://10.10.1.11:2379``），
    函数会拼接标准 HashKV 路径。成功时返回规范化摘要::

        {"cluster_id": str, "member_id": str, "revision": int,
         "raft_term": int|None, "hash": int(0..2^32-1),
         "compact_revision": int}
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise HashKVError("BAD_ENDPOINT", "客户端地址为空")
    base = endpoint.strip().rstrip("/")
    url = base + HASHKV_PATH
    try:
        rev = int(revision)
    except (TypeError, ValueError):
        raise HashKVError("BAD_REVISION", f"非法修订号：{revision!r}")
    if rev < 0:
        raise HashKVError("BAD_REVISION", f"修订号不能为负：{rev}")

    body = json.dumps({"revision": rev}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b""
        status = exc.code
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        raise _classify_http_error(status, payload, raw.decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise HashKVError(
            "ENDPOINT_UNREACHABLE",
            f"无法连接端点 {base}：{reason}",
        )

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HashKVError("BAD_RESPONSE", f"端点返回了无法解析的 JSON：{exc}")

    if not isinstance(data, dict):
        raise HashKVError("BAD_RESPONSE", "HashKV 响应不是 JSON 对象")
    header = data.get("header")
    if not isinstance(header, dict):
        raise HashKVError("BAD_RESPONSE", "HashKV 响应缺少 header（etcd 3.6 ResponseHeader）")

    try:
        return {
            # uint64 id 统一转字符串，避免前端 JS Number 精度问题
            "cluster_id": str(header.get("cluster_id") if header.get("cluster_id") is not None else ""),
            "member_id": str(header.get("member_id") if header.get("member_id") is not None else ""),
            "revision": int(header.get("revision") or 0),
            "raft_term": (int(header["raft_term"]) if header.get("raft_term") is not None else None),
            "hash": int(data.get("hash") or 0) & 0xFFFFFFFF,
            "compact_revision": int(data.get("compact_revision") or 0),
        }
    except (TypeError, ValueError) as exc:
        raise HashKVError("BAD_RESPONSE", f"HashKV 响应字段类型非法：{exc}")
