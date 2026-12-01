/**
 * LabSync Production Frontend v3.0
 * (Dedicated Auth View + Left Sidebar Multi-View + Zero-Snapshot WS SyncEngine + Dual Theme)
 */

const VIEW_META = {
  overview: ["总览与实时资源热力图", "全员实时增量同步 · 乐观锁 CAS 并发防冲突"],
  timeline: ["未来 7 天可视化时间轴矩阵", "直观查看全部 GPU 卡与精密仪器的未来一周占用分布"],
  bookings: ["预约、候补与紧急插队管理", "支持乐观锁 CAS 修改转让、释放自动递补与管理员原子插队"],
  idle: ["闲置算力公告板（Story 4.3）", "发布临时碎算力、一键并发认领与发布者/管理员关闭"],
  analytics: ["机时利用率统计与不可篡改审计", "按统计窗口交集核算有效机时，完整追溯 409 冲突拦截记录"],
  admin: ["课题组管理员治理台", "资源建档、维护态切换与课题组并行配额规则配置"],
};

const STATUS_BADGE = {
  ACTIVE: { cls: "badge-green", label: "运行中 ACTIVE" },
  PENDING: { cls: "badge-amber", label: "待签到 PENDING" },
  COMPLETED: { cls: "badge-blue", label: "已完成 COMPLETED" },
  RELEASED: { cls: "badge-slate", label: "已释放 RELEASED" },
  CANCELLED: { cls: "badge-slate", label: "已取消 CANCELLED" },
  EXPIRED: { cls: "badge-red", label: "超时回收 EXPIRED" },
  PREEMPTED: { cls: "badge-red", label: "已被插队 PREEMPTED" },
};

const state = {
  token: null,
  user: null,
  lastSeq: 0,
  snapshot: null,
  ws: null,
  activeView: "overview",
  modalMode: "reservation",
  statsDays: 7,
  resyncPromise: null,
  pendingEvents: [],
  statsRefreshTimer: null,
};

function genUUID() {
  return "idem-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
}

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function applyTheme(theme) {
  const isDark = theme === "dark";
  document.documentElement.setAttribute("data-theme", isDark ? "dark" : "light");
  try {
    localStorage.setItem("labsync_theme", isDark ? "dark" : "light");
  } catch (_) {}
  const label = isDark ? "浅色模式" : "深色模式";
  const t1 = document.getElementById("btn-theme-toggle");
  const t2 = document.getElementById("btn-auth-theme-toggle");
  if (t1) t1.textContent = label;
  if (t2) t2.textContent = label;
}

function toggleTheme() {
  const isDark = document.documentElement.getAttribute("data-theme") === "dark";
  applyTheme(isDark ? "light" : "dark");
}

function showAuthScreen(tab = "login") {
  document.getElementById("auth-screen").classList.remove("hidden");
  document.getElementById("app-shell").classList.add("hidden");
  document.getElementById("auth-error-box").classList.add("hidden");
  const isLogin = tab === "login";
  document.getElementById("auth-tab-login").classList.toggle("active", isLogin);
  document.getElementById("auth-tab-register").classList.toggle("active", !isLogin);
  document.getElementById("login-form").classList.toggle("hidden", !isLogin);
  document.getElementById("register-form").classList.toggle("hidden", isLogin);
}

function showAuthError(msg) {
  const box = document.getElementById("auth-error-box");
  box.textContent = msg;
  box.classList.remove("hidden");
}

function showBanner(msg, type = "info") {
  document.getElementById("alert-text").textContent = msg;
  document.getElementById("alert-banner").className = `alert-banner ${type}`;
}

function setSyncPill(mode, text) {
  const pill = document.getElementById("sync-pill");
  const label = document.getElementById("sync-status-text");
  pill.className = `sync-pill ${mode}`;
  label.textContent = text;
}

function upsertById(list, item, prepend = false) {
  if (!Array.isArray(list) || !item || item.id === undefined) return;
  const idx = list.findIndex((x) => x.id === item.id);
  if (idx >= 0) list[idx] = item;
  else if (prepend) list.unshift(item);
  else list.push(item);
}

function scheduleStatsAuditRefresh() {
  if (state.activeView !== "analytics") return;
  if (state.statsRefreshTimer) clearTimeout(state.statsRefreshTimer);
  state.statsRefreshTimer = setTimeout(() => {
    state.statsRefreshTimer = null;
    if (state.activeView === "analytics") loadStatsAndAudit();
  }, 80);
}

async function apiFetch(url, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;
  const resp = await fetch(url, { ...options, headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = data.detail || data;
    const msg = detail.message || `请求失败 (${resp.status})`;
    const err = new Error(msg);
    err.status = resp.status;
    err.detail = detail;
    if (!document.getElementById("app-shell").classList.contains("hidden")) {
      if (resp.status === 409) {
        showBanner(`并发冲突拦截 [409]: ${msg}`, "error");
        scheduleStatsAuditRefresh();
        if (detail.latest_snapshot && state.snapshot && detail.latest_snapshot.start_time) {
          upsertById(state.snapshot.reservations, detail.latest_snapshot);
          renderAll();
        }
        if (typeof detail.server_seq === "number" && detail.server_seq > state.lastSeq) {
          await triggerCoalescedSnapshot("conflict-align");
        }
      } else {
        showBanner(msg, "error");
      }
    }
    throw err;
  }
  return data;
}

async function enterApp(authData) {
  state.token = authData ? authData.token : null;
  state.user = authData || null;
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
  window.scrollTo(0, 0);
  if (!state.ws || state.ws.readyState > 1) {
    connectWebSocket();
  } else {
    await triggerCoalescedSnapshot("auth-enter");
  }
  renderAll();
}

async function triggerCoalescedSnapshot(reason = "init", allowFollowUp = true) {
  if (state.resyncPromise) return state.resyncPromise;
  const simBtn = document.getElementById("btn-sim-gap");
  if (simBtn) simBtn.disabled = true;

  state.resyncPromise = (async () => {
    try {
      setSyncPill("syncing", `全量快照对齐中 (${reason})…`);
      const snap = await apiFetch("/api/state/snapshot");
      if (!state.snapshot || snap.global_seq >= state.lastSeq) {
        state.snapshot = snap;
        state.lastSeq = snap.global_seq;
      }
      setSyncPill("synced", `已同步 · seq #${state.lastSeq}`);
      renderAll();
      if (state.activeView === "analytics") await loadStatsAndAudit();
    } finally {
      state.resyncPromise = null;
      if (simBtn) simBtn.disabled = false;
      await drainPendingEvents(allowFollowUp);
    }
  })();
  return state.resyncPromise;
}

function applyIncrementalEvent(ev) {
  const snap = state.snapshot;
  if (!snap) return false;
  const payload = ev.payload || {};
  if (payload.resource) upsertById(snap.resources, payload.resource);
  if (payload.reservation) {
    upsertById(snap.reservations, payload.reservation);
    snap.reservations.sort((a, b) => (a.start_time || "").localeCompare(b.start_time || "") || a.id - b.id);
  }
  if (payload.waitlist_item) {
    upsertById(snap.waitlist, payload.waitlist_item);
    snap.waitlist.sort((a, b) => (a.status || "").localeCompare(b.status || "") || b.priority - a.priority || a.id - b.id);
  }
  if (payload.emergency_request) upsertById(snap.emergency_requests, payload.emergency_request, true);
  if (payload.idle_post) upsertById(snap.idle_board, payload.idle_post, true);
  if (payload.quota) snap.quota = payload.quota;

  if (!snap.recent_events.some((x) => x.seq === ev.seq)) {
    snap.recent_events.unshift(ev);
    if (snap.recent_events.length > 50) snap.recent_events.length = 50;
  }
  state.lastSeq = ev.seq;
  snap.global_seq = ev.seq;
  setSyncPill("synced", `已同步 · seq #${state.lastSeq}`);
  renderAll();

  if (state.activeView === "analytics") scheduleStatsAuditRefresh();
  if (state.user && ev.target_user_id === state.user.user_id) {
    if (ev.event_type === "WAITLIST_PROMOTED") showBanner(`候补递补通知：${ev.summary}`, "success");
    else if (ev.event_type === "EMERGENCY_PREEMPTED") showBanner(`紧急插队通知：${ev.summary}`, "error");
  }
  return true;
}

async function drainPendingEvents(allowFollowUp = true) {
  if (state.resyncPromise || state.pendingEvents.length === 0) return;
  const queued = state.pendingEvents.splice(0, state.pendingEvents.length);
  queued.sort((a, b) => a.seq - b.seq);
  let hasRemainingRealGap = false;
  for (const nextEv of queued) {
    if (nextEv.event_type === "SIMULATED_GAP" || nextEv.seq <= state.lastSeq) continue;
    if (nextEv.seq === state.lastSeq + 1) applyIncrementalEvent(nextEv);
    else hasRemainingRealGap = true;
  }
  if (hasRemainingRealGap && allowFollowUp) await triggerCoalescedSnapshot("queued-gap-heal", false);
}

async function handleIncomingEvent(ev) {
  if (!ev || typeof ev.seq !== "number") return;
  if (state.resyncPromise) {
    if (ev.event_type !== "SIMULATED_GAP") state.pendingEvents.push(ev);
    return;
  }
  if (ev.seq <= state.lastSeq) return;
  if (!state.snapshot || ev.seq > state.lastSeq + 1) {
    setSyncPill("syncing", `检测到缺口 (#${state.lastSeq} -> #${ev.seq})，补帧中…`);
    showBanner(`检测到序列号缺口（本地 #${state.lastSeq}，收到 #${ev.seq}），已自动拉取全量快照自愈对齐！`, "info");
    await triggerCoalescedSnapshot("gap-heal");
    return;
  }
  applyIncrementalEvent(ev);
}

function connectWebSocket() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  state.ws = ws;
  ws.onopen = async () => { await triggerCoalescedSnapshot("ws-open"); };
  ws.onmessage = async (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data.type === "pong") return;
      if (data.type === "audit_refresh") { scheduleStatsAuditRefresh(); return; }
      await handleIncomingEvent(data);
    } catch (_) {}
  };
  ws.onclose = () => {
    setSyncPill("syncing", "断线重连中…");
    setTimeout(connectWebSocket, 2000);
  };
}

function switchView(view) {
  state.activeView = view;
  document.querySelectorAll(".nav-item, .mobile-nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view-section").forEach((s) => s.classList.toggle("active", s.id === `view-${view}`));
  const meta = VIEW_META[view] || ["LabSync", ""];
  document.getElementById("topbar-title").textContent = meta[0];
  document.getElementById("topbar-sub").textContent = meta[1];
  window.scrollTo(0, 0);
  if (view === "analytics") loadStatsAndAudit();
}

function eventAccentClass(type) {
  if (!type) return "";
  if (type.includes("PREEMPT") || type.includes("EXPIRED")) return "ev-danger";
  if (type.includes("EMERGENCY") || type.includes("STATUS")) return "ev-warn";
  if (type.includes("PROMOTED") || type.includes("CHECKED_IN") || type.includes("CREATED")) return "ev-success";
  return "";
}

function renderAll() {
  const snap = state.snapshot;
  if (!snap) return;

  const onlineRes = snap.resources.filter((r) => r.status === "ONLINE").length;
  const activeResv = snap.reservations.filter((r) => r.status === "ACTIVE" || r.status === "PENDING");
  const waiting = snap.waitlist.filter((w) => w.status === "WAITING");
  const openIdle = snap.idle_board.filter((p) => p.status === "OPEN");

  document.getElementById("kpi-online").textContent = `${onlineRes} / ${snap.resources.length}`;
  document.getElementById("kpi-active").textContent = String(activeResv.length);
  document.getElementById("kpi-waitlist").textContent = String(waiting.length);
  document.getElementById("kpi-seq").textContent = `#${snap.global_seq}`;
  document.getElementById("nav-badge-online").textContent = String(onlineRes);
  document.getElementById("nav-badge-active").textContent = String(activeResv.length);
  document.getElementById("nav-badge-queue").textContent = String(waiting.length + snap.emergency_requests.filter((e) => e.status === "PENDING").length);
  document.getElementById("nav-badge-idle").textContent = String(openIdle.length);

  if (state.user) {
    document.getElementById("side-avatar").textContent = state.user.display_name.slice(0, 1);
    document.getElementById("side-user-name").textContent = state.user.display_name;
    document.getElementById("side-user-role").textContent = state.user.role === "admin" ? "Admin 管理员" : "Student 科研成员";
  } else {
    document.getElementById("side-avatar").textContent = "游";
    document.getElementById("side-user-name").textContent = "游客只读模式";
    document.getElementById("side-user-role").textContent = "未登录 (401 写保护)";
  }

  document.getElementById("resource-grid").innerHTML = snap.resources.map((r) => {
    const active = activeResv.find((x) => x.resource_id === r.id);
    const cls = r.status !== "ONLINE" ? "maint" : active ? "busy" : "idle";
    const badge = r.status !== "ONLINE"
      ? `<span class="badge badge-red">${escapeHtml(r.status)}</span>`
      : active
        ? `<span class="badge ${active.status === "ACTIVE" ? "badge-green" : "badge-amber"}">${active.status === "ACTIVE" ? "运行中" : "待签到"}</span>`
        : `<span class="badge badge-green">空闲可用</span>`;
    const isGpu = r.category === "GPU";
    const catChip = `<span class="chip ${isGpu ? "gpu" : "equip"}">${isGpu ? "GPU" : "实验仪器"}</span>`;
    const memChip = r.memory_gb > 0 ? `<span class="chip mono">${r.memory_gb} GB</span>` : "";
    const hostChip = `<span class="chip">${escapeHtml(r.node_host)}</span>`;
    const holderBox = r.status !== "ONLINE"
      ? `<div class="res-holder-box">维护/停机状态，预约接口将返回 409 拦截</div>`
      : active
        ? `<div class="res-holder-box"><strong>${escapeHtml(active.user_name)}</strong> · ${escapeHtml(active.title)}</div>`
        : `<div class="res-holder-box free">当前空闲，可立即预约占用</div>`;
    return `<div class="res-card ${cls}">
      <div class="res-top">
        <div class="res-title-wrap">
          <span class="res-name">${escapeHtml(r.name)}</span>
          <div class="res-tags">${catChip}${memChip}${hostChip}</div>
        </div>
        ${badge}
      </div>
      <div class="res-meta">${escapeHtml(r.spec)}</div>
      ${holderBox}
      <div class="res-actions">
        <button class="btn btn-primary btn-sm" data-action="book" data-rid="${escapeHtml(r.id)}" type="button">立即预约</button>
        <button class="btn btn-secondary btn-sm" data-action="wait" data-rid="${escapeHtml(r.id)}" type="button">加入候补</button>
      </div>
    </div>`;
  }).join("");

  document.getElementById("event-feed").innerHTML = snap.recent_events.slice(0, 12).map((ev) =>
    `<div class="event-item ${eventAccentClass(ev.event_type)}">
      <div class="event-head">
        <span class="mono"><span class="event-seq">#${ev.seq}</span> · ${escapeHtml(ev.event_type)}</span>
        <span class="mono">${escapeHtml((ev.timestamp || "").slice(11, 19))}</span>
      </div>
      <div>${escapeHtml(ev.summary)}</div>
    </div>`
  ).join("") || '<div class="empty-state">暂无实时同步事件</div>';

  const nowMs = Date.now(), totalMs = 7 * 24 * 3600 * 1000;
  const dayLabels = Array.from({ length: 7 }, (_, i) => {
    const d = new Date(nowMs + i * 24 * 3600 * 1000);
    return i === 0 ? "今天" : `${d.getMonth() + 1}月${d.getDate()}日`;
  });
  document.getElementById("timeline-matrix").innerHTML =
    `<div class="tl-row"><div class="tl-res-label">资源 / 7 日窗口</div><div class="tl-header-track">${dayLabels.map((l) => `<span>${l}</span>`).join("")}</div></div>` +
    snap.resources.map((r) => {
      const bars = activeResv.filter((x) => x.resource_id === r.id).map((x) => {
        const s = Date.parse(x.start_time), e = Date.parse(x.end_time);
        const lp = Math.max(0, Math.min(100, ((s - nowMs) / totalMs) * 100));
        const rp = Math.max(0, Math.min(100, ((e - nowMs) / totalMs) * 100));
        if (rp <= 0 || lp >= 100) return "";
        const wp = Math.max(5.5, rp - lp);
        const c = x.title.includes("[紧急插队]") ? "emergency" : x.status === "ACTIVE" ? "active" : "pending";
        const tip = `${x.user_name} · ${x.title} (v${x.version}) | ${x.start_time.slice(5, 16)} ~ ${x.end_time.slice(5, 16)}`;
        return `<div class="tl-bar ${c}" style="left:${lp.toFixed(2)}%;width:${wp.toFixed(2)}%" title="${escapeHtml(tip)}">${escapeHtml(x.user_name)} · ${escapeHtml(x.title)}</div>`;
      }).join("");
      return `<div class="tl-row">
        <div class="tl-res-label">
          <span>${escapeHtml(r.name)}</span>
          <span class="tl-res-sub">${escapeHtml(r.node_host)}</span>
        </div>
        <div class="tl-track">
          <div class="tl-grid-bg">${"<span></span>".repeat(7)}</div>
          <div class="tl-now-line" title="当前时刻"></div>
          ${bars}
        </div>
      </div>`;
    }).join("");

  document.getElementById("reservation-tbody").innerHTML = snap.reservations.slice(0, 25).map((r) => {
    const canAct = state.user && (state.user.role === "admin" || state.user.user_id === r.user_id);
    const isLive = r.status === "PENDING" || r.status === "ACTIVE";
    const stMeta = STATUS_BADGE[r.status] || { cls: "badge-slate", label: r.status };
    let btns = '<span class="hint">—</span>';
    if (canAct && isLive) {
      btns = `<div class="td-actions">` +
        `${r.status === "PENDING" ? `<button class="btn btn-primary btn-sm" data-res-act="checkin" data-id="${r.id}" data-ver="${r.version}" type="button">签到</button>` : ""}` +
        `<button class="btn btn-secondary btn-sm" data-res-act="edit" data-id="${r.id}" data-ver="${r.version}" type="button">修改/转让</button>` +
        `<button class="btn btn-secondary btn-sm" data-res-act="renew" data-id="${r.id}" data-ver="${r.version}" type="button">续期+2h</button>` +
        `<button class="btn btn-danger btn-sm" data-res-act="release" data-id="${r.id}" data-ver="${r.version}" type="button">释放</button>` +
        `</div>`;
    }
    return `<tr>
      <td class="mono">#${r.id} <span class="badge badge-blue">v${r.version}</span></td>
      <td><strong>${escapeHtml(r.resource_name)}</strong></td>
      <td>${escapeHtml(r.title)}</td>
      <td>${escapeHtml(r.user_name)}</td>
      <td class="mono">${escapeHtml(r.start_time.slice(5, 16))} ~ ${escapeHtml(r.end_time.slice(5, 16))}</td>
      <td><span class="badge ${stMeta.cls}">${escapeHtml(stMeta.label)}</span></td>
      <td>${btns}</td>
    </tr>`;
  }).join("") || '<tr><td colspan="7"><div class="empty-state">暂无预约记录</div></td></tr>';

  document.getElementById("waitlist-list").innerHTML = snap.waitlist.map((w) => {
    const wBadge = w.status === "PROMOTED" ? "badge-green" : w.status === "WAITING" ? "badge-amber" : "badge-slate";
    return `<div class="mini-card">
      <div class="event-head">
        <span><strong>${escapeHtml(w.resource_name)}</strong> · ${escapeHtml(w.user_name)}</span>
        <span style="display:flex;gap:5px;"><span class="badge badge-blue">P${w.priority}</span><span class="badge ${wBadge}">${escapeHtml(w.status)}</span></span>
      </div>
      <div class="res-meta">${escapeHtml(w.title)} · <span class="mono">${escapeHtml(w.start_time.slice(5, 16))} ~ ${escapeHtml(w.end_time.slice(5, 16))}</span></div>
    </div>`;
  }).join("") || '<div class="empty-state">当前候补队列为空</div>';

  document.getElementById("emergency-list").innerHTML = snap.emergency_requests.map((e) => {
    const eBadge = e.status === "APPROVED" ? "badge-green" : e.status === "PENDING" ? "badge-amber" : "badge-red";
    return `<div class="mini-card">
      <div class="event-head">
        <span><strong>${escapeHtml(e.resource_name)}</strong> · ${escapeHtml(e.requester_name)}</span>
        <span class="badge ${eBadge}">${escapeHtml(e.status)}</span>
      </div>
      <div class="res-meta">理由：${escapeHtml(e.reason)}</div>
      ${state.user && state.user.role === "admin" && e.status === "PENDING" ? `<button class="btn btn-warn btn-sm" style="margin-top:8px" data-em-approve="${e.id}" type="button">管理员审批并原子插队</button>` : ""}
    </div>`;
  }).join("") || '<div class="empty-state">暂无紧急插队申请</div>';

  document.getElementById("idle-list").innerHTML = snap.idle_board.map((p) => {
    const canClose = state.user && p.status === "OPEN" && (state.user.role === "admin" || state.user.user_id === p.poster_id);
    const statusBadge = p.status === "OPEN" ? "badge-green" : p.status === "CLAIMED" ? "badge-blue" : "badge-slate";
    let footer = p.status === "CLAIMED"
      ? `<div class="res-holder-box">已由 <strong>${escapeHtml(p.claimer_name || "-")}</strong> 认领</div>`
      : `<div class="res-holder-box">该闲置公告已关闭</div>`;
    if (p.status === "OPEN") {
      footer = `<div class="res-actions"><button class="btn btn-primary btn-sm" data-idle-act="claim" data-id="${p.id}" type="button">一键认领</button>${canClose ? `<button class="btn btn-danger btn-sm" data-idle-act="close" data-id="${p.id}" type="button">关闭公告</button>` : ""}</div>`;
    }
    return `<div class="res-card ${p.status === "OPEN" ? "idle" : "busy"}">
      <div class="res-top">
        <span class="res-name">${escapeHtml(p.resource_name)}</span>
        <span class="badge ${statusBadge}">${escapeHtml(p.status)}</span>
      </div>
      <div class="res-meta">发布者：<strong>${escapeHtml(p.poster_name)}</strong> · 截止 <span class="mono">${escapeHtml((p.available_until || "").slice(5, 16))}</span></div>
      <div class="res-meta">${escapeHtml(p.note)}</div>
      ${footer}
    </div>`;
  }).join("") || '<div class="empty-state">暂无闲置算力公告</div>';

  const isAdmin = state.user && state.user.role === "admin";
  document.getElementById("admin-guard-msg").classList.toggle("hidden", !!isAdmin);
  document.getElementById("admin-panel-body").classList.toggle("hidden", !isAdmin);
  if (isAdmin) {
    document.getElementById("admin-res-status-list").innerHTML = snap.resources.map((r) => {
      const stCls = r.status === "ONLINE" ? "badge-green" : "badge-red";
      return `<div class="mini-card" style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
        <div>
          <strong>${escapeHtml(r.name)}</strong> <span class="badge ${stCls}">${escapeHtml(r.status)}</span>
          <div class="res-meta">${escapeHtml(r.node_host)} · ${escapeHtml(r.spec)}</div>
        </div>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-ghost btn-sm" data-adm-edit="${escapeHtml(r.id)}" type="button">编辑资料</button>
          <button class="btn btn-secondary btn-sm" data-adm-st="ONLINE" data-rid="${escapeHtml(r.id)}" type="button">上线</button>
          <button class="btn btn-warn btn-sm" data-adm-st="MAINTENANCE" data-rid="${escapeHtml(r.id)}" type="button">维护</button>
        </div>
      </div>`;
    }).join("");
    if (snap.quota) {
      document.getElementById("aq-conc").value = snap.quota.max_concurrent_per_user;
      document.getElementById("aq-dur").value = snap.quota.max_duration_hours;
    }
  }

  const sel = document.getElementById("form-resource");
  const prev = sel.value;
  sel.innerHTML = snap.resources.map((r) => `<option value="${escapeHtml(r.id)}">${escapeHtml(r.name)} (${escapeHtml(r.status)})</option>`).join("");
  if (prev && snap.resources.some((r) => r.id === prev)) sel.value = prev;

  const auditResSel = document.getElementById("audit-filter-res");
  if (auditResSel) {
    const prevAudRes = auditResSel.value;
    auditResSel.innerHTML = `<option value="">全部资源</option>` +
      snap.resources.map((r) => `<option value="${escapeHtml(r.id)}">${escapeHtml(r.name)}</option>`).join("");
    if (prevAudRes && snap.resources.some((r) => r.id === prevAudRes)) auditResSel.value = prevAudRes;
  }
}

async function loadStatsAndAudit() {
  try {
    const resFilter = document.getElementById("audit-filter-res")?.value || "";
    const actFilter = document.getElementById("audit-filter-action")?.value || "";
    const auditParams = new URLSearchParams({ limit: "25" });
    if (resFilter) auditParams.set("resource_id", resFilter);
    if (actFilter) auditParams.set("action", actFilter);

    const [stats, audits] = await Promise.all([
      apiFetch(`/api/stats/utilization?days=${state.statsDays}`),
      apiFetch(`/api/audit-logs?${auditParams.toString()}`),
    ]);

    document.getElementById("stats-box").innerHTML = stats.resources.map((r) =>
      `<div class="mini-card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
          <strong>${escapeHtml(r.resource_name)}</strong>
          <span class="mono" style="font-weight:700;">${r.booked_hours}h <span class="hint">(${r.utilization_pct}%)</span></span>
        </div>
        <div class="bar-bg"><div class="bar-fill" style="width:${Math.max(r.utilization_pct > 0 ? 4 : 0, r.utilization_pct)}%"></div></div>
      </div>`
    ).join("");

    document.getElementById("member-stats-box").innerHTML = stats.members.map((m) =>
      `<div class="mini-card" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <strong>${escapeHtml(m.display_name)}</strong>
        <span class="mono">有效 ${m.effective_hours}h · 爽约率 ${m.no_show_rate_pct}%（${m.expired_count}/${m.total_bookings}）</span>
      </div>`
    ).join("") || '<div class="empty-state">暂无统计窗口内的成员记录</div>';

    document.getElementById("audit-box").innerHTML = audits.logs.map((a) =>
      `<div class="mini-card">
        <div class="event-head">
          <span class="mono"><span class="event-seq">#${a.seq}</span> · ${escapeHtml(a.action)}</span>
          <span class="badge ${a.outcome === "CONFLICT" ? "badge-red" : "badge-green"}">${escapeHtml(a.outcome)}</span>
        </div>
        <div class="res-meta">${escapeHtml(a.actor_name)} · ${escapeHtml(a.resource_id || "global")} · <span class="mono">${escapeHtml((a.created_at || "").slice(11, 19))}</span></div>
      </div>`
    ).join("") || '<div class="empty-state">当前筛选条件下暂无审计日志</div>';
  } catch (_) {}
}

function openModal(mode, rid = null) {
  state.modalMode = mode;
  const titles = { reservation: "新建算力 / 仪器预约", waitlist: "加入候补队列", emergency: "提交紧急科研插队申请", idle: "发布闲置算力公告" };
  document.getElementById("modal-title").textContent = titles[mode] || "提交";
  const priWrap = document.getElementById("form-priority-wrap");
  if (priWrap) priWrap.classList.toggle("hidden", mode !== "waitlist");
  if (rid) document.getElementById("form-resource").value = rid;
  document.getElementById("modal-backdrop").classList.remove("hidden");
}

document.addEventListener("DOMContentLoaded", () => {
  try {
    const savedTheme = localStorage.getItem("labsync_theme");
    if (savedTheme === "dark" || savedTheme === "light") applyTheme(savedTheme);
  } catch (_) {}

  document.getElementById("auth-tab-login").addEventListener("click", () => showAuthScreen("login"));
  document.getElementById("auth-tab-register").addEventListener("click", () => showAuthScreen("register"));

  document.getElementById("btn-theme-toggle")?.addEventListener("click", toggleTheme);
  document.getElementById("btn-auth-theme-toggle")?.addEventListener("click", toggleTheme);

  document.querySelectorAll("button[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById(btn.dataset.closeModal)?.classList.add("hidden");
    });
  });

  ["modal-backdrop", "edit-backdrop", "edit-res-backdrop"].forEach((id) => {
    const el = document.getElementById(id);
    el?.addEventListener("click", (e) => {
      if (e.target === el) el.classList.add("hidden");
    });
  });

  document.querySelectorAll("button[data-quick-login]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const [username, password] = btn.dataset.quickLogin.split(":");
      try {
        const res = await apiFetch("/api/auth/login", { method: "POST", body: JSON.stringify({ username, password }) });
        await enterApp(res);
        showBanner(`登录成功：${res.display_name} (${res.role})`, "success");
      } catch (err) {
        showAuthError(err.message);
      }
    });
  });

  document.getElementById("btn-guest-enter").addEventListener("click", async () => {
    await enterApp(null);
    showBanner("已进入游客只读模式（写操作将触发 401 鉴权拦截）", "info");
  });

  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({
          username: document.getElementById("login-username").value.trim(),
          password: document.getElementById("login-password").value,
        }),
      });
      await enterApp(res);
      showBanner(`登录成功：欢迎回来，${res.display_name}`, "success");
    } catch (err) {
      showAuthError(err.message);
    }
  });

  document.getElementById("register-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await apiFetch("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({
          username: document.getElementById("reg-username").value.trim(),
          display_name: document.getElementById("reg-display").value.trim(),
          password: document.getElementById("reg-password").value,
        }),
      });
      document.getElementById("register-form").reset();
      await enterApp(res);
      showBanner(`注册并登录成功：欢迎加入 LabSync，${res.display_name}！`, "success");
    } catch (err) {
      showAuthError(err.message);
    }
  });

  document.querySelectorAll(".nav-item, .mobile-nav-btn").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
  document.getElementById("btn-switch-account").addEventListener("click", () => showAuthScreen("login"));
  document.getElementById("btn-logout").addEventListener("click", async () => {
    try { await apiFetch("/api/auth/logout", { method: "POST" }); } catch (_) {}
    state.token = null;
    state.user = null;
    showAuthScreen("login");
  });
  document.getElementById("btn-close-alert").addEventListener("click", () => document.getElementById("alert-banner").classList.add("hidden"));
  document.getElementById("btn-new-res").addEventListener("click", () => openModal("reservation"));
  document.getElementById("btn-emergency").addEventListener("click", () => openModal("emergency"));
  document.getElementById("btn-idle-post").addEventListener("click", () => openModal("idle"));
  document.getElementById("btn-modal-cancel").addEventListener("click", () => document.getElementById("modal-backdrop").classList.add("hidden"));
  document.getElementById("btn-edit-cancel").addEventListener("click", () => document.getElementById("edit-backdrop").classList.add("hidden"));
  document.getElementById("btn-export-csv").addEventListener("click", () => {
    window.open(`/api/stats/export.csv?days=${state.statsDays}`, "_blank");
  });

  document.getElementById("btn-copy-lan").addEventListener("click", async () => {
    try {
      const info = await apiFetch("/api/network/info");
      const url = info.lan_url || location.origin;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(url);
      }
      showBanner(`局域网共享地址：${url}（已复制，当前在线终端 ${info.active_ws_clients} 台）`, "info");
    } catch (_) {
      showBanner(`当前访问地址：${location.origin}`, "info");
    }
  });

  document.getElementById("btn-sim-gap").addEventListener("click", async () => {
    if (state.resyncPromise) return;
    await handleIncomingEvent({ seq: state.lastSeq + 3, event_type: "SIMULATED_GAP" });
  });

  document.getElementById("btn-stats-7d").addEventListener("click", async () => {
    state.statsDays = 7;
    document.getElementById("btn-stats-7d").className = "btn btn-primary btn-sm";
    document.getElementById("btn-stats-30d").className = "btn btn-ghost btn-sm";
    await loadStatsAndAudit();
  });
  document.getElementById("btn-stats-30d").addEventListener("click", async () => {
    state.statsDays = 30;
    document.getElementById("btn-stats-30d").className = "btn btn-primary btn-sm";
    document.getElementById("btn-stats-7d").className = "btn btn-ghost btn-sm";
    await loadStatsAndAudit();
  });

  document.getElementById("audit-filter-res")?.addEventListener("change", loadStatsAndAudit);
  document.getElementById("audit-filter-action")?.addEventListener("change", loadStatsAndAudit);
  document.getElementById("btn-audit-filter-reset")?.addEventListener("click", () => {
    const r = document.getElementById("audit-filter-res");
    const a = document.getElementById("audit-filter-action");
    if (r) r.value = "";
    if (a) a.value = "";
    loadStatsAndAudit();
  });

  document.getElementById("resource-grid").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    openModal(btn.dataset.action === "book" ? "reservation" : "waitlist", btn.dataset.rid);
  });

  document.getElementById("reservation-tbody").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-res-act]");
    if (!btn) return;
    const id = Number(btn.dataset.id), ver = Number(btn.dataset.ver), act = btn.dataset.resAct;
    if (act === "edit") {
      const r = state.snapshot.reservations.find((x) => x.id === id);
      if (!r) return;
      document.getElementById("edit-id").value = String(r.id);
      document.getElementById("edit-expected-ver").value = String(r.version);
      document.getElementById("edit-ver-badge").textContent = `基于 v${r.version}`;
      document.getElementById("edit-title").value = r.title;
      document.getElementById("edit-end-delta").value = "0";
      document.getElementById("edit-transfer-user").innerHTML = `<option value="">保持当前持有人 (${escapeHtml(r.user_name)})</option>` +
        (state.snapshot.users || []).map((u) => `<option value="${u.id}">${escapeHtml(u.display_name)} (${escapeHtml(u.username)})</option>`).join("");
      document.getElementById("edit-backdrop").classList.remove("hidden");
      return;
    }
    try {
      if (act === "checkin") {
        await apiFetch(`/api/reservations/${id}/checkin`, { method: "POST", body: JSON.stringify({ expected_version: ver }) });
        showBanner(`预约 #${id} 签到成功`, "success");
      } else if (act === "renew") {
        await apiFetch(`/api/reservations/${id}/renew`, { method: "POST", body: JSON.stringify({ expected_version: ver, extend_hours: 2 }) });
        showBanner(`预约 #${id} 续期 +2 小时成功`, "success");
      } else if (act === "release") {
        await apiFetch(`/api/reservations/${id}/release`, { method: "POST", body: JSON.stringify({ expected_version: ver }) });
        showBanner(`预约 #${id} 已释放`, "success");
      }
    } catch (_) {}
  });

  document.getElementById("emergency-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-em-approve]");
    if (!btn) return;
    try {
      await apiFetch(`/api/emergency-requests/${btn.dataset.emApprove}/approve`, { method: "POST" });
      showBanner("紧急插队申请已审批并完成原子重排", "success");
    } catch (_) {}
  });

  document.getElementById("idle-list").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-idle-act]");
    if (!btn) return;
    const id = btn.dataset.id;
    try {
      if (btn.dataset.idleAct === "claim") {
        await apiFetch(`/api/idle-board/${id}/claim`, { method: "POST" });
        showBanner(`已成功认领闲置算力公告 #${id}`, "success");
      } else {
        await apiFetch(`/api/idle-board/${id}/close`, { method: "POST" });
        showBanner(`已关闭闲置算力公告 #${id}`, "info");
      }
    } catch (_) {}
  });

  document.getElementById("modal-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const resource_id = document.getElementById("form-resource").value;
    const title = document.getElementById("form-title").value.trim();
    const startOffset = parseInt(document.getElementById("form-start-offset").value, 10) || 0;
    const duration = parseInt(document.getElementById("form-duration").value, 10) || 2;
    const startDt = new Date(Date.now() + startOffset * 3600 * 1000);
    const endDt = new Date(startDt.getTime() + duration * 3600 * 1000);
    const start_time = startDt.toISOString().replace(/\.\d{3}Z$/, "Z");
    const end_time = endDt.toISOString().replace(/\.\d{3}Z$/, "Z");
    try {
      if (state.modalMode === "reservation") {
        await apiFetch("/api/reservations", { method: "POST", headers: { "Idempotency-Key": genUUID() }, body: JSON.stringify({ resource_id, title, start_time, end_time }) });
        showBanner("预约提交成功", "success");
      } else if (state.modalMode === "waitlist") {
        const priority = parseInt(document.getElementById("form-priority")?.value, 10) || 2;
        await apiFetch("/api/waitlist", { method: "POST", body: JSON.stringify({ resource_id, title, start_time, end_time, priority }) });
        showBanner(`已加入候补队列（优先级 P${priority}）`, "success");
      } else if (state.modalMode === "emergency") {
        await apiFetch("/api/emergency-requests", { method: "POST", body: JSON.stringify({ resource_id, title, reason: title, start_time, end_time }) });
        showBanner("紧急插队申请已提交", "info");
      } else if (state.modalMode === "idle") {
        await apiFetch("/api/idle-board", { method: "POST", body: JSON.stringify({ resource_id, note: title, available_until: end_time }) });
        showBanner("闲置算力公告已发布", "success");
      }
      document.getElementById("modal-backdrop").classList.add("hidden");
    } catch (err) {
      if (err && err.status === 409) document.getElementById("modal-backdrop").classList.add("hidden");
    }
  });

  document.getElementById("edit-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const id = Number(document.getElementById("edit-id").value);
    const expected_version = Number(document.getElementById("edit-expected-ver").value);
    const title = document.getElementById("edit-title").value.trim();
    const transferVal = document.getElementById("edit-transfer-user").value;
    const endDelta = parseInt(document.getElementById("edit-end-delta").value, 10) || 0;
    const orig = state.snapshot.reservations.find((x) => x.id === id);
    const payload = { expected_version, title };
    if (transferVal) payload.transfer_to_user_id = Number(transferVal);
    if (endDelta !== 0 && orig) {
      payload.end_time = new Date(Date.parse(orig.end_time) + endDelta * 3600 * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
    }
    try {
      await apiFetch(`/api/reservations/${id}`, { method: "PATCH", body: JSON.stringify(payload) });
      document.getElementById("edit-backdrop").classList.add("hidden");
      showBanner(`预约 #${id} 乐观锁修改成功`, "success");
    } catch (err) {
      if (err && err.status === 409) document.getElementById("edit-backdrop").classList.add("hidden");
    }
  });

  document.getElementById("admin-res-status-list").addEventListener("click", async (e) => {
    const editBtn = e.target.closest("button[data-adm-edit]");
    if (editBtn && state.snapshot) {
      const r = state.snapshot.resources.find((x) => x.id === editBtn.dataset.admEdit);
      if (!r) return;
      document.getElementById("er-id").value = r.id;
      document.getElementById("er-id-badge").textContent = r.id;
      document.getElementById("er-name").value = r.name;
      document.getElementById("er-cat").value = r.category;
      document.getElementById("er-mem").value = r.memory_gb || 0;
      document.getElementById("er-host").value = r.node_host;
      document.getElementById("er-spec").value = r.spec;
      document.getElementById("edit-res-backdrop").classList.remove("hidden");
      return;
    }
    const btn = e.target.closest("button[data-adm-st]");
    if (!btn) return;
    try {
      await apiFetch(`/api/resources/${btn.dataset.rid}/status`, { method: "PATCH", body: JSON.stringify({ status: btn.dataset.admSt }) });
      showBanner(`已切换资源 ${btn.dataset.rid} 状态为 ${btn.dataset.admSt}`, "info");
    } catch (_) {}
  });

  document.getElementById("btn-er-cancel").addEventListener("click", () => {
    document.getElementById("edit-res-backdrop").classList.add("hidden");
  });
  document.getElementById("edit-res-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const rid = document.getElementById("er-id").value;
    try {
      await apiFetch(`/api/resources/${rid}`, {
        method: "PUT",
        body: JSON.stringify({
          name: document.getElementById("er-name").value.trim(),
          category: document.getElementById("er-cat").value,
          memory_gb: parseInt(document.getElementById("er-mem").value, 10) || 0,
          node_host: document.getElementById("er-host").value.trim(),
          spec: document.getElementById("er-spec").value.trim(),
        }),
      });
      document.getElementById("edit-res-backdrop").classList.add("hidden");
      showBanner(`已更新资源 ${rid} 资料并广播同步`, "success");
    } catch (_) {}
  });

  document.getElementById("admin-add-res-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const specRaw = document.getElementById("ar-spec").value.trim();
    const parts = specRaw.split("·").map((s) => s.trim());
    try {
      await apiFetch("/api/resources", {
        method: "POST",
        body: JSON.stringify({
          id: document.getElementById("ar-id").value.trim(),
          name: document.getElementById("ar-name").value.trim(),
          category: document.getElementById("ar-cat").value || "GPU",
          node_host: parts[0] || "node-custom",
          spec: parts[1] || specRaw,
          memory_gb: parseInt(document.getElementById("ar-mem").value, 10) || 0,
        }),
      });
      document.getElementById("admin-add-res-form").reset();
      showBanner("新资源已建档并同步至全员看板", "success");
    } catch (_) {}
  });

  document.getElementById("admin-quota-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/api/quota", {
        method: "PUT",
        body: JSON.stringify({
          max_concurrent_per_user: parseInt(document.getElementById("aq-conc").value, 10) || 2,
          max_duration_hours: parseInt(document.getElementById("aq-dur").value, 10) || 24,
          grace_minutes: 15,
          night_bonus_slots: 1,
          night_start_hour: 22,
          night_end_hour: 8,
        }),
      });
      showBanner("课题组配额规则已更新并广播", "success");
    } catch (_) {}
  });

  showAuthScreen("login");
});
