"use strict";
const { contextBridge, ipcRenderer } = require("electron");

// The main process checks the sender again; this only decides what a page can see.
if (location.protocol === "file:") {
  contextBridge.exposeInMainWorld("vaniOffline", {
    getState: () => ipcRenderer.invoke("offline-state"),
    onState: (listener) => {
      ipcRenderer.on("connection-state", (_event, state) => listener(state));
    },
    retry: () => ipcRenderer.send("offline-retry"),
    openSetup: () => ipcRenderer.send("offline-setup"),
  });
} else {
  contextBridge.exposeInMainWorld("vaniDesktop", {
    notifyIncoming: () => ipcRenderer.send("incoming-call"),
    callEnded: () => ipcRenderer.send("call-ended"),
  });
}
