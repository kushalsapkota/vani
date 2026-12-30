"use strict";
/* Wallboard. Rule for every figure: show a number only when the server really said so.
   Unknown is "–", never 0, because "0 waiting" on a wall means "nobody needs help". */
(() => {
  const STALE = 12;       // s without good data: the alarm band appears
  const BLANK = 60;       // s without good data: old figures are removed
  const LONG_WAIT = 20;   // s a caller may wait before the tile turns red
  const LIST_EVERY = 30;  // s between refreshes of the lists that events also refresh

  Vani.i18n.register({
    en: {
      "wall.title": "Nepal Police · 100 Control Room", "wall.fullscreen": "Full screen", "wall.now": "Now",
      "wall.services": "Services", "wall.desks": "Desks",
      "wall.waiting": "Calls waiting", "wall.longest": "Longest wait", "wall.freedesks": "Desks free",
      "wall.critical": "Critical incidents", "wall.callbacks": "Callbacks pending",
      "wall.rate": "Answered today", "wall.rate.last": "Answered, last {n}",
      "wall.live": "Live, updated {time}", "wall.notlive": "Not live, last data {time}", "wall.nodata": "No data yet",
      "wall.unknown": "Not known", "wall.nowait": "Nobody is waiting", "wall.lastknown": "Not known. Last known: {n} waiting",
      "wall.waitunknown": "{n} with unknown waiting time", "wall.simulated": "{n} simulated",
      "wall.ofdesks": "of {n} desks", "wall.oldest": "Oldest {time}",
      "wall.none": "None open", "wall.nonepending": "None pending", "wall.of": "{a} of {n}, {m} missed", "wall.nocalls": "No finished calls yet",
      "wall.free": "Free", "wall.busy": "Busy", "wall.offline": "Offline", "wall.svcwait": "{n} waiting",
      "wall.svcnone": "NO DESK FREE", "wall.svcoff": "Service switched off", "wall.svcempty": "NO DESK ASSIGNED",
      "wall.svclost": "STATUS NOT KNOWN", "wall.svcunknown": "{n} unknown",
      "wall.s.IDLE": "Free", "wall.s.BUSY": "On call", "wall.s.RINGING": "Ringing", "wall.s.OFFLINE": "Offline",
      "wall.s.OFF": "Disabled", "wall.s.UNKNOWN": "Unknown?",
      "wall.b.never": "NO LIVE DATA", "wall.b.never.t": "This screen has not received any data from the server yet.",
      "wall.b.down": "SERVER DOWN", "wall.b.down.t": "The Vani server does not answer. Last data {time}, {age} ago. Check the phones directly.",
      "wall.b.down.never": "The Vani server does not answer. Check the phones directly.",
      "wall.b.stale": "DATA IS OLD", "wall.b.stale.t": "The server answers but sends no new figures. Last data {time}, {age} ago.",
      "wall.b.auth": "SIGNED OUT", "wall.b.auth.t": "Sign in again on this screen to get live figures.",
      "wall.b.pbx": "DESK STATUSES NOT LIVE", "wall.b.pbx.t": "The phone system does not answer the server. Emergency calls may not be arriving. Check the phones directly.",
      "wall.b.fault": "SERVER FAULT", "wall.b.fault.t": "The server reports a failure: {what}.",
      "wall.b.none": "NO DESK AVAILABLE", "wall.b.offline.t": "Every desk is offline. Emergency calls cannot be answered.",
      "wall.b.busy.t": "Every desk is busy or offline. New emergency calls will wait.",
      "wall.b.wait.t": "{n} waiting, and every desk is busy or offline.",
      "wall.b.warn": "Needs attention", "wall.b.warn.t": "{what}", "wall.b.sim": "No phone system on this server",
      "wall.b.sim.t": "Desk status is simulated. Real calls are not received here.",
      "wall.sound": "Alert sound", "wall.active": "Active calls", "wall.todaysum": "Today summary",
      "wall.todaylines": "Today by line", "wall.topdesks": "Top desks today", "wall.talking": "Talking"
    },
    ne: {
      "wall.title": "नेपाल प्रहरी · १०० नियन्त्रण कक्ष", "wall.fullscreen": "पूरा स्क्रिन", "wall.now": "अहिले",
      "wall.services": "सेवाहरू", "wall.desks": "डेस्कहरू",
      "wall.waiting": "पर्खिरहेका कल", "wall.longest": "सबैभन्दा लामो पर्खाइ", "wall.freedesks": "खाली डेस्क",
      "wall.critical": "अति गम्भीर घटना", "wall.callbacks": "फिर्ता कल बाँकी",
      "wall.rate": "आज उठाइएका कल", "wall.rate.last": "उठाइएका, पछिल्ला {n}",
      "wall.live": "प्रत्यक्ष, अद्यावधिक {time}", "wall.notlive": "प्रत्यक्ष छैन, अन्तिम {time}", "wall.nodata": "अहिलेसम्म डाटा छैन",
      "wall.unknown": "थाहा छैन", "wall.nowait": "कोही पर्खिरहेको छैन", "wall.lastknown": "थाहा छैन। अन्तिम जानकारी: {n} पर्खिरहेका",
      "wall.waitunknown": "{n} को पर्खाइ समय थाहा छैन", "wall.simulated": "{n} अभ्यास कल",
      "wall.ofdesks": "कुल {n} डेस्कमध्ये", "wall.oldest": "पुरानो {time}",
      "wall.none": "कुनै खुला छैन", "wall.nonepending": "कुनै बाँकी छैन", "wall.of": "{n} मध्ये {a}, {m} छुटे", "wall.nocalls": "कुनै कल सकिएको छैन",
      "wall.free": "खाली", "wall.busy": "व्यस्त", "wall.offline": "अफलाइन", "wall.svcwait": "{n} पर्खिरहेका",
      "wall.svcnone": "खाली डेस्क छैन", "wall.svcoff": "सेवा बन्द छ", "wall.svcempty": "डेस्क तोकिएको छैन",
      "wall.svclost": "अवस्था थाहा छैन", "wall.svcunknown": "{n} अज्ञात",
      "wall.s.IDLE": "खाली", "wall.s.BUSY": "कलमा", "wall.s.RINGING": "घन्टी बज्दै", "wall.s.OFFLINE": "अफलाइन",
      "wall.s.OFF": "निष्क्रिय", "wall.s.UNKNOWN": "अज्ञात?",
      "wall.b.never": "प्रत्यक्ष डाटा छैन", "wall.b.never.t": "यस स्क्रिनले सर्भरबाट अहिलेसम्म कुनै डाटा पाएको छैन।",
      "wall.b.down": "सर्भर बन्द छ", "wall.b.down.t": "Vani सर्भरले जवाफ दिएको छैन। अन्तिम डाटा {time}, {age} अघि। फोनहरू सिधै जाँच्नुहोस्।",
      "wall.b.down.never": "Vani सर्भरले जवाफ दिएको छैन। फोनहरू सिधै जाँच्नुहोस्।",
      "wall.b.stale": "डाटा पुरानो छ", "wall.b.stale.t": "सर्भर चलिरहेको छ तर नयाँ डाटा आएको छैन। अन्तिम डाटा {time}, {age} अघि।",
      "wall.b.auth": "साइन आउट भयो", "wall.b.auth.t": "प्रत्यक्ष डाटाका लागि यस स्क्रिनमा फेरि साइन इन गर्नुहोस्।",
      "wall.b.pbx": "डेस्कको अवस्था प्रत्यक्ष छैन", "wall.b.pbx.t": "फोन प्रणालीले सर्भरलाई जवाफ दिएको छैन। आपतकालीन कल नआइरहेको हुन सक्छ। फोनहरू सिधै जाँच्नुहोस्।",
      "wall.b.fault": "सर्भरमा खराबी", "wall.b.fault.t": "सर्भरले खराबी जनाएको छ: {what}।",
      "wall.b.none": "कुनै डेस्क उपलब्ध छैन", "wall.b.offline.t": "सबै डेस्क अफलाइन छन्। आपतकालीन कल उठाउन सकिँदैन।",
      "wall.b.busy.t": "सबै डेस्क व्यस्त वा अफलाइन छन्। नयाँ आपतकालीन कलले पर्खनुपर्नेछ।",
      "wall.b.wait.t": "{n} कल पर्खिरहेका छन्, र सबै डेस्क व्यस्त वा अफलाइन छन्।",
      "wall.b.warn": "ध्यान दिनुहोस्", "wall.b.warn.t": "{what}", "wall.b.sim": "यस सर्भरमा फोन प्रणाली छैन",
      "wall.b.sim.t": "डेस्कको अवस्था अभ्यासका लागि हो। यहाँ वास्तविक कल आउँदैन।",
      "wall.sound": "चेतावनी ध्वनि", "wall.active": "लाइभ कल", "wall.todaysum": "आजको सारांश",
      "wall.todaylines": "आज लाइन अनुसार", "wall.topdesks": "आजका सक्रिय डेस्क", "wall.talking": "कुराकानीमा"
    }
  });

  const t = Vani.t;
  const $ = (id) => document.getElementById(id);
  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const now = () => Vani.time.now();

  let status = null;      // last good /api/status
  let gotAt = 0;          // performance.now() when it came: immune to clock changes on this PC
  let cause = "";         // why data stopped: "down" | "auth" | "stale"
  let probing = false;
  let incidents = null;   // open critical incidents, or null = not known
  let callbacks = null;   // pending callbacks, or null = not known

  // ---------- what the figures mean ----------

  /** "ok", "lost" (statuses are not live) or "none" (no phone system: the simulator owns the desks). */
  function phoneSystem(d) {
    const m = d.monitor;
    if (m && m.synced) return "ok";
    if (d.asterisk_installed) return d.ami_synced && !m ? "ok" : "lost";
    return m && m.mode && m.mode !== "off" ? "lost" : "none"; // Asterisk may run on another host
  }

  const WAITING = (c) => c.kind === "inbound" && c.state !== "TALKING";
  const TALKING = (c) => c.state === "TALKING";

  function talkingCalls(d, pbx) {
    if (pbx === "lost") return [];
    const extNames = new Map((d.extensions || []).map((e) => [String(e.ext), e.name || ""]));
    if (pbx === "ok" && d.monitor) {
      return (d.monitor.calls || []).filter(TALKING).map((c) => {
        const ext = String(c.answered_by || c.desk || c.ext || "");
        return {
          id: String(c.call_id || c.uid || ext + ":" + (c.caller || "")),
          ext,
          desk: ext && extNames.get(ext) ? `${ext} ${extNames.get(ext)}` : ext || t("wall.talking"),
          caller: String(c.caller || ""),
          service: String(c.dialed || ""),
          since: num(c.answered_at) ?? num(c.talking_since) ?? (num(c.duration_sec) === null ? null : now() - c.duration_sec),
        };
      });
    }
    return (d.active_calls || []).filter((c) => c.status === "ANSWERED").map((c) => {
      const ext = String(c.answered_by || "");
      return {
        id: String(c.call_id || ext + ":" + (c.caller || "")),
        ext,
        desk: ext && extNames.get(ext) ? `${ext} ${extNames.get(ext)}` : ext || t("wall.talking"),
        caller: String(c.caller || ""),
        service: String(c.dialed_number || ""),
        since: num(c.answered_at) ?? num(c.started_at),
      };
    });
  }

  /** Calls waiting for an operator: [{service, since (null = not known), simulated}], or null if nobody can tell. */
  function waitingCalls(d, pbx) {
    if (pbx === "lost") return null;
    if (pbx === "ok" && d.monitor) {
      return (d.monitor.calls || []).filter(WAITING).map((c) => ({
        service: String(c.dialed || ""), since: num(c.waiting_since) ?? (num(c.waiting_sec) === null ? null : now() - c.waiting_sec), simulated: false
      }));
    }
    if (pbx === "ok") {
      // Server without call tracking: the calls can be counted, but their waiting time is not known.
      return (d.asterisk_channels || []).filter((c) => /^hunt-\d+$/.test(c.context || "") && c.state === "Ring")
        .map((c) => ({ service: c.context.slice(5), since: null, simulated: false }));
    }
    const logs = new Map((d.call_logs || []).map((l) => [l.call_id, l]));
    return (d.active_calls || []).filter((c) => (c.status || (logs.get(c.call_id) || {}).status) === "RINGING")
      .map((c) => ({ service: String(c.dialed_number || ""), since: num(c.started_at), simulated: true }));
  }

  function deskState(d, e, pbx) {
    if (e.enabled === 0 || e.enabled === false) return "OFF";
    if (pbx === "lost") return "UNKNOWN";
    const live = pbx === "ok" && d.monitor && d.monitor.desks && d.monitor.desks[e.ext];
    const s = live ? live.status : e.status;
    return ["IDLE", "BUSY", "RINGING", "OFFLINE"].includes(s) ? s : "UNKNOWN";
  }

  function count(states) {
    const c = { free: 0, busy: 0, offline: 0, unknown: 0 };
    for (const s of states) {
      if (s === "IDLE") c.free++;
      else if (s === "BUSY" || s === "RINGING") c.busy++;
      else if (s === "OFFLINE") c.offline++;
      else if (s === "UNKNOWN") c.unknown++;
    }
    c.total = c.free + c.busy + c.offline + c.unknown; // disabled desks are not staff
    return c;
  }

  const ANSWERED = new Set(["ANSWERED", "ANSWER", "COMPLETED"]);
  const MISSED = new Set(["MISSED", "BUSY_ALL", "NOANSWER", "BUSY", "CANCEL", "CHANUNAVAIL", "CONGESTION", "FAILED", "ABANDONED"]);

  /** {answered, missed, last}: last = number of calls when the list does not reach back to midnight. */
  function today(d) {
    const s = d.today;
    if (s && num(s.answered) !== null && num(s.missed) !== null) return { answered: s.answered, missed: s.missed, last: 0 };
    if (!Array.isArray(d.call_logs)) return null;
    const start = Vani.time.dayStart(Vani.time.today());
    const real = d.call_logs.filter((l) => !l.simulated);
    const total = d.call_stats && num(d.call_stats.total_calls);
    const whole = d.call_logs.some((l) => l.started_at < start) || (total !== null && total <= d.call_logs.length);
    const rows = whole ? real.filter((l) => l.started_at >= start) : real;
    const answered = rows.filter((l) => ANSWERED.has(l.status)).length;
    const missed = rows.filter((l) => MISSED.has(l.status)).length;
    return { answered, missed, last: whole ? 0 : answered + missed };
  }

  function derive(d) {
    const pbx = phoneSystem(d);
    const states = new Map((d.extensions || []).map((e) => [String(e.ext), deskState(d, e, pbx)]));
    const waiting = waitingCalls(d, pbx);
    const services = (d.hunt_groups || []).map((g) => {
      const members = (g.members || []).map((m) => String(m.ext));
      return {
        number: String(g.number), name: g.name, on: !(g.enabled === 0 || g.enabled === false), members,
        count: count(members.map((x) => states.get(x)).filter(Boolean)),
        waiting: waiting ? waiting.filter((w) => w.service === String(g.number)).length : 0
      };
    });
    // Only desks that a switched-on service rings can take an emergency call.
    const reach = new Set(services.filter((s) => s.on).flatMap((s) => s.members));
    const desks = count([...reach].map((x) => states.get(x)).filter(Boolean));
    const talking = talkingCalls(d, pbx);
    return { pbx, states, waiting, talking, services, desks };
  }

  // ---------- drawing ----------

  function tile(id, value, note, tone) {
    Vani.setText($("v-" + id), value === null ? "–" : String(value));
    Vani.setText($("n-" + id), note || "");
    $("t-" + id).dataset.tone = tone || (value === null && note ? "unknown" : "");
  }

  function oldest(rows) {
    const at = rows.map((r) => num(r.created_at)).filter((x) => x !== null);
    return at.length ? t("wall.oldest", { time: Vani.time.duration(Math.max(0, Math.floor(now() - Math.min(...at)))) }) : "";
  }

  function drawWaiting(v) {
    const w = v && v.waiting;
    if (!w) {
      const last = ((status && status.monitor && status.monitor.calls) || []).filter(WAITING).length;
      tile("wait", null, !v ? "" : last ? t("wall.lastknown", { n: last }) : t("wall.unknown"));
      Vani.setText($("v-longest"), "–");
      return;
    }
    const since = w.map((c) => c.since).filter((x) => x !== null);
    const wait = since.length ? Math.max(0, Math.floor(now() - Math.min(...since))) : null;
    const untimed = w.length - since.length;
    const sim = w.filter((c) => c.simulated).length;
    const note = !w.length ? t("wall.nowait")
      : [untimed && t("wall.waitunknown", { n: untimed }), sim && t("wall.simulated", { n: sim })].filter(Boolean).join(" · ");
    tile("wait", w.length, note, !w.length ? "" : wait !== null && wait >= LONG_WAIT ? "alarm" : "warn");
    Vani.setText($("v-longest"), wait === null ? "–" : Vani.time.duration(wait));
    if (wait !== null && wait >= LONG_WAIT) maybeChime("wait");
  }

  function drawActive(v) {
    const box = $("wb-active");
    if (!box) return;
    const list = (v && v.talking) || [];
    box.hidden = !list.length;
    if (!list.length) {
      box.replaceChildren();
      return;
    }
    Vani.list(box, list, {
      key: (c) => c.id,
      create: () => Vani.el("div", { class: "wb-call" },
        Vani.el("strong", { class: "wb-call__desk" }),
        Vani.el("span", { class: "wb-call__caller" }),
        Vani.el("span", { class: "wb-call__svc" }),
        Vani.el("b", { class: "wb-call__dur" })),
      update: (node, c) => {
        Vani.setText(node.children[0], c.desk);
        Vani.setText(node.children[1], c.caller || "–");
        Vani.setText(node.children[2], c.service || "");
        const dur = c.since === null ? "–" : Vani.time.duration(Math.max(0, Math.floor(now() - c.since)));
        Vani.setText(node.children[3], dur);
      },
    });
  }

  function drawToday(d) {
    const box = $("wb-today");
    if (!box) return;
    const rep = d && d.today_report;
    const svcs = (rep && rep.by_service) || [];
    const desks = (rep && rep.by_desk) || [];
    if (!svcs.length && !desks.length) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    box.hidden = false;
    const extNames = new Map(((d && d.extensions) || []).map((e) => [String(e.ext), e.name || ""]));
    const kids = [];
    if (svcs.length) {
      kids.push(Vani.el("div", { class: "wb-today__grp" },
        Vani.el("span", { class: "wb-today__lbl" }, t("wall.todaylines")),
        ...svcs.slice(0, 6).map((s) => Vani.el("span", { class: "wb-pill" },
          Vani.el("b", {}, String(s.dialed_number || "–")),
          ` ${s.answered || 0}/${s.count || s.total || 0}`))));
    }
    if (desks.length) {
      kids.push(Vani.el("div", { class: "wb-today__grp" },
        Vani.el("span", { class: "wb-today__lbl" }, t("wall.topdesks")),
        ...desks.slice(0, 5).map((x) => {
          const nm = extNames.get(String(x.ext)) || "";
          return Vani.el("span", { class: "wb-pill" },
            Vani.el("b", {}, nm ? `${x.ext} ${nm}` : String(x.ext)),
            ` ${x.answered || 0} (${Vani.time.duration(x.talk_sec || 0)})`);
        })));
    }
    box.replaceChildren(...kids);
  }

  function drawTiles(d, v) {
    drawWaiting(v);
    Vani.setText($("h-rate"), t("wall.rate"));
    if (!v) {
      for (const id of ["free", "crit", "call", "rate"]) tile(id, null);
      return;
    }
    const { free, unknown, total } = v.desks;
    const allUnknown = total > 0 && unknown === total;
    tile("free", allUnknown ? null : free,
      allUnknown ? t("wall.unknown") : [t("wall.ofdesks", { n: total }), unknown && t("wall.svcunknown", { n: unknown })].filter(Boolean).join(", "),
      !allUnknown && free === 0 ? "alarm" : "");

    const crit = num(d.incidents_critical) ?? (incidents && incidents.length);
    tile("crit", crit, crit === null ? t("wall.unknown") : crit ? oldest(incidents || []) : t("wall.none"), crit ? "alarm" : "");

    const pending = num(d.callbacks_pending) ?? (callbacks && callbacks.length);
    tile("call", pending, pending === null ? t("wall.unknown") : pending ? oldest(callbacks || []) : t("wall.nonepending"), pending ? "warn" : "");

    const r = today(d);
    const done = r ? r.answered + r.missed : 0;
    if (r && r.last) Vani.setText($("h-rate"), t("wall.rate.last", { n: r.last }));
    // Rounded down: 100% must mean that no call was missed.
    tile("rate", done ? Math.floor((r.answered / done) * 100) + "%" : null,
      !r ? t("wall.unknown") : done ? t("wall.of", { a: r.answered, n: done, m: r.missed }) : t("wall.nocalls"));
  }

  function drawServices(v) {
    const list = v ? v.services : [];
    const n = list.length;
    $("wb-services").style.setProperty("--svc", n <= 5 ? n || 1 : Math.ceil(n / 2));
    Vani.list($("wb-services"), list, {
      key: (s) => s.number,
      create: () => {
        const figure = (k) => Vani.el("div", {}, Vani.el("dt", { dataset: { k } }), Vani.el("dd"));
        return Vani.el("article", { class: "wb-svc" },
          Vani.el("h2", {}, Vani.el("span"), Vani.el("span")),
          Vani.el("dl", {}, figure("free"), figure("busy"), figure("offline")), Vani.el("p"));
      },
      update: (el, s) => {
        const c = s.count;
        const lost = c.total > 0 && c.unknown === c.total;
        const none = s.on && !lost && c.free === 0;
        const [no, name] = el.querySelectorAll("h2 span");
        const key = "service." + s.number;
        const label = t(key);
        Vani.setText(no, s.number);
        Vani.setText(name, label && label !== key ? label : s.name);
        for (const dt of el.querySelectorAll("dt")) {
          Vani.setText(dt, t("wall." + dt.dataset.k));
          Vani.setText(dt.nextElementSibling, s.on && !lost ? String(c[dt.dataset.k]) : "–");
        }
        const words = !s.on ? [t("wall.svcoff")] : lost ? [t("wall.svclost")] : [
          s.waiting ? t("wall.svcwait", { n: s.waiting }) : "",
          none ? t(c.total ? "wall.svcnone" : "wall.svcempty") : "",
          c.unknown ? t("wall.svcunknown", { n: c.unknown }) : ""];
        Vani.setText(el.querySelector("p"), words.filter(Boolean).join(" · "));
        el.dataset.tone = !s.on ? "off" : lost ? "unknown" : none ? "alarm" : "";
      }
    });
  }

  function drawDesks(d, v) {
    Vani.list($("wb-desks"), v ? d.extensions || [] : [], {
      key: (e) => String(e.ext),
      create: () => Vani.el("div", { class: "wb-desk" }, Vani.el("b"), Vani.el("i"), Vani.el("span")),
      update: (el, e) => {
        const s = v.states.get(String(e.ext));
        el.dataset.s = s;
        Vani.setText(el.children[0], String(e.ext));
        Vani.setText(el.children[1], e.name || "");
        Vani.setText(el.children[2], t("wall.s." + s));
      }
    });
    fitDesks();
  }

  /** Choose the column count that gives the largest text for this many desks in this much room. */
  function fitDesks() {
    const box = $("wb-desks");
    const n = box.children.length;
    if (!n || !box.clientHeight) return;
    const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
    const gap = rem / 2;
    const names = n <= 24;
    let best = { u: 0, cols: 1 };
    for (let cols = 1; cols <= n; cols++) {
      const rows = Math.ceil(n / cols);
      const w = (box.clientWidth - gap * (cols - 1)) / cols;
      const h = (box.clientHeight - gap * (rows - 1)) / rows - rem * 0.4;
      // Text heights needed: 2 lines (3 with a name). Text widths: the longest state word.
      const u = Math.min(h / (names ? 2.9 : 2.05), (w - rem) / (names ? 6.5 : 4.6), rem * 4);
      if (u > best.u + 0.1) best = { u, cols };
    }
    box.dataset.names = String(names);
    box.style.setProperty("--cols", best.cols);
    box.style.setProperty("--u", best.u + "px");
  }

  // ---------- the band: one message, the worst one ----------

  /** [level, title key, text key, text params] or null. */
  function band(v, age) {
    if (!status || age > STALE) {
      const when = status && { time: Vani.time.clock(now() - age), age: Vani.time.duration(Math.floor(age)) };
      if (cause === "auth") return ["alarm", "wall.b.auth", "wall.b.auth.t"];
      if (cause === "down") return ["alarm", "wall.b.down", status ? "wall.b.down.t" : "wall.b.down.never", when];
      return status ? ["alarm", "wall.b.stale", "wall.b.stale.t", when] : ["alarm", "wall.b.never", "wall.b.never.t"];
    }
    const { free, busy, unknown } = v.desks;
    // With no desk known to be free and some not known, nobody can say that a desk is available.
    if (v.pbx === "lost" || (free === 0 && unknown > 0)) return ["alarm", "wall.b.pbx", "wall.b.pbx.t"];
    const health = status.health && typeof status.health === "object" ? status.health : {};
    const what = Object.entries(health.checks || {}).filter(([, c]) => c && c.status && c.status !== "ok")
      .map(([name, c]) => name + (c.detail ? ": " + String(c.detail).replace(/\.$/, "") : "")).join("; ") || t("wall.unknown");
    if (health.status === "down") return ["alarm", "wall.b.fault", "wall.b.fault.t", { what }];
    if (free === 0) {
      const n = v.waiting ? v.waiting.length : 0;
      return ["alarm", "wall.b.none", busy === 0 ? "wall.b.offline.t" : n ? "wall.b.wait.t" : "wall.b.busy.t", { n }];
    }
    if (v.pbx === "none") return ["warn", "wall.b.sim", "wall.b.sim.t"];
    if (health.status === "degraded") return ["warn", "wall.b.warn", "wall.b.warn.t", { what }];
    return null;
  }

  function drawBand(v, age) {
    const el = $("wb-band");
    const b = band(v, age);
    el.hidden = !b;
    if (!b) return;
    const [level, title, text, params] = b;
    el.dataset.level = level;
    el.dataset.pulse = String(level === "alarm");
    Vani.setText($("wb-band-title"), t(title)); // role=alert: read out only when the message changes
    Vani.setText($("wb-band-text"), t(text, params || {}));
  }

  let view = null;
  let blank = true;
  const ageNow = () => (status ? (performance.now() - gotAt) / 1000 : Infinity);

  function draw() {
    blank = ageNow() > BLANK;
    view = status && !blank ? derive(status) : null;
    drawTiles(status || {}, view);
    drawServices(view);
    drawActive(view);
    drawToday(status || {});
    drawDesks(status || {}, view);
    tick();
  }

  /** Every second: the clock, the wait timer and the age of the data. */
  function tick() {
    const age = ageNow();
    if (age > BLANK && !blank) return draw();
    const live = age <= STALE;
    Vani.setText($("wb-time"), Vani.time.clock(now()));
    Vani.setText($("wb-date"), Vani.time.date(now()));
    document.body.dataset.data = live ? "live" : status ? "old" : "none";
    Vani.setText($("wb-fresh-text"), !status ? t("wall.nodata")
      : t(live ? "wall.live" : "wall.notlive", { time: Vani.time.clock(now() - age) }));
    drawBand(view, age);
    if (live && view) {
      drawWaiting(view); // frozen while old: a counting timer looks live
      drawActive(view);
    }
    if (age > STALE / 2) probe();
  }

  /** Data stopped: find out whether the server is gone, we are signed out, or only the figures stopped. */
  async function probe() {
    if (probing) return;
    probing = true;
    const get = async (url) => {
      const stop = new AbortController();
      const timer = setTimeout(() => stop.abort(), 4000);
      try {
        return (await fetch(url, { cache: "no-store", signal: stop.signal })).status;
      } finally {
        clearTimeout(timer);
      }
    };
    try {
      await get("/health");
      cause = (await get("/api/me")) === 401 ? "auth" : "stale";
    } catch (_) {
      cause = "down";
    }
    setTimeout(() => { probing = false; }, 2000);
  }

  // ---------- data ----------

  async function loadLists() {
    const get = async (url, field, keep) => {
      try {
        const d = await Vani.get(url, { reauth: false });
        const rows = Array.isArray(d) ? d : d && d[field];
        return Array.isArray(rows) ? rows.filter(keep) : null;
      } catch (_) {
        return null; // not known is shown as "–", never as an old or zero count
      }
    };
    [incidents, callbacks] = await Promise.all([
      get("/api/incidents?status=OPEN&limit=500", "incidents", (i) => i.priority === "CRITICAL" && i.status !== "CLOSED"),
      get("/api/callbacks?status=PENDING&limit=500", "callbacks", (c) => c.status === "PENDING")
    ]);
    if (status) draw();
  }

  Vani.events.on("snapshot", (d) => {
    if (!d || !Array.isArray(d.extensions)) return; // not a status: let the data go stale
    status = d;
    gotAt = performance.now();
    cause = "";
    draw();
  });
  for (const type of ["incident", "callback", "resync"]) Vani.events.on(type, loadLists);
  Vani.i18n.onChange(draw);

  // A TV has no mouse: /wallboard?lang=ne&theme=dark sets this browser up from its bookmark.
  const ask = new URLSearchParams(location.search);
  if (["en", "ne"].includes(ask.get("lang"))) Vani.i18n.set(ask.get("lang"));
  if (["dark", "light", "system"].includes(ask.get("theme"))) Vani.theme.set(ask.get("theme"));

  const wbPrefs = $("wb-prefs");
  if (wbPrefs) Vani.prefs(wbPrefs);

  let soundOn = localStorage.getItem("vani.wb.sound") === "1";
  let lastChimeAt = 0;
  function maybeChime() {
    if (!soundOn) return;
    const nowMs = Date.now();
    if (nowMs - lastChimeAt < 15000) return;
    lastChimeAt = nowMs;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      [880, 1174].forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.08, ctx.currentTime + idx * 0.14);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + idx * 0.14 + 0.18);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(ctx.currentTime + idx * 0.14);
        osc.stop(ctx.currentTime + idx * 0.14 + 0.2);
      });
    } catch (_) {}
  }

  const wbSound = $("wb-sound");
  if (wbSound) {
    const applySound = () => wbSound.setAttribute("aria-pressed", String(soundOn));
    wbSound.addEventListener("click", () => {
      soundOn = !soundOn;
      localStorage.setItem("vani.wb.sound", soundOn ? "1" : "0");
      applySound();
      if (soundOn) { lastChimeAt = 0; maybeChime(); }
    });
    applySound();
  }

  const wbTv = $("wb-tv");
  if (wbTv) {
    let tv = localStorage.getItem("vani.wb.tv") === "1";
    const applyTv = () => {
      document.body.dataset.tv = tv ? "1" : "0";
      wbTv.setAttribute("aria-pressed", String(tv));
    };
    wbTv.addEventListener("click", () => {
      tv = !tv;
      localStorage.setItem("vani.wb.tv", tv ? "1" : "0");
      applyTv();
    });
    applyTv();
  }

  $("wb-full").addEventListener("click", () => {
    const p = document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
    if (p) p.catch(() => {});
  });
  let still = 0;
  addEventListener("pointermove", () => {
    document.body.classList.add("wb-moved");
    document.body.classList.remove("wb-idle");
    clearTimeout(still);
    still = setTimeout(() => {
      document.body.classList.remove("wb-moved");
      document.body.classList.add("wb-idle");
    }, 4000);
  });
  new ResizeObserver(fitDesks).observe($("wb-desks")); // also when the band comes or goes

  // Keep the screen awake where the browser allows it (HTTPS or localhost).
  const awake = () => {
    if (navigator.wakeLock && document.visibilityState === "visible") navigator.wakeLock.request("screen").catch(() => {});
  };
  document.addEventListener("visibilitychange", awake);
  awake();

  draw();
  setInterval(tick, 1000);
  setInterval(loadLists, LIST_EVERY * 1000);
  loadLists();
  Vani.events.start({ banner: false });
})();
