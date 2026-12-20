const state = {
  extensions: [],
  huntGroups: [],
  selectedHuntNumber: "100",
  huntDraftOrder: [],
  lastLogs: [],
  lastReports: null,
  selectedRecPath: "",
};

const TAB_TITLES = {
  triage: "AI Voice Triage Queue",
  desks: "Operator IP Phones & Desks",
  hunt: "Sequential Hunt-Group Routing",
  logs: "Call Logs & Failover Simulator",
  recordings: "Call Recordings Archive",
  reports: "Dispatch Reports & Repeated Callers",
  config: "SIP Trunks & Asterisk PBX Config",
};

function showToast(msg) {
  const box = document.getElementById("toast-container");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

// Tab switching
document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => {
    const tab = btn.dataset.tab;
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${tab}`).classList.add("active");
    document.getElementById("page-title").textContent = TAB_TITLES[tab] || "Vani Dispatch";
    if (tab === "recordings") loadRecordings().catch(() => {});
  });
});

function renderTriageNotes(notes, callerCounts = {}) {
  const root = document.getElementById("triage-list");
  if (!notes || !notes.length) {
    root.innerHTML = `<div class="muted" style="padding:12px 0;">No active triage calls waiting. Dial <strong>100</strong> from Linphone or test a Nepali statement above.</div>`;
    return;
  }
  const deskOpts = (state.extensions || [])
    .map((e) => `<option value="${esc(e.ext)}">Desk ${esc(e.ext)}</option>`)
    .join("");
  root.innerHTML = notes
    .map((n) => {
      const text = n.transcript_ne || n.transcript_en || n.summary;
      const dt = new Date(n.created_at * 1000).toLocaleTimeString();
      const cnt = callerCounts[n.caller] || 1;
      const repeatBadge = cnt > 1 ? `<span class="repeat-pill">Repeat ${cnt}x</span>` : "";
      const btns =
        n.status === "WAITING"
          ? `<select id="claim-desk-${n.id}" class="desk-select">${deskOpts || '<option value="1001">Desk 1001</option>'}</select>
             <button class="btn btn-primary btn-sm" onclick="claimTriage(${n.id})">Assign</button>
             <button class="btn btn-success btn-sm" onclick="resolveTriage(${n.id})">Resolve</button>`
          : `<span class="cat-pill">${esc(n.status)} ${n.assigned_ext ? "-> Ext " + esc(n.assigned_ext) : ""}</span>
             <button class="btn btn-success btn-sm" onclick="resolveTriage(${n.id})">Resolve</button>`;
      return `
        <div class="triage-card triage-${esc(n.urgency_level)}">
          <div style="flex:1; min-width:260px;">
            <div class="triage-meta">
              <span class="urg-pill urg-${esc(n.urgency_level)}">${esc(n.urgency_level)} &bull; ${n.urgency_score}</span>
              <span class="cat-pill">${esc(n.category)}</span>
              ${repeatBadge}
              <span>Caller: <strong>${esc(n.caller)}</strong></span>
              <span>&bull; ${esc(dt)}</span>
              <span>&bull; ${esc(n.stt_backend)}</span>
            </div>
            <div class="triage-text">${esc(text)}</div>
          </div>
          <div class="triage-actions">${btns}</div>
        </div>
      `;
    })
    .join("");
}

function renderReports(reports) {
  if (!reports) return;
  const stats = reports.stats || {};
  document.getElementById("rep-total").textContent = Math.max(stats.total_calls || 0, stats.triage_total || 0);
  document.getElementById("rep-unique").textContent = reports.unique_callers || 0;
  document.getElementById("rep-repeat").textContent = reports.repeat_caller_count || 0;
  document.getElementById("rep-resolved").textContent = stats.triage_resolved || 0;
  document.getElementById("nav-repeat-count").textContent = reports.repeat_caller_count || 0;

  const repBody = document.getElementById("repeat-body");
  const reps = reports.repeated_callers || [];
  if (!reps.length) {
    repBody.innerHTML = `<tr><td colspan="4" class="muted">No repeated callers detected yet.</td></tr>`;
  } else {
    repBody.innerHTML = reps
      .map((r) => {
        const dt = new Date(r.last_call_at * 1000).toLocaleTimeString();
        return `
          <tr>
            <td><strong>${esc(r.caller)}</strong></td>
            <td><span class="repeat-pill">${r.total_calls}x</span></td>
            <td>${esc(r.last_dialed)}</td>
            <td>${esc(dt)}</td>
          </tr>
        `;
      })
      .join("");
  }

  const bars = document.getElementById("breakdown-bars");
  const cats = reports.by_category || [];
  const svcs = reports.by_service || [];
  const items = [
    ...svcs.map((s) => ({ label: `Service ${s.dialed_number}`, count: s.count })),
    ...cats.map((c) => ({ label: `Category: ${c.category}`, count: c.count })),
  ];
  const maxC = Math.max(1, ...items.map((i) => i.count));
  bars.innerHTML = items.length
    ? items
        .map(
          (i) => `
          <div class="bar-row">
            <div class="bar-head"><span>${esc(i.label)}</span><strong>${i.count}</strong></div>
            <div class="bar-track"><div class="bar-fill" style="width:${Math.round((i.count / maxC) * 100)}%"></div></div>
          </div>
        `
        )
        .join("")
    : `<div class="muted">No call breakdown data yet.</div>`;
}

function renderExtensions(exts) {
  const root = document.getElementById("extensions-list");
  root.innerHTML = exts
    .map((e) => {
      const st = e.status || "IDLE";
      const actions = [];
      if (st === "RINGING") {
        actions.push(`<button class="btn btn-success btn-sm" onclick="answerExt('${esc(e.ext)}')">Answer</button>`);
        actions.push(`<button class="btn btn-danger btn-sm" onclick="hangupExt('${esc(e.ext)}')">Reject</button>`);
      } else if (st === "BUSY") {
        actions.push(`<button class="btn btn-primary btn-sm" onclick="spyExt('${esc(e.ext)}','listen')">Listen</button>`);
        actions.push(`<button class="btn btn-ghost btn-sm" onclick="spyExt('${esc(e.ext)}','whisper')">Whisper</button>`);
        actions.push(`<button class="btn btn-danger btn-sm" onclick="hangupExt('${esc(e.ext)}')">Hang Up</button>`);
      } else if (st === "IDLE") {
        actions.push(`<button class="btn btn-ghost btn-sm" onclick="setExtStatus('${esc(e.ext)}','BUSY')">Set Busy</button>`);
        actions.push(`<button class="btn btn-ghost btn-sm" onclick="setExtStatus('${esc(e.ext)}','OFFLINE')">Offline</button>`);
      } else {
        actions.push(`<button class="btn btn-success btn-sm" onclick="setExtStatus('${esc(e.ext)}','IDLE')">Online</button>`);
      }
      actions.push(`<button class="btn btn-ghost btn-sm" onclick="deleteExt('${esc(e.ext)}')">Remove</button>`);
      return `
        <div class="desk-card">
          <div class="desk-top">
            <span class="desk-num">Ext ${esc(e.ext)}</span>
            <span class="st-badge st-${esc(st)}">${esc(st === "BUSY" ? "TALKING" : st)}</span>
          </div>
          <div class="muted" style="margin:0;">${esc(e.name)}</div>
          <div class="desk-creds">User: ${esc(e.ext)} &bull; Pass: ${esc(e.password)}</div>
          <div class="desk-actions">${actions.join("")}</div>
        </div>
      `;
    })
    .join("");
}

function renderHuntGroups(groups) {
  const sel = document.getElementById("hunt-select");
  const prev = state.selectedHuntNumber;
  sel.innerHTML = groups
    .map((g) => `<option value="${esc(g.number)}">${esc(g.number)} &mdash; ${esc(g.name)}</option>`)
    .join("");
  if (groups.some((g) => g.number === prev)) {
    sel.value = prev;
  } else if (groups.length > 0) {
    state.selectedHuntNumber = groups[0].number;
    sel.value = state.selectedHuntNumber;
  }
  const grp = groups.find((g) => g.number === state.selectedHuntNumber);
  if (!grp) return;
  document.getElementById("hunt-timeout").value = grp.ring_timeout;
  state.huntDraftOrder = grp.members.map((m) => m.ext);
  renderHuntDraft(grp.members);
}

function renderHuntDraft(members) {
  const map = Object.fromEntries(state.extensions.map((e) => [e.ext, e]));
  const ul = document.getElementById("hunt-members");
  ul.innerHTML = state.huntDraftOrder
    .map((ext, idx) => {
      const info = map[ext] || (members && members.find((m) => m.ext === ext)) || { name: ext };
      return `
        <li class="hunt-node">
          <div>
            <span class="hunt-step">${idx + 1}</span>
            <strong>Ext ${esc(ext)}</strong> &mdash; <span class="muted">${esc(info.name)}</span>
          </div>
          <div style="display:flex; gap:6px;">
            <button class="btn btn-ghost btn-sm" onclick="moveHunt(${idx}, -1)" ${idx === 0 ? "disabled" : ""}>&uarr;</button>
            <button class="btn btn-ghost btn-sm" onclick="moveHunt(${idx}, 1)" ${idx === state.huntDraftOrder.length - 1 ? "disabled" : ""}>&darr;</button>
          </div>
        </li>
      `;
    })
    .join("");
}

function renderLogs(logs) {
  const tbody = document.getElementById("logs-body");
  tbody.innerHTML = logs
    .map((l) => {
      const dt = new Date(l.started_at * 1000).toLocaleTimeString();
      const hops = (l.hops || [])
        .map((h) => {
          const cls = h.result === "ANSWERED" ? "hop-ans" : h.result.startsWith("SKIPPED") ? "hop-skip" : "";
          return `<span class="hop-chip ${cls}">Ext ${esc(h.ext)}: ${esc(h.result)}</span>`;
        })
        .join("");
      return `
        <tr>
          <td>${esc(dt)}</td>
          <td>${esc(l.caller)}</td>
          <td><strong>${esc(l.dialed_number)}</strong></td>
          <td>${l.answered_by ? "Ext " + esc(l.answered_by) : "&mdash;"}</td>
          <td>${esc(l.status)}</td>
          <td>${hops}</td>
        </tr>
      `;
    })
    .join("");
}

function renderTrunks(trunks) {
  const ul = document.getElementById("trunks-list");
  if (!trunks.length) {
    ul.innerHTML = `<li class="trunk-item"><span class="muted">No external SIP trunks configured yet.</span></li>`;
    return;
  }
  ul.innerHTML = trunks
    .map(
      (t) => `
      <li class="trunk-item">
        <div><strong>${esc(t.name)}</strong> &mdash; sip:${esc(t.host)}:${esc(t.port)}</div>
        <button class="btn btn-ghost btn-sm" onclick="deleteTrunk(${t.id})">Remove</button>
      </li>
    `
    )
    .join("");
}

async function refreshAll() {
  const data = await api("/api/status");
  state.extensions = data.extensions;
  state.huntGroups = data.hunt_groups;
  state.lastLogs = data.call_logs || [];
  state.lastReports = data.reports || null;

  const callerCounts = {};
  ((data.reports && data.reports.top_callers) || []).forEach((c) => {
    callerCounts[c.caller] = c.total_calls;
  });

  const triage = data.triage_notes || [];
  const stats = data.call_stats || {};
  const waitingCount = triage.filter((n) => n.status === "WAITING").length;
  const critCount = triage.filter((n) => n.urgency_level === "CRITICAL" && n.status !== "RESOLVED").length;
  const idleCount = data.extensions.filter((e) => e.status === "IDLE").length;
  const busyCount = data.extensions.filter((e) => e.status === "BUSY").length;

  const totalCalls = Math.max(stats.total_calls || 0, stats.triage_total || 0);
  document.getElementById("kpi-total-calls").textContent = totalCalls;
  document.getElementById("kpi-calls-sub").textContent =
    `${stats.answered_calls || 0} answered \u2022 ${stats.missed_calls || 0} missed`;
  document.getElementById("kpi-waiting").textContent = waitingCount;
  document.getElementById("kpi-critical").textContent = critCount;
  document.getElementById("kpi-idle").textContent = `${idleCount} / ${data.extensions.length}`;
  document.getElementById("kpi-busy").textContent = busyCount;
  document.getElementById("nav-triage-count").textContent = waitingCount;

  const aiEnabled = data.ai_triage_enabled !== false;
  const toggleEl = document.getElementById("toggle-ai-triage");
  const labelEl = document.getElementById("toggle-ai-label");
  toggleEl.checked = aiEnabled;
  labelEl.textContent = aiEnabled ? "AI Speech: ON" : "AI Speech: OFF";

  document.getElementById("engine-pill").textContent = data.asterisk_installed ? "Asterisk PJSIP" : "Local Simulator";
  document.getElementById("sip-pill").textContent = data.sip_port ? `UDP :${data.sip_port}` : "UDP/TCP :5060";
  const stt = data.stt_status || {};
  document.getElementById("ai-pill").textContent = (stt.model || "local").split("/").pop();
  document.getElementById("gpu-pill").textContent = stt.device === "cuda" ? "RTX CUDA" : "CPU";

  renderTriageNotes(triage, callerCounts);
  renderReports(data.reports);
  renderExtensions(data.extensions);
  renderHuntGroups(data.hunt_groups);
  renderLogs(data.call_logs);
  renderTrunks(data.trunks);
}

window.claimTriage = async (id) => {
  const sel = document.getElementById(`claim-desk-${id}`);
  const desk = sel ? sel.value : "1001";
  await api(`/api/triage/${id}/claim`, {
    method: "POST",
    body: JSON.stringify({ assigned_ext: desk }),
  });
  showToast(`Assigned call #${id} to Desk ${desk}`);
  await refreshAll();
};

window.resolveTriage = async (id) => {
  await api(`/api/triage/${id}/resolve`, { method: "POST" });
  showToast(`Marked triage #${id} resolved`);
  await refreshAll();
};

window.moveHunt = (idx, delta) => {
  const target = idx + delta;
  if (target < 0 || target >= state.huntDraftOrder.length) return;
  const arr = state.huntDraftOrder;
  [arr[idx], arr[target]] = [arr[target], arr[idx]];
  renderHuntDraft();
};

window.setExtStatus = async (ext, status) => {
  await api(`/api/extensions/${encodeURIComponent(ext)}/status`, {
    method: "POST",
    body: JSON.stringify({ status }),
  });
  await refreshAll();
};

window.answerExt = async (ext) => {
  await api(`/api/extensions/${encodeURIComponent(ext)}/answer`, { method: "POST" });
  await refreshAll();
};

window.hangupExt = async (ext) => {
  await api(`/api/extensions/${encodeURIComponent(ext)}/hangup`, { method: "POST" });
  await refreshAll();
};

window.spyExt = async (targetExt, mode) => {
  const res = await api("/api/calls/spy", {
    method: "POST",
    body: JSON.stringify({ supervisor_ext: "1004", target_ext: targetExt, mode }),
  });
  showToast(`Supervisor (${res.mode}) ringing Desk 1004 -> ${targetExt} (${res.feature_code})`);
};

window.deleteExt = async (ext) => {
  await api(`/api/extensions/${encodeURIComponent(ext)}`, { method: "DELETE" });
  await refreshAll();
};

window.deleteTrunk = async (id) => {
  await api(`/api/trunks/${id}`, { method: "DELETE" });
  await refreshAll();
};

document.getElementById("btn-triage-submit").addEventListener("click", async () => {
  const caller = document.getElementById("triage-caller").value.trim() || "9841223344";
  const text = document.getElementById("triage-text").value.trim();
  const wavInput = document.getElementById("triage-wav");
  if (wavInput.files && wavInput.files[0]) {
    const buf = await wavInput.files[0].arrayBuffer();
    await fetch("/api/triage/ingest", {
      method: "POST",
      headers: {
        "Content-Type": "audio/wav",
        "X-Caller": caller,
        "X-Dialed": "100",
        "X-Language": "ne",
      },
      body: buf,
    });
    wavInput.value = "";
  } else if (text) {
    await api("/api/triage/ingest", {
      method: "POST",
      body: JSON.stringify({ caller, dialed_number: "100", nepali_text: text, language: "ne" }),
    });
    document.getElementById("triage-text").value = "";
  }
  await refreshAll();
});

document.getElementById("hunt-select").addEventListener("change", (ev) => {
  state.selectedHuntNumber = ev.target.value;
  renderHuntGroups(state.huntGroups);
});

document.getElementById("btn-save-hunt").addEventListener("click", async () => {
  const timeout = parseInt(document.getElementById("hunt-timeout").value, 10) || 12;
  await api(`/api/hunt-groups/${encodeURIComponent(state.selectedHuntNumber)}`, {
    method: "PUT",
    body: JSON.stringify({ ring_timeout: timeout, members: state.huntDraftOrder }),
  });
  await refreshAll();
});

document.getElementById("btn-sim-call").addEventListener("click", async () => {
  const caller = document.getElementById("sim-caller").value.trim() || "9841000100";
  const dialed_number = document.getElementById("sim-dialed").value;
  const auto_answer = document.getElementById("sim-auto-answer").checked;
  const res = await api("/api/simulate/call", {
    method: "POST",
    body: JSON.stringify({ caller, dialed_number, auto_answer }),
  });
  const box = document.getElementById("sim-result");
  box.classList.remove("hidden");
  const hopText = res.hops.map((h) => `Ext ${h.ext} (${h.result})`).join(" &rarr; ");
  box.innerHTML = `<strong>Call ${esc(res.call_id)}</strong> to <strong>${esc(res.dialed_number)}</strong>:
    <strong>${esc(res.status)}</strong> ${res.answered_by ? "by <strong>Ext " + esc(res.answered_by) + "</strong>" : ""}
    <div class="muted" style="margin-top:4px;">Route: ${hopText}</div>`;
  await refreshAll();
});

document.getElementById("form-add-ext").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const ext = document.getElementById("new-ext").value.trim();
  const name = document.getElementById("new-ext-name").value.trim();
  const password = document.getElementById("new-ext-pass").value.trim();
  await api("/api/extensions", {
    method: "POST",
    body: JSON.stringify({ ext, name, password }),
  });
  ev.target.reset();
  await refreshAll();
});

document.getElementById("form-add-trunk").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const name = document.getElementById("trunk-name").value.trim();
  const host = document.getElementById("trunk-host").value.trim();
  const port = parseInt(document.getElementById("trunk-port").value, 10) || 5060;
  await api("/api/trunks", {
    method: "POST",
    body: JSON.stringify({ name, host, port }),
  });
  ev.target.reset();
  showToast(`Added SIP Trunk ${name} (${host})`);
  await refreshAll();
});

document.getElementById("btn-add-gxw").addEventListener("click", async () => {
  const host = document.getElementById("gxw-ip").value.trim();
  if (!host) {
    showToast("Enter the GXW4104 IP address first");
    return;
  }
  await api("/api/trunks", {
    method: "POST",
    body: JSON.stringify({ name: `GXW4104-${host}`, host, port: 5060 }),
  });
  document.getElementById("gxw-ip").value = "";
  showToast(`Connected Grandstream GXW4104 (${host}) & reloaded PBX`);
  await refreshAll();
});

document.getElementById("btn-load-conf").addEventListener("click", async () => {
  const data = await api("/api/asterisk/config");
  document.getElementById("ast-preview").textContent =
    "=== pjsip.conf ===\n" + data.pjsip_conf + "\n=== extensions.conf ===\n" + data.extensions_conf;
});

document.getElementById("btn-reload-ast").addEventListener("click", async () => {
  const res = await api("/api/asterisk/reload", { method: "POST" });
  showToast(res.message);
});

document.getElementById("btn-refresh").addEventListener("click", refreshAll);

document.getElementById("toggle-ai-triage").addEventListener("change", async (ev) => {
  const enabled = ev.target.checked;
  await api("/api/settings/ai-triage", {
    method: "POST",
    body: JSON.stringify({ enabled }),
  });
  showToast(`AI Speech Recognition turned ${enabled ? "ON" : "OFF"}`);
  await refreshAll();
});

document.getElementById("btn-export-csv").addEventListener("click", () => {
  const rows = [["Time", "Caller", "Dialed", "AnsweredBy", "Status"]];
  (state.lastLogs || []).forEach((l) => {
    rows.push([
      new Date(l.started_at * 1000).toISOString(),
      l.caller,
      l.dialed_number,
      l.answered_by || "",
      l.status,
    ]);
  });
  const csv = rows.map((r) => r.map((v) => `"${String(v).replace(/"/g, '""')}"`).join(",")).join("\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "vani-dispatch-report.csv";
  a.click();
  showToast("Exported vani-dispatch-report.csv");
});

async function loadRecordings() {
  const q = encodeURIComponent(document.getElementById("rec-search").value.trim());
  const mode = encodeURIComponent(document.getElementById("rec-mode").value || "weekly");
  const p = encodeURIComponent(state.selectedRecPath || "");
  const data = await api(`/api/recordings/browse?path=${p}&mode=${mode}&q=${q}`);

  // Breadcrumbs & Back button
  const crumbsEl = document.getElementById("rec-breadcrumbs");
  const crumbs = [
    `<button class="fm-crumb" onclick="openRecFolder('')">Recordings</button>`,
    ...(data.breadcrumbs || []).map(
      (c) => `<span class="fm-sep">/</span><button class="fm-crumb" onclick="openRecFolder('${esc(c.path)}')">${esc(c.name)}</button>`
    ),
  ];
  crumbsEl.innerHTML = crumbs.join("");
  document.getElementById("btn-rec-back").disabled = !data.path;

  // Folders
  const foldersEl = document.getElementById("rec-folders");
  const folders = data.folders || [];
  foldersEl.innerHTML = folders
    .map((f) => {
      const mb = ((f.total_bytes || 0) / (1024 * 1024)).toFixed(2);
      return `
        <button class="fm-folder" onclick="openRecFolder('${esc(f.path)}')">
          <div class="fm-folder-icon">DIR</div>
          <div>
            <div class="fm-folder-name">${esc(f.name)}</div>
            <div class="fm-folder-meta">${f.item_count} files &bull; ${mb} MB</div>
          </div>
        </button>
      `;
    })
    .join("");

  // Files
  const filesWrap = document.getElementById("rec-files-wrap");
  const emptyEl = document.getElementById("rec-empty");
  const tbody = document.getElementById("rec-body");
  const files = data.files || [];

  if (!files.length) {
    filesWrap.classList.add("hidden");
    emptyEl.classList.toggle("hidden", folders.length > 0);
  } else {
    emptyEl.classList.add("hidden");
    filesWrap.classList.remove("hidden");
    tbody.innerHTML = files
      .map((r) => {
        const kb = Math.max(1, Math.round((r.size_bytes || 0) / 1024));
        const dur = r.duration_sec ? `${r.duration_sec}s` : "--";
        return `
          <tr>
            <td><strong>${esc(r.name)}</strong></td>
            <td>${esc(dur)}</td>
            <td>${kb} KB</td>
            <td><audio class="rec-player" controls preload="none" src="${esc(r.url)}"></audio></td>
            <td style="display:flex; gap:6px;">
              <a class="btn btn-ghost btn-sm" style="text-decoration:none;" href="${esc(r.url)}&download=1">Download</a>
              <button class="btn btn-danger btn-sm" onclick="deleteRecording('${esc(r.path)}')">Delete</button>
            </td>
          </tr>
        `;
      })
      .join("");
  }
}

window.openRecFolder = (folderPath) => {
  state.selectedRecPath = folderPath || "";
  loadRecordings().catch(() => {});
};

window.deleteRecording = async (relPath) => {
  await api(`/api/recordings/file?path=${encodeURIComponent(relPath)}`, { method: "DELETE" });
  showToast(`Deleted recording ${relPath}`);
  await loadRecordings();
};

document.getElementById("btn-rec-back").addEventListener("click", () => {
  const parts = (state.selectedRecPath || "").split("/").filter(Boolean);
  parts.pop();
  state.selectedRecPath = parts.join("/");
  loadRecordings().catch(() => {});
});
document.getElementById("rec-mode").addEventListener("change", () => {
  state.selectedRecPath = "";
  loadRecordings().catch(() => {});
});
document.getElementById("btn-rec-organize").addEventListener("click", async () => {
  const res = await api("/api/recordings/organize", { method: "POST" });
  showToast(`Organized ${res.moved} scattered file(s) into Weekly/Daily folders`);
  state.selectedRecPath = "";
  await loadRecordings();
});
document.getElementById("btn-rec-refresh").addEventListener("click", () => loadRecordings());
document.getElementById("rec-search").addEventListener("input", () => loadRecordings());

refreshAll();
setInterval(() => {
  refreshAll().catch(() => {});
}, 3000);
