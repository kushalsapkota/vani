"use strict";
/* Shared state and helpers for the dashboard. Exposes window.C. */
(function () {
  const el = Vani.el;
  const $ = (id) => document.getElementById(id);

  const S = {
    status: null, triage: [], incidents: [], callbacks: [],
    incLimit: 200, cbLimit: 200, triageLimit: 0,
    listErrors: {}, loadedLists: false,
  };

  // Text: English is the key, console/ne.js holds the Nepali.
  function L(s, p) {
    let out = Vani.i18n.lang === "ne" && window.VANI_NE[s] !== undefined ? window.VANI_NE[s] : s;
    if (p) out = out.replace(/\{(\w+)\}/g, (m, k) => (p[k] === undefined ? m : String(p[k])));
    return out;
  }
  const L_ATTRS = [["lLabel", "aria-label"], ["lPlaceholder", "placeholder"], ["lTitle", "title"]];
  function translate(root) {
    root.querySelectorAll("[data-l]").forEach((n) => {
      if (!n.dataset.l) n.dataset.l = n.textContent.trim();
      Vani.setText(n, L(n.dataset.l));
    });
    L_ATTRS.forEach(([d, a]) => root.querySelectorAll("[" + "data-" + d.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase()) + "]")
      .forEach((n) => n.setAttribute(a, L(n.dataset[d]))));
  }

  // Rebuild a node only when its data changed, keeping focus on the same control.
  function fill(node, data, build) {
    const sig = Vani.i18n.lang + JSON.stringify(data);
    if (node._sig === sig) return;
    node._sig = sig;
    const a = document.activeElement;
    const f = a && node !== a && node.contains(a) ? a.dataset.f : null;
    const kids = [].concat(build()).filter(Boolean);
    node.replaceChildren(...kids);
    if (f) {
      const again = [...node.querySelectorAll("[data-f]")].find((n) => n.dataset.f === f && !n.disabled);
      (again || node.closest("[tabindex]") || $("main")).focus({ preventScroll: true });
    }
  }

  function btn(label, onclick, o = {}) {
    const cls = ["v-btn"];
    (o.kind || "").split(" ").filter(Boolean).forEach((k) => cls.push("v-btn--" + k));
    if (o.sm !== false) cls.push("v-btn--sm");
    const b = el("button", { type: "button", class: cls.join(" "), dataset: { f: o.f || label },
      disabled: o.disabled || null, title: o.title, "aria-label": o.aria }, L(label));
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const r = onclick(ev);
      if (r && r.then) Vani.busy(b, r).catch(Vani.fail);
    });
    return b;
  }

  // Run an action; show what went wrong; always refetch so the screen shows the truth.
  async function act(fn, okText) {
    try {
      const r = await fn();
      if (okText) Vani.toast(okText, { kind: "ok" });
      return r === undefined || r === null ? true : r;
    } catch (e) {
      Vani.fail(e);
      return null;
    } finally {
      refresh();
    }
  }
  const refresh = () => Vani.events.refresh().catch(() => {});

  // A settings change is only live once the phone system accepted it.
  function syncResult(res, okText) {
    const a = res && res.asterisk;
    if (a && (a.ok === false || (a.ok === undefined && a.reloaded === false && S.status && S.status.asterisk_installed))) {
      Vani.toast(L("Saved, but the phone system did not accept it: {m}", { m: a.message || "" }), { kind: "error" });
    } else Vani.toast(okText, { kind: "ok" });
  }

  const say = (t) => { $("live-region").textContent = ""; setTimeout(() => { $("live-region").textContent = t; }, 30); };
  const phoneNo = (n) => { const s = String(n || "").trim(); return !s || /^(unknown|anonymous|private|restricted)$/i.test(s) ? "" : s; };
  const caller = (n) => phoneNo(n) || L("Number hidden");
  const deskName = (ext) => {
    if (!ext) return "";
    const d = ((S.status || {}).extensions || []).find((e) => e.ext === String(ext));
    return d ? `${d.ext} ${d.name}` : String(ext);
  };

  const Player = {
    url: "",
    play(url, name) {
      const a = $("player-audio");
      if (this.url !== url) {
        this.url = url;
        a.src = url;
        $("player-name").textContent = name || "";
        a.playbackRate = Number($("player-speed").value);
      }
      $("player").hidden = false;
      a.play().catch((e) => {
        if (e.name !== "AbortError") Vani.toast(L("This recording could not be played. It may have been deleted, or the format is not supported."), { kind: "error" });
      });
    },
    pause() { $("player-audio").pause(); },
    toggle(url, name) {
      const a = $("player-audio");
      if (this.url === url && !a.paused) a.pause(); else this.play(url, name);
    },
    close() {
      const a = $("player-audio");
      a.pause(); a.removeAttribute("src"); a.load();
      this.url = ""; $("player").hidden = true;
    },
  };
  $("player-speed").addEventListener("change", (e) => { $("player-audio").playbackRate = Number(e.target.value); });
  $("player-audio").addEventListener("loadedmetadata", (e) => { e.target.playbackRate = Number($("player-speed").value); });
  $("player-close").addEventListener("click", () => Player.close());

  // Hand a number to the phone page without ever reloading one that may be in a call.
  let chan = null;
  try { chan = new BroadcastChannel("vani-phone"); } catch { /* very old browser */ }
  function dial(number) {
    const id = Math.random().toString(36).slice(2);
    return new Promise((resolve) => {
      if (!chan) return resolve(false);
      const done = (v) => { chan.removeEventListener("message", on); clearTimeout(t); resolve(v); };
      const on = (ev) => { if (ev.data && ev.data.type === "ack" && ev.data.id === id) done(true); };
      const t = setTimeout(() => done(false), 500);
      chan.addEventListener("message", on);
      chan.postMessage({ type: "dial", number, id });
    }).then(async (ok) => {
      if (ok) { Vani.toast(L("{n} is ready to dial on your phone page.", { n: number }), { kind: "ok" }); return; }
      const w = window.open("/phone?dial=" + encodeURIComponent(number), "_blank");
      const copied = await Vani.copy(number);
      Vani.toast(w ? L("Opened the phone page for {n}.", { n: number }) + (copied ? " " + L("The number is also copied.") : "")
        : L("The browser blocked the phone page. Call {n} from your desk phone.", { n: number }), { kind: w ? "ok" : "warn" });
    });
  }

  function field(label, control, hint) {
    const id = control.id || (control.id = "f" + Math.random().toString(36).slice(2, 9));
    return el("div", { class: "v-field" }, el("label", { class: "v-label", for: id }, L(label)), control, hint ? el("p", { class: "v-hint" }, L(hint)) : null);
  }
  const input = (o = {}) => el("input", { class: "v-input", autocomplete: "off", ...o });
  function select(options, value, o = {}) {
    const s = el("select", { class: "v-select", ...o }, ...options.map(([v, t]) => el("option", { value: v }, t)));
    if (value !== undefined && value !== null) {
      if (!options.some(([v]) => v === value)) s.append(el("option", { value }, String(value) || "–"));
      s.value = value;
    }
    return s;
  }
  const empty = (text) => el("div", { class: "v-empty" }, L(text));
  const emptyRow = (cols, text) => el("tr", {}, el("td", { colspan: String(cols), class: "v-muted" }, L(text)));

  window.C = { S, L, el, $, translate, fill, btn, act, refresh, syncResult, say, phoneNo, caller, deskName, Player, dial, field, input, select, empty, emptyRow, views: {} };
})();
