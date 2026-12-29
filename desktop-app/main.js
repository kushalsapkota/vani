"use strict";
const { app, BrowserWindow, Tray, Menu, dialog, ipcMain, powerMonitor, powerSaveBlocker, session } = require("electron");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { pathToFileURL } = require("url");
const core = require("./core");
const { probeServer } = require("./probe");

const ICON = path.join(__dirname, "icon.png");
const SETUP_PAGE = path.join(__dirname, "setup.html");
const OFFLINE_PAGE = path.join(__dirname, "offline.html");
const CONFIG_PATH = path.join(app.getPath("userData"), "vani-config.json");
const WATCH_INTERVAL_MS = 15000;
const RAISE_LIMIT_MS = 45000;

let config = null; // { server, pin, autostart } once set up
let mainWindow = null;
let setupWindow = null;
let tray = null;
let isQuitting = false;

let connection = { phase: "connecting", server: "", error: "", code: "", attempt: 0, retryAt: 0 };
let connectRun = 0; // a newer connect() makes older ones stop
let retryTimer = null;
let phoneLoaded = false;
let watchFailures = 0;
let raiseTimer = null;
let lastProbe = null; // what this process itself saw; setup can only trust that

// ---------- configuration ----------

function loadConfig() {
  try {
    return core.normalizeConfig(JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8")));
  } catch (_) {
    return null;
  }
}

function saveConfig(next) {
  // Write then rename, so a power cut cannot leave a half-written file.
  fs.mkdirSync(path.dirname(CONFIG_PATH), { recursive: true });
  const temp = `${CONFIG_PATH}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(next, null, 2), { mode: 0o600 });
  fs.renameSync(temp, CONFIG_PATH);
  config = next;
}

/** The file the user started. Packaged AppImage and portable builds run from a temporary copy. */
function launcherPath() {
  return process.env.APPIMAGE || process.env.PORTABLE_EXECUTABLE_FILE || process.execPath;
}

function applyAutostart() {
  if (!app.isPackaged || !config) return;
  try {
    if (process.platform === "linux") {
      // Electron's login-item API does nothing on Linux.
      const dir = path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "autostart");
      const file = path.join(dir, "vani-clean-phone-desktop.desktop");
      if (config.autostart) {
        fs.mkdirSync(dir, { recursive: true });
        fs.writeFileSync(file, core.autostartEntry(launcherPath()));
      } else {
        fs.rmSync(file, { force: true });
      }
    } else {
      app.setLoginItemSettings({ openAtLogin: config.autostart, path: launcherPath() });
    }
  } catch (err) {
    console.error("Could not change start at login:", err.message);
  }
}

// ---------- session security ----------

function secureSession() {
  const ses = session.defaultSession;
  ses.setCertificateVerifyProc((request, callback) => {
    callback(core.certificateVerdict(config, request.hostname, request.certificate && request.certificate.data));
  });
  ses.setPermissionRequestHandler((contents, permission, callback, details) => {
    const url = details.securityOrigin || details.requestingUrl || "";
    callback(
      isMainContents(contents) &&
        details.isMainFrame !== false &&
        core.permissionAllowed(config && config.server, permission, url, details.mediaTypes)
    );
  });
  ses.setPermissionCheckHandler((contents, permission, requestingOrigin, details) => {
    if (contents && !isMainContents(contents)) return false;
    const url = requestingOrigin || details.securityOrigin || details.requestingUrl || "";
    return core.permissionAllowed(config && config.server, permission, url, [details.mediaType]);
  });
}

function isMainContents(contents) {
  return Boolean(mainWindow && !mainWindow.isDestroyed() && contents === mainWindow.webContents);
}

app.on("web-contents-created", (_event, contents) => {
  const guard = (event) => {
    const allowed = isMainContents(contents) && config && core.sameOrigin(event.url, config.server);
    if (!allowed) event.preventDefault();
  };
  contents.on("will-navigate", guard);
  contents.on("will-redirect", (event) => {
    if (event.isMainFrame) guard(event);
  });
  contents.on("will-attach-webview", (event) => event.preventDefault());
  contents.setWindowOpenHandler(() => ({ action: "deny" }));
});

function senderIsPage(event, file) {
  const frame = event.senderFrame;
  return Boolean(frame && frame.parent === null && frame.url === pathToFileURL(file).href);
}

function senderIsServer(event) {
  const frame = event.senderFrame;
  return Boolean(
    frame && frame.parent === null && config && isMainContents(event.sender) && core.sameOrigin(frame.url, config.server)
  );
}

function requirePage(event, file) {
  if (!senderIsPage(event, file)) throw new Error("Not allowed");
}

// ---------- windows ----------

function pagePreferences(preload) {
  return {
    preload: path.join(__dirname, preload),
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    webSecurity: true,
    webviewTag: false,
    spellcheck: false,
  };
}

function createMainWindow() {
  mainWindow = new BrowserWindow({
    width: 460,
    height: 760,
    minWidth: 380,
    minHeight: 620,
    title: "Vani Clean Phone",
    icon: ICON,
    autoHideMenuBar: true,
    backgroundColor: "#10161d",
    webPreferences: {
      ...pagePreferences("preload.js"),
      // Hidden in the tray, the phone must stay registered and must ring
      // even if nobody has clicked in it since the computer started.
      backgroundThrottling: false,
      autoplayPolicy: "no-user-gesture-required",
    },
  });

  const contents = mainWindow.webContents;
  contents.on("did-fail-load", (_event, code, description, _url, isMainFrame) => {
    if (!isMainFrame || code === -3 || connection.phase === "waiting") return; // -3: superseded load
    connectionLost({ code: "network", error: `The phone page could not be loaded (${description || code}).` });
  });
  contents.on("did-navigate", (_event, url, status) => {
    if (!config || !core.sameOrigin(url, config.server)) return;
    if (status >= 500) {
      connectionLost({ code: "server-error", error: `The server reported a fault (${status}).` });
      return;
    }
    phoneLoaded = true;
    watchFailures = 0;
    setConnection({ phase: "connected", error: "", code: "", attempt: 0, retryAt: 0 });
  });
  contents.on("render-process-gone", (_event, details) => {
    if (isQuitting || details.reason === "clean-exit") return;
    connectionLost({ code: "crash", error: "The phone stopped unexpectedly and is being restarted." });
  });

  mainWindow.on("focus", () => mainWindow.flashFrame(false));
  mainWindow.on("close", (event) => {
    if (isQuitting) return;
    event.preventDefault(); // keep receiving calls from the tray
    mainWindow.hide();
  });
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

function showMain() {
  if (!app.isReady()) return;
  if (!mainWindow) {
    openSetup();
    return;
  }
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

// Setup has its own window, so opening it does not drop a call in progress.
function openSetup() {
  if (setupWindow) {
    setupWindow.show();
    setupWindow.focus();
    return;
  }
  setupWindow = new BrowserWindow({
    width: 520,
    height: 680,
    minWidth: 380,
    minHeight: 480,
    title: "Vani server",
    icon: ICON,
    autoHideMenuBar: true,
    backgroundColor: "#10161d",
    webPreferences: pagePreferences("setup-preload.js"),
  });
  setupWindow.on("closed", () => {
    setupWindow = null;
    if (!config && !isQuitting) app.quit(); // nothing to run without a server
  });
  setupWindow.loadFile(SETUP_PAGE);
}

function bringForwardForCall() {
  if (!mainWindow) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  // Windows may refuse focus to a background program. Staying on top and
  // flashing the taskbar keeps the call visible anyway.
  mainWindow.setAlwaysOnTop(true, "screen-saver");
  mainWindow.moveTop();
  mainWindow.focus();
  if (!mainWindow.isFocused()) mainWindow.flashFrame(true);
  clearTimeout(raiseTimer);
  raiseTimer = setTimeout(releaseFront, RAISE_LIMIT_MS);
}

function releaseFront() {
  clearTimeout(raiseTimer);
  if (!mainWindow) return;
  mainWindow.setAlwaysOnTop(false);
  mainWindow.flashFrame(false);
}

// ---------- connection ----------

function setConnection(change) {
  connection = { ...connection, server: config ? config.server : "", ...change };
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.webContents.send("connection-state", connection);
  updateTray();
}

async function connect() {
  if (!config || !mainWindow) return;
  const run = ++connectRun;
  clearTimeout(retryTimer);
  phoneLoaded = false;
  setConnection({ phase: "connecting", retryAt: 0 });
  // Check identity first: the page and its saved sign-in never reach another server.
  const result = await probeServer(config.server, { pin: config.pin });
  if (run !== connectRun || !mainWindow) return;
  if (result.ok && result.trust === "unverified") {
    const firstTime = connection.attempt === 0;
    connectionLost({ code: "unverified", error: "This server's certificate has not been confirmed on this computer yet." });
    if (firstTime) openSetup(); // not on every retry: that would keep taking focus
    return;
  }
  if (!result.ok) {
    connectionLost(result);
    return;
  }
  mainWindow.loadURL(`${config.server}/phone`).catch(() => {}); // did-fail-load reports it
}

function connectionLost({ code, error }) {
  if (!mainWindow || isQuitting) return;
  const run = ++connectRun;
  clearTimeout(retryTimer);
  phoneLoaded = false;
  const attempt = connection.attempt + 1;
  const wait = core.retryDelay(attempt) * 1000;
  setConnection({ phase: "waiting", code: code || "network", error, attempt, retryAt: Date.now() + wait });
  const url = pathToFileURL(OFFLINE_PAGE).href;
  if (mainWindow.webContents.isCrashed() || mainWindow.webContents.getURL() !== url) {
    mainWindow.loadFile(OFFLINE_PAGE).catch(() => {});
  }
  retryTimer = setTimeout(() => {
    if (run === connectRun) connect();
  }, wait);
}

// Once loaded, the page is never replaced because the web server is down:
// calls run between the page and Asterisk and may still be working.
async function watchServer() {
  if (!config || !phoneLoaded) return;
  const run = connectRun;
  const result = await probeServer(config.server, { pin: config.pin });
  if (run !== connectRun || !phoneLoaded) return;
  watchFailures = result.ok ? 0 : watchFailures + 1;
  const phase = watchFailures >= 2 ? "degraded" : "connected";
  if (phase !== connection.phase) setConnection({ phase, error: result.error || "", code: result.code || "" });
}

// ---------- tray ----------

const PHASE_TEXT = {
  connecting: "Connecting to the server",
  connected: "Phone page open",
  waiting: "Not connected, retrying",
  degraded: "Server web page not answering",
};

function updateTray() {
  const text = config ? PHASE_TEXT[connection.phase] : "Not set up";
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setTitle(connection.phase === "connected" ? "Vani Clean Phone" : `Vani Clean Phone: ${text}`);
  }
  if (!tray) return;
  tray.setToolTip(`Vani Clean Phone: ${text}`);
  tray.setContextMenu(
    Menu.buildFromTemplate([
      { label: text, enabled: false },
      { type: "separator" },
      { label: "Show phone", click: showMain },
      { label: "Reload phone…", enabled: Boolean(mainWindow), click: confirmReload },
      { label: "Server settings…", click: openSetup },
      {
        label: "Start when this computer starts",
        type: "checkbox",
        checked: Boolean(config && config.autostart),
        enabled: Boolean(config && app.isPackaged),
        click: (item) => {
          try {
            saveConfig({ ...config, autostart: item.checked });
            applyAutostart();
          } catch (err) {
            dialog.showErrorBox("Vani Clean Phone", `The setting could not be saved: ${err.message}`);
          }
          updateTray();
        },
      },
      { type: "separator" },
      { label: "Quit…", click: confirmQuit },
    ])
  );
}

async function confirm(message, detail, action) {
  const { response } = await dialog.showMessageBox({
    type: "warning",
    title: "Vani Clean Phone",
    message,
    detail,
    buttons: [action, "Cancel"],
    defaultId: 1,
    cancelId: 1,
    noLink: true,
  });
  return response === 0;
}

async function confirmReload() {
  if (!phoneLoaded || (await confirm("Reload the phone?", "Any call in progress on this computer will end.", "Reload"))) {
    connect();
  }
}

async function confirmQuit() {
  if (!config || (await confirm("Quit Vani Clean Phone?", "This computer will stop receiving calls until it is opened again.", "Quit"))) {
    app.quit();
  }
}

function createTray() {
  try {
    tray = new Tray(ICON);
    tray.on("click", showMain);
  } catch (err) {
    console.error("No system tray:", err.message); // opening the app again still shows the window
  }
  updateTray();
}

// ---------- messages from pages ----------

ipcMain.on("incoming-call", (event) => {
  if (senderIsServer(event)) bringForwardForCall();
});
ipcMain.on("call-ended", (event) => {
  if (senderIsServer(event)) releaseFront();
});

ipcMain.handle("offline-state", (event) => {
  requirePage(event, OFFLINE_PAGE);
  return { ...connection, now: Date.now() };
});
ipcMain.on("offline-retry", (event) => {
  if (senderIsPage(event, OFFLINE_PAGE) && connection.phase === "waiting") connect();
});
ipcMain.on("offline-setup", (event) => {
  if (senderIsPage(event, OFFLINE_PAGE)) openSetup();
});

ipcMain.handle("setup-get", (event) => {
  requirePage(event, SETUP_PAGE);
  return { server: config ? config.server : "", pin: config ? config.pin : null, phoneOpen: phoneLoaded };
});

ipcMain.handle("setup-test", async (event, address) => {
  requirePage(event, SETUP_PAGE);
  const saved = (() => {
    try {
      const { origin } = core.parseServerAddress(address);
      return config && config.server === origin ? config.pin : null;
    } catch (_) {
      return null;
    }
  })();
  lastProbe = null;
  const result = await probeServer(address, { pin: saved });
  lastProbe = result;
  return result;
});

ipcMain.handle("setup-save", (event, request) => {
  requirePage(event, SETUP_PAGE);
  const probe = lastProbe;
  if (!probe || !request || request.origin !== probe.origin) {
    return { ok: false, error: "Test the connection first." };
  }
  // A changed certificate is confirmed on the strength of the TLS handshake alone,
  // because the probe stops before asking an unknown server for a page.
  if (!probe.ok && probe.code !== "changed") return { ok: false, error: probe.error };
  const seen = probe.certificate ? probe.certificate.fingerprint : null;
  let pin = null;
  if (probe.trust === "pinned") pin = seen;
  if (probe.trust === "unverified" || probe.trust === "changed") {
    if (!seen || request.confirmedFingerprint !== seen) {
      return { ok: false, error: "Confirm the certificate fingerprint first." };
    }
    pin = seen;
  }
  const previous = config;
  try {
    saveConfig({ version: 2, server: probe.origin, pin, autostart: previous ? previous.autostart : true });
  } catch (err) {
    return { ok: false, error: `The settings could not be saved: ${err.message}` };
  }
  applyAutostart();
  if (previous && (previous.server !== config.server || previous.pin !== config.pin)) {
    // Chromium caches certificate decisions; only a fresh process forgets them.
    isQuitting = true;
    app.relaunch({ execPath: launcherPath() });
    app.exit(0);
    return { ok: true };
  }
  if (!mainWindow) {
    createMainWindow();
    connect();
  } else if (!phoneLoaded) {
    connect();
  }
  setImmediate(() => setupWindow && setupWindow.close());
  return { ok: true };
});

// ---------- start ----------

if (!app.requestSingleInstanceLock()) {
  app.exit(0); // the running copy receives "second-instance" and shows itself
} else {
  app.on("second-instance", showMain);
  // Also reached at log-out and shutdown, which hiding to the tray must not block.
  app.on("before-quit", () => {
    isQuitting = true;
  });
  app.on("window-all-closed", () => {
    if (!config) app.quit();
  });

  app.whenReady().then(() => {
    app.setAppUserModelId("np.gov.nepalpolice.vani.phone"); // needed for Windows notifications
    // The default menu has reload and close shortcuts that would drop a call.
    if (process.platform !== "darwin") Menu.setApplicationMenu(null);
    config = loadConfig();
    secureSession();
    applyAutostart();
    if (config) {
      createMainWindow();
      connect();
    } else {
      openSetup();
    }
    createTray();
    powerSaveBlocker.start("prevent-app-suspension");
    powerMonitor.on("resume", () => {
      if (connection.phase === "waiting") connect();
    });
    setInterval(watchServer, WATCH_INTERVAL_MS);
  });
}
