const { app, BrowserWindow, Tray, Menu, ipcMain, session } = require("electron");
const fs = require("fs");
const path = require("path");

let mainWindow = null;
let tray = null;
let isQuitting = false;

const CONFIG_PATH = path.join(app.getPath("userData"), "vani-config.json");

function loadConfig() {
  try {
    return JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8"));
  } catch (_) {
    return { serverIp: "localhost" };
  }
}

function saveConfig(cfg) {
  fs.mkdirSync(path.dirname(CONFIG_PATH), { recursive: true });
  fs.writeFileSync(CONFIG_PATH, JSON.stringify(cfg, null, 2));
}

function getPhoneUrl(serverIp) {
  const ip = (serverIp || "localhost").trim();
  if (ip === "localhost" || ip === "127.0.0.1") {
    return `http://${ip}:8080/phone`;
  }
  return `https://${ip}:8443/phone`;
}

// Single instance lock so operators don't accidentally open duplicate phones
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow) {
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

// Trust Vani's self-signed LAN TLS/WSS certificate automatically
app.on("certificate-error", (event, _webContents, _url, _error, _cert, callback) => {
  event.preventDefault();
  callback(true);
});

function createWindow() {
  const cfg = loadConfig();

  mainWindow = new BrowserWindow({
    width: 460,
    height: 760,
    minWidth: 380,
    minHeight: 620,
    title: "Vani Clean Phone — Nepal Police",
    icon: path.join(__dirname, "icon.png"),
    autoHideMenuBar: true,
    backgroundColor: "#070b14",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  // Always allow microphone & notifications for WebRTC calls
  session.defaultSession.setPermissionRequestHandler((_wc, permission, callback) => {
    if (permission === "media" || permission === "notifications" || permission === "clipboard-read") {
      callback(true);
    } else {
      callback(false);
    }
  });

  const targetUrl = getPhoneUrl(cfg.serverIp);
  mainWindow.loadURL(targetUrl).catch(() => {
    mainWindow.loadFile(path.join(__dirname, "setup.html"));
  });

  mainWindow.webContents.on("did-fail-load", (_e, _code, _desc, validatedURL) => {
    if (!validatedURL.startsWith("file://")) {
      mainWindow.loadFile(path.join(__dirname, "setup.html"));
    }
  });

  // Minimize to System Tray on close for 24/7 operation
  mainWindow.on("close", (event) => {
    if (!isQuitting) {
      event.preventDefault();
      mainWindow.hide();
    }
  });
}

function createTray() {
  tray = new Tray(path.join(__dirname, "icon.png"));
  const menu = Menu.buildFromTemplate([
    {
      label: "Show Vani Clean Phone",
      click: () => {
        if (mainWindow) {
          mainWindow.show();
          mainWindow.focus();
        }
      },
    },
    {
      label: "Change Vani Server IP",
      click: () => {
        if (mainWindow) {
          mainWindow.loadFile(path.join(__dirname, "setup.html"));
          mainWindow.show();
        }
      },
    },
    { type: "separator" },
    {
      label: "Quit Completely",
      click: () => {
        isQuitting = true;
        app.quit();
      },
    },
  ]);
  tray.setToolTip("Vani Clean Phone (24/7 Active)");
  tray.setContextMenu(menu);
  tray.on("click", () => {
    if (mainWindow) {
      mainWindow.show();
      mainWindow.focus();
    }
  });
}

ipcMain.on("incoming-call", () => {
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
  }
});

ipcMain.handle("get-server-ip", () => loadConfig().serverIp);

ipcMain.handle("set-server-ip", (_ev, ip) => {
  const clean = String(ip || "localhost").trim() || "localhost";
  saveConfig({ serverIp: clean });
  if (mainWindow) {
    mainWindow.loadURL(getPhoneUrl(clean));
  }
  return clean;
});

app.whenReady().then(() => {
  // Enable auto-start on Windows/Linux login when packaged
  if (app.isPackaged) {
    app.setLoginItemSettings({ openAtLogin: true });
  }
  createWindow();
  createTray();
});
