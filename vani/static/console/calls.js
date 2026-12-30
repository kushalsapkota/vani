"use strict";
/* Live calls, desk state and call control (transfer, add, listen in, end). */
(function () {
  const { S, L, el, $, fill, btn, refresh, say, phoneNo, caller, deskName, field, input, select } = C;
  const me = () => Vani.user || {};
  const off = (e) => e.enabled === 0 || e.enabled === false;

  // True when a real phone system is behind this page, false for the simulator.
  C.realPbx = () => { const st = S.status || {}; return st.monitor ? st.monitor.mode !== "off" : !!st.asterisk_installed; };
  C.notLive = () => { const st = S.status || {}; return st.monitor ? st.monitor.mode !== "off" && !st.monitor.synced : !!st.asterisk_installed && !st.ami_synced; };

  C.liveCalls = () => {
    const st = S.status || {}, out = [];
    ((st.monitor || {}).calls || []).forEach((c) => {
      if (c.kind === "monitor") return;
      out.push({ call_id: c.call_id, caller: c.caller || c.caller_name, dialed_number: c.dialed, kind: c.kind, held: c.held, stale: c.stale,
        status: c.state === "TALKING" ? "ANSWERED" : c.state, answered_by: c.desk || "", ringing: c.ringing || [],
        since: c.state === "TALKING" ? c.answered_at : c.waiting_since });
    });
    const have = new Set(out.map((c) => c.call_id));
    (st.active_calls || []).forEach((c) => {
      if (have.has(c.call_id) || c.ended_at || !["WAITING", "RINGING", "ANSWERED"].includes(c.status)) return;
      out.push({ ...c, ringing: c.status === "RINGING" && c.answered_by ? [c.answered_by] : [], since: c.answered_at || c.started_at || null });
    });
    const rank = { WAITING: 0, RINGING: 1, ANSWERED: 2 };
    return out.sort((a, b) => rank[a.status] - rank[b.status] || (a.since || 0) - (b.since || 0));
  };
  C.liveCallFor = (ctx) => C.liveCalls().find((c) => (ctx.call_id && c.call_id === ctx.call_id) || (phoneNo(ctx.caller) && c.caller === ctx.caller)) || null;
  const extOf = (d) => (d && typeof d === "object" ? d.ext || d.desk : d);
  C.callWhere = (c) => {
    if (c.status === "WAITING") return L("Waiting for a free desk");
    if (c.status === "RINGING") { const r = (c.ringing || []).map(extOf).filter(Boolean); return r.length ? L("Ringing {d}", { d: r.map(deskName).join(", ") }) : L("Ringing"); }
    return L("Talking to {d}", { d: deskName(c.answered_by) || L("a desk") }) + (c.held ? ", " + L("on hold") : "");
  };

  C.deskStatus = (e) => {
    const map = { IDLE: ["ok", "Ready"], BUSY: ["info", "On a call"], RINGING: ["warn", "Ringing"], OFFLINE: ["muted", "Offline"] };
    const m = off(e) ? ["muted", "Out of service"] : (!C.notLive() && map[e.status]) || ["warn", "Status not known"];
    return el("span", { class: "c-state" }, el("span", { class: "v-dot v-dot--" + m[0], "aria-hidden": "true" }), L(m[1]));
  };
  C.deskStatusText = (e) => (C.notLive() ? L("Status not known") : L({ IDLE: "Ready", BUSY: "On a call", RINGING: "Ringing", OFFLINE: "Offline" }[e.status] || "Status not known"));

  C.callerFlag = (num) => {
    const no = phoneNo(num);
    if (!no) return null;
    return ((S.status || {}).caller_flags || []).find((f) => f.number === no) || null;
  };

  C.flagDialog = (num) => {
    const no = phoneNo(num);
    if (!no) return;
    const cur = C.callerFlag(no);
    const tagSel = select([["VIP", L("VIP / Priority")], ["NUISANCE", L("Nuisance / Prank")], ["KNOWN", L("Known caller")]], cur ? cur.tag : "VIP");
    const noteIn = input({ value: cur ? cur.note : "", maxlength: "200", placeholder: L("Short note for operators") });
    Vani.dialog({
      title: L("Flag caller {n}", { n: no }),
      size: "sm",
      initialFocus: noteIn,
      body: el("div", { class: "v-stack" }, field("Tag", tagSel), field("Note", noteIn)),
      actions: [
        cur ? { label: L("Remove flag"), kind: "ghost", onClick: async () => {
          await Vani.del(`/api/caller-flags/${encodeURIComponent(no)}`);
          Vani.toast(L("Flag removed."), { kind: "ok" });
          refresh();
        } } : null,
        { label: L("Cancel"), kind: "ghost" },
        { label: L("Save flag"), kind: "primary", onClick: async () => {
          await Vani.post("/api/caller-flags", { number: no, tag: tagSel.value, note: noteIn.value.trim() });
          Vani.toast(L("Caller flagged as {t}.", { t: tagSel.value }), { kind: "ok" });
          refresh();
        } },
      ].filter(Boolean),
    });
  };

  C.renderLive = () => {
    const calls = C.liveCalls(), st = S.status || {};
    const callerFreq = new Map();
    (st.call_logs || []).forEach((l) => {
      const no = phoneNo(l.caller);
      if (no) callerFreq.set(no, (callerFreq.get(no) || 0) + 1);
    });
    Vani.setText($("live-count"), C.notLive() ? "" : String(calls.length));
    Vani.list($("live-list"), calls, {
      key: (c) => c.call_id,
      create: (c) => {
        const d = el("div", { class: "c-call", role: "button", tabindex: "0", onclick: () => C.home.open("call:" + c.call_id, true) });
        d.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); C.home.open("call:" + c.call_id, true); }
        });
        return d;
      },
      update: (b, c) => {
        if (C.home.selected() === "call:" + c.call_id) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
        b.classList.toggle("c-call--wait", c.status !== "ANSWERED");
        const freq = callerFreq.get(phoneNo(c.caller)) || 0;
        const flag = C.callerFlag(c.caller);
        fill(b, [c.caller, c.status, c.answered_by, c.ringing, c.dialed_number, c.since, c.simulated, c.held, c.stale, freq, flag && flag.tag, Vani.user && Vani.user.role], () => {
          const quickActs = [
            btn("Incident", () => C.newIncident({ caller: phoneNo(c.caller), service: c.dialed_number || "100", call_id: c.call_id }), { kind: "primary", f: "qi-" + c.call_id }),
          ];
          if (!C.realPbx() && c.status === "RINGING" && c.ringing && c.ringing[0]) {
            quickActs.unshift(btn("Answer", () => C.act(() => Vani.post(`/api/extensions/${encodeURIComponent(c.ringing[0])}/answer`, {})), { kind: "primary", f: "qa-" + c.call_id }));
          }
          if (c.status === "ANSWERED" && c.answered_by) {
            if (Vani.can("supervisor") && C.realPbx()) {
              quickActs.push(btn("Listen in", () => C.spy(c.answered_by), { f: "qs-" + c.call_id }));
            }
            quickActs.push(btn("End call", () => C.hangup(c.answered_by), { kind: "ghost", f: "qh-" + c.call_id }));
          }
          return [
            el("span", { class: "c-row__top" }, el("strong", { class: "v-mono" }, caller(c.caller)), c.since ? el("span", { class: "v-num", dataset: { at: String(c.since) } }, C.age(c.since)) : el("span", { class: "v-muted" }, L("time not known"))),
            el("span", { class: "c-row__meta" }, /^10[0-3]$/.test(c.dialed_number || "") ? Vani.badge.service(c.dialed_number) : c.dialed_number ? el("span", { class: "v-mono" }, c.dialed_number) : null,
              el("span", {}, C.callWhere(c)),
              flag ? el("span", { class: "v-badge " + (flag.tag === "VIP" ? "v-badge--ok" : flag.tag === "NUISANCE" ? "v-badge--warn" : "v-badge--info"), title: flag.note || "" }, flag.tag) : null,
              freq > 1 ? el("span", { class: "v-badge v-badge--warn" }, L("{n}x caller", { n: freq })) : null,
              c.stale ? el("span", { class: "v-badge v-badge--warn" }, L("May have ended")) : null, c.simulated ? C.simBadge() : null),
            el("div", { class: "c-call__acts" }, ...quickActs),
          ];
        });
      },
      empty: () => el("p", { class: "v-muted c-none" }, C.notLive() ? L("Live calls cannot be shown while the phone system is not answering.") : L("No calls right now.")),
    });
    const exts = (st.extensions || []).filter((e) => !off(e)), ready = exts.filter((e) => e.status === "IDLE").length;
    fill($("desk-summary"), [ready, exts.length, C.notLive()], () => C.notLive() ? el("span", { class: "c-warn" }, L("not live")) : el("span", { class: !ready && exts.length ? "c-warn" : "" }, L("{a} of {b} ready", { a: ready, b: exts.length })));
    Vani.list($("desk-list"), exts, {
      key: (e) => e.ext,
      create: () => el("div", { class: "c-desk" }),
      update: (d, e) => fill(d, [e.ext, e.name, e.status, C.notLive(), me().ext === e.ext], () => [
        el("span", { class: "c-desk__name" }, el("strong", { class: "v-mono" }, e.ext), " ", e.name, me().ext === e.ext ? " " + L("(you)") : ""), C.deskStatus(e)]),
      empty: () => el("p", { class: "v-muted c-none" }, L("No desk phones are set up.")),
    });
    drawShiftNotes(st.shift_notes || []);
    drawSpy();
  };

  function drawShiftNotes(notes) {
    const box = $("shift-list");
    if (!box) return;
    fill(box, notes, () => {
      if (!notes.length) return el("p", { class: "v-muted c-none" }, L("No active shift notes."));
      return notes.map((n) => {
        const cls = n.level === "URGENT" ? "v-badge--emergency" : n.level === "WARN" ? "v-badge--warn" : "v-badge--info";
        return el("div", { class: "c-desk", style: "align-items: flex-start; gap: 8px;" },
          el("div", { style: "flex: 1; min-width: 0;" },
            el("div", { class: "v-row", style: "gap: 6px; margin-bottom: 2px;" },
              el("span", { class: "v-badge " + cls }, L(n.level)),
              el("span", { class: "v-muted v-small" }, `${n.author} · ${C.age(n.created_at)}`)),
            el("div", { class: "v-small" }, n.message)),
          btn("Clear", () => C.act(() => Vani.del(`/api/shift-notes/${encodeURIComponent(n.id)}`), L("Shift note cleared.")), { kind: "ghost", f: "csn-" + n.id }));
      });
    });
  }

  const addShiftBtn = $("btn-add-shift");
  if (addShiftBtn) {
    addShiftBtn.addEventListener("click", () => {
      const lvl = select([["INFO", L("Info")], ["WARN", L("Warning")], ["URGENT", L("Urgent")]], "WARN");
      const msg = input({ maxlength: "500", placeholder: L("Road closure, trunk issue, VIP alert...") });
      Vani.dialog({
        title: L("Post shift handover note"),
        size: "sm",
        initialFocus: msg,
        body: el("div", { class: "v-stack" }, field("Level", lvl), field("Message", msg)),
        actions: [
          { label: L("Cancel"), kind: "ghost" },
          { label: L("Post note"), kind: "primary", onClick: async () => {
            Vani.fieldError(msg, msg.value.trim() ? "" : L("Enter a note."));
            if (!msg.value.trim()) return false;
            await Vani.post("/api/shift-notes", { level: lvl.value, message: msg.value.trim() });
            Vani.toast(L("Shift note posted."), { kind: "ok" });
            refresh();
          } },
        ],
      });
    });
  }

  /* A desk can hold several calls. The server then refuses with the list, and the operator picks. */
  function pickCall(calls) {
    const sel = select(calls.map((c) => [c.call_id, `${caller(c.with || c.caller)}`]), calls[0].call_id);
    return Vani.dialog({ title: L("Which call?"), body: el("div", { class: "v-stack" }, el("p", {}, L("This desk has more than one call.")), field("Call with", sel)), actions: [
      { label: L("Cancel"), kind: "ghost" }, { label: L("Use this call"), kind: "primary", value: "ok" }] }).closed.then((v) => (v === "ok" ? sel.value : null));
  }
  const SLOW = { timeout: 30000 };
  // Returns true (accepted), false (refused, message thrown or shown) or null (cancelled / not known). Never repeats by itself.
  async function control(path, body, given, picked) {
    try {
      const r = await Vani.post(path, given ? { ...body, call_id: given } : body, SLOW);
      if (r && (r.redirected === false || r.ok === false || r.started === false)) throw new Error(r.error || r.message || L("The phone system did not do it."));
      return true;
    } catch (e) {
      const d = e.data || {};
      if (e.status === 409 && !picked && Array.isArray(d.calls) && d.calls.length) {
        const id = await pickCall(d.calls);
        return id ? control(path, body, id, true) : null;
      }
      if (d.outcome === "unknown" || (e.status === 0 && !e.aborted)) {
        Vani.toast(L("It is not known whether this worked. Look at the live calls and ask the desk before you try again."), { kind: "error" });
        return null;
      }
      if (d.room && (d.merged || d.invited)) throw new Error(e.message + " " + L("Conference room {r}.", { r: d.room }));
      throw e;
    } finally { refresh(); }
  }

  C.escalate = async (ctx = {}, target, label, mode = "transfer") => {
    const call = C.liveCallFor(ctx) || ctx;
    const ext = call && call.answered_by;
    if (!ext) {
      Vani.toast(L("The call must be answered at a desk before escalating."), { kind: "warn" });
      return;
    }
    if (ext === target) {
      Vani.toast(L("That is the desk already on the call."), { kind: "warn" });
      return;
    }
    const ok = await control("/api/calls/" + mode, { ext, target }, call.call_id || null);
    if (ok) {
      Vani.toast(
        mode === "conference"
          ? L("Adding {t} ({n}) to the call.", { t: label || target, n: target })
          : L("Forwarding caller to {t} ({n}).", { t: label || target, n: target }),
        { kind: "ok" }
      );
    }
  };

  const inCall = () => ((S.status || {}).extensions || []).filter((e) => !off(e) && (e.status === "BUSY" || e.status === "RINGING" || e.status === "UNKNOWN"));
  C.transfer = (ctx = {}) => {
    const call = C.liveCallFor(ctx);
    let desks = inCall();
    if (!Vani.can("supervisor") && me().ext) desks = desks.filter((e) => e.ext === me().ext);
    const from = (call && call.answered_by) || (desks.some((e) => e.ext === me().ext) ? me().ext : "");
    if (!desks.length) { Vani.toast(Vani.can("supervisor") || !me().ext ? L("No desk is on a call, so there is nothing to transfer.") : L("Your desk {d} is not on a call. You can only transfer your own calls.", { d: me().ext }), { kind: "warn" }); return; }
    const desk = select([["", L("Choose the desk")], ...desks.map((e) => [e.ext, `${e.ext} ${e.name}`])], desks.some((e) => e.ext === from) ? from : "");
    const target = input({ inputmode: "tel", maxlength: "20" }), presets = S.status.forward_presets || [];
    const mode = select([["transfer", L("Hand the caller over")], ["conference", L("Add them to the call")]], "transfer");
    const body = el("div", { class: "v-stack" }, field("Desk that is on the call", desk), field("What to do", mode),
      presets.length ? el("div", { class: "c-chips", role: "group", "aria-label": L("Saved numbers") }, ...presets.map((p) => el("button", { type: "button", class: "v-btn v-btn--sm", onclick: () => { target.value = p.target_number; target.focus(); } }, `${p.label} ${p.target_number}`))) : null,
      field("Number or desk", target));
    Vani.dialog({ title: L("Transfer or add someone"), body, initialFocus: target, actions: [
      { label: L("Cancel"), kind: "ghost" },
      { label: L("Connect"), kind: "primary", onClick: async () => {
        const ext = desk.value, to = target.value.replace(/[\s-]/g, ""), good = /^\+?[0-9*#]{2,20}$/.test(to);
        Vani.fieldError(desk, ext ? "" : L("Choose the desk that is on the call."));
        Vani.fieldError(target, !good ? L("Enter a desk or phone number.") : to === ext ? L("That is the desk already on the call.") : "");
        if (!ext || !good || to === ext) return false;
        const ok = await control("/api/calls/" + mode.value, { ext, target: to }, call && call.answered_by === ext ? call.call_id : null);
        if (ok) Vani.toast(mode.value === "transfer" ? L("Transferring the caller. {t} is ringing.", { t: deskName(to) }) : L("Calling {t} to join. The call is ringing.", { t: deskName(to) }), { kind: "ok" });
      } }] });
  };

  /* Listening in: the mode stays on screen for as long as it is active. */
  const MODES = { listen: ["Listen only", "Nobody hears you."], whisper: ["Speak to the operator only", "The operator hears you. The caller does not."], barge: ["Join the call", "The operator and the caller both hear you."] };
  let spy = null;
  C.spy = (ext) => {
    if (!Vani.can("supervisor")) return;
    const exts = (S.status.extensions || []).filter((e) => e.ext !== ext && !off(e));
    const own = select([["", L("Choose a phone")], ...exts.map((e) => [e.ext, `${e.ext} ${e.name}`])], me().ext && me().ext !== ext ? me().ext : "");
    const mode = select(Object.entries(MODES).map(([k, v]) => [k, L(v[0])]), "listen");
    const hint = el("p", { class: "v-hint" }, L(MODES.listen[1]));
    mode.addEventListener("change", () => Vani.setText(hint, L(MODES[mode.value][1])));
    Vani.dialog({ title: L("Listen in on desk {d}", { d: deskName(ext) }), body: el("div", { class: "v-stack" }, field("Mode", mode), hint, field("Phone to ring", own), el("div", { class: "v-alert v-alert--info" }, el("span", {}, L("Your name, the desk, the mode and the time are recorded in the audit log.")))), actions: [
      { label: L("Cancel"), kind: "ghost" },
      { label: L("Ring the phone"), kind: "primary", onClick: async () => {
        Vani.fieldError(own, own.value ? "" : L("Choose the phone to ring."));
        if (!own.value) return false;
        if (await control("/api/calls/spy", { supervisor_ext: own.value, target_ext: ext, mode: mode.value })) {
          spy = { ext, own: own.value, mode: mode.value, at: Date.now(), up: false };
          drawSpy(); say(L("Ringing {d}. Answer it to begin.", { d: deskName(own.value) }));
        }
      } }] });
  };
  function drawSpy() {
    if (spy) {
      const st = ((S.status.extensions || []).find((e) => e.ext === spy.own) || {}).status;
      if (st === "BUSY") spy.up = true;
      if ((spy.up && st === "IDLE") || (!spy.up && st === "IDLE" && Date.now() - spy.at > 45000)) spy = null;
    }
    fill($("spy-bar"), spy && [spy.ext, spy.own, spy.mode, spy.up], () => spy ? el("div", { class: "v-alert v-alert--warn" },
      el("span", {}, el("strong", {}, L(MODES[spy.mode][0]) + ". "), (spy.up ? L("Active on desk {d}.", { d: deskName(spy.ext) }) : L("Answer phone {p} to begin on desk {d}.", { p: spy.own, d: deskName(spy.ext) })) + " " + L(MODES[spy.mode][1]) + " " + L("Hang up your phone to stop.")),
      btn("Hide", () => { spy = null; drawSpy(); }, { kind: "ghost" })) : null);
  }

  C.hangup = async (ext, callId) => {
    if (!(await Vani.confirm({ title: L("End the call at desk {d}?", { d: deskName(ext) }), message: L("The caller is cut off at once."), confirmLabel: L("End call"), danger: true }))) return;
    if (await control(`/api/extensions/${encodeURIComponent(ext)}/hangup`, {}, callId)) Vani.toast(L("Call ended."), { kind: "ok" });
  };
})();
