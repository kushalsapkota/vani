"use strict";
/* Desks, Hunt groups, Call log, Recordings, and Reports views. */
(function () {
  const { S, L, el, $, fill, btn, act, syncResult, caller, deskName, Player, dial, field, input, select, empty, emptyRow, views } = C;

  /* ---------- Desks ---------- */
  function renderDesks() {
    const st = S.status || {};
    const exts = st.extensions || [];
    const body = $("desks-body");
    fill(body, [exts, C.notLive(), Vani.user && Vani.user.role], () => {
      if (!exts.length) return emptyRow(5, "No desk phones are set up.");
      return exts.map((e) => {
        const actions = [];
        if (!C.realPbx() && e.status === "RINGING") {
          actions.push(btn("Answer", () => act(() => Vani.post(`/api/extensions/${encodeURIComponent(e.ext)}/answer`, {})), { kind: "primary", f: "ans" + e.ext }));
        }
        if (e.status === "BUSY" || e.status === "RINGING") {
          actions.push(btn("End call", () => C.hangup(e.ext), { f: "hu" + e.ext }));
        }
        if (Vani.can("supervisor") && C.realPbx() && (e.status === "BUSY" || e.status === "RINGING")) {
          actions.push(btn("Listen in", () => C.spy(e.ext), { f: "spy" + e.ext }));
        }
        if (Vani.can("admin")) {
          actions.push(btn("Provision", () => openProvisionDialog(e.ext), { f: "prov" + e.ext }));
          actions.push(btn("Delete", async () => {
            if (!(await Vani.confirm({ title: L("Remove desk {d}?", { d: `${e.ext} ${e.name}` }), message: L("The phone will no longer be able to register or receive calls."), confirmLabel: L("Remove"), danger: true }))) return;
            await act(async () => {
              const r = await Vani.del(`/api/extensions/${encodeURIComponent(e.ext)}`);
              syncResult(r, L("Desk {e} removed.", { e: e.ext }));
            });
          }, { kind: "ghost", f: "del" + e.ext }));
        }
        return el("tr", {},
          el("td", { class: "v-mono" }, el("strong", {}, e.ext)),
          el("td", {}, e.name || "–"),
          el("td", { class: "v-muted" }, e.device_type || "IP Phone (SIP)"),
          el("td", {}, C.deskStatus(e)),
          el("td", {}, el("div", { class: "v-row" }, ...actions)));
      });
    });
  }

  async function openProvisionDialog(ext) {
    try {
      const p = await Vani.get(`/api/extensions/${encodeURIComponent(ext)}/provisioning`);
      const macIn = input({ placeholder: "00CCFC4B1405", maxlength: "17" });
      const pwdSpan = el("dd", { class: "v-mono" }, p.sip_password || "–");
      Vani.dialog({
        title: L("Provision desk {e} ({n})", { e: p.ext, n: p.name }),
        size: "sm",
        body: el("div", { class: "v-stack" },
          el("dl", { class: "v-kv" },
            el("dt", {}, L("SIP Server")), el("dd", { class: "v-mono" }, `${p.server}:${p.sip_port}`),
            el("dt", {}, L("WebSocket (WSS)")), el("dd", { class: "v-mono" }, `${p.server}:${p.ws_port}`),
            el("dt", {}, L("Username")), el("dd", { class: "v-mono" }, p.ext),
            el("dt", {}, L("Password")), pwdSpan),
          el("div", { class: "v-row" },
            btn("Copy password", async () => {
              if (await Vani.copy(pwdSpan.textContent)) Vani.toast(L("Password copied."), { kind: "ok" });
            }, { kind: "primary" }),
            btn("Rotate password", async () => {
              const r = await Vani.post(`/api/extensions/${encodeURIComponent(ext)}/password`, {});
              pwdSpan.textContent = r.sip_password || "";
              syncResult(r, L("New SIP password generated and applied."));
            })),
          el("div", { class: "c-sec" },
            el("h3", {}, L("Cisco IP Phone XML")),
            field("Phone MAC address", macIn, "12 hex characters for SEP<MAC>.cnf.xml"),
            btn("Download Cisco XML", () => {
              const mac = macIn.value.replace(/[^0-9A-Fa-f]/g, "").toUpperCase();
              const url = `/api/extensions/${encodeURIComponent(ext)}/provisioning` + Vani.qs({ format: "cisco", mac: mac || "000000000000", server: p.server });
              location.assign(url);
            }))),
        actions: [{ label: L("Close"), kind: "ghost" }],
      });
    } catch (e) { Vani.fail(e); }
  }

  $("form-desk").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const extEl = $("nd-ext"), nameEl = $("nd-name"), typeEl = $("nd-type");
    const ext = extEl.value.trim(), name = nameEl.value.trim();
    Vani.fieldError(extEl, /^\d{1,6}$/.test(ext) ? "" : L("Enter a 1 to 6 digit extension."));
    Vani.fieldError(nameEl, name ? "" : L("Enter a desk name."));
    if (!/^\d{1,6}$/.test(ext) || !name) return;

    const submitBtn = ev.target.querySelector("button");
    await Vani.busy(submitBtn, async () => {
      try {
        const res = await Vani.post("/api/extensions", { ext, name, device_type: typeEl.value });
        extEl.value = "";
        nameEl.value = "";
        syncResult(res, L("Desk {e} added.", { e: ext }));
        C.refresh();
        const pwd = res && res.sip_password;
        if (pwd) {
          const host = location.hostname || "localhost";
          const port = (S.status && S.status.sip_port) || 5060;
          Vani.dialog({
            title: L("SIP phone credentials for {e}", { e: ext }),
            size: "sm",
            body: el("div", { class: "v-stack" },
              el("p", {}, L("Save this password now. It is shown only once.")),
              el("dl", { class: "v-kv" },
                el("dt", {}, L("SIP Server")), el("dd", { class: "v-mono" }, `${host}:${port}`),
                el("dt", {}, L("Username")), el("dd", { class: "v-mono" }, ext),
                el("dt", {}, L("Password")), el("dd", { class: "v-mono" }, pwd)),
              el("div", { class: "v-row" }, btn("Copy password", async () => {
                if (await Vani.copy(pwd)) Vani.toast(L("Password copied."), { kind: "ok" });
              }, { kind: "primary" }))),
            actions: [{ label: L("Done"), kind: "ghost" }],
          });
        }
      } catch (e) {
        Vani.fail(e);
      }
    });
  });

  views.desks = { render: renderDesks };

  /* ---------- Hunt groups ---------- */
  let huntDraft = null;
  let huntSelected = null;

  function renderHunt() {
    const groups = (S.status && S.status.hunt_groups) || [];
    const exts = (S.status && S.status.extensions) || [];
    const sel = $("hunt-select");

    if (!groups.length) {
      sel.replaceChildren(el("option", { value: "" }, L("No lines")));
      $("hunt-editor").replaceChildren(empty("No hunt groups configured."));
      return;
    }
    if (!huntSelected || !groups.some((g) => g.number === huntSelected)) {
      huntSelected = groups[0].number;
      huntDraft = null;
    }
    const sig = groups.map((g) => g.number + ":" + g.name).join("|");
    if (sel._sig !== sig) {
      sel._sig = sig;
      sel.replaceChildren(...groups.map((g) => el("option", { value: g.number }, `${g.number} — ${g.name}`)));
    }
    sel.value = huntSelected;

    const grp = groups.find((g) => g.number === huntSelected);
    const grpOrder = (grp.members || grp.ring_order || []).map((m) => (typeof m === "string" ? m : m.ext));
    if (!huntDraft || huntDraft.number !== grp.number) {
      huntDraft = { number: grp.number, name: grp.name, ring_timeout: grp.ring_timeout || 10, order: [...grpOrder] };
    }

    const canEdit = Vani.can("admin");
    const extMap = new Map(exts.map((e) => [e.ext, e]));
    const avail = exts.filter((e) => !huntDraft.order.includes(e.ext));

    const flowNodes = [
      el("span", { class: "c-flow__node c-flow__node--in" }, el("strong", {}, L("Incoming call")), el("small", { class: "v-mono" }, grp.number === "100" ? L("100 & any other") : grp.number)),
      ...huntDraft.order.flatMap((ext, idx) => {
        const info = extMap.get(ext);
        const st = info ? info.status : "OFFLINE";
        const skip = st === "BUSY" || st === "OFFLINE";
        return [
          el("span", { class: "c-flow__arrow", "aria-hidden": "true" }, "->"),
          el("span", { class: "c-flow__node" + (skip ? " c-flow__node--skip" : " c-flow__node--ready") },
            el("strong", { class: "v-mono" }, `${idx + 1}. ${ext}`),
            el("span", { class: "v-small" }, info ? info.name : L("Unknown")),
            el("small", { class: "v-mono" }, skip ? L("Skipped ({s})", { s: st === "BUSY" ? "busy" : "offline" }) : L("Rings {s}s", { s: huntDraft.ring_timeout }))),
        ];
      }),
    ];

    const rows = huntDraft.order.map((ext, idx) => {
      const info = extMap.get(ext);
      return el("tr", {},
        el("td", { class: "v-mono" }, String(idx + 1)),
        el("td", { class: "v-mono" }, el("strong", {}, ext)),
        el("td", {}, info ? info.name : L("Unknown desk")),
        el("td", {}, info ? C.deskStatus(info) : el("span", { class: "v-muted" }, "–")),
        canEdit ? el("td", {}, el("div", { class: "v-row" },
          btn("Up", () => {
            if (idx === 0) return;
            [huntDraft.order[idx - 1], huntDraft.order[idx]] = [huntDraft.order[idx], huntDraft.order[idx - 1]];
            renderHunt();
          }, { disabled: idx === 0, f: "up" + ext }),
          btn("Down", () => {
            if (idx >= huntDraft.order.length - 1) return;
            [huntDraft.order[idx], huntDraft.order[idx + 1]] = [huntDraft.order[idx + 1], huntDraft.order[idx]];
            renderHunt();
          }, { disabled: idx >= huntDraft.order.length - 1, f: "dn" + ext }),
          btn("Remove", () => {
            huntDraft.order.splice(idx, 1);
            renderHunt();
          }, { kind: "ghost", f: "rm" + ext }))) : el("td", {}, ""));
    });

    const addSel = select([["", L("Add a desk to this line...")], ...avail.map((e) => [e.ext, `${e.ext} ${e.name}`])], "");
    const ringIn = input({ type: "number", min: "2", max: "60", value: String(huntDraft.ring_timeout), style: "width: 78px;" });
    ringIn.addEventListener("input", () => {
      huntDraft.ring_timeout = Math.max(2, Math.min(60, Number(ringIn.value) || 10));
      renderHunt();
    });
    const dirty = JSON.stringify(huntDraft.order) !== JSON.stringify(grpOrder) || Number(huntDraft.ring_timeout) !== Number(grp.ring_timeout || 10);

    const card = el("div", { class: "v-card" },
      el("div", { class: "v-card__head" },
        el("h2", { class: "v-card__title" }, `${grp.number} — ${grp.name}`),
        canEdit ? el("label", { class: "v-row v-small" }, L("Ring (sec)"), ringIn) : null,
        btn("Test ring", async () => {
          const r = await Vani.post("/api/simulate/call", { caller: "9841000100", dialed_number: grp.number, auto_answer: true });
          Vani.toast(r.answered_by ? L("Test call answered by {d}.", { d: deskName(r.answered_by) }) : L("Test call status: {s}", { s: r.status || "done" }), { kind: "ok" });
          C.refresh();
        }, { f: "test-hunt" }),
        canEdit ? btn("Save order", async () => {
          const res = await Vani.put(`/api/hunt-groups/${encodeURIComponent(grp.number)}`, {
            name: grp.name,
            ring_timeout: Number(ringIn.value) || 10,
            members: huntDraft.order,
          });
          huntDraft = null;
          syncResult(res, L("Hunt group {n} saved.", { n: grp.number }));
          C.refresh();
        }, { kind: "primary", disabled: !dirty, f: "save-hunt" }) : null),
      el("div", { class: "v-card__body v-stack" },
        el("div", { class: "c-flow", "aria-label": L("Call flow") }, ...flowNodes),
        el("div", { class: "v-table-wrap" },
          el("table", { class: "v-table" },
            el("thead", {}, el("tr", {}, el("th", {}, "#"), el("th", {}, L("Extension")), el("th", {}, L("Name")), el("th", {}, L("Status")), el("th", {}, canEdit ? L("Order") : ""))),
            el("tbody", {}, ...(rows.length ? rows : [emptyRow(5, "No desks in this hunt group yet.")])))),
        canEdit && avail.length ? el("div", { class: "c-formrow" },
          el("div", { class: "v-field c-grow" }, addSel),
          btn("Add to line", () => {
            if (!addSel.value) return;
            huntDraft.order.push(addSel.value);
            renderHunt();
          }, { f: "add-to-hunt" })) : null));

    $("hunt-editor").replaceChildren(card);
  }

  $("hunt-select").addEventListener("change", (e) => {
    huntSelected = e.target.value;
    huntDraft = null;
    renderHunt();
  });

  $("btn-new-hunt").addEventListener("click", () => {
    const num = input({ inputmode: "numeric", placeholder: "104", maxlength: "10" });
    const name = input({ placeholder: "Women & Children Cell", maxlength: "80" });
    Vani.dialog({
      title: L("Add a hunt group line"),
      size: "sm",
      body: el("div", { class: "v-stack" }, field("Number", num), field("Name", name)),
      initialFocus: num,
      actions: [
        { label: L("Cancel"), kind: "ghost" },
        { label: L("Add line"), kind: "primary", onClick: async () => {
          const n = num.value.trim(), nm = name.value.trim();
          Vani.fieldError(num, /^\d{2,10}$/.test(n) ? "" : L("Enter a 2 to 10 digit number."));
          Vani.fieldError(name, nm ? "" : L("Enter a line name."));
          if (!/^\d{2,10}$/.test(n) || !nm) return false;
          const res = await Vani.post("/api/hunt-groups", { number: n, name: nm, ring_order: [] });
          huntSelected = n;
          huntDraft = null;
          syncResult(res, L("Line {n} created.", { n }));
          C.refresh();
        } },
      ],
    });
  });

  views.hunt = { render: renderHunt };

  /* ---------- Call log ---------- */
  function fmtTalkDuration(sec) {
    if (sec == null || sec === "" || !Number.isFinite(Number(sec))) return "–";
    const total = Math.max(0, Math.round(Number(sec)));
    if (total === 0) return "0s";
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h) return `${h}h ${m}m ${s}s`;
    if (m) return `${m}m ${s}s`;
    return `${s}s`;
  }

  function renderLogSummary(summary) {
    const box = $("logs-summary");
    if (!box) return;
    if (!summary) {
      box.replaceChildren();
      return;
    }
    const stats = [
      ["Total calls", summary.total ?? 0],
      ["Calls received", summary.answered ?? 0],
      ["Missed calls", summary.missed ?? 0],
      ["Answer rate", summary.answer_rate != null ? `${summary.answer_rate}%` : "–"],
      ["Total talk time", fmtTalkDuration(summary.total_duration_sec ?? 0)],
      ["Avg talk time", summary.avg_duration_sec != null ? fmtTalkDuration(summary.avg_duration_sec) : "–"],
    ];
    box.replaceChildren(...stats.map(([lbl, val]) =>
      el("div", { class: "v-card v-card__body v-stat" },
        el("div", { class: "v-stat__label" }, L(lbl)),
        el("div", { class: "v-stat__value v-mono" }, String(val)))));
  }

  function syncFilterOptions() {
    const st = S.status || {};
    const groups = st.hunt_groups || [];
    const exts = st.extensions || [];
    for (const id of ["lg-line", "rec-line"]) {
      const s = $(id);
      if (!s) continue;
      const sig = groups.map((g) => g.number + ":" + g.name).join("|");
      if (s._sig === sig) continue;
      s._sig = sig;
      const cur = s.value;
      s.replaceChildren(
        el("option", { value: "" }, L("All lines")),
        ...groups.map((g) => el("option", { value: g.number }, `${g.number} — ${g.name}`))
      );
      s.value = cur;
    }
    for (const id of ["lg-desk", "rec-desk"]) {
      const s = $(id);
      if (!s) continue;
      const sig = exts.map((e) => e.ext + ":" + e.name).join("|");
      if (s._sig === sig) continue;
      s._sig = sig;
      const cur = s.value;
      s.replaceChildren(
        el("option", { value: "" }, L("All desks")),
        ...exts.map((e) => el("option", { value: e.ext }, `${e.ext} ${e.name}`))
      );
      s.value = cur;
    }
  }

  let logLimit = 50;
  async function loadLogs() {
    syncFilterOptions();
    const f = $("form-logs");
    const q = f.q.value.trim(), status = f.status.value, line = f.line.value, desk = f.desk.value, from = f.from.value, to = f.to.value;
    const filterQs = Vani.qs({ q: q || null, status: status || null, line: line || null, desk: desk || null, from: from || null, to: to || null });
    const qs = Vani.qs({ q: q || null, status: status || null, line: line || null, desk: desk || null, from: from || null, to: to || null, limit: logLimit });
    $("logs-csv").href = "/api/logs.csv" + filterQs;
    const zipLink = $("logs-zip");
    if (zipLink) zipLink.href = "/api/logs/recordings.zip" + filterQs;
    const body = $("logs-body");
    try {
      const res = await Vani.get("/api/logs" + qs);
      renderLogSummary(res && res.summary);
      const rows = (res && res.logs) || [];
      if (!rows.length) {
        body.replaceChildren(emptyRow(8, "No calls match this search."));
        $("logs-more").replaceChildren();
        return;
      }
      body.replaceChildren(...rows.map((r) => {
        const len = r.duration_sec != null ? Vani.time.duration(r.duration_sec) : "–";
        const tried = Array.isArray(r.desks_tried) ? r.desks_tried.join(" -> ") : (r.desks_tried || "–");
        const actions = [];
        if (r.recording_url) {
          actions.push(btn("Play", () => Player.play(r.recording_url, `${caller(r.caller)} — ${Vani.time.datetime(r.started_at)}`), { f: "pl" + r.id }));
        }
        if (C.phoneNo(r.caller)) {
          actions.push(btn("Call", () => dial(r.caller), { f: "dl" + r.id }));
          actions.push(btn("Flag", () => C.flagDialog(r.caller), { kind: "ghost", f: "fl" + r.id }));
        }
        actions.push(btn("Incident", () => C.newIncident({ caller: C.phoneNo(r.caller), service: r.dialed_number || "100", call_id: r.call_id }), { kind: "ghost", f: "inc" + r.id }));

        const flag = C.callerFlag(r.caller);
        return el("tr", {},
          el("td", { class: "v-mono v-small" }, Vani.time.datetime(r.started_at)),
          el("td", { class: "v-mono" }, caller(r.caller), flag ? " " : null, flag ? el("span", { class: "v-badge " + (flag.tag === "VIP" ? "v-badge--ok" : flag.tag === "NUISANCE" ? "v-badge--warn" : "v-badge--info") }, flag.tag) : null),
          el("td", {}, /^10[0-3]$/.test(r.dialed_number || "") ? Vani.badge.service(r.dialed_number) : el("span", { class: "v-mono" }, r.dialed_number || "–")),
          el("td", {}, r.status === "ANSWERED" ? el("span", { class: "v-badge v-badge--ok" }, L("Answered")) : el("span", { class: "v-badge v-badge--warn" }, L(r.status || "Missed")), r.simulated ? C.simBadge() : null),
          el("td", {}, r.answered_by ? deskName(r.answered_by) : "–"),
          el("td", { class: "v-num v-mono" }, len),
          el("td", { class: "v-mono v-small" }, tried),
          el("td", {}, el("div", { class: "v-row" }, ...actions)));
      }));
      $("logs-more").replaceChildren(rows.length >= logLimit ? btn("Load more", () => { logLimit += 50; return loadLogs(); }, { f: "logs-more" }) : "");
    } catch (e) {
      body.replaceChildren(emptyRow(8, e.message || "Could not load call log."));
    }
  }

  $("form-logs").addEventListener("submit", (ev) => { ev.preventDefault(); logLimit = 50; loadLogs(); });
  $("form-logs").addEventListener("reset", () => { logLimit = 50; setTimeout(loadLogs, 0); });
  views.logs = { onOpen: loadLogs };

  /* ---------- Recordings ---------- */
  let recPath = "";
  async function openTranscript(f) {
    try {
      const res = await Vani.post("/api/recordings/transcribe", { path: f.path || f.name });
      Vani.dialog({
        title: L("Transcript") + " — " + f.name,
        size: "md",
        body: el("div", { class: "v-stack" },
          el("dl", { class: "v-kv" },
            el("dt", {}, L("Urgency")), el("dd", {}, String(res.urgency_level || "–")),
            el("dt", {}, L("Category")), el("dd", {}, String(res.category || "–")),
            el("dt", {}, L("Summary")), el("dd", {}, String(res.summary || "–")),
            el("dt", {}, L("Transcript (NE)")), el("dd", {}, String(res.transcript_ne || "–")),
            res.transcript_en ? el("dt", {}, L("Transcript (EN)")) : null,
            res.transcript_en ? el("dd", {}, String(res.transcript_en)) : null)),
        actions: [{ label: L("Close"), kind: "ghost" }],
      });
    } catch (e) { Vani.fail(e); }
  }

  async function loadRecordings() {
    syncFilterOptions();
    const mode = $("rec-mode").value;
    const desk = $("rec-desk") ? $("rec-desk").value : "";
    const line = $("rec-line") ? $("rec-line").value : "";
    const q = $("rec-search").value.trim();
    const recQs = Vani.qs({ mode, path: recPath || null, q: q || null, desk: desk || null, line: line || null });
    if ($("rec-zip")) $("rec-zip").href = "/api/recordings/zip" + recQs;
    const crumbs = $("rec-crumbs"), foldersBox = $("rec-folders"), filesBox = $("rec-files");
    try {
      const res = await Vani.get("/api/recordings/browse" + recQs);
      const parts = recPath ? recPath.split("/").filter(Boolean) : [];
      crumbs.replaceChildren(
        btn("All recordings", () => { recPath = ""; return loadRecordings(); }, { kind: parts.length ? "ghost" : "primary", f: "cr-root" }),
        ...parts.map((p, i) => {
          const target = parts.slice(0, i + 1).join("/");
          return btn(p, () => { recPath = target; return loadRecordings(); }, { kind: i === parts.length - 1 ? "primary" : "ghost", f: "cr-" + i });
        })
      );

      const folders = (res && res.folders) || [];
      foldersBox.replaceChildren(...folders.map((f) => {
        const cnt = f.item_count ?? f.count;
        return el("button", {
          type: "button", class: "c-folder v-btn", onclick: () => { recPath = f.path; loadRecordings(); },
        }, el("strong", {}, f.name), cnt != null ? el("span", { class: "v-badge v-badge--muted" }, String(cnt)) : null);
      }));

      const files = (res && res.files) || [];
      if (!files.length && !folders.length) {
        filesBox.replaceChildren(empty("No recordings in this folder."));
        return;
      }
      if (!files.length) {
        filesBox.replaceChildren();
        return;
      }
      filesBox.replaceChildren(el("div", { class: "v-table-wrap" },
        el("table", { class: "v-table v-table--rows" },
          el("thead", {}, el("tr", {},
            el("th", {}, L("File")),
            el("th", {}, L("Desk")),
            el("th", { class: "v-num" }, L("Duration")),
            el("th", {}, L("Time")),
            el("th", { class: "v-num" }, L("Size")),
            el("th", {}, L("Actions")))),
          el("tbody", {}, ...files.map((f) => {
            const url = f.url || ("/api/recordings/file?path=" + encodeURIComponent(f.path || f.name));
            const desk = f.answered_by ? deskName(f.answered_by) : (f.desk_name || "–");
            const dur = f.duration_sec != null && f.duration_sec > 0 ? fmtTalkDuration(f.duration_sec) : "–";
            const sz = f.size_bytes ?? f.size;
            const acts = [
              btn("Play", () => Player.play(url, f.name), { kind: "primary", f: "pl-" + f.name }),
              btn("Transcript", () => openTranscript(f), { f: "tr-" + f.name }),
              el("a", { class: "v-btn v-btn--sm", href: url, download: f.name }, L("Download")),
            ];
            if (Vani.can("admin")) {
              acts.push(btn("Delete", async () => {
                if (!(await Vani.confirm({ title: L("Delete recording?"), message: f.name, confirmLabel: L("Delete"), danger: true }))) return;
                await Vani.del("/api/recordings/file" + Vani.qs({ path: f.path || f.name }));
                Vani.toast(L("Recording deleted."), { kind: "ok" });
                loadRecordings();
              }, { kind: "ghost", f: "del-" + f.name }));
            }
            return el("tr", {},
              el("td", { class: "v-mono v-small" }, f.name),
              el("td", {}, desk),
              el("td", { class: "v-num v-mono v-small" }, dur),
              el("td", { class: "v-mono v-small" }, f.mtime ? Vani.time.datetime(f.mtime) : "–"),
              el("td", { class: "v-num v-mono v-small" }, sz != null ? `${Math.max(1, Math.round(sz / 1024))} KB` : "–"),
              el("td", {}, el("div", { class: "v-row" }, ...acts)));
          })))));
    } catch (e) {
      filesBox.replaceChildren(empty(e.message || "Could not load recordings."));
    }
  }

  $("rec-mode").addEventListener("change", () => { recPath = ""; loadRecordings(); });
  if ($("rec-desk")) $("rec-desk").addEventListener("change", () => loadRecordings());
  if ($("rec-line")) $("rec-line").addEventListener("change", () => loadRecordings());
  $("rec-search").addEventListener("input", () => loadRecordings());
  $("btn-rec-refresh").addEventListener("click", loadRecordings);
  $("btn-rec-organize").addEventListener("click", async () => {
    await Vani.busy($("btn-rec-organize"), async () => {
      const r = await Vani.post("/api/recordings/organize", {});
      Vani.toast(L("Moved {n} recordings into folders.", { n: (r && r.moved) || 0 }), { kind: "ok" });
      loadRecordings();
    });
  });
  views.recordings = { onOpen: loadRecordings };

  /* ---------- Reports & Analytics ---------- */
  const SVG_NS = "http://www.w3.org/2000/svg";
  let rpGranularity = "daily";
  let rpLiveNet = true;
  let rpNetTimer = 0;
  let rpLastReport = null;
  let rpLastSystem = null;

  function svg(tag, attrs = {}, ...kids) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v != null && v !== false) n.setAttribute(k, String(v));
    }
    for (const k of kids) {
      if (k == null || k === false) continue;
      n.appendChild(typeof k === "string" ? document.createTextNode(k) : k);
    }
    return n;
  }

  function fmtBytes(b) {
    const v = Number(b) || 0;
    if (v < 1024) return `${v} B`;
    if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
    if (v < 1024 * 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
    return `${(v / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function fmtRate(bps) {
    return `${fmtBytes(Math.round(Number(bps) || 0))}/s`;
  }

  function isoDate(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function isoWeekKey(dateStr) {
    const d = new Date(dateStr + "T00:00:00Z");
    const dayNum = d.getUTCDay() || 7;
    d.setUTCDate(d.getUTCDate() + 4 - dayNum);
    const yearStart = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
    const wk = Math.ceil((((d - yearStart) / 86400000) + 1) / 7);
    return `${d.getUTCFullYear()}-W${String(wk).padStart(2, "0")}`;
  }

  function bucketCalls(report, gran) {
    if (gran === "hourly") {
      return (report.hourly || []).map((h) => ({
        key: String(h.hour).padStart(2, "0") + ":00",
        short: String(h.hour).padStart(2, "0"),
        total: Number(h.count) || 0,
        answered: Number(h.answered) || 0,
        missed: Number(h.missed) || 0,
      }));
    }
    const daily = report.daily || [];
    if (gran === "daily") {
      return daily.map((d) => ({
        key: d.date,
        short: d.date.slice(5),
        total: Number(d.count) || 0,
        answered: Number(d.answered) || 0,
        missed: Number(d.missed) || 0,
      }));
    }
    const map = new Map();
    for (const d of daily) {
      const k = gran === "weekly" ? isoWeekKey(d.date) : d.date.slice(0, 7);
      const cur = map.get(k) || { key: k, short: gran === "weekly" ? k.slice(5) : k, total: 0, answered: 0, missed: 0 };
      cur.total += Number(d.count) || 0;
      cur.answered += Number(d.answered) || 0;
      cur.missed += Number(d.missed) || 0;
      map.set(k, cur);
    }
    return Array.from(map.values());
  }

  function buildCallVolumeCard(report) {
    const rows = bucketCalls(report, rpGranularity);
    const readout = el("div", { class: "c-chart-readout v-mono v-small" }, L("Hover a bar for details"));

    const seg = el("div", { class: "c-seg", role: "group", "aria-label": L("Granularity") },
      ...[
        ["hourly", "Hourly"],
        ["daily", "Daily"],
        ["weekly", "Weekly"],
        ["monthly", "Monthly"],
      ].map(([id, lbl]) => {
        const b = el("button", {
          type: "button",
          class: "c-seg__btn",
          "aria-pressed": String(rpGranularity === id),
        }, L(lbl));
        b.addEventListener("click", () => {
          rpGranularity = id;
          if (rpLastReport) renderReportsContent(rpLastReport, rpLastSystem);
        });
        return b;
      }));

    let bodyNode;
    const hasData = rows.some((r) => r.total > 0 || r.answered > 0 || r.missed > 0);
    if (!rows.length || !hasData) {
      bodyNode = empty("No calls recorded in this time frame.");
    } else {
      const W = 760, H = 230;
      const padL = 42, padR = 14, padT = 16, padB = 30;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;
      const maxVal = Math.max(1, ...rows.map((r) => Math.max(r.total, r.answered + r.missed)));
      const yTicks = [0, 0.25, 0.5, 0.75, 1];
      const stepX = plotW / rows.length;
      const barW = Math.max(4, Math.min(28, stepX * 0.62));

      const gridNodes = yTicks.map((t) => {
        const y = padT + plotH * (1 - t);
        const val = Math.round(maxVal * t);
        return svg("g", {},
          svg("line", { x1: padL, y1: y, x2: W - padR, y2: y, class: "c-chart-grid" }),
          svg("text", { x: padL - 6, y: y + 4, "text-anchor": "end", class: "c-chart-axis" }, String(val)));
      });

      const linePts = [];
      const barGroups = [];
      const labelStep = Math.max(1, Math.ceil(rows.length / 12));

      rows.forEach((r, idx) => {
        const cx = padL + stepX * (idx + 0.5);
        const ansH = (r.answered / maxVal) * plotH;
        const misH = (r.missed / maxVal) * plotH;
        const totY = padT + plotH - (r.total / maxVal) * plotH;
        linePts.push(`${cx.toFixed(1)},${totY.toFixed(1)}`);

        const g = svg("g", { class: "c-chart-col", tabindex: "0", role: "img", "aria-label": `${r.key}: ${r.total} total, ${r.answered} received, ${r.missed} missed` });
        const hit = svg("rect", { x: padL + stepX * idx, y: padT, width: stepX, height: plotH, class: "c-chart-hit" });
        const ansRect = ansH > 0 ? svg("rect", {
          x: cx - barW / 2, y: padT + plotH - ansH, width: barW, height: ansH, rx: 2, class: "c-bar--ok",
        }) : null;
        const misRect = misH > 0 ? svg("rect", {
          x: cx - barW / 2, y: padT + plotH - ansH - misH, width: barW, height: misH, rx: 2, class: "c-bar--missed",
        }) : null;
        const dot = svg("circle", { cx, cy: totY, r: rows.length > 40 ? 2 : 3.2, class: "c-line-dot" });

        const showReadout = () => {
          const decided = r.answered + r.missed;
          const rate = decided ? `${Math.round((100 * r.answered) / decided)}%` : "–";
          readout.textContent = `${r.key} · ${L("Total")}: ${r.total} · ${L("Received")}: ${r.answered} · ${L("Missed")}: ${r.missed} (${rate})`;
        };
        g.addEventListener("mouseenter", showReadout);
        g.addEventListener("focus", showReadout);

        g.appendChild(hit);
        if (ansRect) g.appendChild(ansRect);
        if (misRect) g.appendChild(misRect);
        g.appendChild(dot);
        if (idx % labelStep === 0 || idx === rows.length - 1) {
          g.appendChild(svg("text", { x: cx, y: H - 8, "text-anchor": "middle", class: "c-chart-axis" }, r.short));
        }
        barGroups.push(g);
      });

      const line = svg("polyline", { fill: "none", points: linePts.join(" "), class: "c-line-total" });
      bodyNode = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "c-chart-svg", role: "img", "aria-label": L("Calls by time frame") },
        ...gridNodes, line, ...barGroups);
    }

    return el("section", { class: "v-card" },
      el("div", { class: "v-card__head c-chart-head" },
        el("h3", { class: "v-card__title" }, L("Calls by time frame")),
        el("div", { class: "c-chart-legend v-small" },
          el("span", { class: "c-leg" }, el("i", { class: "c-leg__sw c-leg__sw--ok" }), L("Received")),
          el("span", { class: "c-leg" }, el("i", { class: "c-leg__sw c-leg__sw--missed" }), L("Missed")),
          el("span", { class: "c-leg" }, el("i", { class: "c-leg__sw c-leg__sw--total" }), L("Total"))),
        seg),
      el("div", { class: "v-card__body v-stack" },
        readout,
        el("div", { class: "c-chart-wrap" }, bodyNode)));
  }

  function buildNetworkCard(net) {
    const toggleBtn = btn(rpLiveNet ? "Pause" : "Resume", () => {
      rpLiveNet = !rpLiveNet;
      if (rpLiveNet) startNetPolling();
      else stopNetPolling();
      if (rpLastReport) renderReportsContent(rpLastReport, rpLastSystem);
    }, { kind: "ghost", f: "net-live" });

    if (!net || !net.supported) {
      return el("section", { class: "v-card" },
        el("div", { class: "v-card__head" },
          el("h3", { class: "v-card__title" }, L("Network traffic")),
          toggleBtn),
        el("div", { class: "v-card__body" },
          empty("Network interface counters are not available on this host.")));
    }

    const hist = net.history || [];
    const W = 440, H = 170;
    const padL = 56, padR = 12, padT = 14, padB = 24;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxBps = Math.max(1024, ...hist.map((p) => Math.max(p.rx_bps || 0, p.tx_bps || 0)));

    const grid = [0, 0.5, 1].map((t) => {
      const y = padT + plotH * (1 - t);
      return svg("g", {},
        svg("line", { x1: padL, y1: y, x2: W - padR, y2: y, class: "c-chart-grid" }),
        svg("text", { x: padL - 6, y: y + 4, "text-anchor": "end", class: "c-chart-axis" }, fmtRate(maxBps * t)));
    });

    const pts = (key) => {
      if (!hist.length) return [];
      const denom = Math.max(1, hist.length - 1);
      return hist.map((p, i) => {
        const x = padL + (hist.length === 1 ? plotW / 2 : (i / denom) * plotW);
        const y = padT + plotH - ((Number(p[key]) || 0) / maxBps) * plotH;
        return [x, y];
      });
    };

    const rxPts = pts("rx_bps");
    const txPts = pts("tx_bps");
    const areaPath = (arr) => {
      if (arr.length < 2) return "";
      const base = padT + plotH;
      return `M ${arr[0][0].toFixed(1)},${base} ` +
        arr.map(([x, y]) => `L ${x.toFixed(1)},${y.toFixed(1)}`).join(" ") +
        ` L ${arr[arr.length - 1][0].toFixed(1)},${base} Z`;
    };
    const polyPts = (arr) => arr.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");

    const svgNode = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "c-chart-svg", role: "img", "aria-label": L("Network traffic") },
      ...grid,
      rxPts.length >= 2 ? svg("path", { d: areaPath(rxPts), class: "c-net-area--rx" }) : null,
      txPts.length >= 2 ? svg("path", { d: areaPath(txPts), class: "c-net-area--tx" }) : null,
      rxPts.length >= 2 ? svg("polyline", { fill: "none", points: polyPts(rxPts), class: "c-net-line--rx" }) : null,
      txPts.length >= 2 ? svg("polyline", { fill: "none", points: polyPts(txPts), class: "c-net-line--tx" }) : null,
      rxPts.length ? svg("circle", { cx: rxPts[rxPts.length - 1][0], cy: rxPts[rxPts.length - 1][1], r: 3.5, class: "c-net-dot--rx" }) : null,
      txPts.length ? svg("circle", { cx: txPts[txPts.length - 1][0], cy: txPts[txPts.length - 1][1], r: 3.5, class: "c-net-dot--tx" }) : null,
      svg("text", { x: padL, y: H - 6, class: "c-chart-axis" }, hist.length > 1 ? Vani.time.clock(hist[0].ts) : ""),
      svg("text", { x: W - padR, y: H - 6, "text-anchor": "end", class: "c-chart-axis" }, hist.length ? Vani.time.clock(hist[hist.length - 1].ts) : ""));

    const ifaces = (net.interfaces || []).slice(0, 4);

    return el("section", { class: "v-card" },
      el("div", { class: "v-card__head" },
        el("h3", { class: "v-card__title" },
          rpLiveNet ? el("span", { class: "live-dot", "aria-hidden": "true" }) : null,
          rpLiveNet ? " " : "",
          L("Network traffic")),
        toggleBtn),
      el("div", { class: "v-card__body v-stack" },
        el("div", { class: "c-net-kpis" },
          el("div", { class: "c-net-kpi" },
            el("span", { class: "v-small v-muted" }, el("i", { class: "c-leg__sw c-leg__sw--rx" }), " ", L("Download (RX)")),
            el("strong", { class: "v-mono" }, fmtRate(net.rx_bps)),
            el("span", { class: "v-small v-muted v-mono" }, `${L("Total")}: ${fmtBytes(net.rx_total_bytes)}`)),
          el("div", { class: "c-net-kpi" },
            el("span", { class: "v-small v-muted" }, el("i", { class: "c-leg__sw c-leg__sw--tx" }), " ", L("Upload (TX)")),
            el("strong", { class: "v-mono" }, fmtRate(net.tx_bps)),
            el("span", { class: "v-small v-muted v-mono" }, `${L("Total")}: ${fmtBytes(net.tx_total_bytes)}`))),
        el("div", { class: "c-chart-wrap" }, svgNode),
        ifaces.length ? el("div", { class: "v-row" }, ...ifaces.map((i) =>
          el("span", { class: "v-badge v-badge--muted v-mono" }, `${i.name}: ↓${fmtBytes(i.rx_bytes)} ↑${fmtBytes(i.tx_bytes)}`))) : null));
  }

  function buildStorageCard(storage) {
    if (!storage || !storage.disk || !storage.disk.total_bytes) {
      return el("section", { class: "v-card" },
        el("div", { class: "v-card__head" }, el("h3", { class: "v-card__title" }, L("Storage usage"))),
        el("div", { class: "v-card__body" }, empty("Storage metrics are not available.")));
    }

    const disk = storage.disk;
    const cats = storage.categories || {};
    const items = [
      { key: "recordings", label: "Recordings", cls: "c-st--rec", bytes: (cats.recordings && cats.recordings.bytes) || 0, count: cats.recordings && cats.recordings.count },
      { key: "database", label: "Database", cls: "c-st--db", bytes: (cats.database && cats.database.bytes) || 0, count: cats.database && cats.database.count },
      { key: "backups", label: "Backups", cls: "c-st--bkp", bytes: (cats.backups && cats.backups.bytes) || 0, count: cats.backups && cats.backups.count },
      { key: "other", label: "System / Other", cls: "c-st--other", bytes: (cats.other && cats.other.bytes) || 0 },
      { key: "free", label: "Free space", cls: "c-st--free", bytes: (cats.free && cats.free.bytes) || 0 },
    ];

    const R = 50, C_CIRC = 2 * Math.PI * R;
    let offset = 0;
    const ringSegs = [];
    for (const it of items) {
      if (it.key === "free" || it.bytes <= 0) continue;
      const frac = Math.min(1, it.bytes / disk.total_bytes);
      const len = Math.max(2, frac * C_CIRC);
      ringSegs.push(svg("circle", {
        cx: 70, cy: 70, r: R, fill: "none", "stroke-width": 16,
        class: it.cls,
        "stroke-dasharray": `${len.toFixed(2)} ${C_CIRC.toFixed(2)}`,
        "stroke-dashoffset": (-offset).toFixed(2),
        transform: "rotate(-90 70 70)",
      }));
      offset += frac * C_CIRC;
    }

    const donut = svg("svg", { viewBox: "0 0 140 140", class: "c-donut-svg", role: "img", "aria-label": `${disk.used_pct}% ${L("used")}` },
      svg("circle", { cx: 70, cy: 70, r: R, fill: "none", "stroke-width": 16, class: "c-donut-track" }),
      ...ringSegs,
      svg("text", { x: 70, y: 68, "text-anchor": "middle", class: "c-donut-pct" }, `${disk.used_pct}%`),
      svg("text", { x: 70, y: 85, "text-anchor": "middle", class: "c-donut-sub" }, L("used")));

    const bar = el("div", { class: "c-st-bar", role: "img", "aria-label": L("Storage breakdown") },
      ...items.filter((i) => i.bytes > 0).map((it) => {
        const pct = Math.max(1.5, (it.bytes / disk.total_bytes) * 100);
        return el("div", { class: `c-st-bar__seg ${it.cls}`, style: `width: ${pct.toFixed(2)}%`, title: `${L(it.label)}: ${fmtBytes(it.bytes)}` });
      }));

    return el("section", { class: "v-card" },
      el("div", { class: "v-card__head" },
        el("h3", { class: "v-card__title" }, L("Storage usage")),
        el("span", { class: "v-mono v-small v-muted" }, `${fmtBytes(disk.used_bytes)} / ${fmtBytes(disk.total_bytes)}`)),
      el("div", { class: "v-card__body v-stack" },
        el("div", { class: "c-st-layout" },
          el("div", { class: "c-donut-wrap" }, donut),
          el("div", { class: "v-stack c-grow" },
            bar,
            el("ul", { class: "c-st-list" }, ...items.map((it) =>
              el("li", { class: "c-st-item" },
                el("span", { class: `c-leg__sw ${it.cls}` }),
                el("span", { class: "c-st-item__lbl" }, L(it.label),
                  it.count != null ? el("span", { class: "v-muted v-small" }, ` (${it.count})`) : null),
                el("span", { class: "v-mono v-small" }, fmtBytes(it.bytes)))))))));
  }

  function renderReportsContent(r, sys) {
    const box = $("reports-body");
    const t = (r && r.summary) || (r && r.totals) || r || {};
    const totalCalls = t.total ?? t.total_calls ?? 0;
    const answeredCalls = t.answered ?? t.answered_calls ?? 0;
    const missedCalls = t.missed ?? t.missed_calls ?? 0;
    const answerRate = t.answer_rate != null ? `${t.answer_rate}%` : "–";
    const avgWait = t.avg_wait_sec != null ? Vani.time.duration(Math.round(t.avg_wait_sec)) : "–";
    const avgTalk = (t.avg_talk_sec ?? t.avg_duration_sec) != null ? Vani.time.duration(Math.round(t.avg_talk_sec ?? t.avg_duration_sec)) : "–";

    const stats = [
      ["Total calls", totalCalls],
      ["Calls received", answeredCalls],
      ["Missed calls", missedCalls],
      ["Answer rate", answerRate],
      ["Avg wait", avgWait],
      ["Avg duration", avgTalk],
    ];

    const repeated = (r && r.repeated_callers) || [];
    const byService = (r && r.by_service) || [];
    const byDesk = (r && r.by_desk) || [];
    const sla = (r && r.sla) || null;

    box.replaceChildren(
      el("div", { class: "v-grid c-kpi-grid" }, ...stats.map(([lbl, val]) =>
        el("div", { class: "v-card v-card__body v-stat" },
          el("div", { class: "v-stat__label" }, L(lbl)),
          el("div", { class: "v-stat__value v-mono" }, String(val))))),
      buildCallVolumeCard(r || {}),
      el("div", { class: "c-two" },
        buildNetworkCard(sys && sys.network),
        buildStorageCard(sys && sys.storage)),
      sla ? el("section", { class: "v-card" },
        el("div", { class: "v-card__head" }, el("h3", { class: "v-card__title" }, L("Dispatch SLA & Response Times"))),
        el("div", { class: "v-card__body v-stack" },
          el("div", { class: "v-grid" },
            ...[
              ["Incidents", `${sla.open_incidents ?? 0} open / ${sla.total_incidents ?? 0} total`],
              ["Avg time to dispatch", sla.avg_dispatch_sec != null ? Vani.time.duration(sla.avg_dispatch_sec) : "–"],
              ["Avg time to on-scene", sla.avg_on_scene_sec != null ? Vani.time.duration(sla.avg_on_scene_sec) : "–"],
              ["Avg time to resolve", sla.avg_resolve_sec != null ? Vani.time.duration(sla.avg_resolve_sec) : "–"],
            ].map(([lbl, val]) => el("div", { class: "v-stat" }, el("div", { class: "v-stat__label" }, L(lbl)), el("div", { class: "v-stat__value v-mono" }, String(val))))),
          (sla.by_service || []).length ? el("div", { class: "v-table-wrap" }, el("table", { class: "v-table" },
            el("thead", {}, el("tr", {}, el("th", {}, L("Service")), el("th", { class: "v-num" }, L("Open")), el("th", { class: "v-num" }, L("Total")), el("th", { class: "v-num" }, L("Avg dispatch")))),
            el("tbody", {}, ...sla.by_service.map((s) => el("tr", {},
              el("td", {}, /^10[0-3]$/.test(s.service || "") ? Vani.badge.service(s.service) : el("span", { class: "v-mono" }, s.service)),
              el("td", { class: "v-num v-mono" }, String(s.open ?? 0)),
              el("td", { class: "v-num v-mono" }, String(s.total ?? 0)),
              el("td", { class: "v-num v-mono" }, s.avg_dispatch_sec != null ? Vani.time.duration(s.avg_dispatch_sec) : "–")))))) : null)) : null,
      byService.length ? el("section", { class: "v-card" },
        el("div", { class: "v-card__head" }, el("h3", { class: "v-card__title" }, L("By emergency line"))),
        el("div", { class: "v-table-wrap" }, el("table", { class: "v-table" },
          el("thead", {}, el("tr", {}, el("th", {}, L("Line")), el("th", { class: "v-num" }, L("Total")), el("th", { class: "v-num" }, L("Answered")), el("th", { class: "v-num" }, L("Missed")))),
          el("tbody", {}, ...byService.map((s) => el("tr", {},
            el("td", {}, /^10[0-3]$/.test(s.dialed_number || "") ? Vani.badge.service(s.dialed_number) : el("span", { class: "v-mono" }, s.dialed_number || "–")),
            el("td", { class: "v-num v-mono" }, String(s.count ?? s.total ?? 0)),
            el("td", { class: "v-num v-mono" }, String(s.answered ?? 0)),
            el("td", { class: "v-num v-mono" }, String(s.missed ?? 0)))))))) : null,
      byDesk.length ? el("section", { class: "v-card" },
        el("div", { class: "v-card__head" }, el("h3", { class: "v-card__title" }, L("By desk"))),
        el("div", { class: "v-table-wrap" }, el("table", { class: "v-table" },
          el("thead", {}, el("tr", {}, el("th", {}, L("Desk")), el("th", { class: "v-num" }, L("Calls answered")), el("th", { class: "v-num" }, L("Talk time")))),
          el("tbody", {}, ...byDesk.map((d) => el("tr", {},
            el("td", {}, deskName(d.ext)),
            el("td", { class: "v-num v-mono" }, String(d.answered ?? 0)),
            el("td", { class: "v-num v-mono" }, fmtTalkDuration(d.talk_sec ?? 0)))))))) : null,
      repeated.length ? el("section", { class: "v-card" },
        el("div", { class: "v-card__head" }, el("h3", { class: "v-card__title" }, L("Repeated callers"))),
        el("div", { class: "v-table-wrap" }, el("table", { class: "v-table" },
          el("thead", {}, el("tr", {}, el("th", {}, L("Caller")), el("th", { class: "v-num" }, L("Calls")), el("th", {}, L("Actions")))),
          el("tbody", {}, ...repeated.map((c) => el("tr", {},
            el("td", { class: "v-mono" }, caller(c.caller)),
            el("td", { class: "v-num v-mono" }, String(c.total_calls ?? c.count ?? c.calls ?? 0)),
            el("td", {}, el("div", { class: "v-row" },
              C.phoneNo(c.caller) ? btn("Call", () => dial(c.caller), { f: "rp-" + c.caller }) : null,
              btn("New incident", () => C.newIncident({ caller: C.phoneNo(c.caller) }), { kind: "ghost", f: "ri-" + c.caller }))))))))) : null
    );
  }

  function stopNetPolling() {
    if (rpNetTimer) { clearInterval(rpNetTimer); rpNetTimer = 0; }
  }

  function startNetPolling() {
    stopNetPolling();
    if (!rpLiveNet) return;
    rpNetTimer = setInterval(async () => {
      const sec = $("view-reports");
      if (!sec || sec.hidden || !rpLiveNet) {
        if (!sec || sec.hidden) stopNetPolling();
        return;
      }
      try {
        rpLastSystem = await Vani.get("/api/analytics/system");
        if (rpLastReport) renderReportsContent(rpLastReport, rpLastSystem);
      } catch { /* ignore transient poll errors */ }
    }, 4000);
  }

  async function loadReports() {
    const f = $("form-reports");
    const qs = Vani.qs({ from: f.from.value || null, to: f.to.value || null });
    $("reports-csv").href = "/api/reports.csv" + qs;
    const box = $("reports-body");
    try {
      const [rep, sys] = await Promise.all([
        Vani.get("/api/reports" + qs),
        Vani.get("/api/analytics/system").catch(() => null),
      ]);
      rpLastReport = rep;
      rpLastSystem = sys;
      $("reports-scope").textContent = f.from.value || f.to.value
        ? L("Showing {a} to {b}", { a: f.from.value || "start", b: f.to.value || "now" })
        : L("All recorded calls (excluding simulated test calls).");
      renderReportsContent(rep, sys);
      startNetPolling();
    } catch (e) {
      box.replaceChildren(empty(e.message || "Could not load reports."));
    }
  }

  function applyPreset(preset) {
    const f = $("form-reports");
    const now = new Date();
    const toStr = isoDate(now);
    let fromStr = "";
    if (preset === "today") {
      fromStr = toStr;
      rpGranularity = "hourly";
    } else if (preset === "7d") {
      const d = new Date(now);
      d.setDate(d.getDate() - 6);
      fromStr = isoDate(d);
      rpGranularity = "daily";
    } else if (preset === "30d") {
      const d = new Date(now);
      d.setDate(d.getDate() - 29);
      fromStr = isoDate(d);
      rpGranularity = "daily";
    } else if (preset === "90d") {
      const d = new Date(now);
      d.setDate(d.getDate() - 89);
      fromStr = isoDate(d);
      rpGranularity = "weekly";
    } else {
      fromStr = "";
      rpGranularity = "daily";
    }
    f.from.value = fromStr;
    f.to.value = preset === "all" ? "" : toStr;
    document.querySelectorAll("#rp-presets .c-seg__btn").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.preset === preset));
    });
    loadReports();
  }

  document.querySelectorAll("#rp-presets .c-seg__btn").forEach((b) => {
    b.addEventListener("click", () => applyPreset(b.dataset.preset));
  });
  $("form-reports").addEventListener("submit", (ev) => {
    ev.preventDefault();
    document.querySelectorAll("#rp-presets .c-seg__btn").forEach((b) => b.setAttribute("aria-pressed", "false"));
    loadReports();
  });
  views.reports = { onOpen: loadReports };
})();
