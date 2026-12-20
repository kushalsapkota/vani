/* Vani Clean Phone — WebRTC SIP Softphone with Preset & Custom Call Forwarding */

let ua = null;
let currentSession = null;
let timerInterval = null;
let callSeconds = 0;
let ringInterval = null;
let presets = [];
let transferMode = "blind"; // "blind" | "conference"
let activePeerNumber = "";
let callHistory = JSON.parse(localStorage.getItem("vani_call_history") || "[]");
let watchdogTimer = null;
let wakeLock = null;
let manualDisconnect = false;

async function acquireWakeLock() {
  if (!("wakeLock" in navigator)) return;
  try {
    wakeLock = await navigator.wakeLock.request("screen");
  } catch (_) {}
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && !manualDisconnect) {
    acquireWakeLock();
  }
});

function notifyIncomingOS(caller) {
  if ("Notification" in window && Notification.permission === "granted") {
    try {
      const n = new Notification("Vani 100 — Incoming Call", {
        body: `Caller: ${caller}`,
        icon: "/icon-192.png",
        requireInteraction: true,
      });
      n.onclick = () => {
        window.focus();
        n.close();
      };
    } catch (_) {}
  }
}

function copyNumber(num) {
  const clean = String(num || "").trim();
  if (!clean) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(clean).then(
      () => toast(`Copied ${clean} to clipboard`),
      () => toast(`Number: ${clean}`)
    );
  } else {
    toast(`Number: ${clean}`);
  }
}

function addCallHistory(number, direction, durationSec) {
  callHistory.unshift({
    number: number || "Unknown",
    direction,
    durationSec: durationSec || 0,
    time: new Date().toLocaleTimeString(),
  });
  callHistory = callHistory.slice(0, 30);
  localStorage.setItem("vani_call_history", JSON.stringify(callHistory));
  renderCallHistory();
}

function renderCallHistory() {
  const root = $("call-history-list");
  if (!root) return;
  if (!callHistory.length) {
    root.innerHTML = `<div class="sub">No calls recorded yet.</div>`;
    return;
  }
  root.innerHTML = callHistory
    .map(
      (h) => `
      <div class="history-row">
        <div>
          <div class="history-num">${h.direction === "IN" ? "&#8601;" : "&#8599;"} ${h.number}</div>
          <div class="history-meta">${h.time} &bull; ${h.durationSec}s</div>
        </div>
        <div class="history-actions">
          <button class="chip-btn" onclick="window._copyHist('${h.number}')">Copy</button>
          <button class="chip-btn" onclick="window._dialPreset('${h.number}')">Call</button>
        </div>
      </div>
    `
    )
    .join("");
}

window._copyHist = (num) => copyNumber(num);

window._setTransferMode = (mode) => {
  transferMode = mode;
  $("mode-blind").classList.toggle("active", mode === "blind");
  $("mode-conf").classList.toggle("active", mode === "conference");
  $("btn-fwd-custom").textContent = mode === "conference" ? "Add 3-Way" : "Transfer";
};

const $ = (id) => document.getElementById(id);

function toast(msg) {
  const el = $("phone-toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => {
    el.style.display = "none";
  }, 3000);
}

function playRingtone(on) {
  if (!on) {
    clearInterval(ringInterval);
    ringInterval = null;
    return;
  }
  if (ringInterval) return;
  const beep = () => {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 440;
      gain.gain.value = 0.08;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      setTimeout(() => {
        osc.stop();
        ctx.close();
      }, 350);
    } catch (_) {}
  };
  beep();
  ringInterval = setInterval(beep, 1400);
}

function startTimer() {
  callSeconds = 0;
  $("call-timer").textContent = "00:00";
  clearInterval(timerInterval);
  timerInterval = setInterval(() => {
    callSeconds += 1;
    const m = String(Math.floor(callSeconds / 60)).padStart(2, "0");
    const s = String(callSeconds % 60).padStart(2, "0");
    $("call-timer").textContent = `${m}:${s}`;
  }, 1000);
}

function stopTimer() {
  clearInterval(timerInterval);
  timerInterval = null;
}

function showPanel(mode) {
  $("incoming-panel").classList.toggle("hidden", mode !== "incoming");
  $("active-panel").classList.toggle("hidden", mode !== "active");
  $("dialer-panel").classList.toggle("hidden", mode !== "idle");
}

function attachAudio(session) {
  if (!session.connection) return;
  const playTracks = (stream) => {
    const audio = $("remote-audio");
    audio.srcObject = stream;
    audio.play().catch(() => {});
  };
  const receivers = session.connection.getReceivers ? session.connection.getReceivers() : [];
  const tracks = receivers.map((r) => r.track).filter(Boolean);
  if (tracks.length) {
    playTracks(new MediaStream(tracks));
  }
  session.connection.ontrack = (ev) => {
    if (ev.streams && ev.streams[0]) {
      playTracks(ev.streams[0]);
    } else if (ev.track) {
      playTracks(new MediaStream([ev.track]));
    }
  };
}

function bindSession(session, peerLabel, direction) {
  currentSession = session;
  activePeerNumber = peerLabel;
  $("active-peer").textContent = peerLabel;

  session.on("accepted", () => {
    playRingtone(false);
    showPanel("active");
    startTimer();
    attachAudio(session);
  });

  session.on("confirmed", () => {
    playRingtone(false);
    showPanel("active");
    attachAudio(session);
  });

  session.on("peerconnection", (e) => {
    e.peerconnection.ontrack = (ev) => {
      const audio = $("remote-audio");
      audio.srcObject = ev.streams && ev.streams[0] ? ev.streams[0] : new MediaStream([ev.track]);
      audio.play().catch(() => {});
    };
  });

  const cleanup = () => {
    playRingtone(false);
    addCallHistory(peerLabel, direction, callSeconds);
    stopTimer();
    currentSession = null;
    $("btn-mute").textContent = "Mute";
    $("btn-hold").textContent = "Hold";
    showPanel("idle");
  };

  session.on("ended", cleanup);
  session.on("failed", (e) => {
    toast(`Call ended: ${e.cause || "Failed"}`);
    cleanup();
  });
}

async function forwardCall(target) {
  const num = String(target || "").trim();
  if (!num) {
    toast("Enter a number first");
    return;
  }
  if (!currentSession) {
    toast("No active call");
    return;
  }
  if (transferMode === "conference") {
    const res = await fetch("/api/calls/conference", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ext: $("sip-ext").value.trim(), target: num }),
    });
    const data = await res.json();
    toast(`3-Way Conference started with ${num} (${data.room})`);
    return;
  }
  const host = $("sip-host").value.trim() || window.location.hostname;
  try {
    currentSession.refer(`sip:${num}@${host}`);
    toast(`Blind forwarding call to ${num}...`);
  } catch (_) {
    const res = await fetch("/api/calls/transfer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ext: $("sip-ext").value.trim(), target: num }),
    });
    const data = await res.json();
    toast(data.redirected ? `Forwarded to ${num}` : data.message);
  }
}

async function loadPresets() {
  try {
    const res = await fetch("/api/forward-presets");
    const data = await res.json();
    presets = data.forward_presets || [];
    renderPresets();
  } catch (_) {}
}

function renderPresets() {
  const fwdEl = $("fwd-presets");
  const idleEl = $("idle-presets");
  fwdEl.innerHTML = presets
    .map(
      (p) =>
        `<button class="preset-btn" onclick="window._fwdPreset('${p.target_number}')"><strong>${p.target_number}</strong>${p.label}</button>`
    )
    .join("");
  idleEl.innerHTML = presets
    .map(
      (p) =>
        `<button class="preset-btn" onclick="window._dialPreset('${p.target_number}')"><strong>${p.target_number}</strong>${p.label}</button>`
    )
    .join("");
}

window._fwdPreset = (num) => forwardCall(num);
window._dialPreset = (num) => {
  $("dial-input").value = num;
  $("btn-call").click();
};

function connectSip() {
  if (typeof JsSIP === "undefined") {
    toast("JsSIP library not loaded");
    return;
  }
  manualDisconnect = false;
  const ext = $("sip-ext").value.trim();
  const pass = $("sip-pass").value;
  const host = $("sip-host").value.trim() || window.location.hostname;
  const wsPort = $("sip-ws-port").value.trim() || "8088";
  const proto = window.location.protocol === "https:" ? "wss" : "ws";

  localStorage.setItem("vani_sip_creds", JSON.stringify({ ext, pass, host, wsPort }));
  if ("Notification" in window && Notification.permission === "default") {
    Notification.requestPermission().catch(() => {});
  }
  acquireWakeLock();

  if (ua) ua.stop();

  const socket = new JsSIP.WebSocketInterface(`${proto}://${host}:${wsPort}/ws`);
  ua = new JsSIP.UA({
    sockets: [socket],
    uri: `sip:${ext}-web@${host}`,
    authorization_user: ext,
    password: pass,
    register: true,
    register_expires: 120,
    connection_recovery_min_interval: 2,
    connection_recovery_max_interval: 15,
  });

  clearInterval(watchdogTimer);
  watchdogTimer = setInterval(() => {
    if (manualDisconnect || !ua) return;
    if (!ua.isConnected()) {
      $("reg-status").textContent = "Reconnecting...";
      $("reg-status").style.color = "#fcd34d";
      try {
        ua.start();
      } catch (_) {}
    } else if (!ua.isRegistered()) {
      try {
        ua.register();
      } catch (_) {}
    }
  }, 15000);

  ua.on("registered", () => {
    $("reg-status").textContent = `Online • Ext ${ext}`;
    $("reg-status").style.color = "#6ee7b7";
    $("btn-connect").disabled = true;
    $("btn-disconnect").disabled = false;
    $("account-panel").classList.add("hidden");
    toast(`Connected as Ext ${ext}`);
  });

  ua.on("registrationFailed", (e) => {
    $("reg-status").textContent = `Auth Failed (${e.cause})`;
    $("reg-status").style.color = "#fda4af";
    toast(`SIP Registration failed: ${e.cause}`);
  });

  ua.on("disconnected", () => {
    $("reg-status").textContent = "Disconnected";
    $("reg-status").style.color = "#94a3b8";
    $("btn-connect").disabled = false;
    $("btn-disconnect").disabled = true;
  });

  ua.on("newRTCSession", (data) => {
    const session = data.session;
    if (session.direction === "incoming") {
      if (currentSession) {
        session.terminate({ status_code: 486 });
        return;
      }
      const caller = session.remote_identity.display_name || session.remote_identity.uri.user || "Caller";
      $("incoming-caller").textContent = caller;
      bindSession(session, caller, "IN");
      showPanel("incoming");
      playRingtone(true);
      notifyIncomingOS(caller);
      if (window.vaniDesktop && window.vaniDesktop.notifyIncoming) {
        window.vaniDesktop.notifyIncoming();
      }
    }
  });

  ua.start();
}

$("btn-connect").addEventListener("click", connectSip);
$("btn-disconnect").addEventListener("click", () => {
  manualDisconnect = true;
  clearInterval(watchdogTimer);
  if (ua) ua.stop();
});
$("btn-settings-toggle").addEventListener("click", () => {
  $("account-panel").classList.toggle("hidden");
});

$("btn-answer").addEventListener("click", () => {
  if (!currentSession) return;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("Mic blocked on HTTP! Open https://<server-ip>:8443/phone");
    return;
  }
  copyNumber(activePeerNumber);
  currentSession.answer({ mediaConstraints: { audio: true, video: false } });
});
$("btn-copy-incoming").addEventListener("click", () => copyNumber(activePeerNumber));
$("btn-copy-active").addEventListener("click", () => copyNumber(activePeerNumber));
$("btn-clear-history").addEventListener("click", () => {
  callHistory = [];
  localStorage.removeItem("vani_call_history");
  renderCallHistory();
});
$("btn-reject").addEventListener("click", () => {
  if (!currentSession) return;
  currentSession.terminate({ status_code: 486 });
});
$("btn-hangup").addEventListener("click", () => {
  if (currentSession) currentSession.terminate();
});
$("btn-mute").addEventListener("click", () => {
  if (!currentSession) return;
  const muted = currentSession.isMuted().audio;
  if (muted) {
    currentSession.unmute({ audio: true });
    $("btn-mute").textContent = "Mute";
  } else {
    currentSession.mute({ audio: true });
    $("btn-mute").textContent = "Unmute";
  }
});
$("btn-hold").addEventListener("click", () => {
  if (!currentSession) return;
  const held = currentSession.isOnHold().local;
  if (held) {
    currentSession.unhold();
    $("btn-hold").textContent = "Hold";
  } else {
    currentSession.hold();
    $("btn-hold").textContent = "Resume";
  }
});

$("btn-fwd-custom").addEventListener("click", () => {
  forwardCall($("fwd-custom-num").value);
});

$("btn-call").addEventListener("click", () => {
  if (!ua || !ua.isRegistered()) {
    toast("Connect SIP account first");
    $("account-panel").classList.remove("hidden");
    return;
  }
  const target = $("dial-input").value.trim();
  if (!target) return;
  const host = $("sip-host").value.trim() || window.location.hostname;
  const session = ua.call(`sip:${target}@${host}`, {
    mediaConstraints: { audio: true, video: false },
  });
  bindSession(session, target, "OUT");
  showPanel("active");
});

document.querySelectorAll(".key").forEach((k) => {
  k.addEventListener("click", () => {
    $("dial-input").value += k.dataset.k;
    if (currentSession) {
      try {
        currentSession.sendDTMF(k.dataset.k);
      } catch (_) {}
    }
  });
});

$("btn-backspace").addEventListener("click", () => {
  const v = $("dial-input").value;
  $("dial-input").value = v.slice(0, -1);
});

$("btn-add-preset").addEventListener("click", async () => {
  const label = $("new-preset-label").value.trim();
  const target_number = $("new-preset-num").value.trim();
  if (!label || !target_number) return;
  await fetch("/api/forward-presets", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ label, target_number }),
  });
  $("new-preset-label").value = "";
  $("new-preset-num").value = "";
  toast(`Added preset ${target_number}`);
  await loadPresets();
});

$("sip-host").value = window.location.hostname || "localhost";
$("sip-ws-port").value = window.location.protocol === "https:" ? "8089" : "8088";
renderCallHistory();
loadPresets();

// Auto-connect 24/7 using saved credentials
try {
  const saved = JSON.parse(localStorage.getItem("vani_sip_creds") || "null");
  if (saved && saved.ext && saved.pass) {
    $("sip-ext").value = saved.ext;
    $("sip-pass").value = saved.pass;
    if (saved.host) $("sip-host").value = saved.host;
    if (saved.wsPort) $("sip-ws-port").value = saved.wsPort;
    setTimeout(connectSip, 400);
  }
} catch (_) {}

// Register Service Worker for native PWA installation (Windows / Linux / Android)
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

let deferredPrompt = null;
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  deferredPrompt = e;
  $("btn-install-pwa").classList.remove("hidden");
});

$("btn-install-pwa").addEventListener("click", async () => {
  if (!deferredPrompt) return;
  deferredPrompt.prompt();
  await deferredPrompt.userChoice;
  deferredPrompt = null;
  $("btn-install-pwa").classList.add("hidden");
});
