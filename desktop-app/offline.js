"use strict";
(async () => {
  const $ = (id) => document.getElementById(id);
  const api = window.vaniOffline;
  let state = null;

  function render() {
    if (!state) return;
    const waiting = state.phase === "waiting";
    const title = titleFor(state);
    if ($("title").textContent !== title) $("title").textContent = title; // it is a live region
    $("error").textContent = state.error;
    $("server").textContent = state.server;
    $("retry").disabled = !waiting;
    const seconds = Math.max(0, Math.ceil((state.retryAt - Date.now()) / 1000));
    $("next").textContent = waiting
      ? `Trying again in ${seconds} s. Attempts so far: ${state.attempt}.`
      : "Connecting…";
  }

  function titleFor(s) {
    if (s.code === "changed") return "The server's certificate has changed";
    if (s.code === "unverified") return "Confirm the server's certificate";
    return "This phone is not connected";
  }

  api.onState((next) => {
    state = next;
    render();
  });
  $("retry").addEventListener("click", () => api.retry());
  $("setup").addEventListener("click", () => api.openSetup());
  state = await api.getState();
  render();
  setInterval(render, 500);
})();
