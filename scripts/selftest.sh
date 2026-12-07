#!/usr/bin/env bash
# 一键自测：pytest 全部用例（含 HashKV 核对）+ 起工作台 + 起 HashKV 样例 +
# HTTP 换机冒烟 + HashKV 三场景端到端冒烟（追平 / 压缩错开 / 核对中移除）。
# 用法：bash scripts/selftest.sh [工作台端口] [样例端口]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${1:-${SELFTEST_PORT:-18000}}"
SIM_PORT="${2:-${HASH_SIM_PORT:-12379}}"
BASE="http://127.0.0.1:${PORT}"
SIM_BASE="http://127.0.0.1:${SIM_PORT}"

# 可选：若依赖被安装在可写的隔离用户站点（例如本开发沙箱的 /tmp/pyhome），
# 加入 PYTHONPATH；标准环境（已 pip install -r requirements-dev.txt）下该目录不存在，无影响。
for pydir in /tmp/pyhome/.local/lib/python3.*/site-packages; do
  if [ -d "$pydir" ]; then
    export PYTHONPATH="${pydir}${PYTHONPATH:+:${PYTHONPATH}}"
  fi
done

PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; done
}
trap cleanup EXIT

echo "=================================================================="
echo "[1/4] Python 单元 + Flask 接口测试 (pytest，含 tests/test_hashcheck.py)"
echo "=================================================================="
python3 -m pytest tests/ -q

echo
echo "=================================================================="
echo "[2/4] 启动 HashKV 本地回包样例 (${SIM_BASE})"
echo "=================================================================="
python3 sim/hashkv_sim.py --host 127.0.0.1 --port "$SIM_PORT" \
  --scenario aligned --auto 0 >"/tmp/etcd-hashsim-selftest-${SIM_PORT}.log" 2>&1 &
SIM_PID=$!
PIDS+=("$SIM_PID")
curl -sf --retry 30 --retry-connrefused --retry-delay 1 "${SIM_BASE}/sim/health" >/dev/null
echo "hashkv-sim ready (pid ${SIM_PID})"

echo
echo "=================================================================="
echo "[3/4] 启动临时工作台 python run.py (${BASE})"
echo "=================================================================="
PORT="$PORT" HOST=127.0.0.1 HASHKV_SIM_BASE="${SIM_BASE}" \
  python3 run.py >"/tmp/etcd-assistant-selftest-${PORT}.log" 2>&1 &
SRV_PID=$!
PIDS+=("$SRV_PID")

# 等待健康检查（curl 自带重试，避免固定 sleep）
curl -sf --retry 30 --retry-connrefused --retry-delay 1 "${BASE}/api/health" >/dev/null

echo
echo "=================================================================="
echo "[3b] 换机 Runbook HTTP 端到端冒烟 (scripts/http_smoke.py)"
echo "=================================================================="
python3 scripts/http_smoke.py "${BASE}"

echo
echo "=================================================================="
echo "[4/4] HashKV 三场景 HTTP 端到端冒烟 (scripts/hash_smoke.py)"
echo "  追平 / 压缩错开 / 核对中移除 / 分歧 / 到期列错"
echo "=================================================================="
python3 scripts/hash_smoke.py "${BASE}" "${SIM_BASE}"

echo
echo "SELFTEST ALL PASSED (app ${PORT} / sim ${SIM_PORT})"
