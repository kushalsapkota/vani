"use strict";
/* Vani Clean Phone — WebRTC SIP Softphone wired to phone.html + ui.js. */
(function () {
  const { el, setText, icon } = Vani;
  const $ = (id) => document.getElementById(id);

  let ua = null;
  let current = null;
  let heldSessions = [];
  let manualOff = true;
  let callSec = 0;
  let timerId = 0;
  let ringId = 0;
  let watchdog = 0;
  let audioCtx = null;
  let statusData = null;

  const CREDS_KEY = "vani.phone.creds";
  const RECENT_KEY = "vani.phone.recent";
  const CUSTOM_DIR_KEY = "vani.phone.dir";

  const isHttps = location.protocol === "https:";
  const defaultWsPort = isHttps ? "8089" : "8088";

  function loadCreds() {
    try {
      const c = JSON.parse(localStorage.getItem(CREDS_KEY) || "{}");
      let wsPort = String(c.wsPort || defaultWsPort);
      if (isHttps && wsPort === "8088") wsPort = "8089";
      if (!isHttps && wsPort === "8089") wsPort = "8088";
      return {
        ext: String(c.ext || (Vani.user && Vani.user.ext) || ""),
        pass: String(c.pass || ""),
        host: String(c.host || location.hostname),
        wsPort,
      };
    } catch {
      return { ext: (Vani.user && Vani.user.ext) || "", pass: "", host: location.hostname, wsPort: defaultWsPort };
    }
  }

  function saveCreds(c) {
    localStorage.setItem(CREDS_KEY, JSON.stringify(c));
  }

  /* ---------- Ringtone & Notifications ---------- */
  function ring(on) {
    if (ringId) { clearInterval(ringId); ringId = 0; }
    if (!on) return;
    const pulse = () => {
      try {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        audioCtx = audioCtx || new Ctx();
        if (audioCtx.state === "suspended") audioCtx.resume();
        const t = audioCtx.currentTime;
        [440, 480].forEach((freq) => {
          const o = audioCtx.createOscillator(), g = audioCtx.createGain();
          o.frequency.value = freq;
          g.gain.setValueAtTime(0.001, t);
          g.gain.exponentialRampToValueAtTime(0.07, t + 0.03);
          g.gain.exponentialRampToValueAtTime(0.001, t + 0.55);
          o.connect(g).connect(audioCtx.destination);
          o.start(t); o.stop(t + 0.58);
        });
      } catch { /* audio blocked */ }
    };
    pulse();
    ringId = setInterval(pulse, 1800);
  }

  function notifyCall(caller) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      const n = new Notification("Vani Phone — Incoming Call", {
        body: `Caller: ${caller}`,
        icon: "/icon-192.png",
        tag: "vani-phone-ring",
        renotify: true,
      });
      n.onclick = () => { window.focus(); n.close(); };
    } catch { /* ignore */ }
  }

  /* ---------- Line Status ---------- */
  function setLine(tone, label, btnLabel) {
    $("line-dot").className = "v-dot v-dot--" + tone;
    setText($("line-text"), label);
    setText($("btn-line"), btnLabel);
  }

  /* ---------- Dialpad & Speed Dial ---------- */
  const KEYS = [
    ["1", ""], ["2", "ABC"], ["3", "DEF"],
    ["4", "GHI"], ["5", "JKL"], ["6", "MNO"],
    ["7", "PQRS"], ["8", "TUV"], ["9", "WXYZ"],
    ["*", ""], ["0", "+"], ["#", ""],
  ];

  function buildKeypad(container, onDigit) {
    container.replaceChildren(...KEYS.map(([d, sub]) => {
      const b = el("button", { type: "button", class: "v-btn p-key" }, d, sub ? el("small", {}, sub) : null);
      b.addEventListener("click", () => onDigit(d));
      return b;
    }));
  }

  buildKeypad($("dial-keys"), (d) => {
    const inp = $("dial-input");
    inp.value += d;
    inp.focus();
  });

  buildKeypad($("tone-keys"), (d) => {
    if (!current) return;
    try {
      current.sendDTMF(d);
      $("tones-sent").textContent += d;
    } catch { /* ignore */ }
  });

  $("btn-back").addEventListener("click", () => {
    const inp = $("dial-input");
    inp.value = inp.value.slice(0, -1);
    inp.focus();
  });

  const SERVICES = [["100", "Police"], ["101", "Fire"], ["102", "Ambulance"], ["103", "Traffic"]];
  $("speed").replaceChildren(...SERVICES.map(([num, name]) => {
    const b = el("button", { type: "button", class: "v-btn v-btn--sm" }, el("strong", { class: "v-mono" }, num), " ", name);
    b.addEventListener("click", () => placeCall(num));
    return b;
  }));

  setText($("dial-h"), "Dial");
  setText($("btn-call"), "Call");

  /* ---------- Recent & Directory ---------- */
  function loadRecent() {
    try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); } catch { return []; }
  }
  function pushRecent(number, dir, sec) {
    const list = loadRecent();
    list.unshift({ number: number || "Unknown", dir, sec: sec || 0, at: Math.floor(Date.now() / 1000) });
    localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, 30)));
    renderRecent();
  }
  function renderRecent() {
    const box = $("recent");
    const list = loadRecent();
    if (!list.length) {
      box.replaceChildren(el("div", { class: "v-empty v-small" }, "No recent calls on this phone."));
      return;
    }
    box.replaceChildren(...list.map((r) => el("div", { class: "p-item" },
      el("div", { class: "p-item__meta" },
        el("strong", { class: "v-mono" }, r.number),
        el("span", { class: "v-muted v-small" }, `${r.dir} · ${Vani.time.duration(r.sec)} · ${Vani.time.clock(r.at)}`)),
      el("button", { type: "button", class: "v-btn v-btn--sm", onclick: () => placeCall(r.number) }, "Call"))));
  }
  $("btn-clear").addEventListener("click", () => {
    localStorage.removeItem(RECENT_KEY);
    renderRecent();
  });

  function loadCustomDir() {
    try { return JSON.parse(localStorage.getItem(CUSTOM_DIR_KEY) || "[]"); } catch { return []; }
  }
  function renderDirectory() {
    const q = ($("dir-filter").value || "").trim().toLowerCase();
    const items = [];
    if (statusData) {
      (statusData.extensions || []).forEach((e) => items.push({ name: e.name, number: e.ext, kind: "Desk" }));
      (statusData.forward_presets || []).forEach((p) => items.push({ name: p.label, number: p.target_number, kind: "Preset" }));
    }
    loadCustomDir().forEach((c) => items.push({ name: c.name, number: c.number, kind: "Saved" }));
    const filtered = items.filter((i) => !q || (i.name + " " + i.number).toLowerCase().includes(q));
    const box = $("dir");
    if (!filtered.length) {
      box.replaceChildren(el("div", { class: "v-empty v-small" }, "No matching numbers."));
      return;
    }
    box.replaceChildren(...filtered.map((i) => el("div", { class: "p-item" },
      el("div", { class: "p-item__meta" },
        el("strong", {}, i.name),
        el("span", { class: "v-mono v-muted v-small" }, `${i.number} · ${i.kind}`)),
      el("button", { type: "button", class: "v-btn v-btn--sm", onclick: () => placeCall(i.number) }, "Call"))));

    $("move-list").replaceChildren(...items.map((i) => el("option", { value: i.number }, `${i.name} (${i.number})`)));
  }
  $("dir-filter").addEventListener("input", renderDirectory);

  $("btn-add").addEventListener("click", () => {
    const nm = el("input", { class: "v-input", placeholder: "Name" });
    const num = el("input", { class: "v-input v-mono", inputmode: "tel", placeholder: "Number" });
    Vani.dialog({
      title: "Add number to directory",
      size: "sm",
      initialFocus: nm,
      body: el("div", { class: "v-stack" }, Vani.field("Name", nm), Vani.field("Number", num)),
      actions: [
        { label: "Cancel", kind: "ghost" },
        { label: "Save", kind: "primary", onClick: () => {
          Vani.fieldError(nm, nm.value.trim() ? "" : "Enter a name.");
          Vani.fieldError(num, num.value.trim() ? "" : "Enter a number.");
          if (!nm.value.trim() || !num.value.trim()) return false;
          const list = loadCustomDir();
          list.unshift({ name: nm.value.trim(), number: num.value.trim() });
          localStorage.setItem(CUSTOM_DIR_KEY, JSON.stringify(list.slice(0, 100)));
          renderDirectory();
        } },
      ],
    });
  });

  /* ---------- Caller Context Panel ---------- */
  async function openCallerContext(number) {
    $("ctx-empty").hidden = true;
    const box = $("contexts");
    const card = el("section", { class: "v-card p-ctx-card" },
      el("div", { class: "v-row" },
        el("strong", { class: "v-mono" }, number || "Unknown"),
        el("span", { class: "v-badge v-badge--info" }, "Live call")),
      el("div", { class: "v-muted v-small" }, "Loading caller history..."));
    box.replaceChildren(card);

    if (number && !/^(unknown|anonymous)$/i.test(number)) {
      try {
        const h = await Vani.get(`/api/callers/${encodeURIComponent(number)}/history`);
        const calls = (h && h.calls) || [];
        card.lastChild.textContent = calls.length ? `${calls.length} previous call(s) on record.` : "First contact from this number.";
      } catch {
        card.lastChild.textContent = "Caller history unavailable.";
      }
    } else {
      card.lastChild.textContent = "Number hidden.";
    }
  }

  $("btn-new-inc").addEventListener("click", () => {
    window.open("/#console", "_blank");
  });

  /* ---------- Audio & Call Session ---------- */
  function getAudioSink() {
    let sink = $("remote-audio");
    if (!sink) {
      const box = $("audio-sinks");
      box.hidden = false;
      sink = el("audio", { id: "remote-audio", autoplay: true, playsinline: true, style: "width:0;height:0;opacity:0;position:fixed;pointer-events:none;" });
      box.append(sink);
    }
    return sink;
  }

  function playStream(stream) {
    if (!stream) return;
    const sink = getAudioSink();
    if (sink.srcObject !== stream) sink.srcObject = stream;
    sink.muted = false;
    sink.volume = 1;
    sink.play().catch(() => {});
  }

  function attachAudio(session) {
    const conn = session && session.connection;
    if (!conn) return;
    const rec = conn.getReceivers ? conn.getReceivers() : [];
    const tracks = rec.map((r) => r.track).filter(Boolean);
    if (tracks.length) playStream(new MediaStream(tracks));
    conn.ontrack = (ev) => {
      playStream(ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]));
    };
  }

  function startTimer() {
    clearInterval(timerId);
    callSec = 0;
    setText($("call-timer"), "00:00");
    timerId = setInterval(() => {
      callSec += 1;
      setText($("call-timer"), Vani.time.duration(callSec));
    }, 1000);
  }

  function paintActiveCall(peer, stateLabel) {
    $("call").hidden = false;
    setText($("call-state"), stateLabel);
    setText($("call-number"), peer || "Unknown");
    setText($("call-name"), "");
    setText($("btn-mute"), current && current.isMuted && current.isMuted().audio ? "Unmute" : "Mute");
    setText($("btn-hold"), current && current.isOnHold && current.isOnHold().local ? "Resume" : "Hold");
    setText($("btn-hangup"), "End call");
  }

  function bindSession(session, peer, direction) {
    current = session;
    paintActiveCall(peer, direction === "IN" ? "Ringing" : "Calling");
    openCallerContext(peer);

    const onUp = () => {
      ring(false);
      $("incoming").hidden = true;
      paintActiveCall(peer, "Connected");
      startTimer();
      attachAudio(session);
    };
    session.on("accepted", onUp);
    session.on("confirmed", onUp);
    session.on("peerconnection", (e) => {
      const pc = e && e.peerconnection;
      if (!pc) return;
      pc.ontrack = (ev) => {
        playStream(ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]));
      };
    });

    const cleanup = () => {
      ring(false);
      $("incoming").hidden = true;
      clearInterval(timerId);
      pushRecent(peer, direction, callSec);
      if (current === session) current = null;
      $("call").hidden = true;
      $("tones").hidden = true;
      $("tones-sent").textContent = "";
    };
    session.on("ended", cleanup);
    session.on("failed", (e) => {
      const code = e && e.message && e.message.status_code;
      const reason = e && e.message && e.message.reason_phrase;
      const detail = code ? `${code} ${reason || ""}`.trim() : (e && e.cause) || "Failed";
      Vani.toast(`Call ended: ${detail}`, { kind: "warn" });
      cleanup();
    });
  }

  function placeCall(target) {
    const num = String(target || "").trim();
    if (!num) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      Vani.toast("Microphone unavailable. Open https://" + location.hostname + ":8443/phone", { kind: "warn" });
      return;
    }
    if (!ua || !ua.isRegistered()) {
      Vani.toast("Connect your phone line first (click Settings or Connect).", { kind: "warn" });
      return;
    }
    const creds = loadCreds();
    const session = ua.call(`sip:${num}@${creds.host}`, {
      mediaConstraints: { audio: true, video: false },
      pcConfig: { iceServers: [] },
    });
    bindSession(session, num, "OUT");
  }

  $("dial").addEventListener("submit", (ev) => {
    ev.preventDefault();
    placeCall($("dial-input").value);
  });

  $("btn-mute").addEventListener("click", () => {
    if (!current) return;
    const muted = current.isMuted().audio;
    if (muted) current.unmute({ audio: true }); else current.mute({ audio: true });
    $("btn-mute").setAttribute("aria-pressed", String(!muted));
    setText($("btn-mute"), !muted ? "Unmute" : "Mute");
  });

  $("btn-hold").addEventListener("click", () => {
    if (!current) return;
    const held = current.isOnHold().local;
    if (held) current.unhold(); else current.hold();
    $("btn-hold").setAttribute("aria-pressed", String(!held));
    setText($("btn-hold"), !held ? "Resume" : "Hold");
  });

  $("btn-tones").addEventListener("click", () => {
    const t = $("tones");
    t.hidden = !t.hidden;
    $("btn-tones").setAttribute("aria-expanded", String(!t.hidden));
  });

  $("btn-hangup").addEventListener("click", () => {
    if (!current) return;
    try { current.terminate(); } catch { /* ignore */ }
  });

  async function serverMove(mode) {
    const target = ($("move-target").value || "").trim();
    const creds = loadCreds();
    if (!target || !creds.ext) return;
    try {
      const r = await Vani.post(`/api/calls/${mode}`, { ext: creds.ext, target });
      Vani.toast(r.message || (mode === "conference" ? `Added ${target} to call.` : `Forwarded to ${target}.`), { kind: "ok" });
    } catch (e) { Vani.fail(e); }
  }

  $("btn-blind").addEventListener("click", () => {
    const target = ($("move-target").value || "").trim();
    if (!target || !current) return;
    const creds = loadCreds();
    try {
      current.refer(`sip:${target}@${creds.host}`);
      Vani.toast(`Transferring to ${target}...`, { kind: "ok" });
    } catch {
      serverMove("transfer");
    }
  });
  $("btn-conf").addEventListener("click", () => serverMove("conference"));
  $("btn-ask").addEventListener("click", () => serverMove("transfer"));

  /* ---------- JsSIP Connection ---------- */
  function connectLine(creds) {
    if (typeof JsSIP === "undefined") {
      setLine("emergency", "Phone engine missing", "Retry");
      return;
    }
    if (!creds.ext || !creds.pass) {
      setLine("muted", "Not configured", "Settings");
      openSettings(creds);
      return;
    }
    manualOff = false;
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
    if (ua) { try { ua.stop(); } catch {} }

    const proto = isHttps ? "wss" : "ws";
    setLine("warn", `Connecting ${creds.ext}...`, "Disconnect");
    const socket = new JsSIP.WebSocketInterface(`${proto}://${creds.host}:${creds.wsPort}/ws`);
    ua = new JsSIP.UA({
      sockets: [socket],
      uri: `sip:${creds.ext}-web@${creds.host}`,
      authorization_user: creds.ext,
      password: creds.pass,
      register: true,
      register_expires: 120,
      connection_recovery_min_interval: 2,
      connection_recovery_max_interval: 15,
    });

    ua.on("registered", () => setLine("ok", `Online · Desk ${creds.ext}`, "Disconnect"));
    ua.on("registrationFailed", (e) => setLine("emergency", `Auth failed (${e.cause})`, "Reconnect"));
    ua.on("disconnected", () => {
      if (manualOff) setLine("muted", "Offline", "Connect");
      else setLine("warn", "Reconnecting...", "Disconnect");
    });
    ua.on("newRTCSession", (data) => {
      const s = data.session;
      if (s.direction !== "incoming") return;
      if (current) { s.terminate({ status_code: 486 }); return; }
      const peer = s.remote_identity.uri.user || s.remote_identity.display_name || "Caller";
      const inc = $("incoming");
      inc.replaceChildren(
        el("div", { class: "p-incoming__who" }, el("span", { class: "v-small" }, "Incoming emergency call"), el("strong", {}, peer)),
        el("div", { class: "p-incoming__acts" },
          el("button", { type: "button", class: "v-btn v-btn--lg v-btn--primary", onclick: () => {
            ring(false); inc.hidden = true;
            s.answer({ mediaConstraints: { audio: true, video: false }, pcConfig: { iceServers: [] } });
          } }, "Answer"),
          el("button", { type: "button", class: "v-btn v-btn--lg v-btn--danger", onclick: () => {
            ring(false); inc.hidden = true;
            s.terminate({ status_code: 486 });
          } }, "Decline")));
      inc.hidden = false;
      bindSession(s, peer, "IN");
      ring(true);
      notifyCall(peer);
    });
    ua.start();
  }

  function disconnectLine() {
    manualOff = true;
    if (ua) { try { ua.stop(); } catch {} }
    setLine("muted", "Offline", "Connect");
  }

  $("btn-line").addEventListener("click", () => {
    const c = loadCreds();
    if (!c.ext || !c.pass) { openSettings(c); return; }
    if (ua && ua.isConnected() && !manualOff) disconnectLine();
    else connectLine(c);
  });

  function openSettings(creds = loadCreds()) {
    const ext = el("input", { class: "v-input v-mono", value: creds.ext, placeholder: "1001" });
    const pass = el("input", { class: "v-input", type: "password", value: creds.pass });
    const host = el("input", { class: "v-input v-mono", value: creds.host });
    const wsPort = el("input", { class: "v-input v-mono", value: creds.wsPort });
    Vani.dialog({
      title: "Phone line settings",
      size: "sm",
      initialFocus: ext,
      body: el("div", { class: "v-stack" },
        Vani.field("Desk extension", ext),
        Vani.field("SIP password", pass),
        Vani.field("Server host", host),
        Vani.field("WebSocket port (8089 WSS / 8088 WS)", wsPort)),
      actions: [
        { label: "Cancel", kind: "ghost" },
        { label: "Save & connect", kind: "primary", onClick: () => {
          const next = {
            ext: ext.value.trim(),
            pass: pass.value,
            host: host.value.trim() || location.hostname,
            wsPort: wsPort.value.trim() || defaultWsPort,
          };
          if (!next.ext || !next.pass) {
            Vani.fieldError(ext, next.ext ? "" : "Enter your desk extension.");
            Vani.fieldError(pass, next.pass ? "" : "Enter your SIP password.");
            return false;
          }
          saveCreds(next);
          connectLine(next);
        } },
      ],
    });
  }
  $("btn-settings").addEventListener("click", () => openSettings());

  $("btn-keys").addEventListener("click", () => {
    Vani.dialog({
      title: "Phone shortcuts",
      size: "sm",
      body: el("dl", { class: "v-kv" },
        el("dt", {}, "Enter"), el("dd", {}, "Dial number in box"),
        el("dt", {}, "M / H"), el("dd", {}, "Mute / Hold active call")),
      actions: [{ label: "Close", kind: "primary" }],
    });
  });

  /* ---------- Watchdog & BroadcastChannel ---------- */
  clearInterval(watchdog);
  watchdog = setInterval(() => {
    if (!manualOff && ua && !ua.isConnected()) {
      try { ua.start(); } catch {}
    }
  }, 15000);

  window.addEventListener("online", () => {
    if (!manualOff && ua && !ua.isConnected()) { try { ua.start(); } catch {} }
  });

  try {
    const ch = new BroadcastChannel("vani-phone");
    ch.addEventListener("message", (ev) => {
      if (ev.data && ev.data.type === "dial" && ev.data.number) {
        ch.postMessage({ type: "ack", id: ev.data.id });
        $("dial-input").value = ev.data.number;
        $("dial-input").focus();
        window.focus();
      }
    });
  } catch { /* no BroadcastChannel */ }

  /* ---------- Boot ---------- */
  async function boot() {
    Vani.prefs($("prefs"));
    $("btn-signout").addEventListener("click", () => Vani.logout());
    renderRecent();

    const user = await Vani.me();
    if (!user) return;

    Vani.events.on("snapshot", (d) => { statusData = d; renderDirectory(); });
    Vani.events.on("status", (d) => { statusData = d; renderDirectory(); });
    Vani.events.start({ snapshotUrl: "/api/status" });

    const qDial = new URLSearchParams(location.search).get("dial");
    if (qDial) $("dial-input").value = qDial;

    const creds = loadCreds();
    if (creds.ext && creds.pass) {
      connectLine(creds);
    } else {
      setLine("muted", "Offline", "Connect");
    }
  }

  boot().catch((e) => Vani.fail(e));
})();
