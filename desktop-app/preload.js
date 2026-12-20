const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("vaniDesktop", {
  notifyIncoming: () => ipcRenderer.send("incoming-call"),
  getServerIp: () => ipcRenderer.invoke("get-server-ip"),
  setServerIp: (ip) => ipcRenderer.invoke("set-server-ip", ip),
});
