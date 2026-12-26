/* Sorted — vanilla JS client (relative paths for Home Assistant Ingress) */

const MEMBER_COLORS = [
  "#4F46E5",
  "#0D9488",
  "#E11D48",
  "#D97706",
  "#2563EB",
  "#7C3AED",
  "#059669",
  "#DB2777",
];

const STATUS_LABELS = {
  pending: "Waiting for reply",
  accepted: "Accepted",
  reschedule_requested: "New time suggested",
  declined: "Can't do it",
  done: "Done",
};

const RECURRENCE_LABELS = {
  daily: "Daily",
  weekdays: "Weekdays",
  weekly: "Weekly",
  monthly: "Monthly",
};

const CHECKLIST_ICONS = ["🎒", "🏊", "🧳", "👶", "🚗", "🏠", "🛒", "🎉"];

const DOSE_CHIPS = ["2.5ml", "5ml", "7.5ml", "10ml"];

const state = {
  appMode: "dev",
  currentMember: null,
  ingressUser: "",
  ingressMatched: false,
  members: [],
  tasks: [],
  checklists: [],
  meds: { presets: [], kids: [], active_cooldown_count: 0 },
  selectedKidId: null,
  openMedForm: null, // { type: 'calpol'|'nurofen'|'custom'|'temp'|'add_kid'|'edit_kid', prefill: {} }
  notifications: [],
  discovery: { persons: [], notify_services: [] },
  geminiConfigured: false,
  geminiModel: "",
  timezone: "",
  activeTab: "for_me",
  selectedAssigneeId: null,
  draftItems: [],
  openInlinePanel: null, // { taskId, type: 'reschedule' | 'decline' | 'edit' }
  openNotifReschedule: null, // { logId, action }
  mediaRecorder: null,
  audioChunks: [],
  isRecording: false,
  toastTimer: null,
  eventSource: null,
  pendingRefresh: false,
  isRefreshing: false,
  refreshTimer: null,
};

const el = (id) => document.getElementById(id);

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function getHeaders() {
  const headers = { "Content-Type": "application/json" };
  if (state.appMode === "dev") {
    const savedMember = sessionStorage.getItem("sorted_member_id");
    if (savedMember) {
      headers["X-Sorted-Member-Id"] = savedMember;
    }
  }
  return headers;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { ...getHeaders(), ...(options.headers || {}) },
  });
  let data = {};
  try {
    data = await res.json();
  } catch {
    // ignore empty body
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

function showToast(message) {
  const toast = el("toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 3200);
}

// ------------------------------------------------------------------
// Date Formatting Helpers
// ------------------------------------------------------------------
function todayLocalIso() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function addDaysIso(isoDate, days) {
  const [y, m, d] = isoDate.split("-").map(Number);
  const dt = new Date(y, m - 1, d + days);
  const pad = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
}

function formatDue(dueAt, allDay) {
  if (!dueAt) return "Anytime";
  const datePart = dueAt.slice(0, 10);
  const timePart = dueAt.includes("T") ? dueAt.split("T")[1].slice(0, 5) : "";
  const today = todayLocalIso();
  const tomorrow = addDaysIso(today, 1);
  const yesterday = addDaysIso(today, -1);

  let dayLabel = "";
  if (datePart === today) {
    dayLabel = "Today";
  } else if (datePart === tomorrow) {
    dayLabel = "Tomorrow";
  } else if (datePart === yesterday) {
    dayLabel = "Yesterday";
  } else {
    const [y, m, d] = datePart.split("-").map(Number);
    const dt = new Date(y, m - 1, d);
    dayLabel = dt.toLocaleDateString(undefined, {
      weekday: "short",
      day: "numeric",
      month: "short",
    });
  }

  if (allDay || !timePart) return dayLabel;
  return `${dayLabel} · ${timePart}`;
}

function formatLocalDateTimeInputs(isoUtcOrDue) {
  const pad = (n) => String(n).padStart(2, "0");
  let dt = new Date();
  if (isoUtcOrDue) {
    const parsed = new Date(isoUtcOrDue);
    if (!Number.isNaN(parsed.getTime())) {
      dt = parsed;
    } else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(isoUtcOrDue)) {
      return { date: isoUtcOrDue.slice(0, 10), time: isoUtcOrDue.slice(11, 16) };
    }
  }
  return {
    date: `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`,
    time: `${pad(dt.getHours())}:${pad(dt.getMinutes())}`,
  };
}

function formatClockTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatDurationMinutes(mins) {
  const total = Math.max(0, Number(mins) || 0);
  if (total < 60) return `${total}m`;
  const h = Math.floor(total / 60);
  const m = total % 60;
  return m ? `${h}h ${m}m` : `${h}h`;
}

function formatRelativeTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  const diffMin = Math.round((Date.now() - d.getTime()) / 60000);
  if (diffMin < 1) return "just now";
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

function getWeekBucket(isoStr) {
  if (!isoStr) return "Earlier";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "Earlier";
  const now = new Date();
  const startOfThisWeek = new Date(now.getFullYear(), now.getMonth(), now.getDate() - ((now.getDay() + 6) % 7));
  const startOfLastWeek = new Date(startOfThisWeek.getTime() - 7 * 86400000);
  if (d >= startOfThisWeek) return "This week";
  if (d >= startOfLastWeek) return "Last week";
  return "Earlier";
}

function isOverdue(task) {
  if (task.status === "done" || !task.due_at) return false;
  const datePart = task.due_at.slice(0, 10);
  const today = todayLocalIso();
  if (datePart < today) return true;
  if (datePart === today && !task.all_day && task.due_at.includes("T")) {
    const now = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    const nowStr = `${today}T${pad(now.getHours())}:${pad(now.getMinutes())}`;
    return task.due_at.slice(0, 16) < nowStr;
  }
  return false;
}

// ------------------------------------------------------------------
// Bootstrap & Refresh
// ------------------------------------------------------------------
async function loadBootstrap() {
  try {
    const data = await api("api/bootstrap");
    state.appMode = data.app_mode;
    state.ingressUser = data.ingress_user || "";
    state.ingressMatched = Boolean(data.ingress_matched);
    if (state.appMode === "ha") {
      sessionStorage.removeItem("sorted_member_id");
    }
    state.members = data.members || [];
    state.currentMember = data.current_member;
    state.tasks = data.tasks || [];
    state.checklists = data.checklists || [];
    state.meds = data.meds || { presets: [], kids: [], active_cooldown_count: 0 };
    ensureSelectedKid();
    state.notifications = data.notifications || [];
    state.geminiConfigured = Boolean(data.gemini_configured);
    state.geminiModel = data.gemini_model || "";
    state.timezone = data.timezone || "";

    if (state.currentMember && !state.selectedAssigneeId) {
      const other = state.members.find((m) => m.id !== state.currentMember.id);
      state.selectedAssigneeId = (other || state.currentMember).id;
    }

    renderHeader();
    renderTimeline();
    renderNotifications();
  } catch (err) {
    showToast(err.message || "Could not load Sorted.");
  }
}

async function refreshTasksAndNotifs() {
  if (state.isRefreshing) {
    state.pendingRefresh = true;
    return;
  }
  state.isRefreshing = true;
  try {
    const [tasksData, notifData, listsData, medsData] = await Promise.all([
      api("api/tasks"),
      api("api/notifications?limit=30"),
      api("api/checklists"),
      api("api/meds"),
    ]);
    state.tasks = tasksData.tasks || [];
    state.notifications = notifData.notifications || [];
    state.checklists = listsData.checklists || [];
    state.meds = medsData.meds || { presets: [], kids: [], active_cooldown_count: 0 };
    ensureSelectedKid();
    renderHeader();
    renderTimeline();
    renderNotifications();
  } catch {
    // quiet retry on next live event / focus / poll
  } finally {
    state.isRefreshing = false;
  }
}

function isUserEditing() {
  const active = document.activeElement;
  const typingInChecklist = Boolean(
    active &&
      (active.id === "newChecklistTitle" ||
        (active.closest && active.closest(".checklist-add-form")))
  );
  const typingInMed = Boolean(
    active && active.closest && active.closest(".med-form-card")
  );
  return Boolean(
    state.openInlinePanel ||
      state.openNotifReschedule ||
      state.openMedForm ||
      typingInChecklist ||
      typingInMed ||
      !el("settingsBackdrop").hidden ||
      !el("confirmCard").hidden
  );
}

function scheduleSafeRefresh() {
  if (isUserEditing()) {
    state.pendingRefresh = true;
    return;
  }
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => {
    state.pendingRefresh = false;
    refreshTasksAndNotifs();
  }, 150);
}

function flushPendingRefresh() {
  if (state.pendingRefresh && !isUserEditing()) {
    state.pendingRefresh = false;
    refreshTasksAndNotifs();
  }
}

function connectLiveEvents() {
  if (typeof EventSource === "undefined") return;
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  try {
    const es = new EventSource("api/events");
    es.onmessage = () => {
      scheduleSafeRefresh();
    };
    es.onerror = () => {
      // Browser auto-reconnects; refresh when back online
      if (es.readyState === EventSource.CLOSED) {
        state.eventSource = null;
      }
    };
    state.eventSource = es;
  } catch {
    // fallback polling still keeps UI synced
  }
}

function getMyNotifications() {
  return state.notifications.filter(
    (n) => !state.currentMember || n.member_id === state.currentMember.id
  );
}

// ------------------------------------------------------------------
// Header & Member Switcher
// ------------------------------------------------------------------
function renderHeader() {
  const badge = el("modeBadge");
  badge.hidden = state.appMode !== "dev";

  const dot = el("currentMemberDot");
  const nameEl = el("currentMemberName");
  if (state.currentMember) {
    dot.style.background = state.currentMember.color;
    nameEl.textContent = state.currentMember.name;
  } else {
    dot.style.background = "#94A3B8";
    nameEl.textContent = "Add parent";
  }

  const unhandledCount = getMyNotifications().filter(
    (n) => !n.handled && n.actions && n.actions.length > 0
  ).length;
  const notifBadge = el("notifBadge");
  if (unhandledCount > 0) {
    notifBadge.textContent = String(unhandledCount);
    notifBadge.hidden = false;
  } else {
    notifBadge.hidden = true;
  }

  const isHa = state.appMode === "ha";
  const switcherBtn = el("memberSwitcherBtn");
  const chevron = el("memberChevron");
  switcherBtn.disabled = isHa;
  switcherBtn.title = isHa ? "Signed in via Home Assistant" : "Switch parent (dev mode)";
  chevron.style.display = isHa ? "none" : "";
  if (isHa) {
    el("memberPopover").hidden = true;
  }

  const popover = el("memberPopover");
  popover.innerHTML = isHa
    ? ""
    : state.members
        .map(
          (m) => `
      <button type="button" class="popover-item ${state.currentMember && m.id === state.currentMember.id ? "is-active" : ""}" data-switch-member="${m.id}">
        <span class="dot" style="background:${escapeHtml(m.color)}"></span>
        <span>${escapeHtml(m.name)}</span>
      </button>`
        )
        .join("");
}

function toggleMemberPopover() {
  if (state.appMode === "ha") return;
  const pop = el("memberPopover");
  pop.hidden = !pop.hidden;
}

// ------------------------------------------------------------------
// Capture / Parse / Confirm Card
// ------------------------------------------------------------------
function renderAssigneePills() {
  const container = el("confirmAssignees");
  container.innerHTML = state.members
    .map((m) => {
      const selected = m.id === state.selectedAssigneeId;
      return `
        <button
          type="button"
          class="assignee-pill ${selected ? "is-selected" : ""}"
          style="--pill-color:${escapeHtml(m.color)}"
          data-pick-assignee="${m.id}"
        >
          <span class="dot" style="background:${escapeHtml(m.color)}"></span>
          ${escapeHtml(m.name)}
        </button>`;
    })
    .join("");

  const saveBtn = el("confirmSaveBtn");
  if (state.currentMember && state.selectedAssigneeId === state.currentMember.id) {
    saveBtn.textContent = "Save for me";
  } else {
    const assignee = state.members.find((m) => m.id === state.selectedAssigneeId);
    saveBtn.textContent = assignee ? `Hand off to ${assignee.name}` : "Save task";
  }
}

function openConfirmCard(parsed = {}, sourceLabel = "Check details before saving") {
  state.draftItems = [];
  el("confirmSingleFields").hidden = false;
  el("confirmBatchList").hidden = true;
  el("confirmBatchList").innerHTML = "";
  el("confirmSourceLabel").textContent = sourceLabel;
  const warnEl = el("confirmWarning");
  if (parsed.warning) {
    warnEl.textContent = parsed.warning;
    warnEl.hidden = false;
  } else {
    warnEl.hidden = true;
  }

  el("confirmTitle").value = parsed.title || "";
  el("confirmNotes").value = parsed.notes || "";
  el("confirmLocation").value = parsed.location || "";

  if (parsed.assigned_to_id) {
    state.selectedAssigneeId = parsed.assigned_to_id;
  } else if (state.currentMember) {
    const other = state.members.find((m) => m.id !== state.currentMember.id);
    state.selectedAssigneeId = (other || state.currentMember).id;
  }

  const dueAt = parsed.due_at || "";
  if (dueAt) {
    el("confirmDate").value = dueAt.slice(0, 10);
    el("confirmTime").value = dueAt.includes("T") ? dueAt.split("T")[1].slice(0, 5) : "";
  } else {
    el("confirmDate").value = "";
    el("confirmTime").value = "";
  }

  const allDay = Boolean(parsed.all_day || (dueAt && !dueAt.includes("T")));
  el("confirmAllDay").checked = allDay;
  el("confirmTimeField").hidden = allDay;
  el("confirmRecurrence").value = parsed.recurrence || "";

  renderAssigneePills();
  el("confirmCard").hidden = false;
  el("confirmTitle").focus();
}

function closeConfirmCard() {
  state.draftItems = [];
  el("confirmBatchList").hidden = true;
  el("confirmBatchList").innerHTML = "";
  el("confirmSingleFields").hidden = false;
  el("confirmCard").hidden = true;
}

function buildDraftItem(item) {
  const entryType = item.entry_type === "med" || item.entry_type === "temp" ? item.entry_type : "task";
  const defaultMember =
    state.currentMember
      ? (state.members.find((m) => m.id !== state.currentMember.id) || state.currentMember)
      : state.members[0];
  const kids = (state.meds && state.meds.kids) || [];
  const dueAt = item.due_at || "";
  if (entryType === "med" || entryType === "temp") {
    const dtParts = formatLocalDateTimeInputs(dueAt || null);
    return {
      entry_type: entryType,
      kid_id: item.kid_id || (kids[0] ? kids[0].id : null),
      med_key: item.med_key || "custom",
      med_name: item.med_name || "",
      dose: item.dose || "",
      temp_c: item.temp_c != null ? String(item.temp_c) : "",
      date: dtParts.date,
      time: dtParts.time,
      notes: item.notes || "",
    };
  }
  const hasTime = Boolean(dueAt && dueAt.includes("T"));
  return {
    entry_type: "task",
    title: item.title || "",
    assigned_to: item.assigned_to_id || (defaultMember ? defaultMember.id : null),
    date: dueAt ? dueAt.slice(0, 10) : "",
    time: hasTime ? dueAt.split("T")[1].slice(0, 5) : "",
    all_day: Boolean(item.all_day || (dueAt && !hasTime) || !dueAt),
    recurrence: item.recurrence || "",
    notes: item.notes || "",
    location: item.location || "",
  };
}

function renderBatchConfirmList() {
  const listEl = el("confirmBatchList");
  const kids = (state.meds && state.meds.kids) || [];
  listEl.innerHTML = state.draftItems
    .map((draft, idx) => {
      const removeBtn = `<button type="button" class="link-btn" data-batch-remove="${idx}">Remove</button>`;
      if (draft.entry_type === "med") {
        const kidOpts = kids
          .map((k) => `<option value="${k.id}" ${k.id === draft.kid_id ? "selected" : ""}>${escapeHtml(k.name)}</option>`)
          .join("");
        return `
          <div class="batch-item-card" data-batch-index="${idx}">
            <div class="batch-item-head">
              <span class="batch-item-tag">💊 Medicine ${idx + 1}</span>
              ${removeBtn}
            </div>
            <div class="field-row">
              <label class="field"><span>Child</span><select data-batch-field="kid_id">${kidOpts || '<option value="">Add a child in Meds</option>'}</select></label>
              <label class="field"><span>Medicine</span><input type="text" data-batch-field="med_name" value="${escapeHtml(draft.med_name || draft.med_key)}" placeholder="Calpol"></label>
            </div>
            <div class="field-row">
              <label class="field"><span>Dose</span><input type="text" data-batch-field="dose" value="${escapeHtml(draft.dose)}" placeholder="5ml"></label>
              <label class="field"><span>Time</span><input type="time" data-batch-field="time" value="${escapeHtml(draft.time)}"></label>
            </div>
          </div>`;
      }
      if (draft.entry_type === "temp") {
        const kidOpts = kids
          .map((k) => `<option value="${k.id}" ${k.id === draft.kid_id ? "selected" : ""}>${escapeHtml(k.name)}</option>`)
          .join("");
        return `
          <div class="batch-item-card" data-batch-index="${idx}">
            <div class="batch-item-head">
              <span class="batch-item-tag">🌡️ Temperature ${idx + 1}</span>
              ${removeBtn}
            </div>
            <div class="field-row">
              <label class="field"><span>Child</span><select data-batch-field="kid_id">${kidOpts || '<option value="">Add a child in Meds</option>'}</select></label>
              <label class="field"><span>Temp (°C)</span><input type="number" step="0.1" min="34" max="43" data-batch-field="temp_c" value="${escapeHtml(draft.temp_c)}"></label>
            </div>
            <div class="field-row">
              <label class="field"><span>Date</span><input type="date" data-batch-field="date" value="${escapeHtml(draft.date)}"></label>
              <label class="field"><span>Time</span><input type="time" data-batch-field="time" value="${escapeHtml(draft.time)}"></label>
            </div>
          </div>`;
      }
      const pills = state.members
        .map(
          (m) => `
          <button type="button" class="assignee-pill ${m.id === draft.assigned_to ? "is-selected" : ""}" style="--pill-color:${escapeHtml(m.color)}" data-batch-assignee="${m.id}" data-batch-index="${idx}">
            <span class="dot" style="background:${escapeHtml(m.color)}"></span>
            ${escapeHtml(m.name)}
          </button>`
        )
        .join("");
      return `
        <div class="batch-item-card" data-batch-index="${idx}">
          <div class="batch-item-head">
            <span class="batch-item-tag">Task ${idx + 1}</span>
            ${removeBtn}
          </div>
          <label class="field">
            <span>Task</span>
            <input type="text" data-batch-field="title" value="${escapeHtml(draft.title)}" placeholder="What needs sorting?">
          </label>
          <div class="field">
            <span>Who’s handling it?</span>
            <div class="assignee-pills">${pills}</div>
          </div>
          <div class="field-row">
            <label class="field"><span>Date</span><input type="date" data-batch-field="date" value="${escapeHtml(draft.date)}"></label>
            <label class="field" ${draft.all_day ? "hidden" : ""}><span>Time</span><input type="time" data-batch-field="time" value="${escapeHtml(draft.time)}"></label>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" data-batch-field="all_day" ${draft.all_day ? "checked" : ""}>
            <span>All day</span>
          </label>
          <div class="field-row">
            <label class="field">
              <span>Repeat</span>
              <select data-batch-field="recurrence">
                <option value="" ${!draft.recurrence ? "selected" : ""}>Once</option>
                <option value="daily" ${draft.recurrence === "daily" ? "selected" : ""}>Daily</option>
                <option value="weekdays" ${draft.recurrence === "weekdays" ? "selected" : ""}>Weekdays</option>
                <option value="weekly" ${draft.recurrence === "weekly" ? "selected" : ""}>Weekly</option>
                <option value="monthly" ${draft.recurrence === "monthly" ? "selected" : ""}>Monthly</option>
              </select>
            </label>
            <label class="field"><span>Notes (optional)</span><input type="text" data-batch-field="notes" value="${escapeHtml(draft.notes)}" placeholder="Extra context…"></label>
          </div>
        </div>`;
    })
    .join("");
  const n = state.draftItems.length;
  el("confirmSaveBtn").textContent = n === 1 ? "Save 1 item" : `Save all ${n} items`;
}

function openBatchConfirmCard(items, warning, sourceLabel) {
  state.draftItems = items.map(buildDraftItem);
  el("confirmSourceLabel").textContent = sourceLabel;
  const warnEl = el("confirmWarning");
  if (warning) {
    warnEl.textContent = warning;
    warnEl.hidden = false;
  } else {
    warnEl.hidden = true;
  }
  el("confirmSingleFields").hidden = true;
  el("confirmBatchList").hidden = false;
  renderBatchConfirmList();
  el("confirmCard").hidden = false;
}

function ensureSelectedKid() {
  const kids = (state.meds && state.meds.kids) || [];
  if (!kids.length) {
    state.selectedKidId = null;
    return;
  }
  if (!kids.some((k) => k.id === state.selectedKidId)) {
    state.selectedKidId = kids[0].id;
  }
}

function handleParsedCaptureResult(parsed, sourceLabel) {
  const items = Array.isArray(parsed.items) && parsed.items.length ? parsed.items : [parsed];
  if (items.length > 1) {
    const parserTag = parsed.parsed_by === "gemini" ? "by Gemini" : "locally";
    openBatchConfirmCard(
      items,
      parsed.warning || "",
      `Split into ${items.length} items ${parserTag} — review before saving`
    );
    showToast(`Split into ${items.length} items — check & tap Save all`);
    return;
  }

  const single = { ...items[0], warning: parsed.warning || items[0].warning || "" };
  if (single.entry_type === "med" || single.entry_type === "temp") {
    el("captureInput").value = parsed.transcript || single.transcript || el("captureInput").value;
    closeConfirmCard();
    state.activeTab = "meds";
    ensureSelectedKid();
    if (single.kid_id) {
      state.selectedKidId = single.kid_id;
    }
    const formType =
      single.entry_type === "temp"
        ? "temp"
        : single.med_key === "nurofen"
          ? "nurofen"
          : single.med_key === "calpol"
            ? "calpol"
            : "custom";
    const dtParts = formatLocalDateTimeInputs(single.due_at || null);
    state.openMedForm = {
      type: formType,
      prefill: {
        med_name: single.med_name || "",
        dose: single.dose || "",
        temp_c: single.temp_c != null ? String(single.temp_c) : "",
        date: dtParts.date,
        time: dtParts.time,
        notes: single.notes || "",
      },
    };
    updateTabsUI();
    renderTimeline();
    showToast(
      single.entry_type === "temp"
        ? "Parsed temperature — check & tap Log"
        : "Parsed medicine — check & tap Log dose"
    );
    return;
  }
  openConfirmCard(single, sourceLabel);
}

async function handleParseText() {
  const input = el("captureInput");
  const text = input.value.trim();
  if (!text || !/[a-z0-9]/i.test(text)) {
    input.focus();
    showToast("Type a task first, tap the mic, or use + Manual entry.");
    return;
  }
  const btn = el("parseBtn");
  btn.disabled = true;
  btn.textContent = "Sorting…";
  try {
    const parsed = await api("api/parse", {
      method: "POST",
      body: JSON.stringify({ text }),
    });
    const label =
      parsed.parsed_by === "gemini"
        ? "Sorted by Gemini — tap to confirm"
        : "Sorted locally — tap to confirm";
    handleParsedCaptureResult(parsed, label);
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Sort";
  }
}

function inferAudioMime(file) {
  const rawType = (file && file.type ? file.type : "").split(";", 1)[0].trim();
  if (rawType && rawType !== "application/octet-stream") {
    return rawType;
  }
  const name = (file && file.name ? file.name : "").toLowerCase();
  if (name.endsWith(".m4a") || name.endsWith(".mp4")) return "audio/mp4";
  if (name.endsWith(".webm")) return "audio/webm";
  if (name.endsWith(".ogg") || name.endsWith(".oga")) return "audio/ogg";
  if (name.endsWith(".wav")) return "audio/wav";
  if (name.endsWith(".mp3")) return "audio/mp3";
  if (name.endsWith(".aac")) return "audio/aac";
  if (name.endsWith(".amr")) return "audio/amr";
  if (name.endsWith(".3gp")) return "audio/3gpp";
  return "audio/mp4";
}

async function uploadAudioForParse(blob, mimeType) {
  if (!blob || blob.size < 300) {
    showToast("Didn't catch any audio — try speaking a bit longer.");
    return;
  }
  const hint = el("captureHint");
  hint.textContent = "Transcribing & sorting voice note…";
  try {
    const base64 = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onloadend = () => {
        const result = String(reader.result || "");
        resolve(result.includes(",") ? result.split(",", 2)[1] : result);
      };
      reader.onerror = reject;
      reader.readAsDataURL(blob);
    });

    const parsed = await api("api/parse", {
      method: "POST",
      body: JSON.stringify({
        audio_base64: base64,
        audio_mime: mimeType || "audio/webm",
      }),
    });
    el("captureInput").value = parsed.transcript || "";
    const label =
      parsed.parsed_by === "gemini"
        ? "Heard & sorted by Gemini — tap to confirm"
        : "Heard & sorted — tap to confirm";
    handleParsedCaptureResult(parsed, label);
  } catch (err) {
    showToast(err.message);
  } finally {
    hint.textContent = "Say it, it’s sorted — preview before handing off.";
  }
}

function pickRecorderMimeType() {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }
  const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/aac"];
  return candidates.find((t) => MediaRecorder.isTypeSupported(t)) || "";
}

async function toggleRecording() {
  const micBtn = el("micBtn");
  const hint = el("captureHint");

  if (state.isRecording && state.mediaRecorder) {
    state.mediaRecorder.stop();
    return;
  }

  // Fallback on plain local HTTP: native audio recorder on Android, keyboard mic hint on iOS
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    const isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent || "");
    if (isIOS) {
      el("captureInput").focus();
      showToast("Voice button needs HTTPS (Nabu Casa) — or tap your keyboard mic.");
    } else {
      el("audioFileInput").click();
    }
    return;
  }

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    state.audioChunks = [];
    const preferredMime = pickRecorderMimeType();
    const recorder = new MediaRecorder(stream, preferredMime ? { mimeType: preferredMime } : undefined);
    state.mediaRecorder = recorder;
    state.isRecording = true;
    micBtn.classList.add("is-recording");
    hint.textContent = "Listening… tap the mic again when done.";

    recorder.ondataavailable = (ev) => {
      if (ev.data.size > 0) state.audioChunks.push(ev.data);
    };

    recorder.onstop = async () => {
      state.isRecording = false;
      micBtn.classList.remove("is-recording");
      stream.getTracks().forEach((t) => t.stop());

      const resolvedMime = recorder.mimeType || preferredMime || "audio/mp4";
      const blob = new Blob(state.audioChunks, { type: resolvedMime });
      await uploadAudioForParse(blob, resolvedMime);
    };

    recorder.start();
  } catch (err) {
    state.isRecording = false;
    micBtn.classList.remove("is-recording");
    if (err && (err.name === "NotAllowedError" || err.name === "PermissionDeniedError")) {
      showToast("Allow Microphone access for Home Assistant in your phone settings (or use your keyboard mic).");
      return;
    }
    const isIOS = /iPhone|iPad|iPod/i.test(navigator.userAgent || "");
    if (isIOS) {
      el("captureInput").focus();
      showToast("Voice button unavailable — tap your keyboard mic to dictate.");
    } else {
      el("audioFileInput").click();
    }
  }
}

async function handleSaveConfirmedTask() {
  if (state.draftItems.length > 0) {
    for (let i = 0; i < state.draftItems.length; i += 1) {
      const d = state.draftItems[i];
      if (d.entry_type === "task" && !String(d.title || "").trim()) {
        showToast(`Please enter a title for Task ${i + 1}.`);
        return;
      }
      if ((d.entry_type === "med" || d.entry_type === "temp") && !d.kid_id) {
        showToast("Add a child in the Meds tab first.");
        return;
      }
      if (d.entry_type === "temp" && (!d.temp_c || Number.isNaN(Number(d.temp_c)))) {
        showToast(`Enter a valid temperature for item ${i + 1}.`);
        return;
      }
    }

    const btn = el("confirmSaveBtn");
    btn.disabled = true;
    try {
      let tasksSaved = 0;
      let medsSaved = 0;
      let tempsSaved = 0;
      for (const d of state.draftItems) {
        if (d.entry_type === "med") {
          await api("api/meds", {
            method: "POST",
            body: JSON.stringify({
              kid_id: Number(d.kid_id),
              med_key: d.med_key || "custom",
              med_name: String(d.med_name || "").trim(),
              dose: String(d.dose || "").trim(),
              given_at: d.date && d.time ? `${d.date}T${d.time}` : null,
              notes: String(d.notes || "").trim(),
              notify_when_safe: true,
            }),
          });
          medsSaved += 1;
        } else if (d.entry_type === "temp") {
          await api("api/temps", {
            method: "POST",
            body: JSON.stringify({
              kid_id: Number(d.kid_id),
              temp_c: Number(d.temp_c),
              measured_at: d.date && d.time ? `${d.date}T${d.time}` : null,
              notes: String(d.notes || "").trim(),
            }),
          });
          tempsSaved += 1;
        } else {
          const allDay = Boolean(d.all_day || !d.time);
          const dueAt = d.date ? (allDay ? d.date : `${d.date}T${d.time}`) : null;
          const assignedTo = Number(d.assigned_to || (state.currentMember && state.currentMember.id));
          await api("api/tasks", {
            method: "POST",
            body: JSON.stringify({
              title: String(d.title || "").trim(),
              notes: String(d.notes || "").trim(),
              location: String(d.location || "").trim(),
              assigned_to: assignedTo,
              created_by: state.currentMember ? state.currentMember.id : assignedTo,
              due_at: dueAt,
              all_day: allDay,
              recurrence: d.recurrence || "",
            }),
          });
          tasksSaved += 1;
        }
      }
      el("captureInput").value = "";
      closeConfirmCard();
      await refreshTasksAndNotifs();
      const parts = [];
      if (tasksSaved) parts.push(`${tasksSaved} task${tasksSaved === 1 ? "" : "s"}`);
      if (medsSaved) parts.push(`${medsSaved} dose${medsSaved === 1 ? "" : "s"}`);
      if (tempsSaved) parts.push(`${tempsSaved} temp${tempsSaved === 1 ? "" : "s"}`);
      showToast(`Saved ${parts.join(", ")}`);
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
    return;
  }

  const title = el("confirmTitle").value.trim();
  if (!title) {
    showToast("Please enter a task title.");
    el("confirmTitle").focus();
    return;
  }
  const assignedTo = state.selectedAssigneeId || (state.currentMember && state.currentMember.id);
  if (!assignedTo) {
    showToast("Add a household member in Settings first.");
    return;
  }

  const dateVal = el("confirmDate").value;
  const timeVal = el("confirmTime").value;
  const allDay = el("confirmAllDay").checked || !timeVal;
  let dueAt = null;
  if (dateVal) {
    dueAt = allDay ? dateVal : `${dateVal}T${timeVal}`;
  }

  const btn = el("confirmSaveBtn");
  btn.disabled = true;
  try {
    await api("api/tasks", {
      method: "POST",
      body: JSON.stringify({
        title,
        notes: el("confirmNotes").value.trim(),
        location: el("confirmLocation").value.trim(),
        assigned_to: assignedTo,
        created_by: state.currentMember ? state.currentMember.id : assignedTo,
        due_at: dueAt,
        all_day: allDay,
        recurrence: el("confirmRecurrence").value || "",
      }),
    });
    el("captureInput").value = "";
    closeConfirmCard();
    await refreshTasksAndNotifs();

    const assignee = state.members.find((m) => m.id === assignedTo);
    if (state.currentMember && assignedTo !== state.currentMember.id && assignee) {
      showToast(`Handed off to ${assignee.name}`);
      state.activeTab = "sent";
      updateTabsUI();
      renderTimeline();
    } else {
      showToast("Saved to For Me");
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
  }
}

// ------------------------------------------------------------------
// Timeline Rendering
// ------------------------------------------------------------------
function updateTabsUI() {
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.tab === state.activeTab;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  });
}

function getFilteredTasks() {
  const meId = state.currentMember ? state.currentMember.id : null;
  const forMe = state.tasks.filter((t) => t.status !== "done" && t.assigned_to === meId);
  const sent = state.tasks.filter(
    (t) => t.status !== "done" && t.created_by === meId && t.assigned_to !== meId
  );
  const everyone = state.tasks.filter((t) => t.status !== "done");
  const done = state.tasks
    .filter((t) => t.status === "done")
    .sort((a, b) => String(b.completed_at || "").localeCompare(String(a.completed_at || "")));

  el("countForMe").textContent = String(forMe.length);
  el("countSent").textContent = String(sent.length);
  el("countEveryone").textContent = String(everyone.length);
  el("countLists").textContent = String(state.checklists.length);
  const cooldownCount = Number((state.meds && state.meds.active_cooldown_count) || 0);
  const countMedsEl = el("countMeds");
  countMedsEl.textContent = String(cooldownCount);
  countMedsEl.classList.toggle("is-alert", cooldownCount > 0);
  el("countDone").textContent = String(done.length);

  if (state.activeTab === "for_me") return forMe;
  if (state.activeTab === "sent") return sent;
  if (state.activeTab === "everyone") return everyone;
  if (state.activeTab === "lists" || state.activeTab === "meds") return [];
  return done;
}

function groupTasks(tasks) {
  if (state.activeTab === "done") {
    const order = ["This week", "Last week", "Earlier"];
    const buckets = new Map(order.map((k) => [k, []]));
    for (const task of tasks) {
      buckets.get(getWeekBucket(task.completed_at)).push(task);
    }
    return order
      .map((label) => ({ label, items: buckets.get(label), overdue: false }))
      .filter((g) => g.items.length > 0);
  }

  const today = todayLocalIso();
  const tomorrow = addDaysIso(today, 1);
  const buckets = [
    { key: "overdue", label: "Overdue", items: [], overdue: true },
    { key: "today", label: "Today", items: [], overdue: false },
    { key: "tomorrow", label: "Tomorrow", items: [], overdue: false },
    { key: "upcoming", label: "Upcoming", items: [], overdue: false },
    { key: "anytime", label: "Anytime", items: [], overdue: false },
  ];
  const map = Object.fromEntries(buckets.map((b) => [b.key, b]));

  for (const task of tasks) {
    if (!task.due_at) {
      map.anytime.items.push(task);
    } else if (isOverdue(task)) {
      map.overdue.items.push(task);
    } else {
      const datePart = task.due_at.slice(0, 10);
      if (datePart === today) map.today.items.push(task);
      else if (datePart === tomorrow) map.tomorrow.items.push(task);
      else map.upcoming.items.push(task);
    }
  }
  return buckets.filter((g) => g.items.length > 0);
}

function renderTaskCard(task) {
  const meId = state.currentMember ? state.currentMember.id : null;
  const isAssignee = task.assigned_to === meId;
  const isCreator = task.created_by === meId;
  const isShared = task.created_by !== task.assigned_to;
  const isDone = task.status === "done";

  const dueText = isDone
    ? `Done ${formatRelativeTime(task.completed_at)}`
    : formatDue(task.due_at, task.all_day);

  const personMeta =
    task.created_by === task.assigned_to
      ? `<span class="meta-person"><span class="dot" style="background:${escapeHtml(task.assigned_to_color)}"></span>${escapeHtml(task.assigned_to_name)}</span>`
      : `<span class="meta-person"><span class="dot" style="background:${escapeHtml(task.created_by_color)}"></span>${escapeHtml(task.created_by_name)} → <span class="dot" style="background:${escapeHtml(task.assigned_to_color)}"></span>${escapeHtml(task.assigned_to_name)}</span>`;

  const locationMeta = task.location ? `<span>📍 ${escapeHtml(task.location)}</span>` : "";
  const repeatMeta =
    task.recurrence && RECURRENCE_LABELS[task.recurrence]
      ? `<span class="repeat-chip">🔁 ${escapeHtml(RECURRENCE_LABELS[task.recurrence])}</span>`
      : "";
  const notesHtml = task.notes ? `<p class="task-notes">${escapeHtml(task.notes)}</p>` : "";

  let statusCallout = "";
  const proposerIsMe = task.proposed_by != null && task.proposed_by === meId;
  const canApproveReschedule =
    task.proposed_by != null
      ? meId !== task.proposed_by && (isCreator || isAssignee)
      : isCreator;

  if (task.status === "reschedule_requested" && task.proposed_due_at) {
    const proposedText = formatDue(task.proposed_due_at, task.proposed_due_at.length === 10);
    const otherName = isCreator ? task.assigned_to_name : task.created_by_name;
    const noteSuffix = task.status_note ? ` — "${escapeHtml(task.status_note)}"` : "";
    if (proposerIsMe) {
      statusCallout = `<div class="task-proposal"><strong>You suggested a new time:</strong> ${escapeHtml(proposedText)}${noteSuffix} <em>(waiting for ${escapeHtml(otherName)} to approve)</em></div>`;
    } else {
      const proposerLabel = task.proposed_by_name || "Partner";
      statusCallout = `<div class="task-proposal"><strong>${escapeHtml(proposerLabel)} suggested a new time:</strong> ${escapeHtml(proposedText)}${noteSuffix}</div>`;
    }
  } else if (task.status === "declined") {
    statusCallout = `<div class="task-decline-note"><strong>${escapeHtml(task.assigned_to_name)} can't do this one</strong>${task.status_note ? ` — "${escapeHtml(task.status_note)}"` : ""}</div>`;
  }

  const isParticipant = isCreator || isAssignee;
  const canSetAnytimeDirect = !task.due_at && (!isShared || isAssignee);

  const actions = [];
  if (isDone) {
    if (isParticipant) {
      actions.push(`<button class="btn btn-secondary btn-sm" data-task-action="reopen" data-task-id="${task.id}">Reopen</button>`);
      actions.push(`<button class="btn btn-ghost btn-sm" data-delete-task="${task.id}">Delete</button>`);
    }
  } else {
    if (isAssignee && task.status === "pending") {
      actions.push(`<button class="btn btn-success btn-sm" data-task-action="accept" data-task-id="${task.id}">Accept</button>`);
    }
    if (task.status === "reschedule_requested" && canApproveReschedule) {
      actions.push(`<button class="btn btn-success btn-sm" data-task-action="accept_reschedule" data-task-id="${task.id}">Approve new time</button>`);
    }
    if (isAssignee) {
      actions.push(`<button class="btn btn-primary btn-sm" data-task-action="done" data-task-id="${task.id}">Done</button>`);
    }
    if (isParticipant) {
      actions.push(`<button class="btn btn-warn btn-sm" data-open-panel="reschedule" data-task-id="${task.id}">${canSetAnytimeDirect ? "Set time" : "Reschedule"}</button>`);
    }
    if (isAssignee && task.status !== "declined") {
      actions.push(`<button class="btn btn-danger btn-sm" data-open-panel="decline" data-task-id="${task.id}">Can't do it</button>`);
    }
    if (task.status === "declined" && !isAssignee) {
      actions.push(`<button class="btn btn-success btn-sm" data-take-back="${task.id}">I'll do it</button>`);
    }
    if (isParticipant) {
      actions.push(`<button class="btn btn-secondary btn-sm" data-open-panel="edit" data-task-id="${task.id}">Edit</button>`);
    }
    if (isCreator) {
      actions.push(`<button class="btn btn-ghost btn-sm" data-delete-task="${task.id}">Delete</button>`);
    }
  }

  let inlinePanel = "";
  if (state.openInlinePanel && state.openInlinePanel.taskId === task.id) {
    if (state.openInlinePanel.type === "edit") {
      const defDate = task.due_at ? task.due_at.slice(0, 10) : "";
      const defTime = task.due_at && task.due_at.includes("T") ? task.due_at.split("T")[1].slice(0, 5) : "";
      const isAllDay = Boolean(task.all_day || (task.due_at && !task.due_at.includes("T")));
      const memberOptions = state.members
        .map(
          (m) =>
            `<option value="${m.id}" ${m.id === task.assigned_to ? "selected" : ""}>${escapeHtml(m.name)}</option>`
        )
        .join("");
      const assigneeField =
        !isShared || isCreator
          ? `<label class="field"><span>Who’s handling it?</span><select id="editAssignee_${task.id}">${memberOptions}</select></label>`
          : "";
      const scheduleFields =
        isShared && !canSetAnytimeDirect
          ? `<div class="capture-hint">Date &amp; time changes on shared tasks go through <strong>Reschedule</strong>.</div>`
          : `<div class="field-row">
            <label class="field"><span>Date</span><input type="date" id="editDate_${task.id}" value="${escapeHtml(defDate)}"></label>
            <label class="field" id="editTimeField_${task.id}" ${isAllDay ? "hidden" : ""}><span>Time</span><input type="time" id="editTime_${task.id}" value="${escapeHtml(defTime)}"></label>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" id="editAllDay_${task.id}" data-edit-all-day="${task.id}" ${isAllDay ? "checked" : ""}>
            <span>All day (no specific time)</span>
          </label>`;
      inlinePanel = `
        <div class="inline-panel">
          <label class="field"><span>Task</span><input type="text" id="editTitle_${task.id}" value="${escapeHtml(task.title)}"></label>
          ${assigneeField}
          ${scheduleFields}
          <div class="field-row">
            <label class="field"><span>Notes</span><input type="text" id="editNotes_${task.id}" value="${escapeHtml(task.notes || "")}"></label>
            <label class="field"><span>Location</span><input type="text" id="editLocation_${task.id}" value="${escapeHtml(task.location || "")}"></label>
          </div>
          <label class="field">
            <span>Repeat</span>
            <select id="editRecurrence_${task.id}">
              <option value="" ${!task.recurrence ? "selected" : ""}>Once (no repeat)</option>
              <option value="daily" ${task.recurrence === "daily" ? "selected" : ""}>Every day</option>
              <option value="weekdays" ${task.recurrence === "weekdays" ? "selected" : ""}>Weekdays (Mon–Fri)</option>
              <option value="weekly" ${task.recurrence === "weekly" ? "selected" : ""}>Every week</option>
              <option value="monthly" ${task.recurrence === "monthly" ? "selected" : ""}>Every month</option>
            </select>
          </label>
          <div class="confirm-actions">
            <button class="btn btn-ghost btn-sm" data-close-panel="1">Cancel</button>
            <button class="btn btn-primary btn-sm" data-submit-edit="${task.id}">Save changes</button>
          </div>
        </div>`;
    } else if (state.openInlinePanel.type === "reschedule") {
      const defDate = task.due_at ? task.due_at.slice(0, 10) : addDaysIso(todayLocalIso(), 1);
      const defTime = task.due_at && task.due_at.includes("T") ? task.due_at.split("T")[1].slice(0, 5) : "";
      inlinePanel = `
        <div class="inline-panel">
          <div class="med-dose-chips">
            <button type="button" class="dose-chip" data-quick-snooze="1h" data-task-id="${task.id}">+1 hour</button>
            <button type="button" class="dose-chip" data-quick-snooze="tonight" data-task-id="${task.id}">Tonight 20:00</button>
            <button type="button" class="dose-chip" data-quick-snooze="tomorrow" data-task-id="${task.id}">Tomorrow 09:00</button>
          </div>
          <div class="field-row">
            <label class="field"><span>New date</span><input type="date" id="reschedDate_${task.id}" value="${escapeHtml(defDate)}"></label>
            <label class="field"><span>New time (optional)</span><input type="time" id="reschedTime_${task.id}" value="${escapeHtml(defTime)}"></label>
          </div>
          <label class="field"><span>Note (optional)</span><input type="text" id="reschedNote_${task.id}" placeholder="e.g. Back late from work"></label>
          <div class="confirm-actions">
            <button class="btn btn-ghost btn-sm" data-close-panel="1">Cancel</button>
            <button class="btn btn-primary btn-sm" data-submit-reschedule="${task.id}">${canSetAnytimeDirect ? "Set time" : "Suggest time"}</button>
          </div>
        </div>`;
    } else if (state.openInlinePanel.type === "decline") {
      inlinePanel = `
        <div class="inline-panel">
          <label class="field"><span>Quick note (optional)</span><input type="text" id="declineNote_${task.id}" placeholder="e.g. Clashes with my call"></label>
          <div class="confirm-actions">
            <button class="btn btn-ghost btn-sm" data-close-panel="1">Cancel</button>
            <button class="btn btn-danger btn-sm" data-submit-decline="${task.id}">Send back</button>
          </div>
        </div>`;
    }
  }

  return `
    <article class="task-card ${isDone ? "is-done" : ""}" style="--card-color:${escapeHtml(task.assigned_to_color)}">
      <div class="task-top">
        <h3 class="task-title">${escapeHtml(task.title)}</h3>
        <span class="status-chip status-${escapeHtml(task.status)}">${escapeHtml(STATUS_LABELS[task.status] || task.status)}</span>
      </div>
      <div class="task-meta">
        <span>🕒 ${escapeHtml(dueText)}</span>
        ${repeatMeta}
        ${personMeta}
        ${locationMeta}
      </div>
      ${notesHtml}
      ${statusCallout}
      <div class="task-actions">${actions.join("")}</div>
      ${inlinePanel}
    </article>`;
}

function renderChecklists() {
  const container = el("timelineContainer");
  const iconOptions = CHECKLIST_ICONS.map(
    (ic) => `<option value="${ic}">${ic}</option>`
  ).join("");
  const createForm = `
    <form class="checklist-create-card" id="createChecklistForm">
      <select class="checklist-icon-select" id="newChecklistIcon" aria-label="List icon">${iconOptions}</select>
      <input type="text" id="newChecklistTitle" placeholder="New checklist… e.g. Weekend away" required>
      <button class="btn btn-primary btn-sm" type="submit">Add</button>
    </form>`;

  if (!state.checklists.length) {
    container.innerHTML =
      createForm +
      `<div class="empty-state"><strong>No checklists yet</strong>Create reusable packing or routine lists you can reset in one tap.</div>`;
    return;
  }

  const cards = state.checklists
    .map((cl) => {
      const itemsHtml = cl.items.length
        ? cl.items
            .map(
              (item) => `
              <div class="checklist-item ${item.checked ? "is-checked" : ""}">
                <label>
                  <input type="checkbox" data-toggle-cl-item="${item.id}" ${item.checked ? "checked" : ""}>
                  <span>${escapeHtml(item.label)}</span>
                </label>
                <button type="button" class="checklist-item-del" data-delete-cl-item="${item.id}" aria-label="Remove item">×</button>
              </div>`
            )
            .join("")
        : `<div class="capture-hint" style="padding:4px 2px;">No items yet — add one below.</div>`;
      return `
        <article class="checklist-card">
          <div class="checklist-head">
            <div class="checklist-title-wrap">
              <span aria-hidden="true">${escapeHtml(cl.icon || "🎒")}</span>
              <h3 class="checklist-title">${escapeHtml(cl.title)}</h3>
              <span class="tab-count">${cl.checked_count}/${cl.total_count}</span>
            </div>
            <div class="checklist-head-actions">
              ${cl.checked_count > 0 ? `<button type="button" class="btn btn-secondary btn-sm" data-reset-cl="${cl.id}">Reset</button>` : ""}
              <button type="button" class="btn btn-ghost btn-sm" data-delete-cl="${cl.id}">Delete</button>
            </div>
          </div>
          <div class="checklist-items">${itemsHtml}</div>
          <form class="checklist-add-form" data-add-cl-item-form="${cl.id}">
            <input type="text" placeholder="Add item…" required>
            <button type="submit" class="btn btn-secondary btn-sm">Add</button>
          </form>
        </article>`;
    })
    .join("");

  container.innerHTML = createForm + cards;
}

function renderMedsTab() {
  const container = el("timelineContainer");
  const kids = (state.meds && state.meds.kids) || [];
  ensureSelectedKid();

  if (!kids.length || (state.openMedForm && state.openMedForm.type === "add_kid")) {
    const cancelBtn = kids.length
      ? `<button type="button" class="btn btn-ghost btn-sm" data-close-med-form="1">Cancel</button>`
      : "";
    const intro = !kids.length
      ? `<div class="empty-state" style="padding:26px 18px;"><strong>Kids’ Medicine &amp; Fever Tracker</strong>Track Calpol &amp; Nurofen doses, see safe next-dose countdowns, and log temperatures in °C. Add your first child below to get started.</div>`
      : "";
    container.innerHTML =
      intro +
      `<form class="med-form-card" id="addKidForm">
        <div class="confirm-header">
          <span class="confirm-label">Add a child</span>
          ${cancelBtn}
        </div>
        <div class="field-row">
          <label class="field"><span>Name</span><input type="text" id="newKidName" placeholder="e.g. Leo" required></label>
          <label class="field"><span>Notes (optional)</span><input type="text" id="newKidNotes" placeholder="e.g. Dose weight / allergies"></label>
        </div>
        <div class="confirm-actions">
          <button type="submit" class="btn btn-primary btn-sm">Add child</button>
        </div>
      </form>
      <p class="med-disclaimer">Guidance only — always follow the bottle label &amp; NHS advice for your child’s age and weight.</p>`;
    return;
  }

  const kid = kids.find((k) => k.id === state.selectedKidId) || kids[0];
  const kidBar = `
    <div class="kid-bar">
      ${kids
        .map(
          (k) => `
          <button
            type="button"
            class="kid-pill ${k.id === kid.id ? "is-active" : ""}"
            style="--pill-color:${escapeHtml(k.color)}"
            data-select-kid="${k.id}"
          >
            <span class="dot" style="background:${escapeHtml(k.color)}"></span>
            ${escapeHtml(k.name)}
          </button>`
        )
        .join("")}
      <button type="button" class="btn btn-secondary btn-sm" data-open-med-form="add_kid">+ Child</button>
      <button type="button" class="btn btn-ghost btn-sm" data-open-med-form="edit_kid">Edit</button>
    </div>`;

  const tempHtml = kid.latest_temp
    ? `<span class="temp-pill ${kid.latest_temp.is_fever ? "is-fever" : ""}">🌡️ ${Number(kid.latest_temp.temp_c).toFixed(1)}°C · ${escapeHtml(formatRelativeTime(kid.latest_temp.measured_at))}</span>`
    : `<span class="capture-hint">No temperature logged yet</span>`;

  const statusCards = (kid.statuses || [])
    .map((st) => {
      const cardCls = st.cap_reached ? "is-cap" : st.is_safe_now ? "" : "is-wait";
      const badgeCls = st.cap_reached ? "is-cap" : st.is_safe_now ? "is-safe" : "is-wait";
      let badgeText = "Safe now";
      if (st.cap_reached) {
        badgeText = `24h limit (${st.doses_24h}/${st.max_doses_24h}) · safe ${formatClockTime(st.next_safe_at)}`;
      } else if (!st.is_safe_now && st.next_safe_at) {
        badgeText = `Safe at ${formatClockTime(st.next_safe_at)} (${formatDurationMinutes(st.minutes_until_safe)})`;
      }
      const lastLine = st.last_dose
        ? `Last: ${escapeHtml(st.last_dose.dose || "dose")} at ${escapeHtml(formatClockTime(st.last_dose.given_at))}${st.last_dose.given_by_name ? ` (${escapeHtml(st.last_dose.given_by_name)})` : ""}`
        : `No doses in the last 24h`;
      const capLine =
        st.max_doses_24h > 0
          ? `${st.doses_24h}/${st.max_doses_24h} in 24h · min ${st.min_interval_hours}h apart`
          : `${st.doses_24h} in 24h · min ${st.min_interval_hours}h apart`;
      return `
        <article class="med-status-card ${cardCls}">
          <div class="med-status-head">
            <h3 class="med-status-title">${escapeHtml(st.short_name)}</h3>
            <span class="med-status-badge ${badgeCls}">${escapeHtml(badgeText)}</span>
          </div>
          <div class="med-status-sub">${lastLine}</div>
          <div class="med-status-sub">${escapeHtml(capLine)}</div>
        </article>`;
    })
    .join("");

  const quickActions = `
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
      ${tempHtml}
      ${kid.notes ? `<span class="capture-hint">${escapeHtml(kid.notes)}</span>` : ""}
    </div>
    <div class="med-quick-actions">
      <button type="button" class="btn btn-primary btn-sm" data-open-med-form="calpol">+ Calpol</button>
      <button type="button" class="btn btn-primary btn-sm" data-open-med-form="nurofen">+ Nurofen</button>
      <button type="button" class="btn btn-secondary btn-sm" data-open-med-form="custom">+ Other med</button>
      <button type="button" class="btn btn-warn btn-sm" data-open-med-form="temp">+ Temp (°C)</button>
    </div>`;

  let formHtml = "";
  if (state.openMedForm) {
    const f = state.openMedForm;
    const pre = f.prefill || {};
    const dtParts = pre.date && pre.time ? { date: pre.date, time: pre.time } : formatLocalDateTimeInputs(null);
    if (f.type === "edit_kid") {
      formHtml = `
        <form class="med-form-card" id="editKidForm" data-kid-id="${kid.id}">
          <div class="confirm-header">
            <span class="confirm-label">Edit ${escapeHtml(kid.name)}</span>
            <button type="button" class="btn btn-ghost btn-sm" data-close-med-form="1">Cancel</button>
          </div>
          <div class="field-row">
            <label class="field"><span>Name</span><input type="text" id="editKidName" value="${escapeHtml(kid.name)}" required></label>
            <label class="field"><span>Notes</span><input type="text" id="editKidNotes" value="${escapeHtml(kid.notes || "")}"></label>
          </div>
          <div class="confirm-actions">
            <button type="button" class="btn btn-danger btn-sm" data-delete-kid="${kid.id}">Remove child</button>
            <button type="submit" class="btn btn-primary btn-sm">Save</button>
          </div>
        </form>`;
    } else if (f.type === "temp") {
      formHtml = `
        <form class="med-form-card" id="logTempForm" data-kid-id="${kid.id}">
          <div class="confirm-header">
            <span class="confirm-label">Log temperature for ${escapeHtml(kid.name)}</span>
            <button type="button" class="btn btn-ghost btn-sm" data-close-med-form="1">Cancel</button>
          </div>
          <div class="field-row">
            <label class="field"><span>Temperature (°C)</span><input type="number" step="0.1" min="34" max="43" id="tempValueInput" value="${escapeHtml(pre.temp_c || "")}" placeholder="e.g. 38.4" required></label>
            <label class="field"><span>Notes (optional)</span><input type="text" id="tempNotesInput" value="${escapeHtml(pre.notes || "")}" placeholder="e.g. Before bed"></label>
          </div>
          <div class="field-row">
            <label class="field"><span>Date</span><input type="date" id="tempDateInput" value="${escapeHtml(dtParts.date)}" required></label>
            <label class="field"><span>Time</span><input type="time" id="tempTimeInput" value="${escapeHtml(dtParts.time)}" required></label>
          </div>
          <div class="capture-hint">Readings of 38.0°C or higher automatically alert the other parent.</div>
          <div class="confirm-actions">
            <button type="submit" class="btn btn-primary btn-sm">Log temperature</button>
          </div>
        </form>`;
    } else {
      const preset = (state.meds.presets || []).find((p) => p.key === f.type) || {
        key: f.type,
        name: f.type === "nurofen" ? "Nurofen (Ibuprofen)" : f.type === "calpol" ? "Calpol (Paracetamol)" : "",
        min_interval_hours: f.type === "nurofen" ? 6 : 4,
        max_doses_24h: f.type === "nurofen" ? 3 : f.type === "calpol" ? 4 : 0,
        default_dose: f.type === "nurofen" ? "2.5ml" : f.type === "calpol" ? "5ml" : "",
      };
      const defaultDose = pre.dose || preset.default_dose || "";
      const titleLabel =
        f.type === "custom" ? "Log other medicine" : `Log ${preset.name}`;
      const customFields =
        f.type === "custom"
          ? `<div class="field-row">
              <label class="field"><span>Medicine name</span><input type="text" id="medCustomName" value="${escapeHtml(pre.med_name || "")}" placeholder="e.g. Amoxicillin" required></label>
              <label class="field"><span>Min hours between doses</span><input type="number" step="0.5" min="0.5" max="72" id="medIntervalInput" value="4"></label>
            </div>
            <label class="field"><span>Max doses per 24h (0 = no cap)</span><input type="number" min="0" max="24" id="medMaxInput" value="0"></label>`
          : "";
      const chipsHtml = DOSE_CHIPS.map(
        (d) => `<button type="button" class="dose-chip" data-pick-dose="${d}">${d}</button>`
      ).join("");
      formHtml = `
        <form class="med-form-card" id="logMedForm" data-kid-id="${kid.id}" data-med-key="${escapeHtml(f.type)}">
          <div class="confirm-header">
            <span class="confirm-label">${escapeHtml(titleLabel)} for ${escapeHtml(kid.name)}</span>
            <button type="button" class="btn btn-ghost btn-sm" data-close-med-form="1">Cancel</button>
          </div>
          ${customFields}
          <label class="field"><span>Dose</span><input type="text" id="medDoseInput" value="${escapeHtml(defaultDose)}" placeholder="e.g. 5ml"></label>
          <div class="med-dose-chips">${chipsHtml}</div>
          <div class="field-row">
            <label class="field"><span>Date</span><input type="date" id="medDateInput" value="${escapeHtml(dtParts.date)}" required></label>
            <label class="field"><span>Time</span><input type="time" id="medTimeInput" value="${escapeHtml(dtParts.time)}" required></label>
          </div>
          <label class="field"><span>Notes (optional)</span><input type="text" id="medNotesInput" value="${escapeHtml(pre.notes || "")}" placeholder="e.g. With milk"></label>
          <label class="checkbox-row">
            <input type="checkbox" id="medNotifySafeInput" checked>
            <span>Push alert when next dose is safe</span>
          </label>
          <div class="confirm-actions">
            <button type="submit" class="btn btn-primary btn-sm">Log dose</button>
          </div>
        </form>`;
    }
  }

  const combined = [
    ...(kid.recent_meds || []).map((m) => ({
      kind: "med",
      ts: m.given_at,
      item: m,
    })),
    ...(kid.recent_temps || []).map((t) => ({
      kind: "temp",
      ts: t.measured_at,
      item: t,
    })),
  ]
    .sort((a, b) => String(b.ts).localeCompare(String(a.ts)))
    .slice(0, 16);

  const historyHtml = combined.length
    ? `<section>
        <h2 class="group-heading">Recent history</h2>
        <div class="med-history-card">
          ${combined
            .map((row) => {
              if (row.kind === "med") {
                const m = row.item;
                return `
                  <div class="med-history-row">
                    <div class="med-history-main">
                      <strong>💊 ${escapeHtml(m.med_name)}${m.dose ? ` · ${escapeHtml(m.dose)}` : ""}</strong>
                      <span class="med-history-meta">${escapeHtml(formatClockTime(m.given_at))} (${escapeHtml(formatRelativeTime(m.given_at))})${m.given_by_name ? ` · ${escapeHtml(m.given_by_name)}` : ""}${m.notes ? ` · ${escapeHtml(m.notes)}` : ""}</span>
                    </div>
                    <button type="button" class="checklist-item-del" data-delete-med-log="${m.id}" aria-label="Delete medicine entry">×</button>
                  </div>`;
              }
              const t = row.item;
              return `
                <div class="med-history-row">
                  <div class="med-history-main">
                    <strong>🌡️ ${Number(t.temp_c).toFixed(1)}°C${t.is_fever ? " · Fever" : ""}</strong>
                    <span class="med-history-meta">${escapeHtml(formatClockTime(t.measured_at))} (${escapeHtml(formatRelativeTime(t.measured_at))})${t.logged_by_name ? ` · ${escapeHtml(t.logged_by_name)}` : ""}${t.notes ? ` · ${escapeHtml(t.notes)}` : ""}</span>
                  </div>
                  <button type="button" class="checklist-item-del" data-delete-temp-log="${t.id}" aria-label="Delete temperature entry">×</button>
                </div>`;
            })
            .join("")}
        </div>
      </section>`
    : `<div class="empty-state" style="padding:24px 16px;"><strong>No entries yet for ${escapeHtml(kid.name)}</strong>Tap Calpol, Nurofen, or Temp above — or say <em>“Gave ${escapeHtml(kid.name)} 5ml Calpol”</em> in the box at the top.</div>`;

  container.innerHTML =
    kidBar +
    `<div class="med-grid">${statusCards}</div>` +
    quickActions +
    formHtml +
    historyHtml +
    `<p class="med-disclaimer">Guidance only — always follow the bottle label &amp; NHS advice for your child’s age and weight.</p>`;
}

function renderTimeline() {
  const container = el("timelineContainer");
  const filtered = getFilteredTasks();
  if (state.activeTab === "lists") {
    renderChecklists();
    return;
  }
  if (state.activeTab === "meds") {
    renderMedsTab();
    return;
  }

  if (filtered.length === 0) {
    const emptyCopy = {
      for_me: ["Nothing waiting on you", "Enjoy the breather — new handoffs will pop up here."],
      sent: ["No open handoffs", "Use the box above to hand off a task without nagging."],
      everyone: ["All clear across the house", "Add your first task above to get started."],
      done: ["No completed tasks yet", "Completed cards stay here so you can see what got sorted."],
    }[state.activeTab];
    container.innerHTML = `<div class="empty-state"><strong>${escapeHtml(emptyCopy[0])}</strong>${escapeHtml(emptyCopy[1])}</div>`;
    return;
  }

  const groups = groupTasks(filtered);
  container.innerHTML = groups
    .map(
      (g) => `
      <section>
        <h2 class="group-heading ${g.overdue ? "is-overdue" : ""}">${escapeHtml(g.label)}</h2>
        <div class="group-list">${g.items.map(renderTaskCard).join("")}</div>
      </section>`
    )
    .join("");
}

// ------------------------------------------------------------------
// Notifications Drawer
// ------------------------------------------------------------------
function renderNotifications() {
  const list = el("notifList");
  const titleEl = el("notifDrawerTitle");
  const sub = el("notifDrawerSub");
  const activeName = state.currentMember ? state.currentMember.name : "";
  titleEl.textContent = activeName ? `${activeName}'s Notifications` : "Push Notifications";
  sub.textContent =
    state.appMode === "dev"
      ? `Simulated phone notifications for ${activeName || "this parent"} — switch parent at the top right to see the other phone.`
      : "Recent Home Assistant notifications sent by Sorted.";

  const myNotifs = getMyNotifications();
  if (!myNotifs.length) {
    list.innerHTML = `<div class="empty-state"><strong>No notifications yet</strong>Hand off a task to see push notifications appear here.</div>`;
    return;
  }

  list.innerHTML = myNotifs
    .map((n) => {
      let actionBtns = "";
      if (n.handled && n.resolved_label) {
        actionBtns = `<div class="notif-actions"><span class="status-chip status-done">✓ ${escapeHtml(n.resolved_label)}</span></div>`;
      } else if ((n.actions || []).length) {
        if (n.handled) {
          actionBtns = `<div class="notif-actions"><span class="status-chip status-done">✓ Handled</span></div>`;
        } else {
          actionBtns = `<div class="notif-actions">${n.actions
            .map(
              (a) =>
                `<button class="btn btn-secondary btn-sm" data-notif-action="${escapeHtml(a.action)}" data-notif-id="${n.id}">${escapeHtml(a.title)}</button>`
            )
            .join("")}</div>`;
        }
      }
      let inlineResched = "";
      if (
        state.openNotifReschedule &&
        state.openNotifReschedule.logId === n.id &&
        !n.handled
      ) {
        const defDate = addDaysIso(todayLocalIso(), 1);
        inlineResched = `
          <div class="inline-panel">
            <label class="field">
              <span>Quick reply (like on your lock screen)</span>
              <input type="text" id="notifReschedText_${n.id}" placeholder="e.g. tomorrow 6pm or in 1 hour">
            </label>
            <div class="field-row">
              <label class="field"><span>Or pick date</span><input type="date" id="notifReschedDate_${n.id}" value="${escapeHtml(defDate)}"></label>
              <label class="field"><span>Time (optional)</span><input type="time" id="notifReschedTime_${n.id}"></label>
            </div>
            <label class="field"><span>Note (optional)</span><input type="text" id="notifReschedNote_${n.id}" placeholder="e.g. Running late"></label>
            <div class="confirm-actions">
              <button class="btn btn-ghost btn-sm" data-close-notif-resched="1">Cancel</button>
              <button class="btn btn-primary btn-sm" data-submit-notif-resched="${n.id}" data-notif-resched-action="${escapeHtml(state.openNotifReschedule.action)}">Suggest time</button>
            </div>
          </div>`;
      }
      return `
        <div class="notif-card ${n.handled ? "is-handled" : ""}">
          <div class="notif-meta">
            <span class="meta-person"><span class="dot" style="background:${escapeHtml(n.member_color)}"></span>To ${escapeHtml(n.member_name || "Household")}</span>
            <span>${escapeHtml(formatRelativeTime(n.created_at))}</span>
          </div>
          <p class="notif-title">${escapeHtml(n.title)}</p>
          <p class="notif-msg">${escapeHtml(n.message)}</p>
          ${actionBtns}
          ${inlineResched}
        </div>`;
    })
    .join("");
}

// ------------------------------------------------------------------
// Settings Modal
// ------------------------------------------------------------------
function renderGeminiSettings() {
  const banner = el("geminiStatusBanner");
  let html = state.geminiConfigured
    ? `<strong>Gemini voice &amp; text parsing active</strong> (${escapeHtml(state.geminiModel)}).`
    : `<strong>Gemini API key not set</strong> — using the built-in quick text parser. Add a free Google AI Studio key ${state.appMode === "dev" ? "below" : "in the Sorted add-on configuration"} to enable smarter parsing &amp; voice notes.`;
  const tzLabel = state.timezone || "Auto (Home Assistant)";
  html += `<div style="margin-top:6px;font-size:0.8rem;opacity:0.85;">Timezone: <strong>${escapeHtml(tzLabel)}</strong></div>`;
  if (state.appMode === "ha" && state.ingressUser && !state.ingressMatched) {
    html += `<div style="margin-top:8px;"><strong>Link your account:</strong> Signed in as <code>${escapeHtml(state.ingressUser)}</code> — enter this in your <em>HA Username</em> field below so Sorted detects you automatically.</div>`;
  }
  banner.innerHTML = html;
  const form = el("geminiSettingsForm");
  form.hidden = state.appMode === "ha";
  if (state.appMode !== "ha") {
    el("geminiModelInput").value = state.geminiModel || "";
    el("geminiClearBtn").hidden = !state.geminiConfigured;
  }
}

async function openSettingsModal() {
  el("settingsBackdrop").hidden = false;
  renderGeminiSettings();
  try {
    state.discovery = await api("api/ha/discovery");
  } catch {
    state.discovery = { persons: [], notify_services: [] };
  }
  renderMembersSettings();
}

function renderMembersSettings() {
  const container = el("membersSettingsList");
  const services = state.discovery.notify_services || [];

  container.innerHTML = state.members
    .map((m) => {
      const swatches = MEMBER_COLORS.map(
        (c) =>
          `<button type="button" class="swatch ${m.color.toLowerCase() === c.toLowerCase() ? "is-selected" : ""}" style="background:${c}" data-member-color="${c}" data-member-id="${m.id}" aria-label="Color ${c}"></button>`
      ).join("");

      const serviceOptions = [
        `<option value="">— Not set —</option>`,
        ...services.map(
          (svc) =>
            `<option value="${escapeHtml(svc)}" ${m.notify_service === svc ? "selected" : ""}>notify.${escapeHtml(svc)}</option>`
        ),
      ];
      if (m.notify_service && !services.includes(m.notify_service)) {
        serviceOptions.push(
          `<option value="${escapeHtml(m.notify_service)}" selected>notify.${escapeHtml(m.notify_service)}</option>`
        );
      }

      return `
        <div class="member-settings-card" data-member-card="${m.id}">
          <div class="member-settings-head">
            <strong class="meta-person"><span class="dot" style="background:${escapeHtml(m.color)}"></span>${escapeHtml(m.name)}</strong>
            ${state.members.length > 1 ? `<button type="button" class="btn btn-ghost btn-sm" data-delete-member="${m.id}">Remove</button>` : ""}
          </div>
          <div class="swatch-row">${swatches}</div>
          <div class="field-row">
            <label class="field">
              <span>Name</span>
              <input type="text" data-member-field="name" value="${escapeHtml(m.name)}">
            </label>
            <label class="field">
              <span>HA Username (for Ingress)</span>
              <input type="text" data-member-field="ha_user_name" value="${escapeHtml(m.ha_user_name)}" placeholder="e.g. alex">
            </label>
          </div>
          <div class="field-row">
            <label class="field">
              <span>Phone notification service</span>
              <select data-member-field="notify_service">${serviceOptions.join("")}</select>
            </label>
            <label class="field">
              <span>Morning digest time</span>
              <input type="time" data-member-field="morning_digest_time" value="${escapeHtml(m.morning_digest_time || "07:30")}">
            </label>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" data-member-field="remind_evening_before" ${m.remind_evening_before ? "checked" : ""}>
            <span>Remind evening before (8 PM)</span>
          </label>
          <label class="checkbox-row">
            <input type="checkbox" data-member-field="remind_hour_before" ${m.remind_hour_before ? "checked" : ""}>
            <span>Remind 1 hour before timed tasks</span>
          </label>
          <div class="confirm-actions">
            <button type="button" class="btn btn-primary btn-sm" data-save-member="${m.id}">Save ${escapeHtml(m.name)}</button>
          </div>
        </div>`;
    })
    .join("");
}

// ------------------------------------------------------------------
// Event Wiring
// ------------------------------------------------------------------
function initEvents() {
  el("memberSwitcherBtn").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleMemberPopover();
  });

  document.addEventListener("click", (e) => {
    const pop = el("memberPopover");
    if (!pop.hidden && !pop.contains(e.target) && e.target !== el("memberSwitcherBtn")) {
      pop.hidden = true;
    }

    const switchBtn = e.target.closest("[data-switch-member]");
    if (switchBtn) {
      const id = Number(switchBtn.dataset.switchMember);
      sessionStorage.setItem("sorted_member_id", String(id));
      pop.hidden = true;
      state.selectedAssigneeId = null;
      loadBootstrap();
      return;
    }

    const batchRemoveBtn = e.target.closest("[data-batch-remove]");
    if (batchRemoveBtn) {
      const idx = Number(batchRemoveBtn.dataset.batchRemove);
      state.draftItems.splice(idx, 1);
      if (state.draftItems.length === 0) {
        closeConfirmCard();
      } else {
        renderBatchConfirmList();
      }
      return;
    }

    const batchAssigneeBtn = e.target.closest("[data-batch-assignee]");
    if (batchAssigneeBtn) {
      const idx = Number(batchAssigneeBtn.dataset.batchIndex);
      if (state.draftItems[idx]) {
        state.draftItems[idx].assigned_to = Number(batchAssigneeBtn.dataset.batchAssignee);
        renderBatchConfirmList();
      }
      return;
    }

    const assigneeBtn = e.target.closest("[data-pick-assignee]");
    if (assigneeBtn) {
      state.selectedAssigneeId = Number(assigneeBtn.dataset.pickAssignee);
      renderAssigneePills();
      return;
    }

    const actionBtn = e.target.closest("[data-task-action]");
    if (actionBtn) {
      const taskId = Number(actionBtn.dataset.taskId);
      const action = actionBtn.dataset.taskAction;
      api(`api/tasks/${taskId}/action`, {
        method: "POST",
        body: JSON.stringify({ action }),
      })
        .then(async () => {
          state.openInlinePanel = null;
          await refreshTasksAndNotifs();
          const msgs = {
            accept: "Task accepted",
            done: "Marked done!",
            reopen: "Task reopened",
            accept_reschedule: "New time approved",
          };
          showToast(msgs[action] || "Updated");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const takeBackBtn = e.target.closest("[data-take-back]");
    if (takeBackBtn && state.currentMember) {
      const taskId = Number(takeBackBtn.dataset.takeBack);
      api(`api/tasks/${taskId}`, {
        method: "PATCH",
        body: JSON.stringify({ assigned_to: state.currentMember.id }),
      })
        .then(async () => {
          await refreshTasksAndNotifs();
          showToast("You've got this one — moved to For Me");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const editSaveBtn = e.target.closest("[data-submit-edit]");
    if (editSaveBtn) {
      const taskId = Number(editSaveBtn.dataset.submitEdit);
      const title = el(`editTitle_${taskId}`).value.trim();
      if (!title) {
        showToast("Please enter a task title.");
        return;
      }
      const payload = {
        title,
        notes: el(`editNotes_${taskId}`).value.trim(),
        location: el(`editLocation_${taskId}`).value.trim(),
        recurrence: el(`editRecurrence_${taskId}`).value || "",
      };
      const assigneeEl = el(`editAssignee_${taskId}`);
      if (assigneeEl) {
        payload.assigned_to = Number(assigneeEl.value);
      }
      const dateEl = el(`editDate_${taskId}`);
      const timeEl = el(`editTime_${taskId}`);
      const allDayEl = el(`editAllDay_${taskId}`);
      if (dateEl && allDayEl) {
        const dateVal = dateEl.value;
        const timeVal = timeEl ? timeEl.value : "";
        const allDay = allDayEl.checked || !timeVal;
        payload.due_at = dateVal ? (allDay ? dateVal : `${dateVal}T${timeVal}`) : null;
        payload.all_day = allDay;
      }
      api(`api/tasks/${taskId}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      })
        .then(async () => {
          state.openInlinePanel = null;
          await refreshTasksAndNotifs();
          showToast("Task updated");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const openPanelBtn = e.target.closest("[data-open-panel]");
    if (openPanelBtn) {
      state.openInlinePanel = {
        taskId: Number(openPanelBtn.dataset.taskId),
        type: openPanelBtn.dataset.openPanel,
      };
      renderTimeline();
      return;
    }

    if (e.target.closest("[data-close-panel]")) {
      state.openInlinePanel = null;
      renderTimeline();
      return;
    }

    const quickSnoozeBtn = e.target.closest("[data-quick-snooze]");
    if (quickSnoozeBtn) {
      const taskId = Number(quickSnoozeBtn.dataset.taskId);
      const preset = quickSnoozeBtn.dataset.quickSnooze;
      const pad = (n) => String(n).padStart(2, "0");
      let proposed = "";
      if (preset === "1h") {
        const dt = new Date(Date.now() + 60 * 60 * 1000);
        proposed = `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}T${pad(dt.getHours())}:${pad(dt.getMinutes())}`;
      } else if (preset === "tonight") {
        const now = new Date();
        const targetDate = now.getHours() < 20 ? todayLocalIso() : addDaysIso(todayLocalIso(), 1);
        proposed = `${targetDate}T20:00`;
      } else {
        proposed = `${addDaysIso(todayLocalIso(), 1)}T09:00`;
      }
      const taskObj = state.tasks.find((t) => t.id === taskId);
      const isSelf = taskObj && taskObj.created_by === taskObj.assigned_to;
      const isDirectAnytime = taskObj && !taskObj.due_at && state.currentMember && taskObj.assigned_to === state.currentMember.id;
      quickSnoozeBtn.disabled = true;
      api(`api/tasks/${taskId}/action`, {
        method: "POST",
        body: JSON.stringify({
          action: "propose_reschedule",
          proposed_due_at: proposed,
          note: "",
        }),
      })
        .then(async () => {
          state.openInlinePanel = null;
          await refreshTasksAndNotifs();
          showToast(isDirectAnytime ? "Time set" : isSelf ? "Snoozed" : "Suggested a new time");
        })
        .catch((err) => {
          showToast(err.message);
          quickSnoozeBtn.disabled = false;
        });
      return;
    }

    const reschedBtn = e.target.closest("[data-submit-reschedule]");
    if (reschedBtn) {
      const taskId = Number(reschedBtn.dataset.submitReschedule);
      const dateVal = el(`reschedDate_${taskId}`).value;
      const timeVal = el(`reschedTime_${taskId}`).value;
      const note = el(`reschedNote_${taskId}`).value.trim();
      if (!dateVal) {
        showToast("Pick a suggested date.");
        return;
      }
      const proposed = timeVal ? `${dateVal}T${timeVal}` : dateVal;
      const taskObj = state.tasks.find((t) => t.id === taskId);
      const isSelf = taskObj && taskObj.created_by === taskObj.assigned_to;
      const isDirectAnytime = taskObj && !taskObj.due_at && state.currentMember && taskObj.assigned_to === state.currentMember.id;
      api(`api/tasks/${taskId}/action`, {
        method: "POST",
        body: JSON.stringify({
          action: "propose_reschedule",
          proposed_due_at: proposed,
          note,
        }),
      })
        .then(async () => {
          state.openInlinePanel = null;
          await refreshTasksAndNotifs();
          showToast(isDirectAnytime ? "Time set" : isSelf ? "Snoozed" : "Suggested a new time");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const declineBtn = e.target.closest("[data-submit-decline]");
    if (declineBtn) {
      const taskId = Number(declineBtn.dataset.submitDecline);
      const note = el(`declineNote_${taskId}`).value.trim();
      api(`api/tasks/${taskId}/action`, {
        method: "POST",
        body: JSON.stringify({ action: "decline", note }),
      })
        .then(async () => {
          state.openInlinePanel = null;
          await refreshTasksAndNotifs();
          showToast("Let them know you can't do this one");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const delBtn = e.target.closest("[data-delete-task]");
    if (delBtn) {
      const taskId = Number(delBtn.dataset.deleteTask);
      api(`api/tasks/${taskId}`, { method: "DELETE" })
        .then(async () => {
          await refreshTasksAndNotifs();
          showToast("Task deleted");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    if (e.target.closest("[data-close-notif-resched]")) {
      state.openNotifReschedule = null;
      renderNotifications();
      return;
    }

    const submitNotifReschedBtn = e.target.closest("[data-submit-notif-resched]");
    if (submitNotifReschedBtn) {
      const logId = Number(submitNotifReschedBtn.dataset.submitNotifResched);
      const action = submitNotifReschedBtn.dataset.notifReschedAction;
      const replyText = el(`notifReschedText_${logId}`).value.trim();
      const dateVal = el(`notifReschedDate_${logId}`).value;
      const timeVal = el(`notifReschedTime_${logId}`).value;
      const note = el(`notifReschedNote_${logId}`).value.trim();
      const payload = { action, log_id: logId, note };
      if (replyText) {
        payload.reply_text = replyText;
      } else if (dateVal) {
        payload.proposed_due_at = timeVal ? `${dateVal}T${timeVal}` : dateVal;
      } else {
        showToast("Type a time (e.g. 'tomorrow 6pm') or pick a date.");
        return;
      }
      submitNotifReschedBtn.disabled = true;
      api("api/dev/notification-action", {
        method: "POST",
        body: JSON.stringify(payload),
      })
        .then(async () => {
          state.openNotifReschedule = null;
          await refreshTasksAndNotifs();
          showToast("Suggested a new time");
        })
        .catch((err) => {
          showToast(err.message);
          submitNotifReschedBtn.disabled = false;
        });
      return;
    }

    const notifActionBtn = e.target.closest("[data-notif-action]");
    if (notifActionBtn) {
      const action = notifActionBtn.dataset.notifAction;
      const logId = Number(notifActionBtn.dataset.notifId);
      if (action.startsWith("SORTED_RESCHEDULE_")) {
        state.openNotifReschedule = { logId, action };
        renderNotifications();
        const textEl = el(`notifReschedText_${logId}`);
        if (textEl) textEl.focus();
        return;
      }
      api("api/dev/notification-action", {
        method: "POST",
        body: JSON.stringify({ action, log_id: logId }),
      })
        .then(async () => {
          state.openNotifReschedule = null;
          await refreshTasksAndNotifs();
          showToast("Notification action handled!");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const swatchBtn = e.target.closest("[data-member-color]");
    if (swatchBtn) {
      const id = Number(swatchBtn.dataset.memberId);
      const color = swatchBtn.dataset.memberColor;
      const member = state.members.find((m) => m.id === id);
      if (member) {
        member.color = color;
        renderMembersSettings();
      }
      return;
    }

    const saveMemberBtn = e.target.closest("[data-save-member]");
    if (saveMemberBtn) {
      const id = Number(saveMemberBtn.dataset.saveMember);
      const card = document.querySelector(`[data-member-card="${id}"]`);
      const member = state.members.find((m) => m.id === id);
      if (!card || !member) return;
      const payload = { color: member.color };
      card.querySelectorAll("[data-member-field]").forEach((input) => {
        const key = input.dataset.memberField;
        payload[key] = input.type === "checkbox" ? input.checked : input.value;
      });
      api(`api/members/${id}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      })
        .then(async () => {
          await loadBootstrap();
          renderMembersSettings();
          showToast("Saved member settings");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const delMemberBtn = e.target.closest("[data-delete-member]");
    if (delMemberBtn) {
      const id = Number(delMemberBtn.dataset.deleteMember);
      api(`api/members/${id}`, { method: "DELETE" })
        .then(async () => {
          await loadBootstrap();
          renderMembersSettings();
          showToast("Member removed");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const resetClBtn = e.target.closest("[data-reset-cl]");
    if (resetClBtn) {
      const cid = Number(resetClBtn.dataset.resetCl);
      const cl = state.checklists.find((c) => c.id === cid);
      if (cl) {
        cl.items.forEach((it) => {
          it.checked = false;
        });
        cl.checked_count = 0;
        renderChecklists();
      }
      showToast("Checklist reset");
      api(`api/checklists/${cid}/reset`, { method: "POST" }).catch(async (err) => {
        showToast(err.message);
        await refreshTasksAndNotifs();
      });
      return;
    }

    const delClBtn = e.target.closest("[data-delete-cl]");
    if (delClBtn) {
      const cid = Number(delClBtn.dataset.deleteCl);
      api(`api/checklists/${cid}`, { method: "DELETE" })
        .then(async () => {
          await refreshTasksAndNotifs();
          showToast("Checklist deleted");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const delClItemBtn = e.target.closest("[data-delete-cl-item]");
    if (delClItemBtn) {
      const itemId = Number(delClItemBtn.dataset.deleteClItem);
      api(`api/checklist-items/${itemId}`, { method: "DELETE" })
        .then(async () => {
          await refreshTasksAndNotifs();
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const selectKidBtn = e.target.closest("[data-select-kid]");
    if (selectKidBtn) {
      state.selectedKidId = Number(selectKidBtn.dataset.selectKid);
      state.openMedForm = null;
      renderMedsTab();
      return;
    }

    const openMedBtn = e.target.closest("[data-open-med-form]");
    if (openMedBtn) {
      state.openMedForm = { type: openMedBtn.dataset.openMedForm, prefill: {} };
      renderMedsTab();
      return;
    }

    if (e.target.closest("[data-close-med-form]")) {
      state.openMedForm = null;
      renderMedsTab();
      flushPendingRefresh();
      return;
    }

    const pickDoseBtn = e.target.closest("[data-pick-dose]");
    if (pickDoseBtn) {
      const input = el("medDoseInput");
      if (input) input.value = pickDoseBtn.dataset.pickDose;
      return;
    }

    const delKidBtn = e.target.closest("[data-delete-kid]");
    if (delKidBtn) {
      const kidId = Number(delKidBtn.dataset.deleteKid);
      api(`api/kids/${kidId}`, { method: "DELETE" })
        .then(async () => {
          state.openMedForm = null;
          state.selectedKidId = null;
          await refreshTasksAndNotifs();
          showToast("Child removed");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const delMedLogBtn = e.target.closest("[data-delete-med-log]");
    if (delMedLogBtn) {
      const logId = Number(delMedLogBtn.dataset.deleteMedLog);
      api(`api/meds/${logId}`, { method: "DELETE" })
        .then(async () => {
          await refreshTasksAndNotifs();
          showToast("Entry removed");
        })
        .catch((err) => showToast(err.message));
      return;
    }

    const delTempLogBtn = e.target.closest("[data-delete-temp-log]");
    if (delTempLogBtn) {
      const logId = Number(delTempLogBtn.dataset.deleteTempLog);
      api(`api/temps/${logId}`, { method: "DELETE" })
        .then(async () => {
          await refreshTasksAndNotifs();
          showToast("Entry removed");
        })
        .catch((err) => showToast(err.message));
    }
  });

  document.addEventListener("submit", async (e) => {
    const createClForm = e.target.closest("#createChecklistForm");
    if (createClForm) {
      e.preventDefault();
      const titleInput = el("newChecklistTitle");
      const iconSelect = el("newChecklistIcon");
      const title = titleInput.value.trim();
      if (!title) return;
      try {
        await api("api/checklists", {
          method: "POST",
          body: JSON.stringify({ title, icon: iconSelect.value }),
        });
        titleInput.value = "";
        await refreshTasksAndNotifs();
        showToast("Checklist created");
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const addItemForm = e.target.closest("[data-add-cl-item-form]");
    if (addItemForm) {
      e.preventDefault();
      const cid = Number(addItemForm.dataset.addClItemForm);
      const input = addItemForm.querySelector("input");
      const label = input ? input.value.trim() : "";
      if (!label) return;
      try {
        await api(`api/checklists/${cid}/items`, {
          method: "POST",
          body: JSON.stringify({ label }),
        });
        if (input) input.value = "";
        await refreshTasksAndNotifs();
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const addKidForm = e.target.closest("#addKidForm");
    if (addKidForm) {
      e.preventDefault();
      const name = el("newKidName").value.trim();
      const notes = el("newKidNotes").value.trim();
      if (!name) return;
      try {
        const res = await api("api/kids", {
          method: "POST",
          body: JSON.stringify({ name, notes }),
        });
        state.selectedKidId = res.kid ? res.kid.id : null;
        state.openMedForm = null;
        await refreshTasksAndNotifs();
        showToast(`Added ${name}`);
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const editKidForm = e.target.closest("#editKidForm");
    if (editKidForm) {
      e.preventDefault();
      const kidId = Number(editKidForm.dataset.kidId);
      const name = el("editKidName").value.trim();
      const notes = el("editKidNotes").value.trim();
      if (!name) return;
      try {
        await api(`api/kids/${kidId}`, {
          method: "PATCH",
          body: JSON.stringify({ name, notes }),
        });
        state.openMedForm = null;
        await refreshTasksAndNotifs();
        showToast("Saved");
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const logMedForm = e.target.closest("#logMedForm");
    if (logMedForm) {
      e.preventDefault();
      const kidId = Number(logMedForm.dataset.kidId);
      const medKey = logMedForm.dataset.medKey;
      const dateVal = el("medDateInput").value;
      const timeVal = el("medTimeInput").value;
      const payload = {
        kid_id: kidId,
        med_key: medKey,
        dose: el("medDoseInput").value.trim(),
        given_at: dateVal && timeVal ? `${dateVal}T${timeVal}` : null,
        notes: el("medNotesInput").value.trim(),
        notify_when_safe: Boolean(el("medNotifySafeInput").checked),
      };
      if (medKey === "custom") {
        payload.med_name = el("medCustomName").value.trim();
        payload.min_interval_hours = Number(el("medIntervalInput").value || 4);
        payload.max_doses_24h = Number(el("medMaxInput").value || 0);
      }
      try {
        await api("api/meds", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        state.openMedForm = null;
        el("captureInput").value = "";
        await refreshTasksAndNotifs();
        showToast("Dose logged");
      } catch (err) {
        showToast(err.message);
      }
      return;
    }

    const logTempForm = e.target.closest("#logTempForm");
    if (logTempForm) {
      e.preventDefault();
      const kidId = Number(logTempForm.dataset.kidId);
      const tempVal = Number(el("tempValueInput").value);
      const dateVal = el("tempDateInput").value;
      const timeVal = el("tempTimeInput").value;
      try {
        await api("api/temps", {
          method: "POST",
          body: JSON.stringify({
            kid_id: kidId,
            temp_c: tempVal,
            measured_at: dateVal && timeVal ? `${dateVal}T${timeVal}` : null,
            notes: el("tempNotesInput").value.trim(),
          }),
        });
        state.openMedForm = null;
        el("captureInput").value = "";
        await refreshTasksAndNotifs();
        showToast(tempVal >= 38.0 ? "Fever logged & partner alerted" : "Temperature logged");
      } catch (err) {
        showToast(err.message);
      }
    }
  });

  // Capture controls
  el("parseBtn").addEventListener("click", handleParseText);
  el("captureInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") handleParseText();
  });
  el("micBtn").addEventListener("click", toggleRecording);
  el("audioFileInput").addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!file) return;
    await uploadAudioForParse(file, inferAudioMime(file));
  });
  el("manualOpenBtn").addEventListener("click", () => openConfirmCard({}, "New task"));
  el("confirmCancelBtn").addEventListener("click", closeConfirmCard);
  el("confirmEditResetBtn").addEventListener("click", () => openConfirmCard({}, "New task"));
  el("confirmSaveBtn").addEventListener("click", handleSaveConfirmedTask);
  el("confirmAllDay").addEventListener("change", (e) => {
    el("confirmTimeField").hidden = e.target.checked;
  });

  document.addEventListener("input", (e) => {
    const batchCard = e.target.closest("[data-batch-index]");
    const fieldEl = e.target.closest("[data-batch-field]");
    if (batchCard && fieldEl && fieldEl.type !== "checkbox") {
      const idx = Number(batchCard.dataset.batchIndex);
      const field = fieldEl.dataset.batchField;
      if (state.draftItems[idx]) {
        state.draftItems[idx][field] = field === "kid_id" ? Number(fieldEl.value) : fieldEl.value;
      }
    }
  });

  document.addEventListener("change", (e) => {
    const batchCard = e.target.closest("[data-batch-index]");
    const fieldEl = e.target.closest("[data-batch-field]");
    if (batchCard && fieldEl) {
      const idx = Number(batchCard.dataset.batchIndex);
      const field = fieldEl.dataset.batchField;
      if (state.draftItems[idx]) {
        if (fieldEl.type === "checkbox") {
          state.draftItems[idx][field] = fieldEl.checked;
          renderBatchConfirmList();
        } else {
          state.draftItems[idx][field] = field === "kid_id" ? Number(fieldEl.value) : fieldEl.value;
        }
      }
      return;
    }

    const toggle = e.target.closest("[data-edit-all-day]");
    if (toggle) {
      const taskId = toggle.dataset.editAllDay;
      const field = el(`editTimeField_${taskId}`);
      if (field) field.hidden = toggle.checked;
      return;
    }

    const clToggle = e.target.closest("[data-toggle-cl-item]");
    if (clToggle) {
      const itemId = Number(clToggle.dataset.toggleClItem);
      const checked = clToggle.checked;
      let targetList = null;
      let targetItem = null;
      for (const cl of state.checklists) {
        const found = (cl.items || []).find((it) => it.id === itemId);
        if (found) {
          targetList = cl;
          targetItem = found;
          break;
        }
      }
      const prevChecked = targetItem ? targetItem.checked : !checked;
      if (targetItem && targetList) {
        targetItem.checked = checked;
        targetList.checked_count = targetList.items.filter((it) => it.checked).length;
        renderChecklists();
      }
      api(`api/checklist-items/${itemId}`, {
        method: "PATCH",
        body: JSON.stringify({ checked }),
      }).catch((err) => {
        if (targetItem && targetList) {
          targetItem.checked = prevChecked;
          targetList.checked_count = targetList.items.filter((it) => it.checked).length;
          renderChecklists();
        }
        showToast(err.message);
      });
    }
  });

  // Tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeTab = btn.dataset.tab;
      state.openInlinePanel = null;
      state.openMedForm = null;
      updateTabsUI();
      renderTimeline();
    });
  });

  // Drawers & Modals
  el("notificationsBtn").addEventListener("click", async () => {
    el("notifBackdrop").hidden = false;
    await refreshTasksAndNotifs();
  });
  el("closeNotifBtn").addEventListener("click", () => {
    el("notifBackdrop").hidden = true;
    state.openNotifReschedule = null;
    flushPendingRefresh();
  });
  el("notifBackdrop").addEventListener("click", (e) => {
    if (e.target === el("notifBackdrop")) {
      el("notifBackdrop").hidden = true;
      state.openNotifReschedule = null;
      flushPendingRefresh();
    }
  });

  el("settingsBtn").addEventListener("click", openSettingsModal);
  el("closeSettingsBtn").addEventListener("click", () => {
    el("settingsBackdrop").hidden = true;
    flushPendingRefresh();
  });
  el("settingsBackdrop").addEventListener("click", (e) => {
    if (e.target === el("settingsBackdrop")) {
      el("settingsBackdrop").hidden = true;
      flushPendingRefresh();
    }
  });

  el("geminiSettingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const keyInput = el("geminiKeyInput");
    const modelInput = el("geminiModelInput");
    const payload = { gemini_model: modelInput.value.trim() };
    if (keyInput.value.trim()) {
      payload.gemini_api_key = keyInput.value.trim();
    }
    const saveBtn = el("geminiSaveBtn");
    saveBtn.disabled = true;
    try {
      const res = await api("api/settings/gemini", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      keyInput.value = "";
      state.geminiConfigured = Boolean(res.gemini_configured);
      state.geminiModel = res.gemini_model || "";
      renderGeminiSettings();
      showToast("Gemini key saved to .env — ready to use!");
    } catch (err) {
      showToast(err.message);
    } finally {
      saveBtn.disabled = false;
    }
  });

  el("geminiClearBtn").addEventListener("click", async () => {
    try {
      const res = await api("api/settings/gemini", {
        method: "POST",
        body: JSON.stringify({ clear_key: true }),
      });
      el("geminiKeyInput").value = "";
      state.geminiConfigured = Boolean(res.gemini_configured);
      state.geminiModel = res.gemini_model || "";
      renderGeminiSettings();
      showToast("Gemini key removed");
    } catch (err) {
      showToast(err.message);
    }
  });

  el("addMemberForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = el("newMemberName");
    const name = input.value.trim();
    if (!name) return;
    try {
      await api("api/members", {
        method: "POST",
        body: JSON.stringify({ name }),
      });
      input.value = "";
      await loadBootstrap();
      renderMembersSettings();
      showToast(`Added ${name}`);
    } catch (err) {
      showToast(err.message);
    }
  });
}

initEvents();
loadBootstrap().then(() => {
  connectLiveEvents();
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    scheduleSafeRefresh();
    if (!state.eventSource || state.eventSource.readyState === EventSource.CLOSED) {
      connectLiveEvents();
    }
  }
});

window.addEventListener("focus", () => {
  scheduleSafeRefresh();
});

setInterval(() => {
  if (!document.hidden) {
    scheduleSafeRefresh();
  }
}, 20000);
