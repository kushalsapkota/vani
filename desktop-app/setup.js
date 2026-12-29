"use strict";
(async () => {
  const $ = (id) => document.getElementById(id);
  const api = window.vaniSetup;
  let saved = { server: "", pin: null, phoneOpen: false };
  let tested = null;
  let testRun = 0;

  function say(text, kind) {
    $("message").textContent = text;
    $("message").className = kind || "";
  }

  function clearResult() {
    testRun += 1;
    tested = null;
    $("test").disabled = false;
    $("confirm").checked = false;
    for (const id of ["cert", "save", "restart"]) $(id).hidden = true;
    say("");
  }

  const needsConfirm = () => tested.trust === "unverified" || tested.trust === "changed";

  function show(result) {
    const changed = result.code === "changed";
    if (!result.ok && !changed) {
      say(result.error, "bad");
      $("address").focus();
      return;
    }
    tested = result;
    if (needsConfirm()) {
      say(changed ? "" : "Vani server found. Confirm its certificate to continue.");
      $("cert-title").textContent = changed ? "The server's certificate has changed" : "Confirm this is your server";
      $("cert-text").textContent = changed
        ? "This happens after the server is reinstalled. It also happens when another computer pretends to be the server. Ask your administrator before you accept it."
        : "The server uses its own certificate. Compare the fingerprint once; afterwards the phone connects only to this server.";
      $("cert-name").textContent = result.certificate.subject;
      $("cert-until").textContent = result.certificate.validTo;
      $("cert-print").textContent = result.certificate.fingerprint;
      $("old-row").hidden = !changed;
      $("cert-old").textContent = saved.pin || "";
      $("cert").hidden = false;
    } else {
      say("Vani server found. The connection works.", "good");
    }
    $("restart").hidden = !(saved.phoneOpen && (saved.server !== result.origin || needsConfirm()));
    $("save").hidden = false;
    $("save").disabled = needsConfirm();
  }

  $("address").addEventListener("input", clearResult);
  $("confirm").addEventListener("change", () => {
    $("save").disabled = !$("confirm").checked;
  });

  $("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    clearResult();
    const run = testRun;
    $("test").disabled = true;
    say("Testing the connection…");
    let result;
    try {
      result = await api.test($("address").value);
    } catch (_) {
      result = { ok: false, error: "The test could not run. Close this window and try again." };
    }
    if (run !== testRun) return; // the address was edited meanwhile
    $("test").disabled = false;
    show(result);
  });

  $("save").addEventListener("click", async () => {
    if (!tested) return;
    $("save").disabled = true;
    const fingerprint = needsConfirm() && $("confirm").checked ? tested.certificate.fingerprint : null;
    let reply;
    try {
      reply = await api.save(tested.origin, fingerprint);
    } catch (_) {
      reply = { ok: false, error: "The settings could not be saved. Try again." };
    }
    if (!reply.ok) {
      say(reply.error, "bad");
      $("save").disabled = false;
    }
  });

  saved = await api.get();
  if (!$("address").value) $("address").value = saved.server;
})();
