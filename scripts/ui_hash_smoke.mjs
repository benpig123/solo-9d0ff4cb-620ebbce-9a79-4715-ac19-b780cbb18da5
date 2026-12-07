// HashKV 工作台的 jsdom UI 冒烟：加载真实运行中的工作台首页与 app.js，
// 从网页点击走通「一致核对」与「核对中移除 -> 作废」两条主流程，并监听未捕获错误。
//
// 用法（jsdom 为可选依赖，不纳入 Python selftest）：
//   1) 另起目录安装 jsdom： mkdir -p /tmp/uitest && cd /tmp/uitest && npm i jsdom@24
//   2) JSDOM_PATH=/tmp/uitest/node_modules/jsdom \
//      node scripts/ui_hash_smoke.mjs [APP_BASE] [SIM_BASE]
// 或在能解析到 jsdom 的环境直接： node scripts/ui_hash_smoke.mjs
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const JSDOM_PATH = process.env.JSDOM_PATH || "jsdom";
const { JSDOM } = require(JSDOM_PATH);

const APP_BASE = process.argv[2] || "http://127.0.0.1:18000";
const SIM_BASE = process.argv[3] || "http://127.0.0.1:12379";
const failures = [];
const check = (name, cond, detail = "") => {
  console.log(`[${cond ? "PASS" : "FAIL"}] ${name}${cond ? "" : " -- " + detail}`);
  if (!cond) failures.push(name + (detail ? `: ${detail}` : ""));
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, { timeout = 12000, interval = 100, label = "condition" } = {}) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    try { last = fn(); if (last) return last; } catch (e) { last = e; }
    await sleep(interval);
  }
  throw new Error(`等待超时：${label}；last=${String(last).slice(0, 300)}`);
}

async function simPost(action, payload = {}) {
  const r = await fetch(`${SIM_BASE}/sim/control`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, ...payload }),
  });
  if (!r.ok) throw new Error(`sim control ${action} HTTP ${r.status}`);
  return r.json();
}

const htmlResp = await fetch(`${APP_BASE}/`);
const html = await htmlResp.text();
const windowErrors = [];
const dom = new JSDOM(html, {
  url: `${APP_BASE}/`,
  runScripts: "dangerously",
  resources: "usable",
  pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = (input, init) => {
      const url = typeof input === "string" ? new URL(input, window.location.href).href : input.url;
      return globalThis.fetch(url, init);
    };
    window.Element.prototype.scrollIntoView = function () {};
    window.addEventListener("error", (e) => windowErrors.push(String(e.message || e.error)));
    window.addEventListener("unhandledrejection", (e) => windowErrors.push("unhandledrejection: " + String(e.reason)));
  },
});
const { window } = dom;
const doc = window.document;

try {
  // 等待 app.js 初始化并自动载入 standard 示例到表单（6 台机器）
  await waitFor(() => doc.querySelectorAll("#machine-rows tr").length === 6,
    { label: "示例表单载入 6 行" });
  check("首屏自动载入 standard 示例（6 台机器）", doc.querySelectorAll("#machine-rows tr").length === 6);
  await waitFor(() => doc.querySelectorAll("#example-bar .example-btn").length >= 4,
    { label: "示例按钮" });

  // 重置样例为 aligned
  await simPost("reset", { scenario: "aligned" });

  // 生成会话
  doc.getElementById("btn-generate").click();
  await waitFor(() => !doc.getElementById("workbench").hidden, { label: "工作台出现" });
  await waitFor(() => doc.querySelectorAll("#hash-member-picker .hash-member-row").length === 3,
    { label: "Hash 选择器列出 3 台已加入旧成员" });
  const checks = Array.from(doc.querySelectorAll(".hash-member-checkbox"));
  check("默认勾选 3 台已加入成员", checks.length === 3 && checks.every((c) => c.checked),
    `checked=${checks.map((c) => c.checked).join(",")}`);
  const firstSelect = doc.querySelector(".hash-endpoint-select");
  check("每台成员有预设客户端地址下拉（样例+录入地址）",
    firstSelect.options.length === 2 && firstSelect.value === "sample",
    `options=${firstSelect.options.length} value=${firstSelect.value}`);
  const sampleOpt = firstSelect.querySelector('option[value="sample"]');
  check("样例预设地址指向 hashkv-sim/本机样例的 /m/<id> 路由",
    sampleOpt.textContent.includes("/m/old-a1") && sampleOpt.textContent.includes("12379"),
    sampleOpt.textContent);

  // 发起第一次核对（aligned -> 一致）
  doc.getElementById("hash-min-rev").value = "100";
  doc.getElementById("hash-deadline").value = "10";
  doc.getElementById("btn-hash-start").click();
  await waitFor(() => doc.querySelector("#hash-round-panel .hash-banner-ok"),
    { timeout: 12000, label: "一致结果横幅" });
  check("网页显示绿色「摘要一致」结论",
    doc.querySelector(".hash-banner-ok").textContent.includes("摘要一致"));
  check("五项门禁全部 ✓", doc.querySelectorAll("#hash-round-panel .hash-gate.ok").length === 5,
    `ok gates=${doc.querySelectorAll(".hash-gate.ok").length}`);
  check("结果摘要表列出 3 个成员摘要",
    doc.querySelectorAll(".hash-digest-table tbody tr").length === 3);
  check("端点表 3 行均成功回报",
    doc.querySelectorAll("#hash-round-panel .hash-ep-row.ok").length === 3);
  const panelText = doc.getElementById("hash-round-panel").textContent;
  check("结果展示核对修订 R=120 与压缩修订 C=40",
    panelText.includes("R=120") && panelText.includes("C=40"), panelText.slice(0, 200));
  await waitFor(() => Number(doc.getElementById("hash-history-count").textContent) >= 1,
    { label: "历史轮次计数刷新" });
  check("历史核对轮次已记录", doc.getElementById("hash-history-list").querySelectorAll(".hash-history-item").length >= 1);

  // ---- 第二条流程：压缩错开下发起长轮次，网页上逐确认 A 单元前三步，再确认移除 ----
  await simPost("reset", { scenario: "compact_stagger" });
  // 重新生成同配置会话（新会话 id -> 选择器重置为默认三台旧成员）。
  // 注意：必须等会话 id 文案切换到新会话，不能只等 12 条时间线（旧会话也有 12 条）。
  const oldSidText = doc.getElementById("session-id").textContent;
  doc.getElementById("btn-generate").click();
  await waitFor(() => doc.getElementById("session-id").textContent !== oldSidText
    && doc.getElementById("session-id").textContent.includes("…"),
    { timeout: 10000, label: "新会话 id 渲染" });
  await waitFor(() => doc.querySelectorAll("#hash-member-picker .hash-member-checkbox:checked").length === 3,
    { label: "新会话默认勾选" });

  const doneCount = () => doc.querySelectorAll("#plan-timeline .step-item.done").length;
  const clickActiveSuccess = async () => {
    const before = doneCount();
    const btn = await waitFor(() => doc.querySelector("#plan-timeline .step-item.active [data-act='confirm'][data-outcome='success']"),
      { label: "当前活动步骤确认按钮" });
    btn.click();
    // 等确认响应回来、时间线重渲染、完成数 +1
    await waitFor(() => doneCount() === before + 1, { timeout: 8000, label: "步骤确认后完成数增加" });
    await sleep(120);
  };
  await clickActiveSuccess(); // add_learner new-a2
  await clickActiveSuccess(); // wait_catchup
  await clickActiveSuccess(); // promote
  const activeKind = () => {
    const item = doc.querySelector("#plan-timeline .step-item.active");
    return item ? item.querySelector(".kind-tag").textContent : "";
  };
  await waitFor(() => activeKind().includes("移除旧机"), { label: "活动步变为 remove_old" });
  check("前三步确认后当前步为「④ 移除旧机」", activeKind().includes("移除旧机"), activeKind());

  // 发起核对（压缩错开 -> 持续等待）
  doc.getElementById("hash-deadline").value = "30";
  doc.getElementById("btn-hash-start").click();
  await waitFor(() => doc.querySelector("#hash-round-panel .hash-gate.bad[data-gate='compact_equal']"),
    { timeout: 10000, label: "压缩错开门禁变红" });
  check("网页实时显示压缩修订门禁未过（错开等待中）",
    !!doc.querySelector(".hash-gate.bad[data-gate='compact_equal']"));

  // 核对进行中照常确认移除 old-a1
  const removeBtn = doc.querySelector("#plan-timeline .step-item.active [data-act='confirm'][data-outcome='success']");
  check("核对期间移除步骤按钮仍可点击", !!removeBtn && !removeBtn.disabled);
  removeBtn.click();
  await waitFor(() => doc.querySelector("#hash-round-panel .hash-banner-voided"),
    { timeout: 8000, label: "作废横幅" });
  const voidText = doc.querySelector("#hash-round-panel .hash-banner-voided").textContent;
  check("网页显示本轮作废且原因是所选成员移除",
    voidText.includes("作废") && voidText.includes("移除"), voidText.slice(0, 300));
  check("作废轮次不展示比较结果表", !doc.querySelector(".hash-digest-table"));

  // 等待超过一个轮询周期，确认不会翻案
  await sleep(1800);
  check("延迟后仍为作废结论（迟到回包不改判）",
    !!doc.querySelector("#hash-round-panel .hash-banner-voided")
    && !doc.querySelector("#hash-round-panel .hash-banner-ok")
    && !doc.querySelector("#hash-round-panel .hash-banner-divergent"));

  // 页面无未捕获 JS 错误（忽略 jsdom 环境本身的资源警告）
  const realErrors = windowErrors.filter((m) => !/Could not load|Not implemented|scrollIntoView/.test(m));
  check("页面无未捕获 JavaScript 错误", realErrors.length === 0, realErrors.join(" | "));
} catch (e) {
  check("UI 冒烟流程异常", false, e.stack || String(e));
} finally {
  dom.window.close();
}

console.log();
if (failures.length) {
  console.log(`UI HASH SMOKE FAILED: ${failures.length} 项`);
  for (const f of failures) console.log(" -", f);
  process.exit(1);
}
console.log("UI HASH SMOKE ALL PASSED");
