"use strict";
/* The detail pane: work on one call, message, call back or incident without losing typed text. */
(function () {
  const { S, L, el, $, fill, btn, act, refresh, say, phoneNo, caller, deskName, Player, dial, field, input, select, unwrap } = C;
  const drafts = new Map(); // item key -> {base, cur}
  const notes = new Map(); // incident id -> unsent note text
  const outcomes = new Map(); // callback id -> outcome text that could not be saved
  const newSrc = new Map();
  let P = null, SEL = null; // open pane, selected key
  const me = () => Vani.user || {};

  /* ---------- drafts and the incident form ---------- */
  const FIELDS = ["priority", "service", "category", "location", "summary", "caller", "unit"];
  const changed = (d) => (d ? Object.keys(d.cur).filter((k) => d.cur[k] !== d.base[k]) : []);
  const isDirty = C.isDirty = (key) => changed(drafts.get(key)).length > 0 || (key.startsWith("incident:") && !!(notes.get(key.slice(9)) || "").trim());
  C.anyDraft = () => [...drafts.keys()].some(isDirty) || [...notes.values()].some((v) => v.trim());

  const NAMES = { priority: "Priority", service: "Service", category: "Type", location: "Location", summary: "What is happening", caller: "Caller", unit: "Unit sent", status: "Status", assigned_to: "With" };
  const show = (k, v) => (!v ? L("empty") : ["priority", "status"].includes(k) || (k === "service" && /^10[0-3]$/.test(v)) ? Vani.t(k + "." + v) : v);
  C.serviceOptions = () => {
    const out = ((S.status || {}).hunt_groups || []).map((g) => [g.number, `${g.number} ${/^10[0-3]$/.test(g.number) ? Vani.t("service." + g.number) : g.name}`]);
    return out.length ? out : ["100", "101", "102", "103"].map((n) => [n, `${n} ${Vani.t("service." + n)}`]);
  };

  function makeForm(key, initial, { onSubmit, submitLabel, edit }) {
    let d = drafts.get(key);
    if (!d) { d = { base: { ...initial }, cur: { ...initial } }; drafts.set(key, d); }
    const c = {
      priority: select(["CRITICAL", "HIGH", "MEDIUM", "LOW"].map((p) => [p, Vani.t("priority." + p)]), d.cur.priority),
      service: select(C.serviceOptions(), d.cur.service),
      category: input({ list: "cat-list", maxlength: "60" }),
      location: el("textarea", { class: "v-textarea", rows: "2", maxlength: "300" }),
      summary: el("textarea", { class: "v-textarea", rows: "3", maxlength: "4000" }),
      caller: input({ inputmode: "tel", maxlength: "80" }),
      unit: edit ? input({ maxlength: "80" }) : null,
    };
    const put = (k, v) => {
      if (c[k].tagName === "SELECT" && ![...c[k].options].some((o) => o.value === v)) c[k].append(el("option", { value: v }, v || "–"));
      c[k].value = v;
    };
    const conflicts = el("div", { class: "v-stack" });
    const save = el("button", { class: "v-btn v-btn--primary", type: "submit" }, L(submitLabel));
    const state = el("span", { class: "v-muted v-small" });
    const mark = () => { const dirty = changed(d).length > 0; Vani.setText(state, dirty ? L("Not saved yet") : ""); if (edit) save.disabled = !dirty; };
    FIELDS.forEach((k) => {
      if (!c[k]) return;
      put(k, d.cur[k] || "");
      c[k].addEventListener("input", () => { d.cur[k] = c[k].value; mark(); C.renderQueueSoon(); });
    });
    const PRESETS = !edit ? el("div", { class: "c-chips", role: "group", "aria-label": L("Quick presets") },
      ...[
        ["Police 100", "100", "GENERAL", "HIGH"],
        ["Fire 101", "101", "FIRE", "CRITICAL"],
        ["Medical 102", "102", "MEDICAL", "CRITICAL"],
        ["Accident 103", "103", "ACCIDENT", "HIGH"],
        ["Violence", "100", "VIOLENCE", "CRITICAL"],
      ].map(([lbl, svc, cat, pri]) => btn(lbl, () => {
        c.service.value = svc; d.cur.service = svc;
        c.category.value = cat; d.cur.category = cat;
        c.priority.value = pri; d.cur.priority = pri;
        mark(); C.renderQueueSoon();
        c.location.focus();
      }, { f: "pre-" + cat }))) : null;
    const form = el("form", { class: "c-inc", novalidate: "" }, conflicts, PRESETS,
      el("div", { class: "c-inc__two" }, field("Priority", c.priority), field("Service", c.service)),
      field("Location", c.location, "Ward, road and a landmark."), field("What is happening", c.summary),
      el("div", { class: "c-inc__two" }, field("Type", c.category), field("Caller", c.caller), c.unit ? field("Unit sent", c.unit) : null),
      el("datalist", { id: "cat-list" }, ...["FIRE", "MEDICAL", "VIOLENCE", "ACCIDENT", "THEFT", "GENERAL"].map((v) => el("option", { value: v }))),
      el("div", { class: "v-row" }, save, state));
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const r = Vani.busy(save, onSubmit);
      if (r && r.then) r.catch(Vani.fail).finally(mark);
    });
    form.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); form.requestSubmit(); } });
    mark();
    return {
      el: form, controls: c,
      values: () => ({ ...d.cur }),
      changes: () => Object.fromEntries(changed(d).map((k) => [k, d.cur[k]])),
      // Take over a newer record: untouched fields follow it, edited fields keep the operator's text.
      rebase(next, who) {
        const clash = [];
        FIELDS.forEach((k) => {
          if (!c[k]) return;
          const nv = next[k] || "";
          if (nv === d.base[k]) return;
          if (d.cur[k] === d.base[k] && document.activeElement !== c[k]) { d.cur[k] = nv; put(k, nv); }
          else if (d.cur[k] !== nv) clash.push([k, nv]);
          d.base[k] = nv;
        });
        clash.forEach(([k, nv]) => {
          [...conflicts.children].filter((n) => n.dataset.k === k).forEach((n) => n.remove());
          const row = el("div", { class: "v-alert v-alert--warn", dataset: { k } },
            el("span", {}, L("{who} changed {field} to: {value}", { who: who || L("Someone"), field: L(NAMES[k]), value: show(k, nv) })),
            btn("Use theirs", () => { d.cur[k] = nv; put(k, nv); row.remove(); mark(); C.renderQueueSoon(); }, { f: "u" + k }),
            btn("Keep mine", () => row.remove(), { kind: "ghost", f: "m" + k }));
          conflicts.append(row);
        });
        if (clash.length) say(L("Something you are editing was changed. Your text is kept."));
        mark();
      },
    };
  }

  /* ---------- shared parts ---------- */
  const histCache = new Map();
  const info = (kind, ...kids) => el("div", { class: "v-alert v-alert--" + kind }, ...kids);
  const section = (title, body) => el("section", { class: "c-sec" }, el("h3", {}, L(title)), body);
  const headBox = (title, meta) => [el("h2", {}, title), el("div", { class: "c-det__meta" }, ...meta.filter(Boolean))];
  const blank = (o) => ({ priority: "MEDIUM", service: "100", category: "", location: "", summary: "", caller: "", unit: "", ...o });
  const canCall = (n) => !!phoneNo(n) && /^\+?[\d\s-]{2,}$/.test(n);
  const stamp = (t) => el("span", { class: "v-muted" }, Vani.time.datetime(t));
  const patchList = (list, next) => { const i = list.findIndex((x) => x.id === next.id); if (i >= 0) list[i] = next; };

  function historyBlock(number, skipIncident) {
    const box = el("div", { class: "c-hist" }), no = phoneNo(number);
    const out = { el: section("Caller history", box), recordings: [], load() {} };
    if (!no) { box.append(el("p", { class: "v-muted" }, L("The number is hidden, so earlier calls cannot be matched."))); return out; }
    const lines = (list, n, map) => {
      const rest = list.slice(n);
      return [el("ul", { class: "c-lines" }, ...list.slice(0, n).map(map)),
        rest.length ? el("details", {}, el("summary", {}, L("Show {n} more", { n: rest.length })), el("ul", { class: "c-lines" }, ...rest.map(map))) : null].filter(Boolean);
    };
    const draw = (h) => {
      out.recordings = (h.recordings || []).filter((r) => r.url);
      fill(box, h, () => {
        const inc = (h.incidents || []).filter((i) => i.id !== skipIncident), calls = h.calls || [], rec = out.recordings;
        if (!inc.length && !calls.length && !rec.length) return el("p", { class: "v-muted" }, L("First contact from this number."));
        const kids = [];
        if (inc.length) kids.push(el("h4", {}, L("Incidents ({n})", { n: inc.length })), ...lines(inc, 3, (i) => el("li", {}, el("button", { type: "button", class: "v-link", dataset: { f: "i" + i.id }, onclick: () => open("incident:" + i.id, true) }, i.ref), Vani.badge.status(i.status), el("span", {}, i.location || i.summary || i.category), stamp(i.created_at))));
        if (rec.length) kids.push(el("h4", {}, L("Recordings ({n})", { n: rec.length })), ...lines(rec, 3, (r) => {
          const t = Vani.time.datetime(r.at || r.mtime);
          return el("li", {}, btn("Play", () => Player.play(r.url, caller(number) + ", " + t), { f: "r" + r.url, aria: L("Play recording from {t}", { t }) }), stamp(r.at || r.mtime));
        }));
        if (calls.length) kids.push(el("h4", {}, L("Calls ({n})", { n: calls.length })), ...lines(calls, 5, (c) => el("li", {}, Vani.badge.call(C.callResult(c.status)), c.dialed_number ? el("span", { class: "v-mono" }, c.dialed_number) : null, c.answered_by ? el("span", {}, deskName(c.answered_by)) : null, stamp(c.started_at))));
        return kids;
      });
    };
    let busy = false, last = 0;
    out.load = async (force) => {
      if (busy || (!force && Date.now() - last < 15000)) return;
      busy = true;
      if (histCache.has(no)) draw(histCache.get(no)); else if (!last) fill(box, "loading", () => el("p", { class: "v-muted" }, L("Loading")));
      last = Date.now();
      try {
        const h = await Vani.get(`/api/callers/${encodeURIComponent(no)}/history`);
        histCache.set(no, h);
        if (histCache.size > 50) histCache.delete(histCache.keys().next().value);
        draw(h);
        if (P && P.hist === out) P.update();
      } catch (e) {
        if (!histCache.has(no)) fill(box, "err" + e.message, () => info("warn", el("span", {}, L("Caller history could not be loaded: {m}", { m: e.message })), btn("Try again", () => out.load(true))));
      } finally { busy = false; }
    };
    return out;
  }
  C.callResult = (s) => ({ ANSWER: "ANSWERED", COMPLETED: "ANSWERED", UP: "ANSWERED", NOANSWER: "MISSED", CANCEL: "MISSED", BUSY_ALL: "MISSED", RINGING: "MISSED", CONGESTION: "FAILED", CHANUNAVAIL: "FAILED" }[s] || s || "MISSED");

  const commonActions = (ctx) => [
    canCall(ctx.caller) ? btn("Call back", () => dial(ctx.caller), { title: "B" }) : null,
    C.liveCallFor(ctx) ? btn("Transfer or add", () => C.transfer(ctx), { title: "T" }) : null,
  ];
  function audioOf(n) {
    if (n.audio_url) return n.audio_url;
    if (n.audio_url === null) return "";
    const m = /(?:^|\/)recordings\/(.+)$/.exec(n.audio_path || "");
    return m ? "/api/recordings/file?path=" + encodeURIComponent(m[1]) : "";
  }
  const linkedBox = (box, inc) => fill(box, inc ? [inc.id, inc.ref] : null, () => inc ? info("info", el("span", {}, L("This call has incident {ref}.", { ref: inc.ref })), btn("Open", () => open("incident:" + inc.id, true))) : null);

  async function createIncident(form, src) {
    const v = form.values(), missing = !v.location.trim() && !v.summary.trim();
    Vani.fieldError(form.controls.location, missing ? L("Write where it is or what is happening.") : "");
    if (missing) { form.controls.location.focus(); return; }
    const body = { ...v, call_id: src.call_id, assigned_to: me().username };
    delete body.unit;
    let inc;
    try { inc = unwrap(await Vani.post("/api/incidents", body), "incident"); } catch (e) {
      const cur = e.data && e.data.current;
      if (e.status !== 409 || !cur) throw e;
      // Same call, second incident: open the existing one and carry the typed text over as a note.
      const typed = [v.location, v.summary].map((s) => s.trim()).filter(Boolean).join("\n"), old = notes.get(String(cur.id));
      notes.set(String(cur.id), old && old.trim() ? old + "\n" + typed : typed);
      drafts.delete(src.key);
      refresh();
      open("incident:" + cur.id, true);
      Vani.toast(L("This call already has incident {ref}, so it was opened. What you typed is in the note box, not saved yet.", { ref: cur.ref }), { kind: "warn", timeout: 15000 });
      return;
    }
    drafts.delete(src.key);
    Vani.toast(L("Incident {ref} created.", { ref: inc.ref }), { kind: "ok" });
    if (src.triage) {
      try { await Vani.post(`/api/triage/${src.triage}/resolve`, {}); } catch (e) {
        if (e.status !== 409) Vani.toast(L("The incident is saved, but the voice message is still in the queue: {m}", { m: e.message }), { kind: "warn" });
      }
    }
    if (!S.incidents.some((i) => i.id === inc.id)) { const slim = { ...inc }; delete slim.timeline; S.incidents.unshift(slim); }
    refresh();
    open("incident:" + inc.id, true);
  }

  /* ---------- panes ---------- */
  const PANES = {
    new(key) {
      const src = newSrc.get(key) || {}, hist = src.caller ? historyBlock(src.caller) : null;
      const form = makeForm(key, blank({ caller: phoneNo(src.caller), service: src.service || "100" }), { submitLabel: "Create incident", onSubmit: () => createIncident(form, { key, call_id: src.call_id || "manual-" + key.slice(4) }) });
      return { nodes: [el("div", { class: "c-det__head" }, headBox(L("New incident"), [src.caller ? el("span", { class: "v-mono" }, src.caller) : null])), form.el, hist && hist.el], hist, form, ctx: () => src, update() { if (hist) hist.load(); } };
    },

    call(key) {
      const id = key.slice(5);
      let c = C.liveCalls().find((x) => x.call_id === id);
      if (!c) return null;
      const head = el("div", { class: "c-det__head" }), acts = el("div", { class: "c-acts" }), escBox = el("div", {}), linked = el("div", {}), hist = historyBlock(c.caller);
      const form = makeForm(key, blank({ caller: phoneNo(c.caller), service: String(c.dialed_number || "100") }), { submitLabel: "Create incident", onSubmit: () => createIncident(form, { key, call_id: id }) });
      const newSec = section("Create an incident", form.el);
      return { nodes: [head, acts, escBox, linked, newSec, hist.el], hist, form, ctx: () => c, update() {
        const live = C.liveCalls().find((x) => x.call_id === id);
        if (live) c = live;
        const inc = S.incidents.find((i) => i.call_id === id), desk = c.answered_by, talking = c.status === "ANSWERED";
        const presets = (S.status && S.status.forward_presets) || [];
        fill(head, [c, !!live], () => headBox(caller(c.caller), [el("span", { class: "v-badge v-badge--" + (live ? "info" : "muted") }, live ? C.callWhere(c) : L("Call ended")), /^10[0-3]$/.test(c.dialed_number || "") ? Vani.badge.service(c.dialed_number) : null, c.simulated ? C.simBadge() : null]));
        fill(acts, [!!live, c.status, desk, c.caller, C.realPbx(), Vani.can("supervisor")], () => live ? [
          !C.realPbx() && c.status === "RINGING" && desk ? btn("Answer", () => act(() => Vani.post(`/api/extensions/${encodeURIComponent(desk)}/answer`, {})), { kind: "primary" }) : null,
          talking ? btn("Transfer or add", () => C.transfer(c), { title: "T" }) : null,
          phoneNo(c.caller) ? btn("Flag caller", () => C.flagDialog(c.caller), { kind: "ghost" }) : null,
          talking && desk && Vani.can("supervisor") ? btn("Listen in", () => C.spy(desk)) : null,
          desk ? btn("End call", () => C.hangup(desk, C.realPbx() ? id : null), { kind: "danger" }) : null,
        ] : commonActions(c));
        fill(escBox, [!!live, talking, desk, presets], () => (live && talking && presets.length) ? section("Escalate to commander or station",
          el("div", { class: "c-chips" }, ...presets.flatMap((p) => [
            btn(`${p.label} (${p.target_number})`, () => C.escalate(c, p.target_number, p.label, "transfer"), { f: "esc-" + p.id }),
            btn(`+ ${p.label}`, () => C.escalate(c, p.target_number, p.label, "conference"), { kind: "ghost", f: "escc-" + p.id, title: L("Add to this call") }),
          ]))) : null);
        linkedBox(linked, inc);
        newSec.hidden = !!inc && !isDirty(key);
        hist.load();
      } };
    },

    triage(key) {
      const id = Number(key.slice(7));
      let n = S.triage.find((x) => x.id === id);
      if (!n) return null;
      const head = el("div", { class: "c-det__head" }), gone = el("div", {}), review = el("div", {}), acts = el("div", { class: "c-acts" }), text = el("div", { class: "c-said", "aria-live": "polite" }), linked = el("div", {}), hist = historyBlock(n.caller);
      // Built once and never rebuilt, so a late transcript cannot interrupt playback.
      const audio = el("audio", { controls: "", preload: "metadata", class: "c-audio", "aria-label": L("Recording") });
      const listen = el("div", { class: "c-listen", hidden: "" }, audio);
      let src = "";
      audio.addEventListener("play", () => Player.pause());
      const suggested = () => blank({ caller: phoneNo(n.caller), service: String(n.dialed_number || "100"), priority: n.urgency_level, category: n.category === "UNKNOWN" ? "" : n.category || "", summary: C.triageState(n) === "pending" ? "" : n.transcript_ne || n.transcript_en || "" });
      const form = makeForm(key, suggested(), { submitLabel: "Create incident", onSubmit: () => createIncident(form, { key, call_id: n.call_id, triage: id }) });
      const newSec = section("Create an incident", el("div", { class: "v-stack" }, el("p", { class: "v-hint" }, L("The priority, type and words are automatic suggestions. Correct them here.")), form.el));
      const claim = (ext) => act(() => Vani.post(`/api/triage/${id}/claim`, { assigned_ext: ext }), L("Given to {d}.", { d: deskName(ext) }));
      // Built once too: a refresh can never change the chosen desk under the operator's hand.
      const sel = select([], "");
      let selSig = "";
      const desk = el("div", { class: "c-assign" }, field("Give to desk", sel), btn("Assign", () => {
        Vani.fieldError(sel, sel.value ? "" : L("Choose a desk."));
        if (sel.value) return claim(sel.value);
      }, { sm: false }));
      const resolve = async () => {
        if ((["CRITICAL", "HIGH"].includes(n.urgency_level) || C.triageState(n) !== "ok") && !(await Vani.confirm({ title: L("Remove this message from the queue?"), message: L("Do this only if the caller has been helped or it is a false alarm."), confirmLabel: L("Remove from queue") }))) return;
        if (await act(() => Vani.post(`/api/triage/${id}/resolve`, {})))
          Vani.toast(L("Message from {c} removed from the queue.", { c: caller(n.caller) }), { kind: "ok", timeout: 12000, action: { label: L("Undo"), onClick: () => act(() => Vani.post(`/api/triage/${id}/reopen`, {}), L("Back in the queue.")) } });
      };
      return { nodes: [head, gone, review, listen, text, acts, desk, linked, newSec, hist.el], hist, form, ctx: () => n,
        claim: () => (me().ext ? claim(me().ext) : Vani.toast(L("Your account has no desk. Choose one in the list."), { kind: "warn" })),
        play: () => { if (src) { if (audio.paused) audio.play().catch(() => {}); else audio.pause(); } },
        dispose: () => audio.pause(),
        update() {
          const cur = S.triage.find((x) => x.id === id);
          if (cur) n = cur;
          const url = audioOf(n), state = C.triageState(n), inc = S.incidents.find((i) => i.call_id && i.call_id === n.call_id);
          if (url && !src) { src = url; audio.src = url; }
          listen.hidden = !src;
          fill(gone, !!cur, () => cur ? null : info("info", el("span", {}, L("This message is no longer in the queue. Someone resolved it."))));
          fill(review, [state, !!src], () => state === "review" ? info("warn", Vani.icon("alert"), el("strong", {}, src ? L("Needs review: listen to the recording") : L("Needs review: there is no recording. Call back.")))
            : state === "pending" ? info("info", el("span", { class: "v-spinner", "aria-hidden": "true" }), el("span", {}, L("Transcribing. The words appear here when ready. You can listen now."))) : null);
          fill(head, [n.caller, n.urgency_level, n.dialed_number, n.category, n.created_at, n.assigned_ext, n.simulated], () => headBox(caller(n.caller), [Vani.badge.priority(n.urgency_level), Vani.badge.service(String(n.dialed_number || "100")), n.category && n.category !== "UNKNOWN" ? el("span", {}, n.category) : null, stamp(n.created_at), n.assigned_ext ? el("span", {}, L("With {who}", { who: deskName(n.assigned_ext) })) : null, n.simulated ? C.simBadge() : null]));
          fill(text, [state === "pending", n.transcript_ne, n.transcript_en, n.summary], () => state === "pending" ? null : [
            el("p", { class: "c-said__main", lang: n.transcript_ne ? "ne" : null }, n.transcript_ne || n.transcript_en || n.summary || L("No words were recognised.")),
            n.transcript_ne && n.transcript_en ? el("p", { class: "v-muted" }, n.transcript_en) : null,
            el("p", { class: "v-hint" }, L("Automatic transcript. It can be wrong, so check it against the recording."))]);
          form.rebase(suggested(), L("The automatic transcript"));
          fill(acts, [!!cur, !!C.liveCallFor(n), me().ext, n.assigned_ext, n.caller], () => [
            cur && me().ext && n.assigned_ext !== me().ext ? btn("Take it", () => claim(me().ext), { kind: "primary", title: "A" }) : null,
            ...commonActions(n), cur ? btn("Resolve", resolve) : null]);
          const exts = (S.status.extensions || []).filter((e) => e.enabled !== 0 && e.enabled !== false), sig = JSON.stringify(exts.map((e) => [e.ext, e.name, C.deskStatusText(e)]));
          if (sig !== selSig && document.activeElement !== sel) {
            const keep = sel.value;
            sel.replaceChildren(el("option", { value: "" }, L("Choose a desk")), ...exts.map((e) => el("option", { value: e.ext }, `${e.ext} ${e.name} (${C.deskStatusText(e)})`)));
            sel.value = exts.some((e) => e.ext === keep) ? keep : "";
            selSig = sig;
          }
          desk.hidden = !cur;
          linkedBox(linked, inc);
          newSec.hidden = !!inc && !isDirty(key);
          hist.load();
        } };
    },

    callback(key) {
      const id = Number(key.slice(9));
      let n = S.callbacks.find((x) => x.id === id), rang = "";
      if (!n) return null;
      const head = el("div", { class: "c-det__head" }), gone = el("div", {}), warn = el("div", {}), acts = el("div", { class: "c-acts" }), hint = el("p", { class: "v-muted" }), hist = historyBlock(n.caller);
      const form = makeForm(key, blank({ caller: phoneNo(n.caller), service: String(n.dialed_number || "100") }), { submitLabel: "Create incident", onSubmit: () => createIncident(form, { key, call_id: n.call_id }) });
      const isMine = () => n.status === "IN_PROGRESS" && n.claimed_by === me().username;
      const redraw = (next) => { n = next; patchList(S.callbacks, next); if (P && P.key === key) P.update(); C.renderQueue(); };
      const post = async (verb, body, ok) => {
        const r = await act(() => Vani.post(`/api/callbacks/${id}/${verb}`, body || {}), ok), next = r && unwrap(r, "callback");
        if (next && next.id === id) redraw(next);
        return r;
      };
      const claim = () => post("claim", {}, L("This call back is yours."));
      const ring = async () => { if (isMine() || (await claim())) await dial(n.caller); };
      const done = async () => {
        const seen = n.missed_count; // the count on screen when the operator decided
        const outcome = await Vani.prompt({ title: L("Finish this call back"), label: L("What happened?"), value: outcomes.get(id) || "", multiline: true, required: true, maxLength: 1000, confirmLabel: L("Finish") });
        if (!outcome) return;
        outcomes.set(id, outcome);
        if (!isMine() && !(await claim())) return;
        try {
          await Vani.post(`/api/callbacks/${id}/done`, { outcome, missed_count: seen });
          outcomes.delete(id); rang = "";
          Vani.toast(L("Call back finished."), { kind: "ok" });
        } catch (e) {
          if (!(e.data && e.data.code === "missed_again")) throw e;
          rang = L("This caller rang again and nobody answered. The call back stays open. Ring them again before you finish it. Your note is kept.");
          say(rang);
          redraw(e.data.current || n);
        } finally { refresh(); }
      };
      const force = async (verb, title, message, label, ok) => { if (await Vani.confirm({ title, message, confirmLabel: label })) await post(verb, { force: true }, ok); };
      return { nodes: [head, gone, warn, acts, hint, section("Create an incident", form.el), hist.el], hist, form, ctx: () => n, claim, ring, update() {
        const cur = S.callbacks.find((x) => x.id === id && x.status !== "DONE");
        if (cur) n = cur;
        const mine = isMine(), held = n.status === "IN_PROGRESS" && !mine, boss = Vani.can("supervisor");
        fill(gone, !!cur, () => cur ? null : info("info", el("span", {}, L("This call back is finished."))));
        fill(warn, cur ? rang : "", () => rang && cur ? el("div", { class: "v-alert v-alert--emergency", role: "alert" }, el("span", {}, rang)) : null);
        fill(head, [n.caller, n.missed_count, n.dialed_number, n.last_missed_at, n.attempts, n.claimed_by, n.status], () => headBox(caller(n.caller), [Vani.badge.callback(n.status), n.dialed_number ? Vani.badge.service(String(n.dialed_number)) : null, el("span", {}, n.missed_count > 1 ? L("Missed {n} times", { n: n.missed_count }) : L("Missed call")), stamp(n.last_missed_at || n.created_at), n.attempts ? el("span", {}, L("Tried {n}", { n: n.attempts })) : null, n.claimed_by && !mine ? el("span", {}, L("With {who}", { who: n.claimed_by })) : null]));
        fill(acts, [!!cur, mine, held, n.caller, n.claimed_by, boss], () => !cur ? null : [
          canCall(n.caller) && !held ? btn("Call back", ring, { kind: "primary", title: "B" }) : null,
          !mine && !held ? btn("Take it", claim, { title: "A" }) : null,
          mine ? btn("No answer", () => post("attempt", {}, L("Attempt recorded."))) : null,
          !held ? btn("Finish", done) : null,
          mine ? btn("Give back to queue", () => post("release", {}, L("Anyone can take this call back now."))) : null,
          held && boss ? btn("Take over", () => force("claim", L("Take this call back from {who}?", { who: n.claimed_by }), L("They may be on the phone with the caller now. Ask them first if you can."), L("Take over"), L("This call back is yours."))) : null,
          held && boss ? btn("Give back to queue", () => force("release", L("Give this call back to the queue?"), L("{who} is handling it now.", { who: n.claimed_by }), L("Give back to queue"), L("Anyone can take this call back now."))) : null]);
        const until = n.claim_expires_at ? " " + L("Without activity it returns to the queue at {t}, after 15 minutes.", { t: Vani.time.short(n.claim_expires_at) }) : "";
        Vani.setText(hint, !cur ? "" : (mine ? L("You are handling this.") + until : held ? L("{who} is handling it now.", { who: n.claimed_by }) + until : L("When you take it, it stays yours until 15 minutes pass without activity.")) + (canCall(n.caller) ? "" : " " + L("The number is hidden, so nobody can ring back. Finish it with a note.")));
        hist.load();
      } };
    },

    incident(key) {
      const id = Number(key.slice(9)), sid = String(id);
      let inc = S.incidents.find((x) => x.id === id) || null, full = null, form = null, hist = null, loadErr = "", busy = false;
      const head = el("div", { class: "c-det__head" }), err = el("div", {}), acts = el("div", { class: "c-acts" }), formBox = el("div", {}), histBox = el("div", {}), tl = el("ol", { class: "c-time" });
      const note = el("textarea", { class: "v-textarea", rows: "2", maxlength: "4000" });
      note.value = notes.get(sid) || "";
      note.addEventListener("input", () => { notes.set(sid, note.value); C.renderQueueSoon(); });
      const noteBtn = btn("Add note", async () => {
        const t = note.value.trim();
        Vani.fieldError(note, t ? "" : L("Write the note first."));
        if (!t) { note.focus(); return; }
        const r = unwrap(await Vani.post(`/api/incidents/${id}/notes`, { text: t }), "incident");
        if (note.value.trim() === t) { note.value = ""; notes.delete(sid); }
        if (r && r.timeline) take(r); else await load();
        say(L("Note added."));
      }, { sm: false });
      note.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); noteBtn.click(); } });

      function take(next) {
        if (full && next.version < full.version) return;
        full = next; inc = next;
        const slim = { ...next }; delete slim.timeline;
        const i = S.incidents.findIndex((x) => x.id === id);
        if (next.status === "CLOSED") { if (i >= 0) S.incidents.splice(i, 1); } else if (i >= 0) S.incidents[i] = slim; else S.incidents.unshift(slim);
        const last = (next.timeline || []).filter((e) => e.kind !== "NOTE").slice(-1)[0];
        if (form) form.rebase(next, last && last.user);
        draw(); C.renderQueue();
      }
      async function patch(changes, okText) {
        const before = full;
        try {
          const r = unwrap(await Vani.patch(`/api/incidents/${id}`, { ...changes, version: full.version }), "incident");
          take(r.timeline ? r : { ...full, ...r });
          if (okText) Vani.toast(okText, { kind: "ok" });
          return true;
        } catch (e) {
          if (e.status !== 409) throw e;
          if (e.data && e.data.current) take(e.data.current); else await load();
          const what = FIELDS.concat("status", "assigned_to").filter((k) => before[k] !== full[k]).map((k) => `${L(NAMES[k])}: ${show(k, full[k])}`).join(", ");
          loadErr = "";
          fill(clash, [full.version, what], () => info("warn", el("span", {}, e.message + (what ? " " + L("Now: {what}.", { what }) : "") + " " + L("Nothing you typed was lost. Check it and save again.")), btn("OK", () => { clash._sig = ""; clash.replaceChildren(); })));
          say(e.message);
          return false;
        } finally { refresh(); }
      }
      const clash = el("div", { role: "alert" });
      async function move(status) {
        const ch = { ...form.changes(), status };
        if (status === "DISPATCHED" && !form.values().unit.trim()) {
          ch.unit = await Vani.prompt({ title: L("Which unit is going?"), label: L("Unit sent"), maxLength: 80, required: true, confirmLabel: L("Mark dispatched") });
          if (!ch.unit) return;
        }
        if (status === "CLOSED") {
          ch.note = await Vani.prompt({ title: L("Close incident {ref}", { ref: inc.ref }), label: L("How did it end?"), multiline: true, required: true, maxLength: 4000, confirmLabel: L("Close incident") });
          if (!ch.note) return;
        }
        await patch(ch, L("Status is now {s}.", { s: Vani.t("status." + status) }));
      }
      const reopen = async () => {
        const t = await Vani.prompt({ title: L("Reopen incident {ref}", { ref: full.ref }), label: L("Why?"), required: true, maxLength: 500, confirmLabel: L("Reopen") });
        if (t) await patch({ status: "ASSIGNED", assigned_to: me().username, note: t }, L("Reopened."));
      };
      const claim = () => full && patch({ ...form.changes(), assigned_to: me().username }, L("This incident is yours."));
      const ORDER = ["NEW", "ASSIGNED", "DISPATCHED", "ON_SCENE"];
      const FORWARD = { DISPATCHED: "Mark dispatched", ON_SCENE: "Mark on scene" }, BACK = { NEW: "Back to new", ASSIGNED: "Back to assigned", DISPATCHED: "Back to dispatched" };
      const describe = (e) => Object.entries(e.changes || {}).filter(([k]) => NAMES[k]).map(([k, v]) => (["summary", "location"].includes(k) && v[0] ? L("{field} rewritten, was: {old}", { field: L(NAMES[k]), old: v[0] }) : `${L(NAMES[k])}: ${show(k, v[1])}`)).join(", ");
      const callRec = () => hist && hist.recordings.find((r) => r.call_id && r.call_id === full.call_id);
      function draw() {
        fill(err, loadErr, () => loadErr ? el("div", { class: "v-alert v-alert--warn", role: "alert" }, el("span", {}, loadErr), btn("Try again", load)) : null);
        if (!inc) { fill(head, "wait", () => el("h2", {}, L("Incident"))); return; }
        const own = inc.assigned_to === me().username;
        fill(head, [inc.ref, inc.priority, inc.status, inc.service, inc.caller, inc.assigned_to, inc.unit, inc.created_at], () => headBox(inc.ref, [Vani.badge.priority(inc.priority), Vani.badge.status(inc.status), inc.service ? Vani.badge.service(inc.service) : null, el("span", { class: "v-mono" }, caller(inc.caller)), inc.assigned_to ? el("span", {}, own ? L("With you") : L("With {who}", { who: inc.assigned_to })) : null, inc.unit ? el("span", {}, L("Unit {u}", { u: inc.unit })) : null, stamp(inc.created_at)]));
        if (!full) return;
        if (!form) {
          const vals = blank(Object.fromEntries(FIELDS.map((k) => [k, full[k] || ""])));
          form = makeForm(key, vals, { submitLabel: "Save changes", edit: true, onSubmit: async () => { const ch = form.changes(); if (Object.keys(ch).length) await patch(ch, L("Saved.")); } });
          form.rebase(full, "");
          formBox.append(form.el);
          hist = historyBlock(full.caller, id);
          histBox.append(hist.el);
          if (P && P.key === key) { P.hist = hist; P.form = form; }
          hist.load();
        }
        const closed = full.status === "CLOSED", allowed = full.allowed_statuses || [], at = ORDER.indexOf(full.status), rec = callRec();
        const play = rec ? btn("Play recording", () => Player.play(rec.url, full.ref), { title: "R" }) : null;
        form.el.hidden = closed;
        fill(acts, [full.status, own, full.caller, allowed, !!C.liveCallFor(full), rec && rec.url], () => closed ? [btn("Reopen", reopen, { kind: "primary" }), play, ...commonActions(full)] : [
          ...allowed.filter((s) => FORWARD[s] && ORDER.indexOf(s) > at).map((s) => btn(FORWARD[s], () => move(s), { kind: "primary" })),
          own ? null : btn("Take it", claim, { title: "A" }), play, ...commonActions(full),
          allowed.includes("CLOSED") ? btn("Close incident", () => move("CLOSED")) : null,
          ...allowed.filter((s) => BACK[s] && ORDER.indexOf(s) < at).map((s) => btn(BACK[s], () => move(s), { kind: "ghost" }))]);
        Vani.list(tl, (full.timeline || []).slice().reverse(), { key: (e) => String(e.id), create: () => el("li", {}), update: (li, e) => fill(li, e, () => {
          const ch = describe(e);
          return [el("div", { class: "c-time__top" }, el("strong", {}, L({ CREATED: "Created", UPDATED: "Changed", STATUS: "Status changed", REOPENED: "Reopened", NOTE: "Note" }[e.kind] || e.kind)), el("span", { class: "v-muted" }, `${e.user}, ${Vani.time.datetime(e.at)}`)), ch ? el("p", {}, ch) : null, e.text ? el("p", { class: "c-time__text" }, e.text) : null];
        }) });
      }
      async function load() {
        if (busy) return;
        busy = true;
        try { const r = unwrap(await Vani.get(`/api/incidents/${id}`), "incident"); loadErr = ""; if (P && P.key === key) take(r); }
        catch (e) { loadErr = L("This incident could not be loaded: {m}", { m: e.message }); draw(); }
        finally { busy = false; }
      }
      load();
      return { nodes: [head, err, clash, acts, formBox, section("Notes and timeline", el("div", { class: "v-stack" }, el("div", { class: "c-note" }, field("Add a note", note), noteBtn), tl)), histBox], note, ctx: () => inc || {}, claim,
        play: () => { const r = callRec() || (hist && hist.recordings[0]); if (r) Player.toggle(r.url, inc.ref); },
        update() {
          const cur = S.incidents.find((x) => x.id === id);
          if (full && (cur ? cur.version !== full.version || cur.updated_at !== full.updated_at : full.status !== "CLOSED")) load();
          draw();
          if (hist) hist.load();
        } };
    },
  };

  /* ---------- opening and closing ---------- */
  function open(key, focus) {
    if (P && P.key === key) { if (focus) focusDetail(); return; }
    const make = PANES[key.split(":")[0]], old = P;
    P = { key };
    const pane = make && make(key);
    if (old && old.dispose) old.dispose();
    if (!pane) { close(); return; }
    Object.assign(P, pane);
    SEL = key;
    const back = btn("Back to queue", () => close(true), { kind: "ghost" });
    back.classList.add("c-back");
    $("detail").replaceChildren(el("div", { class: "c-det" }, back, ...P.nodes.filter(Boolean)));
    $("detail").scrollTop = 0;
    $("console-grid").classList.add("has-detail");
    P.update();
    C.renderQueue(); C.renderLive();
    if (focus) focusDetail();
  }
  function focusDetail() {
    $("detail").focus({ preventScroll: true });
    if (matchMedia("(max-width: 1100px)").matches) window.scrollTo(0, 0);
  }
  function close(focusRow) {
    const key = SEL;
    if (P && P.dispose) P.dispose();
    P = null; SEL = null;
    $("console-grid").classList.remove("has-detail");
    drawEmpty(); C.renderQueue(); C.renderLive();
    if (focusRow) { const rows = C.queueRows(); (rows.find((r) => r.dataset.key === key) || rows[0] || $("queue-search")).focus(); }
  }
  function drawEmpty() { $("detail").replaceChildren(el("div", { class: "v-empty" }, el("p", {}, L("Choose something from the queue to see the details.")), el("p", { class: "v-muted" }, L("Press ? for keyboard shortcuts.")))); }
  C.newIncident = (src = {}) => {
    if (C.go("console") === false) return;
    // Return to an unfinished blank form instead of losing track of it.
    const old = !src.caller && [...drafts.keys()].find((k) => k.startsWith("new:") && isDirty(k));
    const key = old || "new:" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
    if (!old) newSrc.set(key, src);
    open(key, true);
    P.form.controls.location.focus();
  };
  $("btn-new-incident").addEventListener("click", () => C.newIncident());

  const callThem = () => { if (!P || !P.ctx) return; if (P.ring) return P.ring(); const c = P.ctx().caller; if (canCall(c)) return dial(c); };
  C.consoleKeys = {
    j: () => C.queueStep(1), k: () => C.queueStep(-1), "/": () => $("queue-search").focus(),
    a: () => P && P.claim && P.claim(), b: callThem, t: () => C.transfer(P && P.ctx ? P.ctx() : {}),
    m: () => P && P.note && P.note.focus(), r: () => P && P.play && P.play(),
    e: () => P && P.form && !P.form.el.hidden && P.form.controls.location.focus(),
    Escape: () => P && close(true),
  };
  C.home = {
    open, selected: () => SEL,
    render() { if (!S.status) return; C.renderLive(); C.renderQueue(); if (P) P.update(); },
    relabel() { const k = SEL; if (P && P.dispose) P.dispose(); P = null; SEL = null; if (k && S.status) open(k, false); else drawEmpty(); this.render(); },
  };
})();
