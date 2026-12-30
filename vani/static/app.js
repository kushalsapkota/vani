"use strict";
/* Vani operator console bootstrap: auth, navigation, live events, clock, sound, and shortcuts. */
(function () {
  const { S, L, el, $, translate, say, views } = C;

  let currentView = "console";
  let soundOn = localStorage.getItem("vani.sound") !== "off";
  let lastRingIds = new Set();
  let flashTimer = 0;
  let flashOn = false;
  let baseTitle = "Vani dispatch";

  function stopTitleFlash() {
    if (flashTimer) { clearInterval(flashTimer); flashTimer = 0; }
    flashOn = false;
    document.title = baseTitle;
  }

  function updateTitleFlash(hasRinging) {
    if (!hasRinging || !document.hidden) {
      stopTitleFlash();
      return;
    }
    if (flashTimer) return;
    flashTimer = setInterval(() => {
      flashOn = !flashOn;
      document.title = flashOn ? L("INCOMING CALL — Vani dispatch") : baseTitle;
    }, 900);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) stopTitleFlash();
  });

  function notifyIncomingCall(call) {
    if (!document.hidden || !("Notification" in window) || Notification.permission !== "granted") return;
    try {
      const n = new Notification(L("Vani — Incoming Emergency Call"), {
        body: `${C.caller(call.caller)} · ${C.callWhere(call)}`,
        icon: "/icon-192.png",
        tag: "vani-call-" + call.call_id,
        renotify: true,
      });
      n.onclick = () => {
        window.focus();
        C.home.open("call:" + call.call_id, true);
        n.close();
      };
    } catch { /* notifications blocked */ }
  }

  const NAV_ICONS = {
    console: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/></svg>',
    desks: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.127.96.361 1.903.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.907.339 1.85.573 2.81.7A2 2 0 0 1 22 16.92z"/></svg>',
    hunt: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg>',
    logs: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>',
    recordings: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/></svg>',
    reports: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>',
    system: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="8" rx="2"/><rect x="2" y="13" width="20" height="8" rx="2"/><line x1="6" y1="7" x2="6.01" y2="7"/><line x1="6" y1="17" x2="6.01" y2="17"/></svg>',
    test: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>',
    users: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
    audit: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    backup: '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>',
  };

  function decorateNav() {
    document.querySelectorAll("#nav .c-nav__item").forEach((a) => {
      const ico = NAV_ICONS[a.dataset.view];
      if (ico && !a.querySelector(".v-icon")) {
        a.insertAdjacentHTML("afterbegin", ico);
      }
    });
  }

  /* ---------- Navigation ---------- */
  function allowed(node) {
    const req = node.getAttribute("data-role");
    return !req || Vani.can(req);
  }

  function applyRoles() {
    document.querySelectorAll("[data-role]").forEach((n) => {
      n.hidden = !allowed(n);
    });
  }

  function setDrawer(open) {
    const shell = document.querySelector(".c-shell");
    const btn = $("btn-menu");
    if (!shell || !btn) return;
    shell.classList.toggle("is-rail-open", !!open);
    btn.setAttribute("aria-expanded", String(!!open));
  }

  function go(name, pushHash = true) {
    const section = $("view-" + name);
    const navItem = document.querySelector(`#nav .c-nav__item[data-view="${name}"]`);
    if (!section || (navItem && !allowed(navItem))) {
      name = "console";
    }
    currentView = name;
    document.querySelectorAll(".c-view").forEach((v) => {
      const active = v.id === "view-" + name;
      v.hidden = !active;
      if (active) v.classList.add("c-view--enter");
    });
    document.querySelectorAll("#nav .c-nav__item").forEach((a) => {
      if (a.dataset.view === name) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    const activeSec = $("view-" + name);
    const title = activeSec ? (activeSec.dataset.title || name) : name;
    Vani.setText($("view-title"), L(title));
    if (pushHash && location.hash !== "#" + name) {
      history.replaceState(null, "", "#" + name);
    }
    setDrawer(false);
    const v = views[name];
    if (v && v.onOpen) v.onOpen();
    if (v && v.render) v.render();
    return true;
  }
  C.go = go;

  $("nav").addEventListener("click", (ev) => {
    const a = ev.target.closest(".c-nav__item");
    if (!a) return;
    ev.preventDefault();
    go(a.dataset.view);
  });

  $("btn-menu").innerHTML = '<svg class="v-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>';
  $("btn-menu").addEventListener("click", () => {
    const open = !document.querySelector(".c-shell").classList.contains("is-rail-open");
    setDrawer(open);
  });

  /* ---------- Sound alerts ---------- */
  let audioCtx = null;
  function chime() {
    if (!soundOn) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!audioCtx) audioCtx = new Ctx();
      if (audioCtx.state === "suspended") audioCtx.resume();
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.setValueAtTime(880, now + 0.11);
      gain.gain.setValueAtTime(0.001, now);
      gain.gain.exponentialRampToValueAtTime(0.08, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start(now);
      osc.stop(now + 0.36);
    } catch { /* audio blocked */ }
  }

  function paintSoundBtn() {
    const b = $("btn-sound");
    b.setAttribute("aria-pressed", String(soundOn));
    Vani.setText(b, L(soundOn ? "Sound on" : "Sound off"));
  }
  $("btn-sound").addEventListener("click", () => {
    soundOn = !soundOn;
    localStorage.setItem("vani.sound", soundOn ? "on" : "off");
    paintSoundBtn();
    if (soundOn) {
      chime();
      if ("Notification" in window && Notification.permission === "default") {
        Notification.requestPermission().catch(() => {});
      }
    }
  });
  paintSoundBtn();

  /* ---------- Clock & relative ages ---------- */
  function tickClock() {
    const d = new Date(Vani.time.now() * 1000);
    try {
      $("clock").textContent = d.toLocaleTimeString("en-GB", {
        timeZone: "Asia/Kathmandu",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    } catch {
      $("clock").textContent = d.toTimeString().slice(0, 8);
    }
    document.querySelectorAll("[data-at]").forEach((n) => {
      const at = Number(n.dataset.at);
      if (at) n.textContent = C.age(at);
    });
  }
  setInterval(tickClock, 1000);

  /* ---------- Shortcuts dialog ---------- */
  function showShortcuts() {
    const keys = [
      ["j / k", "Move down / up in work queue"],
      ["/", "Focus queue search"],
      ["n", "New incident"],
      ["a", "Claim or assign selected item"],
      ["b", "Call back / dial caller"],
      ["t", "Transfer or add someone to call"],
      ["m", "Focus incident note box"],
      ["r", "Play or pause recording"],
      ["e", "Focus location field"],
      ["Esc", "Close detail pane"],
    ];
    Vani.dialog({
      title: L("Keyboard shortcuts"),
      size: "sm",
      body: el("dl", { class: "v-kv" }, ...keys.flatMap(([k, desc]) => [
        el("dt", {}, el("kbd", { class: "c-kbd v-mono" }, k)),
        el("dd", {}, L(desc)),
      ])),
      actions: [{ label: L("Close"), kind: "primary" }],
    });
  }
  $("btn-help").addEventListener("click", showShortcuts);

  document.addEventListener("keydown", (ev) => {
    if (Vani.dialogOpen) return;
    const t = ev.target;
    const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
    if (ev.key === "?" && !typing) { ev.preventDefault(); showShortcuts(); return; }
    if (ev.key === "n" && !typing && !ev.ctrlKey && !ev.metaKey) { ev.preventDefault(); C.newIncident(); return; }
    if (currentView === "console" && C.consoleKeys && C.consoleKeys[ev.key]) {
      if (ev.key === "Escape" || !typing) {
        if (ev.key === "/" || (!typing && ev.key !== "Escape")) ev.preventDefault();
        C.consoleKeys[ev.key](ev);
      }
    }
  });

  /* ---------- Live status & events ---------- */
  function applyStatus(st) {
    if (!st) return;
    S.status = st;

    const activeRing = C.liveCalls().filter((c) => c.status !== "ANSWERED");
    const ringIds = new Set(activeRing.map((c) => c.call_id));
    for (const c of activeRing) {
      if (!lastRingIds.has(c.call_id)) {
        chime();
        notifyIncomingCall(c);
        break;
      }
    }
    lastRingIds = ringIds;
    updateTitleFlash(activeRing.length > 0);

    const incOpen = (st.incident_totals && st.incident_totals.open) || 0;
    const cbOpen = (st.callback_totals && st.callback_totals.open) || 0;
    const navCount = $("nav-count");
    const total = incOpen + cbOpen + ((st.triage_notes || []).length);
    if (total > 0) {
      navCount.textContent = String(total);
      navCount.hidden = false;
    } else {
      navCount.hidden = true;
    }

    const badTrunks = Object.values(st.trunk_health || {}).filter((t) => t && t.status === "UNREACHABLE").length;
    if (C.notLive()) {
      $("sys-banner").replaceChildren(el("div", { class: "v-alert v-alert--warn" },
        el("strong", {}, L("Phone system link lost.")),
        el("span", {}, L("Asterisk AMI is not synced. Calls still ring, but live desk status may be stale."))));
    } else if (badTrunks > 0) {
      $("sys-banner").replaceChildren(el("div", { class: "v-alert v-alert--emergency" },
        el("strong", {}, L("SIP trunk unreachable.")),
        el("span", {}, L("{n} trunk(s) failed health check. Check Phone system.", { n: badTrunks }))));
    } else if (st.disk_warning) {
      const dw = st.disk_warning;
      const freeGb = (Number(dw.free_bytes || 0) / (1024 * 1024 * 1024)).toFixed(1);
      $("sys-banner").replaceChildren(el("div", { class: "v-alert v-alert--warn" },
        el("strong", {}, L("Low disk space.")),
        el("span", {}, L("{pct}% used ({free} GB free). Back up and clean old recordings.", { pct: dw.used_pct, free: freeGb }))));
    } else {
      $("sys-banner").replaceChildren();
    }

    if (currentView === "console") {
      if (C.loadLists && !S.loadedLists) C.loadLists();
      C.home.render();
    } else {
      const v = views[currentView];
      if (v && v.render) v.render();
    }
  }

  /* ---------- Boot ---------- */
  async function boot() {
    decorateNav();
    Vani.prefs($("prefs"));
    $("btn-logout").addEventListener("click", () => Vani.logout());

    window.addEventListener("vani:lang", () => {
      translate(document);
      paintSoundBtn();
      C.home.relabel();
      const activeSec = $("view-" + currentView);
      if (activeSec) Vani.setText($("view-title"), L(activeSec.dataset.title || currentView));
    });

    translate(document);
    tickClock();

    const user = await Vani.me();
    if (!user) return;
    applyRoles();
    Vani.setText($("me"), `${user.display_name || user.username} (${user.role})`);

    Vani.connection($("conn"));
    Vani.events.on("status", (st) => { applyStatus(st); if (C.loadLists) C.loadLists(); });
    Vani.events.on("snapshot", (st) => { applyStatus(st); if (C.loadLists) C.loadLists(); });
    ["call", "config", "incident", "callback", "triage"].forEach((evName) => {
      Vani.events.on(evName, () => { C.refresh(); if (C.loadLists) C.loadLists(); });
    });

    const initialHash = (location.hash || "").replace(/^#/, "");
    go(initialHash && $("view-" + initialHash) ? initialHash : "console", false);
    if (C.home && C.home.relabel) C.home.relabel();

    Vani.events.start({ snapshotUrl: "/api/status" });
    C.refresh();
  }

  boot().catch((e) => Vani.fail(e));
})();
