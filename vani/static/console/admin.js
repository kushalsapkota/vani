"use strict";
/* Phone system, Test calls, Users, Audit log, and Backup & health views. */
(function () {
  const { S, L, el, $, fill, btn, act, syncResult, deskName, field, input, select, empty, emptyRow, views } = C;

  /* ---------- Phone system ---------- */
  function renderSystem() {
    const st = S.status || {};
    $("gxw-server").textContent = `${location.hostname}:${st.sip_port || 5060}`;
    $("sys-ai").checked = !!st.ai_triage_enabled;

    fill($("sys-facts"), [st.asterisk_installed, st.ami_synced, st.sip_port, st.stt_status], () => [
      el("dt", {}, L("Asterisk PBX")), el("dd", {}, st.asterisk_installed ? L("Installed") : L("Not installed (local simulator)")),
      el("dt", {}, L("AMI connection")), el("dd", {}, st.ami_synced ? L("Connected") : L("Not connected")),
      el("dt", {}, L("SIP UDP port")), el("dd", { class: "v-mono" }, String(st.sip_port || 5060)),
      el("dt", {}, L("Voice transcription")), el("dd", {}, (st.stt_status && st.stt_status.backend) || "keyword"),
    ]);

    const trunks = st.trunks || [];
    const th = st.trunk_health || {};
    fill($("trunks-body"), [trunks, th], () => {
      if (!trunks.length) return emptyRow(5, "No SIP trunks configured.");
      return trunks.map((t) => {
        const info = th[String(t.id)] || {};
        const stLabel = info.status || "UNKNOWN";
        const badgeCls = stLabel === "ONLINE" ? "v-badge--ok" : stLabel === "UNREACHABLE" ? "v-badge--emergency" : stLabel === "SIMULATOR" ? "v-badge--info" : "v-badge--muted";
        return el("tr", {},
          el("td", {}, el("strong", {}, t.name)),
          el("td", { class: "v-mono" }, `${t.host}:${t.port || 5060}`),
          el("td", { class: "v-mono" }, t.username || "–"),
          el("td", {}, el("span", { class: "v-badge " + badgeCls }, L(stLabel))),
          el("td", {}, btn("Remove", async () => {
            if (!(await Vani.confirm({ title: L("Remove SIP trunk {n}?", { n: t.name }), message: L("Calls over this trunk will stop."), confirmLabel: L("Remove"), danger: true }))) return;
            await act(async () => {
              const r = await Vani.del(`/api/trunks/${encodeURIComponent(t.id)}`);
              syncResult(r, L("Trunk {n} removed.", { n: t.name }));
            });
          }, { kind: "ghost", f: "dt-" + t.id })));
      });
    });

    const presets = st.forward_presets || [];
    fill($("presets-body"), presets, () => {
      if (!presets.length) return emptyRow(4, "No escalation targets saved.");
      return presets.map((p) => el("tr", {},
        el("td", {}, el("strong", {}, p.label)),
        el("td", { class: "v-mono" }, p.target_number),
        el("td", { class: "v-mono" }, p.short_code || "–"),
        el("td", {}, btn("Remove", async () => {
          if (!(await Vani.confirm({ title: L("Remove escalation target {n}?", { n: p.label }), message: p.target_number, confirmLabel: L("Remove"), danger: true }))) return;
          await act(async () => {
            await Vani.del(`/api/forward-presets/${encodeURIComponent(p.id)}`);
            Vani.toast(L("Escalation target removed."), { kind: "ok" });
          });
        }, { kind: "ghost", f: "dp-" + p.id }))));
    });
  }

  $("sys-ai").addEventListener("change", async (e) => {
    try {
      await Vani.post("/api/settings/ai-triage", { enabled: e.target.checked });
      Vani.toast(e.target.checked ? L("Spoken message triage enabled.") : L("Spoken message triage disabled."), { kind: "ok" });
      C.refresh();
    } catch (err) {
      e.target.checked = !e.target.checked;
      Vani.fail(err);
    }
  });

  $("btn-reload").addEventListener("click", () => Vani.busy($("btn-reload"), async () => {
    const r = await Vani.post("/api/asterisk/reload", {});
    syncResult(r, L("Phone system settings applied."));
    C.refresh();
  }).catch(Vani.fail));

  $("form-gxw").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const ipEl = $("gxw-ip"), host = ipEl.value.trim();
    Vani.fieldError(ipEl, host ? "" : L("Enter the gateway IP address."));
    if (!host) return;
    await Vani.busy(ev.target.querySelector("button"), async () => {
      try {
        const r = await Vani.post("/api/trunks", { name: "GXW4104", host, port: 5060 });
        ipEl.value = "";
        syncResult(r, L("Gateway trunk added."));
        C.refresh();
      } catch (e) { Vani.fail(e); }
    });
  });

  $("form-trunk").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const nEl = $("tr-name"), hEl = $("tr-host"), pEl = $("tr-port"), uEl = $("tr-user"), pwEl = $("tr-pass");
    const mEl = $("tr-match"), prEl = $("tr-proxy");
    const name = nEl.value.trim(), host = hEl.value.trim(), port = Number(pEl.value) || 5060;
    Vani.fieldError(nEl, name ? "" : L("Enter a trunk name."));
    Vani.fieldError(hEl, host ? "" : L("Enter a host or IP address."));
    if (!name || !host) return;
    await Vani.busy(ev.target.querySelector("button"), async () => {
      try {
        const r = await Vani.post("/api/trunks", {
          name, host, port,
          username: uEl.value.trim(),
          password: pwEl.value,
          match_ip: mEl ? mEl.value.trim() : "",
          outbound_proxy: prEl ? prEl.value.trim() : "",
        });
        nEl.value = ""; hEl.value = ""; uEl.value = ""; pwEl.value = ""; pEl.value = "5060";
        if (mEl) mEl.value = "";
        if (prEl) prEl.value = "";
        syncResult(r, L("Trunk {n} added.", { n: name }));
        C.refresh();
      } catch (e) { Vani.fail(e); }
    });
  });

  $("form-preset").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const lEl = $("pr-label"), nEl = $("pr-num"), cEl = $("pr-code");
    const label = lEl.value.trim(), target = nEl.value.replace(/[\s-]/g, "");
    const short_code = cEl ? cEl.value.trim() : "";
    Vani.fieldError(lEl, label ? "" : L("Enter a label."));
    Vani.fieldError(nEl, /^\+?[0-9*#]{2,20}$/.test(target) ? "" : L("Enter a desk or phone number."));
    if (!label || !/^\+?[0-9*#]{2,20}$/.test(target)) return;
    await Vani.busy(ev.target.querySelector("button"), async () => {
      try {
        await Vani.post("/api/forward-presets", { label, target_number: target, short_code });
        lEl.value = ""; nEl.value = "";
        if (cEl) cEl.value = "";
        Vani.toast(L("Escalation target {n} added.", { n: label }), { kind: "ok" });
        C.refresh();
      } catch (e) { Vani.fail(e); }
    });
  });

  $("btn-conf").addEventListener("click", async () => {
    const pre = $("conf-text");
    if (!pre.hidden) { pre.hidden = true; Vani.setText($("btn-conf"), L("Show")); return; }
    await Vani.busy($("btn-conf"), async () => {
      const r = await Vani.get("/api/asterisk/config");
      pre.textContent = `# pjsip.conf\n${(r && r.pjsip_conf) || ""}\n\n# extensions.conf\n${(r && r.extensions_conf) || ""}`;
      pre.hidden = false;
      Vani.setText($("btn-conf"), L("Hide"));
    }).catch(Vani.fail);
  });

  views.system = { render: renderSystem };

  /* ---------- Test calls ---------- */
  function renderTest() {
    const groups = (S.status && S.status.hunt_groups) || [];
    const sel = $("sim-dialed");
    const sig = groups.map((g) => g.number).join(",");
    if (sel._sig !== sig) {
      sel._sig = sig;
      const opts = groups.length ? groups : [{ number: "100", name: "Nepal Police Control" }];
      sel.replaceChildren(...opts.map((g) => el("option", { value: g.number }, `${g.number} — ${g.name}`)));
    }
  }

  $("form-sim").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    await Vani.busy(f.querySelector("button"), async () => {
      try {
        const res = await Vani.post("/api/simulate/call", {
          caller: f.caller.value.trim() || "9841000100",
          dialed_number: f.dialed_number.value || "100",
          auto_answer: f.auto_answer.checked,
        });
        $("sim-result").replaceChildren(el("div", { class: "v-alert v-alert--ok" },
          el("span", {}, L("Simulated call {id}: {st}", { id: res.call_id || "", st: res.status || "started" }) + (res.answered_by ? " (" + deskName(res.answered_by) + ")" : ""))));
        C.refresh();
      } catch (e) {
        $("sim-result").replaceChildren(el("div", { class: "v-alert v-alert--warn" }, el("span", {}, e.message || "Simulation failed.")));
      }
    });
  });

  $("form-triage").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    const callerVal = $("ti-caller").value.trim() || "9841223344";
    const textVal = $("ti-text").value.trim();
    const file = $("ti-wav").files[0];
    await Vani.busy(f.querySelector("button"), async () => {
      try {
        if (file) {
          const buf = await file.arrayBuffer();
          const res = await fetch("/api/triage/ingest" + Vani.qs({ caller: callerVal }), {
            method: "POST",
            headers: { "Content-Type": "audio/wav" },
            body: buf,
          });
          if (!res.ok) throw new Error("WAV upload failed");
        } else {
          await Vani.post("/api/triage/ingest", { caller: callerVal, text: textVal || "यहाँ आगो लागेको छ, दमकल पठाइदिनुहोस्" });
        }
        Vani.toast(L("Added to work queue."), { kind: "ok" });
        $("ti-text").value = "";
        $("ti-wav").value = "";
        C.refresh();
      } catch (e) { Vani.fail(e); }
    });
  });

  views.test = { render: renderTest };

  /* ---------- Users ---------- */
  async function loadUsers() {
    const body = $("users-body");
    try {
      const res = await Vani.get("/api/users");
      const users = (res && res.users) || [];
      if (!users.length) { body.replaceChildren(emptyRow(6, "No users found.")); return; }
      body.replaceChildren(...users.map((u) => {
        const active = u.disabled ? el("span", { class: "v-badge v-badge--muted" }, L("Disabled")) : el("span", { class: "v-badge v-badge--ok" }, L("Active"));
        const isMe = Vani.user && Vani.user.username === u.username;
        return el("tr", {},
          el("td", { class: "v-mono" }, el("strong", {}, u.username), isMe ? " " + L("(you)") : ""),
          el("td", {}, u.display_name || "–"),
          el("td", {}, el("span", { class: "v-badge v-badge--info" }, u.role)),
          el("td", { class: "v-mono" }, u.ext || "–"),
          el("td", {}, active),
          el("td", {}, el("div", { class: "v-row" },
            btn("Edit", () => openUserDialog(u), { f: "eu-" + u.id }),
            !isMe ? btn("Remove", async () => {
              if (!(await Vani.confirm({ title: L("Remove user {u}?", { u: u.username }), message: L("They will be signed out immediately."), confirmLabel: L("Remove"), danger: true }))) return;
              await Vani.del(`/api/users/${encodeURIComponent(u.id)}`);
              Vani.toast(L("User removed."), { kind: "ok" });
              loadUsers();
            }, { kind: "ghost", f: "du-" + u.id }) : null)));
      }));
    } catch (e) {
      body.replaceChildren(emptyRow(6, e.message || "Could not load users."));
    }
  }

  function openUserDialog(u) {
    const isEdit = !!u;
    const un = input({ value: u ? u.username : "", disabled: isEdit, autocapitalize: "none" });
    const dn = input({ value: u ? (u.display_name || "") : "" });
    const role = select([["operator", "Operator"], ["supervisor", "Supervisor"], ["admin", "Admin"]], u ? u.role : "operator");
    const ext = input({ value: u ? (u.ext || "") : "", inputmode: "numeric", placeholder: "1001" });
    const pw = input({ type: "password", autocomplete: "new-password", placeholder: isEdit ? L("Leave blank to keep current") : "" });

    Vani.dialog({
      title: isEdit ? L("Edit user {u}", { u: u.username }) : L("Add user"),
      size: "sm",
      initialFocus: isEdit ? dn : un,
      body: el("div", { class: "v-stack" },
        field("Username", un), field("Display name", dn),
        el("div", { class: "c-inc__two" }, field("Role", role), field("Desk extension", ext)),
        field(isEdit ? "New password (optional)" : "Password", pw)),
      actions: [
        { label: L("Cancel"), kind: "ghost" },
        { label: isEdit ? L("Save") : L("Create user"), kind: "primary", onClick: async () => {
          if (!isEdit) {
            Vani.fieldError(un, un.value.trim() ? "" : L("Enter a username."));
            Vani.fieldError(pw, pw.value ? "" : L("Enter a password."));
            if (!un.value.trim() || !pw.value) return false;
            await Vani.post("/api/users", { username: un.value.trim(), display_name: dn.value.trim(), role: role.value, ext: ext.value.trim(), password: pw.value });
            Vani.toast(L("User created."), { kind: "ok" });
          } else {
            const patch = { display_name: dn.value.trim(), role: role.value, ext: ext.value.trim() };
            if (pw.value) patch.password = pw.value;
            await Vani.patch(`/api/users/${encodeURIComponent(u.id)}`, patch);
            Vani.toast(L("User updated."), { kind: "ok" });
          }
          loadUsers();
        } },
      ],
    });
  }

  $("btn-new-user").addEventListener("click", () => openUserDialog(null));
  views.users = { onOpen: loadUsers };

  /* ---------- Audit log ---------- */
  let auditLimit = 100;
  async function loadAudit() {
    const body = $("audit-body");
    try {
      const res = await Vani.get("/api/audit" + Vani.qs({ limit: auditLimit }));
      const rows = (res && res.audit) || [];
      if (!rows.length) { body.replaceChildren(emptyRow(6, "No audit entries yet.")); $("audit-more").replaceChildren(); return; }
      body.replaceChildren(...rows.map((a) => el("tr", {},
        el("td", { class: "v-mono v-small" }, Vani.time.datetime(a.at || a.created_at)),
        el("td", { class: "v-mono" }, a.username || a.actor || "–"),
        el("td", {}, el("span", { class: "v-badge v-badge--muted" }, a.action || "–")),
        el("td", { class: "v-mono v-small" }, a.target || "–"),
        el("td", { class: "v-small" }, a.detail || "–"),
        el("td", { class: "v-mono v-small" }, a.ip || "–"))));
      $("audit-more").replaceChildren(rows.length >= auditLimit ? btn("Load more", () => { auditLimit += 100; return loadAudit(); }, { f: "aud-more" }) : "");
    } catch (e) {
      body.replaceChildren(emptyRow(6, e.message || "Could not load audit log."));
    }
  }
  $("btn-audit-refresh").addEventListener("click", () => { auditLimit = 100; loadAudit(); });
  views.audit = { onOpen: loadAudit };

  async function loadBackups() {
    const listBox = $("backup-list");
    if (!listBox) return;
    try {
      const res = await Vani.get("/api/backups");
      const items = (res && res.backups) || [];
      if (!items.length) {
        listBox.replaceChildren(el("p", { class: "v-muted v-small" }, L("No backup archives yet.")));
        return;
      }
      listBox.replaceChildren(
        el("h3", { class: "v-small v-muted" }, L("Saved backups")),
        el("div", { class: "v-table-wrap" }, el("table", { class: "v-table" },
          el("thead", {}, el("tr", {}, el("th", {}, L("File")), el("th", {}, L("Time")), el("th", { class: "v-num" }, L("Size")), el("th", {}, L("Download")))),
          el("tbody", {}, ...items.map((b) => el("tr", {},
            el("td", { class: "v-mono v-small" }, b.filename),
            el("td", { class: "v-mono v-small" }, Vani.time.datetime(b.mtime)),
            el("td", { class: "v-num v-mono v-small" }, `${Math.max(1, Math.round((b.size || 0) / 1024))} KB`),
            el("td", {}, el("a", { class: "v-btn v-btn--sm", href: b.url, download: b.filename }, L("Download")))))))))
    } catch (e) {
      listBox.replaceChildren(el("p", { class: "v-muted v-small" }, e.message || "Could not list backups."));
    }
  }

  /* ---------- Backup & health ---------- */
  async function loadHealth() {
    loadBackups();
    const box = $("health-body");
    try {
      const h = await Vani.get("/api/health");
      const checks = h.checks || {};
      const disk = checks.disk || {};
      const freeTxt = disk.detail || (disk.free_bytes != null ? `${Math.round(disk.free_bytes / (1024 * 1024))} MB` : "–");
      const isOk = h.status === "ok";
      const badgeCls = isOk ? "v-badge--ok" : h.status === "degraded" ? "v-badge--warn" : "v-badge--emergency";
      box.replaceChildren(el("dl", { class: "v-kv" },
        el("dt", {}, L("Status")), el("dd", {}, el("span", { class: "v-badge " + badgeCls }, L(isOk ? "Healthy" : (h.status || "Check warnings")))),
        el("dt", {}, L("Database")), el("dd", { class: "v-mono" }, `${h.db_path || "ok"}${checks.database && checks.database.detail ? " — " + checks.database.detail : ""}`),
        el("dt", {}, L("Free disk")), el("dd", { class: "v-mono" }, freeTxt),
        el("dt", {}, L("Asterisk")), el("dd", {}, h.asterisk_installed ? L("Installed") : L("Simulator mode"))));
    } catch (e) {
      box.replaceChildren(empty(e.message || "Could not load health."));
    }
  }

  $("btn-backup").addEventListener("click", () => Vani.busy($("btn-backup"), async () => {
    try {
      const r = await Vani.post("/api/backup", {});
      $("backup-result").replaceChildren(el("div", { class: "v-alert v-alert--ok" },
        el("span", {}, L("Backup saved: {p}", { p: (r && r.filename) || (r && r.path) || "ok" })),
        r && r.url ? el("a", { class: "v-btn v-btn--sm v-btn--primary", href: r.url, download: r.filename }, L("Download")) : null));
      loadBackups();
    } catch (e) {
      $("backup-result").replaceChildren(el("div", { class: "v-alert v-alert--warn" }, el("span", {}, e.message || "Backup failed.")));
    }
  }));

  views.backup = { onOpen: loadHealth };
})();
