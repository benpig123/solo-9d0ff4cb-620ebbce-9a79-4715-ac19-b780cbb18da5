/* etcd 换机助手前端（原生 JS，无外部依赖，可离线运行） */
"use strict";

const MAX_MACHINES = 8;
let currentSession = null;
let uidSeq = 0;
const nextUid = (p) => `${p}-${Date.now().toString(36)}-${++uidSeq}`;

/* ---------------- 工具 ---------------- */

function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  if (isNaN(d.getTime())) return ts;
  return d.toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

let toastTimer = null;
function toast(message, kind = "info") {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = `toast ${kind === "error" ? "error" : kind === "success" ? "success" : ""}`;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON */ }
  if (!res.ok) {
    const err = new Error((data && data.error && data.error.message) || `请求失败（HTTP ${res.status}）`);
    err.code = data && data.error && data.error.code;
    err.session = data && data.session;
    err.status = res.status;
    throw err;
  }
  return data;
}

/* ---------------- 配置表单 ---------------- */

const rackRows = () => Array.from(document.querySelectorAll("#rack-rows tr"));
const machineRows = () => Array.from(document.querySelectorAll("#machine-rows tr"));

function rackOptions(selectedId) {
  const opts = rackRows().map((tr) => {
    const id = tr.dataset.id;
    const name = tr.querySelector(".r-name").value.trim() || id;
    return `<option value="${esc(id)}"${id === selectedId ? " selected" : ""}>${esc(name)}</option>`;
  });
  return opts.join("");
}

function oldMachineOptions(selectedId, includeBlank) {
  const olds = machineRows()
    .map((tr) => ({ id: tr.dataset.id, name: tr.querySelector(".m-name").value.trim() || tr.dataset.id }))
    .filter((_, i) => machineRows()[i].querySelector(".m-kind").value === "old");
  let html = includeBlank
    ? `<option value="">选择换机目标…</option>`
    : `<option value="">— 不适用 —</option>`;
  html += olds.map((m) =>
    `<option value="${esc(m.id)}"${m.id === selectedId ? " selected" : ""}>${esc(m.name)}</option>`
  ).join("");
  return html;
}

function refreshRackSelects() {
  machineRows().forEach((tr) => {
    const sel = tr.querySelector(".m-rack");
    const cur = sel.value;
    sel.innerHTML = rackOptions(cur);
    if (!rackRows().some((r) => r.dataset.id === cur)) {
      sel.selectedIndex = 0;
    }
  });
}

function refreshTargetSelects() {
  machineRows().forEach((tr) => {
    const kind = tr.querySelector(".m-kind").value;
    const sel = tr.querySelector(".m-target");
    const cur = sel.value;
    if (kind === "new") {
      sel.disabled = false;
      sel.innerHTML = oldMachineOptions(cur, true);
      if (cur && !Array.from(sel.options).some((o) => o.value === cur)) sel.value = "";
    } else {
      sel.disabled = true;
      sel.innerHTML = `<option value="">旧成员（本身是目标）</option>`;
      sel.value = "";
    }
  });
  updateMachineCount();
}

function updateMachineCount() {
  const n = machineRows().length;
  document.getElementById("machine-count").textContent = `${n} / ${MAX_MACHINES}`;
  document.getElementById("btn-add-machine").disabled = n >= MAX_MACHINES;
}

function addRack(data = {}) {
  const id = data.id || nextUid("rack");
  const tr = document.createElement("tr");
  tr.dataset.id = id;
  tr.innerHTML = `
    <td><input type="text" class="r-name" maxlength="40" value="${esc(data.name || "")}" placeholder="例如：机架 A" /></td>
    <td><input type="number" class="r-cap" min="1" max="64" step="1" value="${esc(data.capacity ?? 2)}" /></td>
    <td><button type="button" class="row-del" data-act="del-rack" title="删除机架">删除</button></td>
  `;
  document.getElementById("rack-rows").appendChild(tr);
  tr.querySelector(".r-name").addEventListener("input", refreshRackSelects);
  refreshRackSelects();
  return tr;
}

function addMachine(data = {}) {
  const id = data.id || nextUid("m");
  const tr = document.createElement("tr");
  tr.dataset.id = id;
  const kind = data.kind || "old";
  tr.innerHTML = `
    <td><input type="text" class="m-name" maxlength="40" value="${esc(data.name || "")}" placeholder="例如：etcd-A1" /></td>
    <td>
      <select class="m-kind">
        <option value="old"${kind === "old" ? " selected" : ""}>旧成员</option>
        <option value="new"${kind === "new" ? " selected" : ""}>新机</option>
      </select>
    </td>
    <td><select class="m-rack"></select></td>
    <td class="check-cell"><input type="checkbox" class="m-online"${data.online === false ? "" : " checked"} /></td>
    <td><select class="m-target" disabled></select></td>
    <td><input type="text" class="m-addr addr-input" maxlength="64" value="${esc(data.address || "")}" placeholder="10.0.0.11" /></td>
    <td><button type="button" class="row-del" data-act="del-machine" title="删除机器">删除</button></td>
  `;
  document.getElementById("machine-rows").appendChild(tr);
  tr.querySelector(".m-kind").addEventListener("change", refreshTargetSelects);
  refreshRackSelects();
  refreshTargetSelects();
  // 恢复目标选择（refreshTargetSelects 会保留同值）
  if (kind === "new" && data.target_id) {
    const sel = tr.querySelector(".m-target");
    sel.value = data.target_id;
  }
  updateMachineCount();
  return tr;
}

function clearForm() {
  document.getElementById("rack-rows").innerHTML = "";
  document.getElementById("machine-rows").innerHTML = "";
  document.getElementById("form-error").hidden = true;
  addRack({ name: "机架 A", capacity: 2 });
  addRack({ name: "机架 B", capacity: 2 });
  addMachine({ name: "旧成员 1", kind: "old", rack_id: null, online: true });
  const firstRack = rackRows()[0].dataset.id;
  machineRows()[0].querySelector(".m-rack").value = firstRack;
  updateMachineCount();
}

function collectConfig() {
  const racks = rackRows().map((tr) => ({
    id: tr.dataset.id,
    name: tr.querySelector(".r-name").value.trim(),
    capacity: Number(tr.querySelector(".r-cap").value),
  }));
  const machines = machineRows().map((tr) => {
    const kind = tr.querySelector(".m-kind").value;
    return {
      id: tr.dataset.id,
      name: tr.querySelector(".m-name").value.trim(),
      kind,
      rack_id: tr.querySelector(".m-rack").value,
      online: tr.querySelector(".m-online").checked,
      target_id: kind === "new" ? (tr.querySelector(".m-target")?.value || null) : null,
      address: tr.querySelector(".m-addr").value.trim(),
    };
  });
  return { racks, machines };
}

function clientValidate(cfg) {
  const errors = [];
  if (cfg.racks.length === 0) errors.push("请至少定义一个机架。");
  cfg.racks.forEach((r, i) => {
    if (!r.name) errors.push(`第 ${i + 1} 个机架缺少名称。`);
    if (!Number.isInteger(r.capacity) || r.capacity < 1) errors.push(`机架「${r.name || i + 1}」的机位上限必须是 ≥1 的整数。`);
  });
  if (cfg.machines.length === 0) errors.push("请至少录入一台机器。");
  if (cfg.machines.length > MAX_MACHINES) errors.push(`机器合计最多 ${MAX_MACHINES} 台。`);
  cfg.machines.forEach((m) => {
    if (!m.name) errors.push("存在未填写名称的机器。");
    if (!m.rack_id) errors.push(`机器「${m.name}」未选择机架。`);
    if (m.kind === "new" && !m.target_id) errors.push(`新机「${m.name}」必须选择换机目标（旧成员）。`);
  });
  const targets = cfg.machines.filter((m) => m.kind === "new").map((m) => m.target_id);
  if (new Set(targets).size !== targets.length) errors.push("同一台旧成员不能被多台新机同时指定为换机目标。");
  return errors;
}

function showFormError(messages) {
  const box = document.getElementById("form-error");
  box.textContent = Array.isArray(messages) ? messages.join("\n") : String(messages);
  box.hidden = false;
}

async function loadExample(key) {
  try {
    const cfg = await api(`/api/examples/${encodeURIComponent(key)}`);
    document.getElementById("rack-rows").innerHTML = "";
    document.getElementById("machine-rows").innerHTML = "";
    document.getElementById("form-error").hidden = true;
    cfg.racks.forEach((r) => addRack(r));
    cfg.machines.forEach((m) => addMachine(m));
    // addMachine 内部 refreshRackSelects 会按当前机架填充；显式恢复 rack 选择
    machineRows().forEach((tr, i) => {
      const m = cfg.machines[i];
      tr.querySelector(".m-rack").value = m.rack_id;
      if (m.kind === "new" && m.target_id) tr.querySelector(".m-target").value = m.target_id;
    });
    toast(`已载入示例：${cfg.name}`, "success");
  } catch (e) {
    toast(`载入示例失败：${e.message}`, "error");
  }
}

async function loadExampleBar() {
  try {
    const data = await api("/api/examples");
    const bar = document.getElementById("example-bar");
    data.examples.forEach((ex) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "example-btn";
      btn.textContent = ex.name;
      btn.title = ex.description;
      btn.dataset.key = ex.key;
      btn.addEventListener("click", () => loadExample(ex.key));
      bar.appendChild(btn);
    });
    // 默认载入标准场景，方便直接体验
    if (data.examples.some((e) => e.key === "standard")) {
      await loadExample("standard");
    }
  } catch (e) {
    toast("示例列表加载失败：" + e.message, "error");
  }
}

/* ---------------- 工作台渲染 ---------------- */

const STATUS_META = {
  running: { text: "执行中", cls: "badge-running" },
  blocked: { text: "无可行方案", cls: "badge-blocked" },
  completed: { text: "已完成", cls: "badge-completed" },
};

function roleChipClass(m) {
  // 机位行成员摘要的角色在 m.role；机器清单视图的角色在 m.runtime.role
  const role = m.role !== undefined ? m.role : m.runtime && m.runtime.role;
  if (role === "removed") return "removed";
  if (role === "learner") return "learner";
  if (role === "voting" && m.kind === "new") return "new-voter";
  if (role === "voting" && m.kind === "old") return "old-voter";
  return "";
}

function renderMetrics(s) {
  const m = s.metrics;
  document.getElementById("session-id").textContent = s.id.slice(0, 12) + "…";
  const st = STATUS_META[s.status] || STATUS_META.running;
  const badge = document.getElementById("session-status");
  badge.textContent = st.text;
  badge.className = `badge ${st.cls}`;
  document.getElementById("session-rev").textContent = `规划版本 r${s.rev} · 创建于 ${fmtTime(s.created_at)}`;

  document.getElementById("metric-voters").textContent = m.voters_total;
  const onlineEl = document.getElementById("metric-online");
  onlineEl.textContent = m.voters_online;
  onlineEl.className = "metric-value " + (m.quorum_ok ? "ok" : "bad");
  document.getElementById("metric-online-sub").textContent =
    `全体 V=${m.voters_total} · ${m.quorum_ok ? "变更前多数满足" : "变更前多数不满足"}`;
  const needEl = document.getElementById("metric-need");
  needEl.textContent = m.majority_need;
  needEl.className = "metric-value " + (m.quorum_ok ? "ok" : "warn");

  const worst = m.worst_rack;
  const worstEl = document.getElementById("metric-worst");
  const worstSub = document.getElementById("metric-worst-sub");
  if (worst) {
    worstEl.textContent = worst.remaining_after_loss;
    worstEl.className = "metric-value " + (worst.safe ? "ok" : "bad");
    worstSub.textContent = `最危险机架：${worst.rack_name}（门槛 ${worst.need}）`;
  } else {
    worstEl.textContent = "–";
    worstEl.className = "metric-value";
    worstSub.textContent = "未定义机架";
  }

  const totalUsed = s.occupancy.reduce((a, r) => a + r.used, 0);
  const totalCap = s.occupancy.reduce((a, r) => a + r.capacity, 0);
  const peak = s.occupancy.reduce((a, r) => (r.capacity > 0 && r.used / r.capacity > a.ratio ? { ratio: r.used / r.capacity, row: r } : a), { ratio: -1, row: null }).row;
  document.getElementById("metric-slots").textContent = `${totalUsed}/${totalCap}`;
  const slotEl = document.getElementById("metric-slots");
  slotEl.className = "metric-value " + (s.occupancy.every((r) => r.ok) ? "" : "bad");
  document.getElementById("metric-slots-sub").textContent = peak
    ? `最高占用：${peak.rack_name} ${peak.used}/${peak.capacity}`
    : "—";
}

function renderBlockers(s) {
  const panel = document.getElementById("blockers-panel");
  if (s.status === "blocked" && s.blockers.length) {
    panel.hidden = false;
    document.getElementById("blockers-list").innerHTML = s.blockers.map((b) => `
      <div class="blocker-item">
        <div><span class="blocker-code">${esc(b.code)}</span><span class="blocker-title">${esc(b.title)}</span></div>
        <p class="blocker-msg">${esc(b.message)}</p>
        ${b.hint ? `<p class="blocker-hint">${esc(b.hint)}</p>` : ""}
      </div>`).join("");
  } else {
    panel.hidden = true;
    document.getElementById("blockers-list").innerHTML = "";
  }

  const done = document.getElementById("complete-banner");
  if (s.status === "completed") {
    done.hidden = false;
    const finalV = s.metrics.voters_total;
    document.getElementById("complete-text").textContent =
      `共确认 ${s.counts.completed_steps} 个步骤，${s.counts.new_machines} 台新机全部提升为投票成员、` +
      `${s.counts.old_machines} 台旧成员全部移除；最终投票成员 ${finalV} 名、在线 ${s.metrics.voters_online} 名，` +
      `任意单机架故障后剩余在线票仍过半。`;
  } else {
    done.hidden = true;
  }
}

function renderOccupancy(s) {
  document.getElementById("occupancy-body").innerHTML = s.occupancy.map((r) => {
    const pct = r.capacity ? Math.min(100, Math.round((r.used / r.capacity) * 100)) : 0;
    const fillCls = r.over ? "over" : r.used >= r.capacity ? "full" : "";
    const chips = r.members.map((m) => {
      const cls = roleChipClass(m);
      const offline = !m.online;
      const tag = m.role === "voting" ? "投票" : m.role === "learner" ? "Learner" : m.role === "removed" ? "已移除" : "未加入";
      return `<span class="machine-chip ${cls}" title="${esc(m.name)}｜${esc(tag)}｜${m.online ? "在线" : "离线"}">
        <span class="chip-dot ${offline ? "offline" : ""}"></span>
        <span class="chip-name">${esc(m.name)}</span>
        <span class="chip-role-tag">${esc(tag)}</span>
      </span>`;
    }).join("");
    return `
      <div class="rack-block ${r.over ? "over" : ""}">
        <div class="rack-head-row">
          <span class="rack-name">🏗️ ${esc(r.rack_name)}</span>
          <span class="rack-usage-text ${r.over ? "over" : ""}">机位 ${r.used}/${r.capacity}${r.over ? "（超限！）" : ` · 空闲 ${r.free}`}</span>
        </div>
        <div class="usage-bar"><div class="usage-fill ${fillCls}" style="width:${pct}%"></div></div>
        <div class="chip-row">${chips || '<span class="empty-slot-hint">无机位占用</span>'}</div>
      </div>`;
  }).join("");

  const body = document.getElementById("rack-fault-body");
  body.innerHTML = s.rack_fault.map((r) => `
    <tr>
      <td><strong>${esc(r.rack_name)}</strong></td>
      <td>${r.votes_total}（在线 ${r.votes_online}）</td>
      <td>${r.remaining_after_loss} / 需 ≥ ${r.need}</td>
      <td class="${r.safe ? "pass" : "fail"}">${r.safe ? "✓ 过半" : "✗ 不过半"}</td>
    </tr>`).join("");
}

function renderDrift(s) {
  const box = document.getElementById("drift-list");
  const rackName = Object.fromEntries(s.config.racks.map((r) => [r.id, r.name]));
  box.innerHTML = s.machines.map((m) => {
    const rt = m.runtime;
    const online = !!rt.online;
    const stateText = m.role_label;
    return `
      <div class="drift-item ${online ? "" : "is-offline"}">
        <div class="drift-meta">
          <div class="drift-name">
            <span class="online-pill ${online ? "on" : "off"}">${online ? "在线" : "离线"}</span>
            ${esc(m.name)}
          </div>
          <div class="drift-sub">${esc(rackName[m.rack_id] || m.rack_id)} · ${esc(stateText)}${m.counts_as_vote ? " · 计票" : ""}${m.occupies ? " · 占机位" : " · 未占机位"}</div>
        </div>
        <div class="drift-btns">
          ${online
            ? `<button type="button" class="btn btn-danger-outline btn-sm" data-act="event" data-type="member_offline" data-mid="${esc(m.id)}">上报掉线</button>`
            : `<button type="button" class="btn btn-success btn-sm" data-act="event" data-type="member_online" data-mid="${esc(m.id)}">恢复在线</button>`}
        </div>
      </div>`;
  }).join("");
}

function checkChipHtml(c) {
  let icon = "•";
  let cls = "";
  if (c.manual) { icon = "☐"; cls = "manual"; }
  else if (c.ok === true) { icon = "✓"; cls = "ok"; }
  else if (c.ok === false) { icon = "✗"; cls = c.advisory ? "advisory-bad" : "bad"; }
  return `<div class="check-chip ${cls}"><span class="check-icon">${icon}</span><span><span class="check-label">${esc(c.label)}：</span>${esc(c.detail)}</span></div>`;
}

function stepBodyHtml(step, opts = {}) {
  const isActive = opts.active;
  const isDone = opts.done;
  const statusTag = isDone
    ? `<span class="step-status-tag done">✓ 已确认${step.confirmed_at ? " · " + fmtTime(step.confirmed_at) : ""}</span>`
    : isActive
      ? `<span class="step-status-tag active">● 当前步骤</span>`
      : `<span class="step-status-tag pending">待执行</span>`;

  const checks = (step.checks || []).map(checkChipHtml).join("");
  const warnings = (step.warnings || []).map((w) => `<div class="step-warning">⚠️ ${esc(w)}</div>`).join("");

  const confirmBox = isActive ? `
    <div class="confirm-box">
      <textarea class="confirm-note" id="confirm-note" maxlength="1000" placeholder="可选：记录实际观察（如 member status 的 applied index、滞后、命令输出摘要）"></textarea>
      <div class="confirm-actions">
        <button type="button" class="btn btn-success" data-act="confirm" data-outcome="success" data-step-id="${esc(step.id)}">✓ 确认实际结果成功</button>
        <button type="button" class="btn btn-danger-outline" data-act="confirm" data-outcome="failed" data-step-id="${esc(step.id)}">✗ 上报失败 / 结果不符</button>
      </div>
    </div>` : "";

  const noteRecord = isDone && step.note ? `<div class="record-note">备注：${esc(step.note)}</div>` : "";

  return `
    <div class="step-title-row">
      <span class="kind-tag k-${esc(step.kind)}">${kindLabel(step.kind)}</span>
      <span class="step-title">${esc(step.title)}</span>
      ${statusTag}
    </div>
    <p class="step-detail">${esc(step.detail)}</p>
    <div class="step-command"><span class="cmd-text">${esc(step.command)}</span><button type="button" class="copy-btn" data-act="copy-cmd">复制</button></div>
    <div class="step-meta-grid">
      <div class="meta-block">
        <div class="meta-label">执行前条件</div>
        <ul>${(step.preconditions || []).map((p) => `<li>${esc(p)}</li>`).join("")}</ul>
      </div>
      <div class="meta-block effect">
        <div class="meta-label">预期效果（成员关系 / 机位 / 计票）</div>
        <div>${esc(step.effect || "—")}</div>
      </div>
    </div>
    ${checks ? `<div class="check-list">${checks}</div>` : ""}
    ${warnings}
    ${noteRecord}
    ${confirmBox}
    ${!isActive && !isDone ? `<div class="step-pending-hint">按路线顺序执行；前一步确认后本步才会成为当前步骤。</div>` : ""}
  `;
}

function kindLabel(k) {
  return {
    add_learner: "① 加入 Learner",
    wait_catchup: "② 等待追平",
    promote: "③ 提升投票",
    remove_old: "④ 移除旧机",
  }[k] || k;
}

function renderTimeline(s) {
  const items = [];
  s.completed_steps.forEach((st, i) => {
    items.push(`
      <div class="step-item done">
        <div class="step-marker">✓</div>
        <div class="step-body">${stepBodyHtml(st, { done: true })}</div>
      </div>`);
  });
  s.steps.forEach((st, i) => {
    items.push(`
      <div class="step-item ${i === 0 ? "active" : ""}">
        <div class="step-marker">${i + 1 + s.completed_steps.length}</div>
        <div class="step-body">${stepBodyHtml(st, { active: i === 0 })}</div>
      </div>`);
  });
  document.getElementById("plan-timeline").innerHTML = items.join("") ||
    '<p class="empty-slot-hint">当前没有待执行步骤。</p>';

  const total = s.counts.completed_steps + s.counts.pending_steps;
  document.getElementById("plan-progress").textContent =
    `已完成 ${s.counts.completed_steps} / ${total} 步` +
    (s.plan_order && s.plan_order.length ? ` · 单元顺序：${s.plan_order.map(esc).join(" → ")}` : "");

  const warnBox = document.getElementById("warnings-panel");
  const warns = [];
  s.steps.forEach((st) => (st.warnings || []).forEach((w) => warns.push(`【${st.title}】${w}`)));
  if (warns.length) {
    warnBox.hidden = false;
    warnBox.innerHTML = `<strong>重叠期安全提示（规划已考虑，执行时请勿在重叠期停留）：</strong><ul>${warns.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
  } else {
    warnBox.hidden = true;
    warnBox.innerHTML = "";
  }
}

function renderRecords(s) {
  document.getElementById("completed-count").textContent = s.completed_steps.length;
  document.getElementById("completed-list").innerHTML = s.completed_steps.map((st) => `
    <div class="done-record">
      <div class="record-head">
        <span class="status-pill done">已确认</span>
        <span class="record-title">${esc(st.title)}</span>
        <span class="record-time">${fmtTime(st.confirmed_at)}</span>
      </div>
      ${st.note ? `<div class="record-note">备注：${esc(st.note)}</div>` : ""}
    </div>`).join("") || '<p class="empty-slot-hint">尚无已确认步骤。</p>';

  document.getElementById("archive-count").textContent = s.archive_steps.length;
  document.getElementById("archive-list").innerHTML = s.archive_steps
    .slice()
    .reverse()
    .map((st) => `
      <div class="archive-record ${st.archived_status || st.status || "superseded"}">
        <div class="record-head">
          <span class="status-pill ${st.archived_status || st.status || "superseded"}">${st.archived_status === "failed" || st.status === "failed" ? "失败失效" : "已被重排取代"}</span>
          <span class="record-title">${esc(st.title)}</span>
          <span class="record-time">${fmtTime(st.archived_at || st.failed_at)}</span>
        </div>
        ${st.archived_reason ? `<div class="record-note">原因：${esc(st.archived_reason)}</div>` : ""}
        ${st.note ? `<div class="record-note">上报说明：${esc(st.note)}</div>` : ""}
      </div>`).join("") || '<p class="empty-slot-hint">暂无失效步骤。</p>';

  document.getElementById("log-count").textContent = s.log.length;
  document.getElementById("log-list").innerHTML = s.log.map((e) => `
    <div class="log-entry ${esc(e.type)}">
      <span class="log-time">${fmtTime(e.ts)}</span><span class="log-type">${esc(e.type)}</span>
      ${e.title ? ` · ${esc(e.title)}` : ""}
      ${e.reason ? ` · 原因：${esc(e.reason)}` : ""}
      ${e.machine_name ? ` · ${esc(e.machine_name)}（${e.online ? "在线" : "离线"}）` : ""}
      ${e.blockers ? ` · 阻断：${e.blockers.map(esc).join("；")}` : ""}
      ${e.note ? ` · ${esc(e.note)}` : ""}
      ${e.message ? ` · ${esc(e.message)}` : ""}
    </div>`).join("");
}

function renderSession(s) {
  currentSession = s;
  document.getElementById("workbench").hidden = false;
  renderMetrics(s);
  renderBlockers(s);
  renderOccupancy(s);
  renderDrift(s);
  renderTimeline(s);
  renderRecords(s);
  renderHashPicker(s);
  renderHashHistory(s);
}

async function refreshSession() {
  if (!currentSession) return;
  try {
    const data = await api(`/api/sessions/${currentSession.id}`);
    renderSession(data.session);
  } catch (e) {
    /* 轮询收尾时刷新会话失败不影响核对面板 */
  }
}

/* ---------------- HashKV 跨成员核对 ---------------- */

let hashSelection = new Set();
let hashEndpointChoice = {};
let hashRound = null;
let hashPollTimer = null;
let hashPollInFlight = false;
let hashPickerSessionId = null;

const HASH_STATUS_META = {
  running: { text: "核对进行中", cls: "hash-banner-running" },
  matched: { text: "已完成比较", cls: "" },
  expired: { text: "时限到期 · 仍无法比较", cls: "hash-banner-expired" },
  voided: { text: "本轮作废（所选成员已移除）", cls: "hash-banner-voided" },
  cancelled: { text: "已手动停止", cls: "hash-banner-voided" },
  failed: { text: "核对引擎异常", cls: "hash-banner-divergent" },
};

function hashShowError(message) {
  const box = document.getElementById("hash-form-error");
  if (!message) { box.hidden = true; box.textContent = ""; return; }
  box.textContent = message;
  box.hidden = false;
}

function hashJoinableMachines(s) {
  return s.machines.filter((m) => m.runtime && m.runtime.joined && m.runtime.role !== "removed");
}

function renderHashPicker(s) {
  const box = document.getElementById("hash-member-picker");
  if (!box) return;
  const joinable = hashJoinableMachines(s);

  // 新会话：默认勾选配置顺序中前三台已加入成员（标准示例即三台旧投票成员）。
  if (hashPickerSessionId !== s.id) {
    hashPickerSessionId = s.id;
    hashSelection = new Set(joinable.slice(0, 3).map((m) => m.id));
    hashEndpointChoice = {};
  }
  // 已被确认移除/不再加入的成员从选择中剔除（服务端同时会作废进行中的轮次）。
  for (const mid of Array.from(hashSelection)) {
    if (!joinable.some((m) => m.id === mid)) hashSelection.delete(mid);
  }

  box.innerHTML = joinable.map((m) => {
    const presets = (s.hash_presets && s.hash_presets[m.id]) || [];
    const chosen = hashEndpointChoice[m.id] || (presets[0] && presets[0].id) || "sample";
    hashEndpointChoice[m.id] = chosen;
    const checked = hashSelection.has(m.id);
    const opts = presets.map((p) =>
      `<option value="${esc(p.id)}"${p.id === chosen ? " selected" : ""}>${esc(p.label)}</option>`).join("");
    const roleCls = m.runtime.role === "learner" ? "learner"
      : m.runtime.role === "voting" && m.kind === "new" ? "new-voter"
      : m.runtime.role === "voting" ? "old-voter" : "";
    return `
      <div class="hash-member-row ${checked ? "selected" : ""}" data-mid="${esc(m.id)}">
        <label class="hash-member-check">
          <input type="checkbox" class="hash-member-checkbox" data-mid="${esc(m.id)}"${checked ? " checked" : ""} />
          <span class="hash-member-name" title="${esc(m.name)}">${esc(m.name)}</span>
          <span class="machine-chip ${roleCls} hash-role-chip"><span class="chip-role-tag">${esc(m.role_label)}</span></span>
        </label>
        <select class="hash-endpoint-select" data-mid="${esc(m.id)}" title="为该成员选择预设客户端地址">${opts}</select>
      </div>`;
  }).join("") || '<p class="empty-slot-hint">当前会话还没有已加入的成员：请先在路线中确认「加入新机为 learner」（旧成员初始即已加入）。</p>';

  document.getElementById("hash-selected-count").textContent = String(hashSelection.size);
  const startBtn = document.getElementById("btn-hash-start");
  if (startBtn && !(hashRound && hashRound.status === "running")) {
    startBtn.disabled = hashSelection.size < 2 || hashSelection.size > 3;
    startBtn.textContent = hashRound ? "再次发起 HashKV 核对" : "开始 HashKV 核对";
  }
}

function hashCountdown(r) {
  if (r.status !== "running" || !r.deadline_at) return "";
  const ms = new Date(r.deadline_at).getTime() - Date.now();
  return ` · 剩余 ${Math.max(0, Math.ceil(ms / 1000))}s`;
}

function hashGateHtml(key, g) {
  const icon = g.ok === true ? "✓" : g.ok === false ? "✗" : "…";
  const cls = g.ok === true ? "ok" : g.ok === false ? "bad" : "pending";
  return `<div class="hash-gate ${cls}" data-gate="${esc(key)}">
    <span class="hash-gate-icon">${icon}</span>
    <div class="hash-gate-body">
      <div class="hash-gate-label">${esc(g.label)}</div>
      <div class="hash-gate-detail">${esc(g.detail)}</div>
    </div>
  </div>`;
}

function hashIdCell(l) {
  if (!l) return "—";
  return `cluster <code>${esc(l.cluster_id_hex || l.cluster_id || "?")}</code><br/>
          member <code>${esc(l.member_id_hex || l.member_id || "?")}</code>`;
}

function hashReportCell(ep) {
  const l = ep.last;
  if (l) {
    return `<div>哈希修订 <b>${l.revision}</b> · 压缩修订 <b>${l.compact_revision}</b></div>
            <div class="hash-hash-line">Hash <code>${esc(l.hash_hex || ("0x" + Number(l.hash).toString(16).padStart(8, "0")))}</code>
            <span class="muted">(${l.hash})</span></div>`;
  }
  if (ep.last_error) {
    return `<span class="hash-err-code">${esc(ep.last_error.code)}</span>
            <div class="hash-err-msg">${esc(ep.last_error.message)}</div>`;
  }
  return '<span class="muted">等待回包…</span>';
}

function hashEndpointTableHtml(r) {
  const rows = (r.endpoints || []).map((ep) => `
    <tr class="hash-ep-row ${ep.status}">
      <td><strong>${esc(ep.machine_name)}</strong><br/><span class="muted mono">${esc(ep.machine_id)}</span></td>
      <td class="hash-url-cell"><code>${esc(ep.endpoint_url)}</code></td>
      <td class="hash-id-cell">${hashIdCell(ep.last)}</td>
      <td class="hash-report-cell">${hashReportCell(ep)}</td>
      <td class="hash-time-cell">${ep.last_at ? fmtTime(ep.last_at) : "—"}<br/><span class="muted">${ep.attempts} 次调用</span></td>
    </tr>`).join("");
  return `<div class="table-wrap"><table class="data-table hash-table">
    <thead><tr><th>成员</th><th>所选预设客户端地址</th><th>集群 / 成员 ID</th><th>最后回报：修订 · 压缩 · 摘要 / 错误</th><th>最近回报</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function hashDigestTableHtml(result) {
  const rows = result.digests.map((d) => `
    <tr class="${result.hashes_equal ? "digest-same" : "digest-diff"}">
      <td><strong>${esc(d.machine_name)}</strong><br/><span class="muted mono">${esc(d.machine_id)}</span></td>
      <td><code>${esc(d.member_id_hex || d.member_id)}</code></td>
      <td>${d.revision}</td>
      <td>${d.compact_revision}</td>
      <td class="hash-digest-value"><code>${esc(d.hash_hex)}</code> <span class="muted">(${d.hash})</span></td>
    </tr>`).join("");
  return `<div class="table-wrap"><table class="data-table hash-table hash-digest-table">
    <thead><tr><th>成员</th><th>member_id</th><th>哈希修订</th><th>压缩修订</th><th>HashKV 摘要 hash（uint32）</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

function renderHashRound(r) {
  hashRound = r;
  const panel = document.getElementById("hash-round-panel");
  if (!panel) return;

  const startBtn = document.getElementById("btn-hash-start");
  const cancelBtn = document.getElementById("btn-hash-cancel");
  if (startBtn) {
    startBtn.disabled = r.status === "running";
    startBtn.textContent = r.status === "running" ? "核对进行中…" : "再次发起 HashKV 核对";
  }
  if (cancelBtn) cancelBtn.hidden = r.status !== "running";

  let banner = "";
  if (r.status === "running") {
    banner = `<div class="hash-banner hash-banner-running">
      <span class="hash-spinner" aria-hidden="true"></span>
      <div class="hash-banner-body">
        <strong>核对进行中</strong> · 第 ${r.tick} 轮探测${hashCountdown(r)}
        <div class="hash-banner-msg">${esc(r.wait_message || "")}</div>
      </div></div>`;
  } else if (r.status === "matched" && r.result) {
    const ok = r.result.conclusion === "consistent";
    banner = `<div class="hash-banner ${ok ? "hash-banner-ok" : "hash-banner-divergent"}">
      <div class="hash-banner-icon">${ok ? "✅" : "⚠️"}</div>
      <div class="hash-banner-body">
        <strong>${ok ? "核对通过：各成员摘要一致，未发现键值分歧" : "核对完成但摘要不一致：键值可能存在分歧"}</strong>
        <div class="hash-banner-msg">
          核对所用修订 <code>R=${r.result.revision}</code>（≥ 下限 ${r.min_revision}）·
          压缩修订 <code>C=${r.result.compact_revision}</code> ·
          集群 <code>${esc(r.result.cluster_id_hex || r.result.cluster_id)}</code> ·
          第 ${r.result.tick} 轮命中${r.result.matched_at ? " · " + fmtTime(r.result.matched_at) : ""}
        </div>
        <div class="hash-banner-msg">${esc(r.result.conclusion_text)}</div>
      </div></div>`;
  } else if (r.status === "expired") {
    banner = `<div class="hash-banner hash-banner-expired">
      <div class="hash-banner-icon">⏳</div>
      <div class="hash-banner-body"><strong>等待时限到期，仍无法完成可比核对</strong>
        <div class="hash-banner-msg">${esc(r.wait_message || "")}</div></div></div>`;
  } else if (r.status === "voided" && r.void) {
    banner = `<div class="hash-banner hash-banner-voided">
      <div class="hash-banner-icon">🚫</div>
      <div class="hash-banner-body"><strong>本轮核对已作废</strong>
        <div class="hash-banner-msg">${esc(r.wait_message || "")}</div>
        <div class="hash-banner-msg muted">作废时间 ${fmtTime(r.void.at)}；轮次 ${esc(r.id)}；此后迟到回包不会改变本结论。</div>
      </div></div>`;
  } else if (r.status === "cancelled") {
    banner = `<div class="hash-banner hash-banner-voided">
      <div class="hash-banner-icon">⏹️</div>
      <div class="hash-banner-body"><strong>本轮核对已手动停止</strong>
        <div class="hash-banner-msg">${esc(r.wait_message || "")}</div></div></div>`;
  } else {
    banner = `<div class="hash-banner hash-banner-divergent">
      <div class="hash-banner-icon">❗</div>
      <div class="hash-banner-body"><strong>核对引擎异常</strong><div class="hash-banner-msg">${esc(r.error || r.wait_message || "未知错误")}</div></div></div>`;
  }

  const gates = Object.entries(r.checks || {}).map(([k, g]) => hashGateHtml(k, g)).join("");

  let lastReportsHtml = "";
  if (r.status === "expired" && (r.last_reports || []).length) {
    lastReportsHtml = `<div class="hash-last-reports"><h4>各端点最后回报（修订或错误）</h4><ul>${
      r.last_reports.map((it) => {
        if (it.kind === "revision") {
          return `<li><strong>${esc(it.machine_name)}</strong>：最后回报修订 <code>${it.revision}</code>，压缩 <code>${it.compact_revision}</code>，摘要 <code>${esc(it.hash_hex || "")}</code>（${esc(it.endpoint_url)}）</li>`;
        }
        if (it.kind === "error") {
          return `<li><strong>${esc(it.machine_name)}</strong>：<span class="hash-err-code">${esc(it.code)}</span> — ${esc(it.message)}（${esc(it.endpoint_url)}）</li>`;
        }
        return `<li><strong>${esc(it.machine_name)}</strong>：${esc(it.message || "无回包")}（${esc(it.endpoint_url)}）</li>`;
      }).join("")}</ul></div>`;
  }

  const resultHtml = r.result ? `
    <div class="hash-result-box ${r.result.conclusion === "consistent" ? "consistent" : "divergent"}">
      <h4>核对结果 · 所用修订与各成员摘要</h4>
      ${hashDigestTableHtml(r.result)}
    </div>` : "";

  const eventsHtml = (r.events || []).length ? `
    <details class="hash-events">
      <summary>本轮事件轨迹（${r.events.length}）</summary>
      <div class="hash-event-list">${r.events.map((e) =>
        `<div class="hash-event ${esc(e.type)}"><span class="muted">${fmtTime(e.at)}</span> · <strong>${esc(e.type)}</strong> · ${esc(e.message)}</div>`).join("")}</div>
    </details>` : "";

  panel.innerHTML = `
    ${banner}
    <div class="hash-gates">${gates}</div>
    ${resultHtml}
    ${hashEndpointTableHtml(r)}
    ${lastReportsHtml}
    ${eventsHtml}`;
}

function renderHashHistory(s) {
  const box = document.getElementById("hash-history-list");
  if (!box) return;
  const rounds = s.hash_rounds || [];
  document.getElementById("hash-history-count").textContent = String(rounds.length);
  box.innerHTML = rounds.map((r) => {
    let tag = `<span class="status-pill ${r.status === "matched" ? (r.result && r.result.conclusion === "consistent" ? "done" : "failed") : r.status === "running" ? "superseded" : "superseded"}">${HASH_STATUS_META[r.status] ? HASH_STATUS_META[r.status].text : r.status}</span>`;
    let extra = "";
    if (r.status === "matched" && r.result) {
      extra = ` · R=${r.result.revision} · ${r.result.conclusion === "consistent" ? "摘要一致" : "摘要分歧"}`;
    } else if (r.status === "voided" && r.void) {
      extra = ` · 移除 ${r.void.machine_name}`;
    } else {
      extra = ` · ${esc(r.wait_message || "")}`;
    }
    return `<button type="button" class="hash-history-item" data-act="hash-history" data-rid="${esc(r.id)}">
      ${tag}<span class="hash-history-time">${fmtTime(r.created_at)}</span>
      <span class="hash-history-text">${r.selections.map((x) => esc(x.machine_name)).join("、")} · 下限 ${r.min_revision} · ${r.deadline_seconds}s${extra}</span>
    </button>`;
  }).join("") || '<p class="empty-slot-hint">暂无核对轮次。</p>';
}

function stopHashPolling() {
  if (hashPollTimer) { clearInterval(hashPollTimer); hashPollTimer = null; }
  hashPollInFlight = false;
}

function startHashPolling() {
  stopHashPolling();
  hashPollTimer = setInterval(pollHashRound, 800);
  pollHashRound();
}

async function pollHashRound() {
  if (!hashRound || hashPollInFlight) return;
  hashPollInFlight = true;
  try {
    const data = await api(`/api/hash-checks/${hashRound.id}`);
    renderHashRound(data.round);
    if (data.round.status !== "running") {
      stopHashPolling();
      refreshSession();
    }
  } catch (e) {
    // 单次轮询失败保留面板，下个周期重试
  } finally {
    hashPollInFlight = false;
  }
}

async function startHashRound() {
  hashShowError("");
  const mids = Array.from(hashSelection);
  if (mids.length < 2 || mids.length > 3) {
    hashShowError(`请选择 2–3 台已加入成员（当前 ${mids.length} 台）。`);
    return;
  }
  const minRev = Number(document.getElementById("hash-min-rev").value);
  const deadline = Number(document.getElementById("hash-deadline").value);
  if (!Number.isInteger(minRev) || minRev < 0) {
    hashShowError("最低修订号必须是 ≥ 0 的整数。");
    return;
  }
  if (!Number.isInteger(deadline) || deadline < 1 || deadline > 600) {
    hashShowError("等待时限必须是 1–600 秒的整数。");
    return;
  }
  if (!currentSession) { hashShowError("请先生成换机方案创建会话。"); return; }

  const selections = mids.map((mid) => ({
    machine_id: mid,
    endpoint_id: hashEndpointChoice[mid] || "sample",
  }));
  const btn = document.getElementById("btn-hash-start");
  btn.disabled = true;
  btn.textContent = "正在发起核对…";
  try {
    const data = await api(`/api/sessions/${currentSession.id}/hash-checks`, {
      method: "POST",
      body: JSON.stringify({ selections, min_revision: minRev, deadline_seconds: deadline }),
    });
    hashRound = data.round;
    renderHashRound(hashRound);
    startHashPolling();
    document.getElementById("hash-round-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
    toast(`HashKV 核对已开始（${mids.length} 台成员，时限 ${deadline}s）`, "success");
  } catch (e) {
    hashShowError(e.message);
    toast(e.message, "error");
    btn.disabled = false;
    btn.textContent = "开始 HashKV 核对";
  }
}

async function cancelHashRound() {
  if (!hashRound) return;
  try {
    const data = await api(`/api/hash-checks/${hashRound.id}/cancel`, { method: "POST" });
    renderHashRound(data.round);
    stopHashPolling();
    refreshSession();
    toast("已停止本轮核对", "info");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function loadHashRound(rid) {
  try {
    const data = await api(`/api/hash-checks/${encodeURIComponent(rid)}`);
    hashRound = data.round;
    renderHashRound(hashRound);
    if (hashRound.status === "running") startHashPolling(); else stopHashPolling();
    document.getElementById("hash-round-panel").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) {
    toast(`载入历史轮次失败：${e.message}`, "error");
  }
}

/* ---------------- 换机步骤动作 ---------------- */

async function generatePlan() {
  const cfg = collectConfig();
  const errors = clientValidate(cfg);
  if (errors.length) {
    showFormError(errors);
    return;
  }
  document.getElementById("form-error").hidden = true;
  const btn = document.getElementById("btn-generate");
  btn.disabled = true;
  btn.textContent = "正在规划…";
  try {
    const data = await api("/api/sessions", { method: "POST", body: JSON.stringify(cfg) });
    renderSession(data.session);
    document.getElementById("workbench").scrollIntoView({ behavior: "smooth", block: "start" });
    if (data.session.status === "blocked") {
      toast("已生成方案但存在阻断，请查看红色原因面板", "error");
    } else {
      toast(`方案已生成：${data.session.counts.pending_steps} 个步骤`, "success");
    }
  } catch (e) {
    showFormError(e.message);
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "生成换机方案";
  }
}

async function confirmStep(stepId, outcome) {
  const noteEl = document.getElementById("confirm-note");
  const detail = noteEl ? noteEl.value : "";
  try {
    const data = await api(`/api/sessions/${currentSession.id}/confirm`, {
      method: "POST",
      body: JSON.stringify({ step_id: stepId, outcome, detail }),
    });
    renderSession(data.session);
    if (outcome === "success") toast("已记录确认，下一步已激活", "success");
    else toast("已上报失败，系统保留实际状态并重排剩余步骤", "error");
  } catch (e) {
    if (e.session) renderSession(e.session);
    toast(e.message, "error");
  }
}

async function reportEvent(machineId, type) {
  try {
    const data = await api(`/api/sessions/${currentSession.id}/events`, {
      method: "POST",
      body: JSON.stringify({ machine_id: machineId, type }),
    });
    renderSession(data.session);
    toast(type === "member_offline" ? "已记录掉线并重新规划" : "已记录恢复在线并重新规划", "success");
  } catch (e) {
    if (e.session) renderSession(e.session);
    toast(e.message, "error");
  }
}

async function replan() {
  try {
    const data = await api(`/api/sessions/${currentSession.id}/replan`, { method: "POST" });
    renderSession(data.session);
    toast("已按当前实际状态重新规划", "success");
  } catch (e) {
    if (e.session) renderSession(e.session);
    toast(e.message, "error");
  }
}

/* ---------------- 事件绑定 ---------------- */

document.addEventListener("DOMContentLoaded", () => {
  // 健康检查
  api("/api/health").then((h) => {
    const dot = document.getElementById("health-dot");
    dot.className = "health-dot ok";
    document.getElementById("health-text").textContent =
      `服务正常 · ${h.service} · 会话 ${h.sessions}`;
  }).catch(() => {
    document.getElementById("health-dot").className = "health-dot bad";
    document.getElementById("health-text").textContent = "服务不可达";
  });

  document.getElementById("btn-add-rack").addEventListener("click", () => {
    addRack({ name: "", capacity: 2 });
    const rows = rackRows();
    rows[rows.length - 1].querySelector(".r-name").focus();
  });
  document.getElementById("btn-add-machine").addEventListener("click", () => {
    if (machineRows().length >= MAX_MACHINES) {
      toast(`新旧机器合计最多 ${MAX_MACHINES} 台`, "error");
      return;
    }
    addMachine({ kind: "old", online: true });
    const rows = machineRows();
    rows[rows.length - 1].querySelector(".m-name").focus();
  });
  document.getElementById("btn-clear").addEventListener("click", clearForm);
  document.getElementById("btn-generate").addEventListener("click", generatePlan);
  document.getElementById("btn-replan").addEventListener("click", replan);
  document.getElementById("btn-back-form").addEventListener("click", () => {
    document.getElementById("config-card").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // 表单行删除（事件委托）
  document.getElementById("rack-rows").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='del-rack']");
    if (!btn) return;
    if (rackRows().length <= 1) { toast("至少保留一个机架", "error"); return; }
    btn.closest("tr").remove();
    refreshRackSelects();
  });
  document.getElementById("machine-rows").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='del-machine']");
    if (!btn) return;
    btn.closest("tr").remove();
    refreshRackSelects();
    refreshTargetSelects();
  });

  // 工作台事件委托：确认 / 复制 / 漂移
  document.getElementById("plan-timeline").addEventListener("click", (e) => {
    const copyBtn = e.target.closest("[data-act='copy-cmd']");
    if (copyBtn) {
      const cmd = copyBtn.parentElement.querySelector(".cmd-text").textContent;
      const done = () => toast("命令已复制到剪贴板", "success");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(cmd).then(done).catch(() => fallbackCopy(cmd, done));
      } else {
        fallbackCopy(cmd, done);
      }
      return;
    }
    const btn = e.target.closest("[data-act='confirm']");
    if (btn) {
      confirmStep(btn.dataset.stepId, btn.dataset.outcome);
    }
  });

  document.getElementById("drift-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act='event']");
    if (!btn) return;
    reportEvent(btn.dataset.mid, btn.dataset.type);
  });

  // HashKV 核对：成员勾选 / 预设地址选择 / 开始 / 停止 / 历史轮次
  const hashPicker = document.getElementById("hash-member-picker");
  hashPicker.addEventListener("change", (e) => {
    const cb = e.target.closest(".hash-member-checkbox");
    if (cb) {
      const mid = cb.dataset.mid;
      if (cb.checked) hashSelection.add(mid); else hashSelection.delete(mid);
      if (currentSession) renderHashPicker(currentSession);
      return;
    }
    const sel = e.target.closest(".hash-endpoint-select");
    if (sel) hashEndpointChoice[sel.dataset.mid] = sel.value;
  });
  document.getElementById("hash-card").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act]");
    if (!btn) return;
    if (btn.dataset.act === "hash-start") startHashRound();
    else if (btn.dataset.act === "hash-cancel") cancelHashRound();
    else if (btn.dataset.act === "hash-history") loadHashRound(btn.dataset.rid);
  });

  // 初始表单 + 示例
  clearForm();
  loadExampleBar();
});

function fallbackCopy(text, done) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); done(); } catch (_) { toast("复制失败，请手动选择命令", "error"); }
  document.body.removeChild(ta);
}
