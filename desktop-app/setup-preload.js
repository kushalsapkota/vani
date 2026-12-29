"use strict";
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("vaniSetup", {
  get: () => ipcRenderer.invoke("setup-get"),
  test: (address) => ipcRenderer.invoke("setup-test", String(address)),
  save: (origin, confirmedFingerprint) => ipcRenderer.invoke("setup-save", { origin, confirmedFingerprint }),
});
