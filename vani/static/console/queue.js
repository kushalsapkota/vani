"use strict";
/* The one priority queue: voice messages, open incidents and pending call backs. */
(function () {
  const { S, L, el, $, fill, btn, say, caller, deskName } = C;
  const RANK = { CRITICAL: 0, HIGH: 1, MEDIUM: 2, LOW: 3 };
  const UI = { kind: "all", pri: "", q: "", seen: null };
  const me = () => Vani.user || {};
  C.unwrap = (r, k) => (r && r[k] !== undefined ? r[k] : r);
  C.simBadge = () => el("span", { class: "v-badge v-badge--muted" }, L("Simulated"));
  C.age = (at) => {
    const s = Math.max(0, Math.round(Vani.time.now() - at));
    return s < 3600 ? Vani.time.duration(s) : s < 172800 ? L("{h} h {m} min", { h: Math.floor(s / 3600), m: Math.floor((s % 3600) / 60) }) : L("{d} days", { d: Math.floor(s / 86400) });
  };
  // Same rule as needs_human_review() on the server.
  C.triageState = (n) => {
    const b = String(n.stt_backend || "");
    if (b === "stt-pending") return "pending";
    return n.category === "UNKNOWN" || b.startsWith("stt-") || b.includes("low confidence") ? "review" : "ok";
  };

  /* ---------- data ---------- */
  let loading = null, again = false;
  async function loadLists() {
    if (loading) { again = true; return loading; }
    const get = async (name, fn) => {
      try { const v = await fn(); S.listErrors[name] = ""; return v; } catch (e) { S.listErrors[name] = e.message; return null; }
    };
    loading = (async () => {
      const [inc, cb, tr] = await Promise.all([
        get("incidents", pageIncidents),
        get("callbacks", async () => C.unwrap(await Vani.get("/api/callbacks" + Vani.qs({ status: "OPEN", limit: S.cbLimit })), "callbacks")),
        S.triageLimit ? get("triage", async () => C.unwrap(await Vani.get("/api/triage" + Vani.qs({ limit: S.triageLimit })), "triage_notes")) : null,
      ]);
      if (inc) S.incidents = inc;
      if (cb) S.callbacks = cb;
      // If the longer list was asked for and failed this time, keep the longer one we have.
      const fromStatus = (S.status && S.status.triage_notes) || [];
      if (tr) S.triage = tr; else if (!(S.triageLimit && S.triage.length > fromStatus.length)) S.triage = fromStatus;
      S.loadedLists = true;
    })();
    try { await loading; } finally { loading = null; }
    C.home.render();
    if (again) { again = false; return loadLists(); }
  }
  C.loadLists = loadLists;
  async function pageIncidents() {
    let out = [], before;
    while (out.length < S.incLimit) {
      const size = Math.min(200, S.incLimit - out.length);
      const page = C.unwrap(await Vani.get("/api/incidents" + Vani.qs({ status: "OPEN", limit: size, before_id: before })), "incidents");
      out = out.concat(page);
      if (page.length < size) break;
      before = page[page.length - 1].id;
    }
    return out;
  }
  const count = (list, st) => list.filter((x) => x.status === st).length;
  function totals() {
    const st = S.status || {}, tc = st.triage_counts || {}, cs = st.call_stats || {};
    const pick = (...v) => v.find((x) => typeof x === "number");
    return {
      waiting: pick(tc.waiting, cs.triage_waiting, count(S.triage, "WAITING")),
      assigned: pick(tc.assigned, count(S.triage, "ASSIGNED")),
      critical: pick(tc.critical, S.triage.filter((n) => n.urgency_level === "CRITICAL").length),
      incidents: pick(st.incidents_open, S.incidents.length),
      callbacks: pick(st.callbacks_pending, count(S.callbacks, "PENDING")),
    };
  }

  /* ---------- rows ---------- */
  function items() {
    const u = me(), out = [];
    S.triage.forEach((n) => { if (n.status !== "RESOLVED") out.push({
      key: "triage:" + n.id, kind: "triage", id: n.id, raw: n, pri: n.urgency_level, at: n.created_at, caller: n.caller, service: n.dialed_number,
      state: C.triageState(n), text: n.transcript_ne || n.transcript_en || n.summary, open: n.status === "WAITING", owner: n.assigned_ext ? deskName(n.assigned_ext) : "",
      mine: !!u.ext && n.assigned_ext === u.ext, sim: n.simulated }); });
    S.incidents.forEach((n) => out.push({
      key: "incident:" + n.id, kind: "incident", id: n.id, raw: n, pri: n.priority, at: n.created_at, caller: n.caller, service: n.service, ref: n.ref,
      text: [n.location, n.summary].filter(Boolean).join(": ") || n.category, open: n.status === "NEW", status: n.status, owner: n.assigned_to, unit: n.unit, mine: n.assigned_to === u.username }));
    S.callbacks.forEach((n) => { if (n.status !== "DONE") out.push({
      key: "callback:" + n.id, kind: "callback", id: n.id, raw: n, pri: "HIGH", at: n.created_at, caller: n.caller, service: n.dialed_number,
      text: n.missed_count > 1 ? L("Missed {n} times", { n: n.missed_count }) : L("Missed call"), open: n.status === "PENDING", owner: n.claimed_by, mine: !!n.claimed_by && n.claimed_by === u.username, tries: n.attempts }); });
    const rank = (i) => (RANK[i.pri] === undefined ? 1 : RANK[i.pri]);
    return out.sort((a, b) => (b.open - a.open) || rank(a) - rank(b) || a.at - b.at || a.id - b.id);
  }
  function visible(all) {
    const q = UI.q.trim().toLowerCase();
    return all.filter((i) => {
      if (UI.kind === "mine" ? !i.mine : UI.kind !== "all" && i.kind !== UI.kind) return false;
      if (UI.pri && i.pri !== UI.pri) return false;
      if (!q) return true;
      const r = i.raw;
      return [i.caller, i.text, i.ref, i.owner, i.unit, r.category, r.summary, r.transcript_en, r.transcript_ne, r.location].join(" ").toLowerCase().includes(q);
    });
  }
  const KIND = { triage: "Voice message", incident: "Incident", callback: "Call back" };
  function rowUpdate(li, i) {
    if (i.head) { fill(li, i, () => el("h3", { class: "c-queue__head" }, i.head)); return; }
    const draft = C.isDirty(i.key), b = li.firstChild;
    b.className = `c-row c-row--${i.pri}` + (i.open ? "" : " c-row--held");
    if (C.home.selected() === i.key) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
    fill(b, [i.pri, i.caller, i.service, i.text, i.state, i.owner, i.status, i.ref, i.unit, i.tries, draft, i.sim, i.mine], () => [
      el("span", { class: "c-row__pri" }, Vani.badge.priority(i.pri), el("span", { class: "c-row__age v-num", dataset: { at: String(i.at) } }, C.age(i.at))),
      el("span", { class: "c-row__body" },
        el("span", { class: "c-row__top" }, el("strong", { class: "v-mono" }, caller(i.caller)), el("span", { class: "v-muted" }, L(KIND[i.kind]) + (i.ref ? " " + i.ref : ""))),
        el("span", { class: "c-row__text" }, i.state === "pending" ? L("Writing down the message. You can listen now.") : i.text || L("No words were recognised. Listen to the recording.")),
        el("span", { class: "c-row__meta" },
          i.state === "review" ? el("span", { class: "v-badge v-badge--warn" }, Vani.icon("alert"), L("Needs review: listen")) : i.state === "pending" ? el("span", { class: "v-badge v-badge--info" }, L("Transcribing")) : null,
          i.service ? Vani.badge.service(String(i.service)) : null,
          i.status && i.status !== "NEW" ? Vani.badge.status(i.status) : null,
          i.owner ? el("span", {}, i.mine ? L("With you") : L("With {who}", { who: i.owner })) : null,
          i.unit ? el("span", {}, L("Unit {u}", { u: i.unit })) : null,
          i.tries ? el("span", {}, L("Tried {n}", { n: i.tries })) : null,
          draft ? el("span", { class: "v-badge v-badge--warn" }, L("Unsaved text")) : null,
          i.sim ? C.simBadge() : null)),
    ]);
  }
  function renderQueue() {
    if (!S.status) return;
    const t = totals(), all = items(), vis = visible(all);
    fill($("queue-totals"), t, () => [["waiting", "messages waiting"], ["critical", "critical messages", t.critical > 0], ["assigned", "messages being handled"], ["incidents", "open incidents"], ["callbacks", "to call back"]]
      .map(([k, label, hot]) => el("span", { class: "c-total" + (hot ? " c-total--hot" : "") }, el("strong", {}, String(t[k])), " " + L(label))));
    fill($("queue-kinds"), UI.kind, () => [["all", "All"], ["triage", "Messages"], ["incident", "Incidents"], ["callback", "Call backs"], ["mine", "Mine"]]
      .map(([k, label]) => { const b = btn(label, () => { UI.kind = k; renderQueue(); }, { kind: "ghost", f: "k" + k }); b.setAttribute("aria-pressed", String(UI.kind === k)); return b; }));

    const cut = [];
    if (S.loadedLists) {
      const shown = count(S.triage, "WAITING") + count(S.triage, "ASSIGNED"), pend = count(S.callbacks, "PENDING");
      if (shown < t.waiting + t.assigned) cut.push(["Showing {a} of {b} voice messages.", shown, t.waiting + t.assigned, () => { S.triageLimit = Math.max(S.triageLimit, S.triage.length) + 200; }]);
      if (!S.listErrors.incidents && S.incidents.length < t.incidents) cut.push(["Showing {a} of {b} open incidents.", S.incidents.length, t.incidents, () => { S.incLimit += 200; }]);
      if (!S.listErrors.callbacks && pend < t.callbacks) cut.push(["Showing {a} of {b} call backs.", pend, t.callbacks, () => { S.cbLimit += 200; }]);
    }
    const errs = Object.entries(S.listErrors).filter(([, m]) => m);
    fill($("queue-notice"), [cut.map((c) => c.slice(0, 3)), errs], () => [
      ...cut.map(([msg, a, b, more]) => el("div", { class: "v-alert v-alert--warn" }, el("span", {}, L(msg, { a, b })), btn("Load more", async () => { more(); await loadLists(); }, { f: msg }))),
      ...errs.map(([k, m]) => el("div", { class: "v-alert v-alert--warn", role: "alert" }, el("span", {}, L({ incidents: "Incidents could not be updated: {m}", callbacks: "Call backs could not be updated: {m}", triage: "Voice messages could not be updated: {m}" }[k], { m })), btn("Try again", loadLists, { f: "e" + k }))),
    ]);

    const open = vis.filter((i) => i.open), held = vis.filter((i) => !i.open), rows = [];
    if (open.length) rows.push({ key: "h1", head: L("Needs someone") }, ...open);
    if (held.length) rows.push({ key: "h2", head: L("Being handled") }, ...held);
    Vani.list($("queue-list"), rows, {
      key: (i) => i.key,
      create: (i) => {
        const li = el("li", {});
        if (!i.head) li.append(el("button", { type: "button", class: "c-row", dataset: { key: i.key }, onclick: () => C.home.open(i.key, true) }));
        return li;
      },
      update: rowUpdate,
      empty: () => el("li", { class: "v-empty" }, !S.loadedLists ? L("Loading") : all.length ? L("Nothing matches these filters.") : L("Nothing is waiting. New calls and messages appear here by themselves.")),
    });

    const need = t.waiting + t.callbacks + count(S.incidents, "NEW"), nav = $("nav-count");
    nav.hidden = !need; Vani.setText(nav, String(need));
    document.title = (need ? `(${need}) ` : "") + L("Vani dispatch");
    alertNew(all);
  }
  C.renderQueue = renderQueue;
  let soon = 0;
  C.renderQueueSoon = () => { clearTimeout(soon); soon = setTimeout(renderQueue, 250); };

  /* New critical work: sound and spoken text, so colour is never the only signal. */
  let actx = null;
  C.beep = () => {
    if (localStorage.getItem("vani.sound") === "off") return;
    try {
      actx = actx || new AudioContext();
      actx.resume();
      [0, 0.28, 0.56].forEach((t) => {
        const o = actx.createOscillator(), g = actx.createGain(), at = actx.currentTime + t;
        o.frequency.value = 880;
        g.gain.setValueAtTime(0.0001, at); g.gain.exponentialRampToValueAtTime(0.25, at + 0.02); g.gain.exponentialRampToValueAtTime(0.0001, at + 0.2);
        o.connect(g).connect(actx.destination); o.start(at); o.stop(at + 0.22);
      });
    } catch { /* sound is an extra */ }
  };
  function alertNew(all) {
    if (!S.loadedLists) return;
    const hot = all.filter((i) => i.pri === "CRITICAL" && i.open).map((i) => i.key);
    if (!UI.seen) UI.seen = new Set();
    else if (hot.some((k) => !UI.seen.has(k))) { C.beep(); say(L("New critical item in the queue")); }
    hot.forEach((k) => UI.seen.add(k));
  }

  const rows = () => [...document.querySelectorAll("#queue-list .c-row")];
  C.queueRows = rows;
  C.queueStep = (delta) => {
    const r = rows();
    if (!r.length) return;
    let i = r.indexOf(document.activeElement);
    if (i < 0) i = r.findIndex((x) => x.dataset.key === C.home.selected());
    const next = r[i < 0 ? 0 : Math.max(0, Math.min(r.length - 1, i + delta))];
    next.focus(); next.scrollIntoView({ block: "nearest" });
  };
  $("queue-search").addEventListener("input", (e) => { UI.q = e.target.value; renderQueue(); });
  $("queue-search").addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    e.stopPropagation(); e.preventDefault();
    if (e.target.value) { e.target.value = ""; UI.q = ""; renderQueue(); } else C.queueStep(0);
  });
  $("queue-priority").addEventListener("change", (e) => { UI.pri = e.target.value; renderQueue(); });
  $("queue-list").addEventListener("keydown", (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); C.queueStep(e.key === "ArrowDown" ? 1 : -1); } });
  setInterval(() => document.querySelectorAll("#view-console [data-at]").forEach((n) => Vani.setText(n, C.age(Number(n.dataset.at)))), 1000);
})();
