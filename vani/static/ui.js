/* Vani shared browser code: window.Vani.
   Load in <head> without defer, so theme and language are set before first paint. No dependencies. */
(function () {
  "use strict";
  if (window.Vani) return;

  const root = document.documentElement;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const store = {
    get(key) { try { return localStorage.getItem("vani." + key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem("vani." + key, value); } catch { /* private mode */ } },
  };

  function openChannel(name) {
    try { return window.BroadcastChannel ? new BroadcastChannel(name) : null; } catch { return null; }
  }

  function emitter() {
    const map = new Map();
    return {
      on(type, fn) {
        if (!map.has(type)) map.set(type, new Set());
        map.get(type).add(fn);
        return () => map.get(type).delete(fn);
      },
      emit(type, ...args) {
        for (const fn of [...(map.get(type) || [])]) {
          try { fn(...args); } catch (err) { console.error(`Vani handler for "${type}" failed`, err); }
        }
      },
    };
  }

  /* ---------------------------------------------------------------- DOM */

  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" };
  const esc = (value) => (value == null ? "" : String(value).replace(/[&<>"'`]/g, (c) => ESC[c]));

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs || {})) {
      if (value == null || value === false) continue;
      if (name === "class") node.className = value;
      else if (name === "dataset") Object.assign(node.dataset, value);
      else if (name.startsWith("on") && typeof value === "function") node.addEventListener(name.slice(2), value);
      else if (name === "value" && "value" in node) node.value = value;
      else node.setAttribute(name, value === true ? "" : value);
    }
    for (const child of children.flat(Infinity)) {
      if (child == null || child === false) continue;
      node.append(child instanceof Node ? child : String(child));
    }
    return node;
  }

  function setText(node, text) {
    const next = text == null ? "" : String(text);
    if (node && node.textContent !== next) node.textContent = next;
  }

  function whenReady(fn) {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fn, { once: true });
    else fn();
  }

  const HANDSET = "M6 3h3l2 5-2.5 1.8a12 12 0 0 0 5.7 5.7L16 13l5 2v3a3 3 0 0 1-3 3A15 15 0 0 1 3 6a3 3 0 0 1 3-3Z";
  const ICONS = {
    phone: HANDSET,
    "phone-in": HANDSET + "M21 3l-6 6M15 4v5h5",
    "phone-missed": HANDSET + "M15 3l6 6M21 3l-6 6",
    "phone-off": "M10.7 13.3a12 12 0 0 0 3.5 2.2L16 13l5 2v3a3 3 0 0 1-3 3 15 15 0 0 1-9.4-4.3M5.7 13A15 15 0 0 1 3 6a3 3 0 0 1 3-3h3l2 5-2.5 1.8M3 21 21 3",
    transfer: "M4 8h15M15 4l4 4-4 4M20 16H5M9 12l-4 4 4 4",
    user: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM4 21a8 8 0 0 1 16 0",
    users: "M9 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM2 21a7 7 0 0 1 14 0M16 4.5a4 4 0 0 1 0 7M18.5 14.5A7 7 0 0 1 22 21",
    mic: "M12 15a3 3 0 0 0 3-3V6a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3ZM5 11v1a7 7 0 0 0 14 0v-1M12 19v3",
    "mic-off": "M9 9v3a3 3 0 0 0 4.5 2.6M15 11V6a3 3 0 0 0-5.7-1.3M5 11v1a7 7 0 0 0 10.8 5.9M19 11v1a7 7 0 0 1-.4 2.2M12 19v3M3 3l18 18",
    pause: "M8 5v14M16 5v14",
    play: "M7 4.5v15l12-7.5Z",
    alert: "M12 3.5 22 20.5H2ZM12 10v4.5M12 17.5v.1",
    info: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM12 11v5.5M12 7.8v.1",
    check: "m4.5 12.5 5 5L20 7",
    x: "M6 6l12 12M18 6 6 18",
    search: "M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14ZM16 16l5 5",
    plus: "M12 5v14M5 12h14",
    edit: "M4 20h4L20 8l-4-4L4 16ZM13.5 6.5l4 4",
    trash: "M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6M14 11v6",
    download: "M12 4v12M7 11l5 5 5-5M4 20h16",
    copy: "M9 9h11v12H9ZM5 15H4V3h11v2",
    clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM12 7v5l3.5 2",
    pin: "M12 21.5s7-6.5 7-11.5a7 7 0 0 0-14 0c0 5 7 11.5 7 11.5ZM12 12.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z",
    sun: "M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6 19 19M5 19l1.4-1.4M17.6 6.4 19 5",
    moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z",
    monitor: "M3 4h18v12H3ZM8 20h8M12 16v4",
    globe: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM3 12h18M12 3c5 5.5 5 12.5 0 18M12 3c-5 5.5-5 12.5 0 18",
    logout: "M10 4H4v16h6M9 12h12M17 8l4 4-4 4",
    menu: "M4 7h16M4 12h16M4 17h16",
    "chevron-down": "m6 9 6 6 6-6",
    "chevron-right": "m9 6 6 6-6 6",
    eye: "M2 12s3.5-6.5 10-6.5S22 12 22 12s-3.5 6.5-10 6.5S2 12 2 12ZM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z",
    "eye-off": "M10 5.7A10 10 0 0 1 12 5.5c6.5 0 10 6.5 10 6.5a18 18 0 0 1-3 3.7M6.2 7.2A17 17 0 0 0 2 12s3.5 6.5 10 6.5c1.7 0 3.2-.4 4.5-1.1M10 10a3 3 0 0 0 4 4M3 3l18 18",
    refresh: "M20 11a8 8 0 0 0-14.5-3.5L4 9M4 4v5h5M4 13a8 8 0 0 0 14.5 3.5L20 15M20 20v-5h-5",
    "wifi-off": "M2 9a15 15 0 0 1 4.5-2.8M10.5 5.1A15 15 0 0 1 22 9M5.5 13A10 10 0 0 1 9 10.9M14.5 10.7a10 10 0 0 1 4 2.3M9 16.5a5 5 0 0 1 6 0M12 20v.1M3 3l18 18",
    shield: "M12 3l8 3v6c0 4.5-3.2 7.8-8 9.5C7.2 19.8 4 16.5 4 12V6Z",
    flame: "M12 3c1 4 6 6 6 11.5a6 6 0 0 1-12 0c0-2.5 1.5-4 2.5-5 .3 1.5 1 2.3 2 2.5C10 8.5 10.5 6 12 3Z",
    medical: "M9 3h6v6h6v6h-6v6H9v-6H3V9h6Z",
    car: "M3 17v-5l2.5-6h13L21 12v5ZM3 12h18M6.5 17v2.5M17.5 17v2.5M7 14.5h1M16 14.5h1",
    settings: "M4 7h9M17 7h3M15 5v4M4 12h3M11 12h9M9 10v4M4 17h8M16 17h4M14 15v4",
    list: "M9 6h11M9 12h11M9 18h11M4.5 6v.1M4.5 12v.1M4.5 18v.1",
    circle: "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z",
    "arrow-right": "M4 12h15M14 7l5 5-5 5",
  };

  function icon(name) {
    const svg = document.createElementNS(SVG_NS, "svg");
    const attrs = {
      class: "v-icon", viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2",
      "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false",
    };
    for (const key in attrs) svg.setAttribute(key, attrs[key]);
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", ICONS[name] || ICONS.info);
    svg.append(path);
    return svg;
  }

  /* --------------------------------------------------------- Translation */

  const dict = { en: Object.create(null), ne: Object.create(null) };
  const langBus = emitter();
  const I18N_ATTRS = ["placeholder", "title", "aria-label", "value"];

  const i18n = {
    lang: "en",
    register(strings) {
      for (const lang of Object.keys(strings)) Object.assign(dict[lang] || (dict[lang] = Object.create(null)), strings[lang]);
      if (document.readyState !== "loading") i18n.apply();
    },
    set(lang, remember = true) {
      const next = dict[lang] ? lang : "en";
      if (remember) store.set("lang", next);
      if (next === i18n.lang) return;
      i18n.lang = next;
      root.lang = next;
      i18n.apply();
      langBus.emit("change", next);
    },
    onChange: (fn) => langBus.on("change", fn),
    missing: (lang = "ne") => Object.keys(dict.en).filter((key) => !(key in dict[lang])
      && !(key.endsWith(".one") && key.replace(/\.one$/, ".other") in dict[lang])),
    apply(scope = document) {
      const selector = ["[data-i18n]", ...I18N_ATTRS.map((a) => `[data-i18n-${a}]`)].join(",");
      const nodes = [...scope.querySelectorAll(selector)];
      if (scope.matches && scope.matches(selector)) nodes.unshift(scope);
      for (const node of nodes) {
        let params;
        try { params = JSON.parse(node.dataset.i18nParams || "{}"); } catch { params = {}; }
        const key = node.getAttribute("data-i18n");
        if (key) {
          if (node.childElementCount) console.warn("data-i18n needs an element without child elements", node);
          else setText(node, t(key, params));
        }
        for (const attr of I18N_ATTRS) {
          const attrKey = node.getAttribute("data-i18n-" + attr);
          if (attrKey) node.setAttribute(attr, t(attrKey, params));
        }
      }
    },
  };

  function lookup(key, count) {
    for (const lang of [i18n.lang, "en"]) {
      const words = dict[lang];
      if (count != null) {
        if (Number(count) === 1 && key + ".one" in words) return words[key + ".one"];
        if (key + ".other" in words) return words[key + ".other"];
      }
      if (key in words) return words[key];
    }
    return key;
  }

  function t(key, params) {
    const text = lookup(key, params && params.count);
    return params ? text.replace(/\{(\w+)\}/g, (all, name) => (params[name] == null ? all : String(params[name]))) : text;
  }

  i18n.register({
    en: {
      "ui.skip": "Skip to main content",
      "ui.save": "Save", "ui.cancel": "Cancel", "ui.close": "Close", "ui.delete": "Delete", "ui.edit": "Edit",
      "ui.add": "Add", "ui.retry": "Try again", "ui.search": "Search", "ui.loading": "Loading…", "ui.yes": "Yes",
      "ui.no": "No", "ui.ok": "OK", "ui.signout": "Sign out", "ui.copy": "Copy", "ui.copied": "Copied",
      "ui.refresh": "Refresh", "ui.more": "More", "ui.required": "Required", "ui.none": "None",
      "ui.notifications": "Notifications", "ui.dismiss": "Dismiss notification", "ui.fillThis": "Fill in this field.",
      "ui.theme": "Theme: {name}. Change theme", "ui.theme.dark": "dark", "ui.theme.light": "light", "ui.theme.system": "same as computer",
      "ui.langSwitch": "नेपाली", "ui.langSwitchLabel": "Switch to Nepali",
      "ui.conn.live": "Live", "ui.conn.polling": "Checking every few seconds", "ui.conn.stale": "No connection", "ui.conn.connecting": "Connecting…", "ui.conn.idle": "Not connected",
      "ui.stale.title": "Connection lost. This screen may be out of date.",
      "ui.stale.age": "Last update {time} ({ago}).", "ui.stale.never": "Nothing has been received yet.",
      "ui.stale.retry": "Try now", "ui.stale.back": "Connection restored. The screen is up to date.",
      "ui.stale.signedOut": "You are signed out. This screen may be out of date.",
      "ui.err.network": "Can't reach the server. Check the network cable or Wi-Fi.",
      "ui.err.timeout": "The server took too long to answer. The action may still have gone through, so check before trying again.",
      "ui.err.timeoutGet": "The server took too long to answer.",
      "ui.err.401": "You need to sign in.", "ui.err.403": "Your account isn't allowed to do this.",
      "ui.err.404": "That item no longer exists.", "ui.err.409": "Someone else changed this first. Reload it and try again.",
      "ui.err.413": "That is too large to send.", "ui.err.429": "Too many attempts. Wait a moment and try again.",
      "ui.err.503": "The service is not available right now.", "ui.err.other": "The server could not do that (error {status}).",
      "ui.err.unknown": "Something went wrong on this page.",
      "ui.reauth.title": "Sign in again", "ui.reauth.message": "Your session has ended. Your work on this page is still here.",
      "ui.time.now": "just now", "ui.time.sec": "{count} sec ago", "ui.time.min": "{count} min ago",
      "ui.time.hour": "{count} h ago", "ui.time.day.one": "{count} day ago", "ui.time.day.other": "{count} days ago",
      "login.username": "Username", "login.password": "Password", "login.submit": "Sign in",
      "service.100": "Police", "service.101": "Fire", "service.102": "Ambulance", "service.103": "Traffic police",
      "priority.CRITICAL": "Critical", "priority.HIGH": "High", "priority.MEDIUM": "Medium", "priority.LOW": "Low",
      "status.NEW": "New", "status.ASSIGNED": "Assigned", "status.DISPATCHED": "Dispatched", "status.ON_SCENE": "On scene", "status.CLOSED": "Closed",
      "callback.PENDING": "To call back", "callback.IN_PROGRESS": "In progress", "callback.DONE": "Done",
      "call.ANSWERED": "Answered", "call.MISSED": "Missed", "call.BUSY": "Busy", "call.FAILED": "Failed",
      "role.operator": "Operator", "role.supervisor": "Supervisor", "role.admin": "Administrator",
    },
    ne: {
      "ui.skip": "मुख्य सामग्रीमा जानुहोस्",
      "ui.save": "सेभ गर्नुहोस्", "ui.cancel": "रद्द गर्नुहोस्", "ui.close": "बन्द गर्नुहोस्", "ui.delete": "मेटाउनुहोस्", "ui.edit": "सम्पादन गर्नुहोस्",
      "ui.add": "थप्नुहोस्", "ui.retry": "फेरि प्रयास गर्नुहोस्", "ui.search": "खोज्नुहोस्", "ui.loading": "लोड हुँदैछ…", "ui.yes": "हो",
      "ui.no": "होइन", "ui.ok": "ठिक छ", "ui.signout": "साइन आउट", "ui.copy": "कपी गर्नुहोस्", "ui.copied": "कपी भयो",
      "ui.refresh": "ताजा गर्नुहोस्", "ui.more": "थप", "ui.required": "आवश्यक", "ui.none": "छैन",
      "ui.notifications": "सूचनाहरू", "ui.dismiss": "सूचना हटाउनुहोस्", "ui.fillThis": "यो विवरण भर्नुहोस्।",
      "ui.theme": "थिम: {name}। थिम बदल्नुहोस्", "ui.theme.dark": "गाढा", "ui.theme.light": "उज्यालो", "ui.theme.system": "कम्प्युटर अनुसार",
      "ui.langSwitch": "English", "ui.langSwitchLabel": "अंग्रेजीमा बदल्नुहोस्",
      "ui.conn.live": "प्रत्यक्ष", "ui.conn.polling": "केही सेकेन्डमा जाँच हुँदै", "ui.conn.stale": "जडान छैन", "ui.conn.connecting": "जडान हुँदैछ…", "ui.conn.idle": "जडान भएको छैन",
      "ui.stale.title": "जडान टुट्यो। यो स्क्रिनको जानकारी पुरानो हुन सक्छ।",
      "ui.stale.age": "अन्तिम अपडेट {time} ({ago})।", "ui.stale.never": "अहिलेसम्म कुनै जानकारी आएको छैन।",
      "ui.stale.retry": "अहिले प्रयास गर्नुहोस्", "ui.stale.back": "जडान फेरि भयो। स्क्रिन अद्यावधिक छ।",
      "ui.stale.signedOut": "तपाईं साइन आउट हुनुभएको छ। यो स्क्रिनको जानकारी पुरानो हुन सक्छ।",
      "ui.err.network": "सर्भरमा पुग्न सकिएन। नेटवर्क केबल वा वाइफाइ जाँच्नुहोस्।",
      "ui.err.timeout": "सर्भरले जवाफ दिन धेरै समय लगायो। काम भइसकेको हुन सक्छ, त्यसैले फेरि प्रयास गर्नुअघि जाँच्नुहोस्।",
      "ui.err.timeoutGet": "सर्भरले जवाफ दिन धेरै समय लगायो।",
      "ui.err.401": "साइन इन गर्नुपर्छ।", "ui.err.403": "तपाईंको खातालाई यो गर्ने अनुमति छैन।",
      "ui.err.404": "त्यो विवरण अब छैन।", "ui.err.409": "अरू कसैले यसलाई पहिले नै बदलिसक्यो। फेरि लोड गरेर प्रयास गर्नुहोस्।",
      "ui.err.413": "यो पठाउनका लागि धेरै ठूलो छ।", "ui.err.429": "धेरै पटक प्रयास भयो। केही बेर पर्खेर फेरि प्रयास गर्नुहोस्।",
      "ui.err.503": "सेवा अहिले उपलब्ध छैन।", "ui.err.other": "सर्भरले यो गर्न सकेन (त्रुटि {status})।",
      "ui.err.unknown": "यो पृष्ठमा केही गडबड भयो।",
      "ui.reauth.title": "फेरि साइन इन गर्नुहोस्", "ui.reauth.message": "तपाईंको सत्र सकियो। यो पृष्ठमा गरेको काम सुरक्षित छ।",
      "ui.time.now": "भर्खरै", "ui.time.sec": "{count} सेकेन्ड अघि", "ui.time.min": "{count} मिनेट अघि",
      "ui.time.hour": "{count} घण्टा अघि", "ui.time.day.other": "{count} दिन अघि",
      "login.username": "प्रयोगकर्ता नाम", "login.password": "पासवर्ड", "login.submit": "साइन इन",
      "service.100": "प्रहरी", "service.101": "दमकल", "service.102": "एम्बुलेन्स", "service.103": "ट्राफिक प्रहरी",
      "priority.CRITICAL": "अति गम्भीर", "priority.HIGH": "उच्च", "priority.MEDIUM": "मध्यम", "priority.LOW": "न्यून",
      "status.NEW": "नयाँ", "status.ASSIGNED": "जिम्मा दिइएको", "status.DISPATCHED": "टोली पठाइयो", "status.ON_SCENE": "घटनास्थलमा", "status.CLOSED": "बन्द",
      "callback.PENDING": "फोन फर्काउनुपर्ने", "callback.IN_PROGRESS": "हुँदैछ", "callback.DONE": "सकियो",
      "call.ANSWERED": "उठाइयो", "call.MISSED": "छुटेको", "call.BUSY": "व्यस्त", "call.FAILED": "असफल",
      "role.operator": "अपरेटर", "role.supervisor": "सुपरभाइजर", "role.admin": "प्रशासक",
    },
  });
  if (store.get("lang") === "ne") i18n.lang = "ne";
  root.lang = i18n.lang;
  whenReady(() => i18n.apply());

  /* --------------------------------------------------------------- Theme */

  const themeBus = emitter();
  const darkQuery = matchMedia("(prefers-color-scheme: dark)");
  const theme = {
    choice: "system",
    current: "light",
    set(choice, remember = true) {
      theme.choice = ["dark", "light"].includes(choice) ? choice : "system";
      if (remember) store.set("theme", theme.choice);
      const next = theme.choice === "system" ? (darkQuery.matches ? "dark" : "light") : theme.choice;
      const changed = root.dataset.theme !== next;
      theme.current = next;
      root.dataset.theme = next;
      if (changed) themeBus.emit("change", next);
      themeBus.emit("choice");
    },
    onChange: (fn) => themeBus.on("change", fn),
  };
  theme.set(store.get("theme"), false);
  darkQuery.addEventListener("change", () => theme.set(theme.choice, false));
  window.addEventListener("storage", (e) => {
    if (e.key === "vani.theme") theme.set(e.newValue, false);
    if (e.key === "vani.lang") i18n.set(e.newValue, false);
  });

  function prefs(host) {
    const lang = el("button", {
      class: "v-btn v-btn--ghost v-btn--sm", type: "button",
      onclick: () => i18n.set(i18n.lang === "ne" ? "en" : "ne"),
    });
    const mode = el("button", {
      class: "v-btn v-btn--ghost v-btn--sm v-btn--icon", type: "button",
      onclick: () => {
        const order = ["system", "light", "dark"];
        theme.set(order[(order.indexOf(theme.choice) + 1) % 3]);
      },
    });
    const draw = () => {
      lang.replaceChildren(icon("globe"), el("span", { lang: i18n.lang === "ne" ? "en" : "ne" }, t("ui.langSwitch")));
      lang.setAttribute("aria-label", `${t("ui.langSwitch")} (${t("ui.langSwitchLabel")})`);
      mode.replaceChildren(icon({ system: "monitor", light: "sun", dark: "moon" }[theme.choice]));
      const label = t("ui.theme", { name: t("ui.theme." + theme.choice) });
      mode.setAttribute("aria-label", label);
      mode.title = label;
    };
    draw();
    i18n.onChange(draw);
    themeBus.on("choice", draw);
    host.append(lang, mode);
  }

  /* ---------------------------------------------------------------- Time */

  const KTM_OFFSET = 20700; // UTC+05:45, no daylight saving
  let clockSkew = 0;
  const pad = (n) => String(n).padStart(2, "0");

  function toEpoch(value) {
    if (value == null || value === "" || typeof value === "boolean") return NaN;
    if (value instanceof Date) return value.getTime() / 1000;
    const n = Number(value);
    if (Number.isFinite(n)) return Math.abs(n) > 1e11 ? n / 1000 : n;
    return Date.parse(value) / 1000;
  }
  function parts(value) {
    const d = new Date((toEpoch(value) + KTM_OFFSET) * 1000);
    if (Number.isNaN(d.getTime())) return null;
    return {
      date: `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`,
      hm: `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`,
      s: pad(d.getUTCSeconds()),
    };
  }
  const shown = (value, fn) => { const p = parts(value); return p ? fn(p) : "–"; };

  const time = {
    now: () => Date.now() / 1000 + clockSkew,
    clock: (v) => shown(v, (p) => `${p.hm}:${p.s}`),
    short: (v) => shown(v, (p) => p.hm),
    date: (v) => shown(v, (p) => p.date),
    datetime: (v) => shown(v, (p) => `${p.date} ${p.hm}:${p.s}`),
    today: () => time.date(time.now()),
    ago(v) {
      const then = toEpoch(v);
      if (!Number.isFinite(then)) return "–";
      const s = Math.max(0, Math.floor(time.now() - then));
      if (s < 5) return t("ui.time.now");
      if (s < 60) return t("ui.time.sec", { count: s });
      if (s < 3600) return t("ui.time.min", { count: Math.floor(s / 60) });
      if (s < 86400) return t("ui.time.hour", { count: Math.floor(s / 3600) });
      return t("ui.time.day", { count: Math.floor(s / 86400) });
    },
    duration(sec) {
      if (sec == null || sec === "" || !Number.isFinite(Number(sec))) return "–";
      const s = Math.max(0, Math.floor(Number(sec)));
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
    },
    dayStart(day) {
      const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day || "");
      return m ? Date.UTC(+m[1], +m[2] - 1, +m[3]) / 1000 - KTM_OFFSET : null;
    },
    dayEnd(day) { const start = time.dayStart(day); return start == null ? null : start + 86399; },
  };

  // The Date header has 1 s resolution, so small differences are noise.
  function syncClock(res, sentAt) {
    const server = Date.parse(res.headers.get("Date") || "");
    if (Number.isNaN(server) || Date.now() - sentAt > 3000) return;
    const skew = (server + 500 - (sentAt + Date.now()) / 2) / 1000;
    if (Math.abs(skew - clockSkew) > 1.5) clockSkew = Math.abs(skew) > 1.5 ? skew : 0;
  }

  /* ------------------------------------------------------------ Requests */

  class ApiError extends Error {
    constructor(message, props) { super(message); this.name = "ApiError"; Object.assign(this, { status: 0, data: null }, props); }
  }

  let signedOut = false; // the person closed the sign-in dialog; background requests must not reopen it

  async function send(path, opts) {
    const method = (opts.method || "GET").toUpperCase();
    const headers = { Accept: "application/json", "X-Vani-Request": "1", ...opts.headers };
    let body = opts.body;
    if (body !== undefined && body !== null && (Array.isArray(body) || Object.getPrototypeOf(body) === Object.prototype)) {
      body = JSON.stringify(body);
      headers["Content-Type"] = "application/json";
    }
    const ctl = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; ctl.abort(); }, opts.timeout ?? 15000);
    const relay = () => ctl.abort();
    if (opts.signal) {
      if (opts.signal.aborted) ctl.abort();
      else opts.signal.addEventListener("abort", relay, { once: true });
    }
    const sentAt = Date.now();
    try {
      const res = await fetch(path, { method, headers, body, signal: ctl.signal, cache: "no-store", credentials: "same-origin" });
      syncClock(res, sentAt);
      const raw = await res.text();
      let data = raw || null;
      if (raw && (res.headers.get("Content-Type") || "").includes("json")) {
        try { data = JSON.parse(raw); } catch { throw new ApiError(t("ui.err.other", { status: res.status }), { status: res.status }); }
      }
      if (!res.ok) {
        const known = t("ui.err." + res.status);
        const message = (data && typeof data.error === "string" && data.error)
          || (known.startsWith("ui.err.") ? t("ui.err.other", { status: res.status }) : known);
        throw new ApiError(message, { status: res.status, data, retryAfter: Number(res.headers.get("Retry-After")) || 0 });
      }
      return data;
    } catch (err) {
      if (err instanceof ApiError) throw err;
      if (timedOut) throw new ApiError(t(method === "GET" ? "ui.err.timeoutGet" : "ui.err.timeout"), { timeout: true });
      if (ctl.signal.aborted) throw new ApiError("Cancelled", { aborted: true });
      throw new ApiError(t("ui.err.network"), { network: true });
    } finally {
      clearTimeout(timer);
      if (opts.signal) opts.signal.removeEventListener("abort", relay);
    }
  }

  async function api(path, opts = {}) {
    try {
      return await send(path, opts);
    } catch (err) {
      if (err.status !== 401 || opts.reauth === false) throw err;
      if (opts.background && signedOut) throw err;
      // 401 means the server did nothing, so repeating even a POST is safe.
      if (!(await reauth())) throw err;
      return send(path, opts);
    }
  }

  function qs(params) {
    const out = new URLSearchParams();
    for (const [key, value] of Object.entries(params || {})) {
      if (value !== undefined && value !== null && value !== "") out.append(key, value);
    }
    const text = out.toString();
    return text ? "?" + text : "";
  }

  /* Signing in again happens in a dialog on top of the page: leaving for /login would destroy typed text and drop a softphone call. */
  let reauthing = null;
  let reauthDialog = null;
  const sessionChannel = openChannel("vani-session");
  const signedInElsewhere = () => { if (sessionChannel) sessionChannel.postMessage("signed-in"); };

  function reauth() {
    if (!reauthing) reauthing = askSignIn().finally(() => { reauthing = null; });
    return reauthing;
  }

  async function askSignIn() {
    const before = Vani.user;
    const user = el("input", { class: "v-input", name: "username", autocomplete: "username", autocapitalize: "none", spellcheck: "false", required: true, value: before ? before.username : "" });
    const pass = el("input", { class: "v-input", name: "password", type: "password", autocomplete: "current-password", required: true });
    reauthDialog = dialog({
      title: t("ui.reauth.title"),
      size: "sm",
      initialFocus: before ? pass : user,
      body: el("div", { class: "v-stack" },
        el("p", { class: "v-muted" }, t("ui.reauth.message")),
        field(t("login.username"), user), field(t("login.password"), pass)),
      actions: [
        { label: t("ui.cancel"), kind: "ghost", value: false },
        {
          label: t("login.submit"), kind: "primary", value: true,
          onClick: async () => {
            try {
              await send("/api/login", { method: "POST", body: { username: user.value.trim(), password: pass.value } });
            } catch (err) { pass.value = ""; throw err; }
            signedInElsewhere();
          },
        },
      ],
    });
    const ok = await reauthDialog.closed;
    reauthDialog = null;
    if (!ok) { signedOut = true; events._paint(); return false; }
    await afterSignIn(before);
    return true;
  }

  async function afterSignIn(before) {
    signedOut = false;
    let now = null;
    try { now = await me({ fresh: true, reauth: false }); } catch { /* the next request reports it */ }
    if (before && now && now.username !== before.username) {
      const go = window.dispatchEvent(new CustomEvent("vani:userchange", { cancelable: true, detail: { before, now } }));
      if (go) { location.reload(); return new Promise(() => {}); }
    }
    events._reconnect();
    return undefined;
  }

  // One sign-in serves every open tab.
  if (sessionChannel) {
    sessionChannel.onmessage = (e) => {
      if (e.data !== "signed-in") return;
      if (reauthDialog) reauthDialog.close(true);
      else if (Vani.user || signedOut) afterSignIn(Vani.user);
    };
  }

  let mePromise = null;
  function me({ fresh = false, reauth: ask = true } = {}) {
    if (!mePromise || fresh) {
      const mine = api("/api/me", { reauth: ask }).then((data) => {
        if (data && data.setup_mode && !data.user) { location.assign("/login"); return new Promise(() => {}); }
        Vani.user = (data && data.user) || null;
        return Vani.user;
      });
      mePromise = mine;
      mine.catch(() => { if (mePromise === mine) mePromise = null; });
    }
    return mePromise;
  }

  const ROLES = ["operator", "supervisor", "admin"];
  const can = (role) => !!Vani.user && ROLES.includes(role) && ROLES.indexOf(Vani.user.role) >= ROLES.indexOf(role);

  async function logout() {
    try { await api("/api/logout", { method: "POST", reauth: false }); } catch (err) { if (err.status !== 401) throw err; }
    location.assign("/login");
  }

  function safeNext(url, fallback = "/") {
    if (!url || !/^\/(?![/\\])/.test(url)) return fallback;
    try {
      const to = new URL(url, location.origin);
      if (to.origin !== location.origin || to.pathname === "/login" || to.pathname.startsWith("/api/")) return fallback;
      return to.pathname + to.search + to.hash;
    } catch { return fallback; }
  }

  /* -------------------------------------------------------------- Dialogs */

  const dialogs = [];
  const madeInert = new Set();
  let uid = 0;
  const nextId = () => "v-id-" + (++uid);
  const FOCUSABLE = 'a[href],button,input,select,textarea,summary,audio[controls],video[controls],iframe,[contenteditable="true"],[tabindex]';

  function focusables(scope) {
    return [...scope.querySelectorAll(FOCUSABLE)].filter((n) => {
      if (n.disabled || n.tabIndex < 0 || n.type === "hidden" || !n.getClientRects().length || getComputedStyle(n).visibility === "hidden") return false;
      if (n.type !== "radio" || !n.name || n.checked) return true;
      // Tab stops once per radio group: at the checked button, otherwise the first.
      const group = [...(n.form || scope).querySelectorAll('input[type="radio"]')].filter((r) => r.name === n.name);
      return !group.some((r) => r.checked) && group[0] === n;
    });
  }

  const isKept = (node) => node.matches("[data-vani-keep], .v-toasts, .v-stale, [data-vani-banner]");

  function applyInert() {
    const top = dialogs[dialogs.length - 1];
    for (const node of madeInert) node.inert = false;
    madeInert.clear();
    root.toggleAttribute("data-dialog", !!top);
    if (!top) return;
    for (const node of document.body.children) {
      if (node === top.overlay || isKept(node) || node.inert || /^(SCRIPT|STYLE|TEMPLATE)$/.test(node.tagName)) continue;
      node.inert = true;
      madeInert.add(node);
    }
  }

  document.addEventListener("keydown", (e) => {
    const top = dialogs[dialogs.length - 1];
    if (!top || e.isComposing) return;
    if (e.key === "Escape" && !e.defaultPrevented) {
      if (top.dismissible && !top.busy) { e.preventDefault(); top.handle.close(); }
    } else if (e.key === "Tab" && !e.ctrlKey && !e.altKey && !e.metaKey) {
      // The browser moves focus within a group; at its edge we wrap to the next allowed group.
      const groups = [top.overlay, ...[...document.body.children].filter(isKept)].map(focusables).filter((g) => g.length);
      if (!groups.length) { e.preventDefault(); top.box.focus(); return; }
      const at = groups.findIndex((g) => g.includes(document.activeElement));
      const step = e.shiftKey ? -1 : 1;
      let target = null;
      if (at < 0) target = e.shiftKey ? groups[0][groups[0].length - 1] : groups[0][0];
      else {
        const edge = e.shiftKey ? groups[at][0] : groups[at][groups[at].length - 1];
        if (document.activeElement === edge) {
          const next = groups[(at + step + groups.length) % groups.length];
          target = e.shiftKey ? next[next.length - 1] : next[0];
        }
      }
      if (target) { e.preventDefault(); target.focus(); }
    }
  });

  function dialog({ title, body, actions, size = "md", dismissible = true, initialFocus, beforeClose, returnFocus }) {
    const opener = returnFocus || document.activeElement;
    const titleId = nextId();
    const bodyId = nextId();
    const textBody = !(body instanceof Node);
    const errorBox = el("div", { class: "v-dialog__error", role: "alert" });
    const content = el("div", { class: "v-dialog__body", id: bodyId }, textBody ? el("p", { class: "v-dialog__text" }, body) : body);
    const foot = el("div", { class: "v-dialog__foot" });
    const form = el("form", { class: "v-dialog__form", novalidate: true }, content, errorBox, foot);
    const closeBtn = dismissible && el("button", {
      class: "v-btn v-btn--ghost v-btn--icon v-btn--sm", type: "button", "aria-label": t("ui.close"), onclick: () => handle.close(),
    }, icon("x"));
    const box = el("div", {
      class: `v-dialog v-dialog--${size}`, role: "dialog", "aria-modal": "true", "aria-labelledby": titleId,
      "aria-describedby": textBody ? bodyId : null, tabindex: "-1",
    }, el("div", { class: "v-dialog__head" }, el("h2", { class: "v-dialog__title", id: titleId }, title), closeBtn), form);
    const overlay = el("div", { class: "v-overlay" }, box);

    let settle;
    let closing = false;
    const entry = { overlay, box, dismissible, busy: false };
    const list = actions || [{ label: t("ui.close"), kind: "primary" }];
    const buttons = [];

    const handle = {
      el: box,
      body: content,
      closed: new Promise((resolve) => { settle = resolve; }),
      setError(text) {
        errorBox.replaceChildren(...(text ? [el("div", { class: "v-alert v-alert--warn" }, icon("alert"), el("span", {}, text))] : []));
      },
      setBusy(on, active) {
        entry.busy = on;
        const had = document.activeElement;
        for (const b of buttons) {
          b.disabled = on;
          b.querySelector(".v-spinner")?.remove();
        }
        if (closeBtn) closeBtn.disabled = on;
        if (on && active) active.prepend(el("span", { class: "v-spinner", "aria-hidden": "true" }));
        if (on && had !== box && box.contains(had) && had.disabled) { entry.refocus = had; box.focus(); }
        else if (!on && entry.refocus) { if (document.activeElement === box) entry.refocus.focus(); entry.refocus = null; }
      },
      async close(value) {
        if (closing) return;
        closing = true;
        let allowed = true;
        try { allowed = !beforeClose || (await beforeClose(value)) !== false; } catch (err) { console.error(err); }
        if (!allowed) { closing = false; return; }
        const hadFocus = overlay.contains(document.activeElement) || document.activeElement === document.body;
        dialogs.splice(dialogs.indexOf(entry), 1);
        applyInert();
        overlay.remove();
        if (hadFocus) {
          const top = dialogs[dialogs.length - 1];
          const back = opener && opener !== document.body && opener.isConnected && opener.getClientRects().length && !opener.closest("[inert]") ? opener : top && top.box;
          if (back) back.focus({ preventScroll: true });
        }
        settle(value);
      },
    };
    entry.handle = handle;

    async function run(action, button) {
      if (entry.busy) return;
      handle.setError("");
      if (action.onClick) {
        handle.setBusy(true, button);
        let result;
        try { result = await action.onClick(handle); }
        catch (err) {
          handle.setBusy(false);
          if (!err || !err.aborted) { if (!(err instanceof ApiError)) console.error(err); handle.setError((err && err.message) || t("ui.err.unknown")); }
          return;
        }
        handle.setBusy(false);
        if (result === false) return;
      }
      await handle.close(action.value);
    }

    const main = list.find((a) => a.kind === "primary" || a.kind === "danger");
    for (const action of list) {
      const button = el("button", {
        class: "v-btn" + (action.kind ? ` v-btn--${action.kind}` : ""),
        type: action === main ? "submit" : "button",
        onclick: action === main ? null : () => run(action, button),
      }, el("span", {}, action.label));
      buttons.push(button);
      foot.append(button);
    }
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      if (!main || entry.busy) return;
      let firstBad = null;
      for (const input of form.elements) {
        if (!input.willValidate) continue;
        const v = input.validity;
        if (v.valid) { if (input.dataset.vNative) { fieldError(input, ""); delete input.dataset.vNative; } continue; }
        fieldError(input, v.valueMissing ? t("ui.fillThis") : input.validationMessage);
        input.dataset.vNative = "1";
        firstBad = firstBad || input;
      }
      if (firstBad) firstBad.focus();
      else run(main, buttons[list.indexOf(main)]);
    });
    form.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.tagName === "TEXTAREA") { e.preventDefault(); form.requestSubmit(); }
    });

    document.body.append(overlay);
    dialogs.push(entry);
    applyInert();
    const first = typeof initialFocus === "string" ? box.querySelector(initialFocus) : initialFocus;
    (first || focusables(content)[0] || buttons[list.indexOf(main)] || buttons[0] || box).focus();
    return handle;
  }

  function confirmDialog({ title, message, confirmLabel, cancelLabel, danger = false }) {
    return dialog({
      title, body: message || "", size: "sm",
      actions: [
        { label: cancelLabel || t("ui.cancel"), value: false },
        { label: confirmLabel || t("ui.ok"), value: true, kind: danger ? "danger" : "primary" },
      ],
      initialFocus: danger ? ".v-dialog__foot .v-btn" : undefined,
    }).closed.then((v) => v === true);
  }

  function promptDialog({ title, message, label, value = "", type = "text", multiline, required, maxLength, confirmLabel, validate }) {
    const input = el(multiline ? "textarea" : "input", {
      class: multiline ? "v-textarea" : "v-input", type: multiline ? null : type, required, maxlength: maxLength, value,
    });
    return dialog({
      title, size: "sm", initialFocus: input,
      body: el("div", { class: "v-stack" }, message && el("p", { class: "v-dialog__text" }, message), field(label || title, input)),
      actions: [
        { label: t("ui.cancel"), value: null },
        {
          label: confirmLabel || t("ui.ok"), kind: "primary", value: true,
          onClick: async () => {
            const problem = validate && (await validate(input.value));
            fieldError(input, problem || "");
            return !problem;
          },
        },
      ],
    }).closed.then((v) => (v === true ? input.value : null));
  }

  function field(label, input) {
    if (!input.id) input.id = nextId();
    return el("div", { class: "v-field" }, el("label", { class: "v-label", for: input.id }, label), input);
  }

  function fieldError(input, message) {
    const id = (input.id || (input.id = nextId())) + "-error";
    const host = input.closest(".v-field");
    let box = (host || input.parentNode).querySelector(`[id="${CSS.escape(id)}"]`);
    const described = (input.getAttribute("aria-describedby") || "").split(" ").filter((x) => x && x !== id);
    if (message) {
      if (!box) {
        box = el("div", { class: "v-error", id });
        if (host) host.append(box); else input.after(box);
      }
      box.replaceChildren(icon("alert"), el("span", {}, message));
      input.setAttribute("aria-invalid", "true");
      described.push(id);
    } else {
      if (box) box.remove();
      input.removeAttribute("aria-invalid");
    }
    if (described.length) input.setAttribute("aria-describedby", described.join(" "));
    else input.removeAttribute("aria-describedby");
  }

  /* --------------------------------------------------------------- Toasts */

  const TOAST_ICON = { info: "info", ok: "check", warn: "alert", error: "alert", emergency: "alert" };
  const MAX_TOASTS = 5;
  let toastHost = null;
  let live = null;
  const toasts = [];

  // Announcements go through two permanent live regions: regions added together with their text are often not read out.
  function mountToasts() {
    if (toastHost) return;
    const stack = el("div", { class: "v-stack" });
    live = {
      polite: el("div", { class: "v-sr-only", role: "status", "aria-live": "polite" }),
      assertive: el("div", { class: "v-sr-only", role: "alert", "aria-live": "assertive" }),
    };
    toastHost = el("div", { class: "v-toasts", role: "region", "aria-label": t("ui.notifications"), "data-i18n-aria-label": "ui.notifications" }, stack, live.polite, live.assertive);
    toastHost.stack = stack;
    document.body.append(toastHost);
  }
  whenReady(mountToasts);

  function announce(message, urgent) {
    whenReady(() => {
      mountToasts();
      const line = el("div", {}, message);
      (urgent ? live.assertive : live.polite).append(line);
      setTimeout(() => line.remove(), 4000);
    });
  }

  function toast(message, { kind = "info", timeout, action } = {}) {
    const text = String(message);
    const sticky = kind === "error" || kind === "emergency";
    const life = timeout ?? (sticky ? 0 : 6000);
    announce(text, sticky);
    const same = toasts.find((x) => x.text === text && x.kind === kind && !action && !x.action);
    if (same) { same.count += 1; setText(same.counter, "×" + same.count); same.arm(); return same.handle; }

    const entry = { text, kind, action, count: 1, counter: el("span", { class: "v-toast__count" }) };
    let timer = 0;
    entry.arm = () => { clearTimeout(timer); if (life > 0) timer = setTimeout(close, life); };
    function close() {
      const i = toasts.indexOf(entry);
      if (i < 0) return;
      clearTimeout(timer);
      toasts.splice(i, 1);
      const hadFocus = node.contains(document.activeElement);
      node.remove();
      if (hadFocus) {
        const top = dialogs[dialogs.length - 1];
        const next = toastHost.querySelector("button") || (top && (focusables(top.overlay)[0] || top.box)) || entry.cameFrom;
        if (next && next.isConnected) next.focus({ preventScroll: true });
      }
    }
    const node = el("div", { class: `v-toast v-toast--${kind}` },
      icon(TOAST_ICON[kind] || "info"),
      el("div", { class: "v-toast__text" }, text, " ", entry.counter),
      action && el("button", { class: "v-btn v-btn--sm", type: "button", onclick: () => { close(); if (action.onClick) action.onClick(); } }, action.label),
      el("button", { class: "v-btn v-btn--ghost v-btn--sm v-btn--icon", type: "button", "aria-label": t("ui.dismiss"), onclick: close }, icon("x")));
    const pause = () => clearTimeout(timer);
    node.addEventListener("mouseenter", pause);
    node.addEventListener("mouseleave", () => { if (!node.contains(document.activeElement)) entry.arm(); });
    node.addEventListener("focusin", (e) => { pause(); if (e.relatedTarget && !toastHost.contains(e.relatedTarget)) entry.cameFrom = e.relatedTarget; });
    node.addEventListener("focusout", entry.arm);
    entry.handle = { close };
    toasts.push(entry);
    whenReady(() => {
      if (!toasts.includes(entry)) return;
      mountToasts();
      toastHost.stack.append(node);
      // Make room by dropping the oldest that would have left by itself; errors go only when nothing else is left.
      while (toasts.length > MAX_TOASTS) {
        (toasts.find((x) => x.kind !== "error" && x.kind !== "emergency") || toasts.find((x) => x.kind === "error") || toasts[0]).handle.close();
      }
      entry.arm();
    });
    return entry.handle;
  }

  function fail(err) {
    if (err && err.aborted) return;
    if (!(err instanceof ApiError)) console.error(err);
    toast((err instanceof ApiError && err.message) || t("ui.err.unknown"), { kind: "error" });
  }

  /* --------------------------------------------------- Shared event stream
     Browsers allow about six HTTP/1.1 connections per host, so the tabs of one
     browser share a single /api/events stream: the leader holds it and relays
     each message over a BroadcastChannel. A Web Lock elects the leader, and the
     browser hands it on when that tab closes. Web Locks need https or
     localhost; on plain http the tabs elect a leader by message instead, and
     if two lead, the higher id gives way. Without BroadcastChannel every tab
     has its own stream. */

  function sharedStream({ onMessage, onOpen, onChange }) {
    const TYPES = ["heartbeat", "reset", "status", "call", "incident", "callback", "triage", "config"];
    const LOCK = "vani-events";
    const self = Math.random().toString(36).slice(2) + Date.now().toString(36);
    const canLock = !!(navigator.locks && window.isSecureContext);
    let channel = null;
    let joined = false;
    let leading = false;
    let leaderId = null;
    let release = null;       // gives the lock back
    let lockAbort = null;     // leaves the queue for the lock
    let source = null;
    let open = false;         // the stream, here or in the leading tab, is delivering
    let lastId = null;
    let interval = 15;
    let heardAt = 0;
    let backoff = 1000;
    let retryTimer = 0;
    let joinTimer = 0;
    let askedAt = 0;

    const say = (msg) => { if (channel) channel.postMessage({ ...msg, from: self }); };
    const setOpen = (next) => { if (next !== open) { open = next; onChange(); } };
    const silent = () => performance.now() - heardAt > interval * 2500;

    function join() {
      if (joined) return;
      joined = true;
      heardAt = performance.now();
      channel = openChannel("vani-events");
      if (!channel) { lead(); return; }
      channel.onmessage = (e) => hear(e.data);
      if (canLock) queueForLock(false);
      else elect();
      say({ k: "hello" });
    }

    function leave() {
      if (!joined) return;
      joined = false;
      clearTimeout(joinTimer);
      const was = leading;
      stepDown();
      if (lockAbort) { lockAbort.abort(); lockAbort = null; }
      if (was) say({ k: "bye" });
      if (channel) channel.close();
      channel = null;
      open = false;
    }

    function queueForLock(steal) {
      const ctl = steal ? null : new AbortController();
      if (lockAbort) lockAbort.abort();
      lockAbort = ctl;
      navigator.locks.request(LOCK, steal ? { steal: true } : { signal: ctl.signal }, () => {
        if (!joined) return undefined;
        lockAbort = null;
        return new Promise((resolve) => { release = resolve; lead(); });
      }).catch(() => {
        // Either we left the queue ourselves, or another tab took the lock because we looked dead.
        if (!joined || (ctl && ctl.signal.aborted)) return;
        release = null;
        stepDown();
        queueForLock(false);
      });
    }

    // Plain http: ask whether someone leads, and lead if nobody answers.
    function elect(delay = 250 + Math.random() * 250) {
      clearTimeout(joinTimer);
      leaderId = null;
      say({ k: "hello" });
      joinTimer = setTimeout(() => { if (joined && !leading && !leaderId) lead(); }, delay);
    }

    function lead() {
      leading = true;
      leaderId = self;
      backoff = 1000;
      say({ k: "state", open: false, interval });
      connect();
    }

    function stepDown() {
      leading = false;
      if (leaderId === self) leaderId = null;
      clearTimeout(retryTimer);
      if (source) source.close();
      source = null;
      if (release) { release(); release = null; }
    }

    function connect() {
      clearTimeout(retryTimer);
      if (source) source.close();
      source = null;
      if (!joined || !leading || signedOut || !window.EventSource) return;
      const after = lastId;
      const mine = source = new EventSource("/api/events" + (after == null ? "" : "?last_event_id=" + after));
      heardAt = performance.now();
      mine.onopen = () => {
        if (mine !== source) return;
        backoff = 1000;
        say({ k: "open", after });
        opened(after);
      };
      mine.onerror = () => {
        if (mine !== source) return;
        // The browser gives up for good on 401 or 503, so reconnecting is always done here.
        mine.close();
        source = null;
        say({ k: "down" });
        setOpen(false);
        retryTimer = setTimeout(connect, backoff * (0.7 + Math.random() * 0.6));
        backoff = Math.min(backoff * 2, 15000);
      };
      for (const type of TYPES) {
        mine.addEventListener(type, (e) => {
          if (mine !== source) return;
          const id = type === "heartbeat" ? null : e.lastEventId;
          say({ k: "msg", type, data: e.data, id });
          receive(type, e.data, id);
        });
      }
    }

    function opened(after) {
      heardAt = performance.now();
      // The server replays from "after". If this tab was behind that point, or there was none, something may be missing.
      const gap = after == null || lastId == null || Number(after) > Number(lastId);
      if (after == null) lastId = null;
      setOpen(true);
      onOpen(gap);
    }

    function receive(type, raw, id) {
      heardAt = performance.now();
      let data = raw;
      try { data = JSON.parse(raw); } catch { /* not JSON: pass it on as text */ }
      if (type === "heartbeat") {
        if (data && data.interval > 0) interval = data.interval;
      } else if (id) {
        // A replay after a change of leader can repeat events. A reset starts a new count.
        if (type !== "reset" && lastId != null && Number(id) <= Number(lastId)) return;
        lastId = id;
      }
      setOpen(true);
      onMessage(type, data, id);
    }

    function hear(msg) {
      if (!joined || !msg || msg.from === self) return;
      const fromLeader = msg.k === "msg" || msg.k === "open" || msg.k === "state" || msg.k === "down";
      if (msg.k === "hello") {
        if (leading) say({ k: "state", open, interval });
        return;
      }
      if (msg.k === "nudge") {
        if (leading && !source) connect();
        return;
      }
      if (msg.k === "bye") {
        if (msg.from !== leaderId) return;
        leaderId = null;
        setOpen(false);
        if (!canLock) elect(50 + Math.random() * 200);
        return;
      }
      if (!fromLeader) return;
      if (leading) {
        // With a lock there is one leader; a message from another is a leftover from before the change.
        if (canLock) return;
        if (self < msg.from) { say({ k: "state", open, interval }); return; }
        stepDown();
      }
      leaderId = msg.from;
      clearTimeout(joinTimer);
      heardAt = performance.now();
      if (msg.k === "msg") receive(msg.type, msg.data, msg.id);
      else if (msg.k === "open") opened(msg.after);
      else if (msg.k === "down") setOpen(false);
      else { interval = msg.interval || interval; if (msg.open && !open) opened(null); else setOpen(!!msg.open); }
    }

    // Called every second.
    function watch() {
      if (!joined || signedOut) return;
      const now = performance.now();
      if (leading) {
        if (source && silent()) { setOpen(false); say({ k: "down" }); connect(); }
        return;
      }
      if (open && silent()) setOpen(false);
      if (open || now - askedAt < 4000) return;
      // Timers in a hidden leading tab run slowly, but a message wakes it at once.
      const unanswered = askedAt > heardAt && silent();
      askedAt = now;
      if (!unanswered) { say({ k: "hello" }); say({ k: "nudge" }); }
      else if (canLock) queueForLock(true);
      else elect();
    }

    return {
      join, leave, watch,
      reconnect() { backoff = 1000; if (leading) connect(); else say({ k: "nudge" }); },
      retryNow() { backoff = 1000; if (leading) { if (!open) connect(); } else say({ k: "nudge" }); },
      get open() { return open; },
      get leading() { return leading; },
      get heardAt() { return heardAt; },
      get maxSilence() { return interval * 2500; },
    };
  }

  /* ----------------------------------------------------------- Live data */

  const events = (() => {
    const bus = emitter();
    const TYPES = new Set(["snapshot", "state", "resync", "status", "call", "incident", "callback", "triage", "config"]);
    const RESYNC_MS = 10000;
    let opts = null;
    let pollTimer = 0;
    let soonTimer = 0;
    let tick = 0;
    let inflight = null;
    let again = false;
    let failures = 0;
    let startedAt = 0;   // monotonic ms, immune to changes of the PC clock
    let freshAt = 0;     // last successful request
    let graceUntil = 0;
    let lastResync = -Infinity;
    let state = "idle";
    let lastAt = null;
    let banner = null;

    const stream = sharedStream({
      onMessage(type, data, id) {
        if (type === "heartbeat") { if (!failures && lastAt != null) lastAt = time.now(); evaluate(); return; }
        if (type === "reset") { resync(); return; }
        soon();
        bus.emit(type, data, { type, id });
        evaluate();
      },
      onOpen(gap) { if (gap) resync(); else soon(); evaluate(); },
      onChange() { if (!stream.open) poll(); evaluate(); },
    });

    function on(type, fn) {
      if (!TYPES.has(type)) console.warn(`Vani.events: the server sends no "${type}" event`);
      return bus.on(type, fn);
    }

    function start(options = {}) {
      if (opts) return;
      opts = { snapshotUrl: "/api/status", pollMs: 3000, safetyMs: 10000, staleMs: 12000, banner: true, ...options };
      startedAt = performance.now();
      setState("connecting");
      stream.join();
      poll();
      tick = setInterval(() => { stream.watch(); evaluate(); }, 1000);
      document.addEventListener("visibilitychange", wake);
      window.addEventListener("online", wake);
      window.addEventListener("pagehide", stream.leave);
      window.addEventListener("pageshow", back);
      if (opts.banner) whenReady(mountBanner);
    }

    function stop() {
      if (!opts) return;
      opts = null;
      stream.leave();
      clearTimeout(pollTimer);
      clearTimeout(soonTimer);
      soonTimer = 0;
      clearInterval(tick);
      document.removeEventListener("visibilitychange", wake);
      window.removeEventListener("online", wake);
      window.removeEventListener("pagehide", stream.leave);
      window.removeEventListener("pageshow", back);
      setState("idle");
    }

    function resync() {
      lastResync = performance.now();
      soon(0);
      bus.emit("resync");
    }

    function soon(ms = 200) {
      if (!opts || soonTimer) return;
      soonTimer = setTimeout(() => { soonTimer = 0; refresh().catch(() => {}); }, ms);
    }

    // One request at a time, so an older answer can never overwrite a newer one.
    function refresh() {
      if (!opts) return Promise.reject(new Error("Vani.events is not started"));
      if (inflight) { again = true; return inflight; }
      const { snapshotUrl } = opts;
      inflight = (async () => {
        try {
          const data = await api(snapshotUrl || "/api/me", { timeout: 8000, background: true });
          failures = 0;
          signedOut = false;
          freshAt = performance.now();
          lastAt = time.now();
          evaluate();
          if (snapshotUrl && opts) bus.emit("snapshot", data);
          return data;
        } catch (err) {
          failures += 1;
          evaluate();
          throw err;
        } finally {
          inflight = null;
          if (again) { again = false; soon(); }
        }
      })();
      return inflight;
    }

    async function poll() {
      clearTimeout(pollTimer);
      if (!opts) return;
      await refresh().catch(() => {});
      if (!opts) return;
      // Without the stream, lists that rely on events must be refetched now and then.
      if (!stream.open && !failures && performance.now() - lastResync > RESYNC_MS) resync();
      clearTimeout(pollTimer);
      pollTimer = setTimeout(poll, stream.open && !failures ? opts.safetyMs : opts.pollMs);
    }

    // Browsers slow timers in hidden tabs, so give a returning tab a moment to catch up before calling it stale.
    function wake() {
      if (!opts || document.hidden) return;
      graceUntil = performance.now() + 2500;
      if (!stream.open) stream.retryNow();
      poll();
    }

    function back(e) {
      if (e.persisted) stream.join();
      wake();
    }

    function evaluate() {
      if (!opts) return;
      const now = performance.now();
      // A quiet stream with heartbeats proves the data is current, unless requests are failing.
      const vouched = stream.open && !failures && freshAt && now - stream.heardAt <= stream.maxSilence;
      const age = now - (freshAt || startedAt);
      let next = state;
      if (signedOut) next = "stale";
      else if (vouched) next = "live";
      else if (age > opts.staleMs) { if (now > graceUntil && !(document.hidden && !failures)) next = "stale"; }
      else if (!freshAt) next = "connecting";
      else next = stream.open ? "live" : "polling";
      setState(next);
      paintBanner();
    }

    function setState(next) {
      if (next === state) return;
      const was = state;
      state = next;
      if (next === "stale") root.dataset.stale = "true"; else delete root.dataset.stale;
      paintBanner();
      if (was === "stale" && (next === "live" || next === "polling")) toast(t("ui.stale.back"), { kind: "ok" });
      bus.emit("state", next, { lastAt });
    }

    function mountBanner() {
      if (banner) return;
      const title = el("span");
      const label = el("span");
      const retry = el("button", { class: "v-btn v-btn--sm", type: "button" }, label);
      retry.addEventListener("click", () => {
        if (signedOut) { reauth(); return; }
        busy(retry, async () => { stream.retryNow(); await refresh().catch(() => {}); });
      });
      banner = { title, label, age: el("span", { class: "v-stale__age" }) };
      banner.inner = el("div", { class: "v-stale__in", hidden: true }, icon("wifi-off"), el("div", { role: "alert" }, title), banner.age, retry);
      const node = el("div", { class: "v-stale" }, banner.inner);
      const slot = document.querySelector("[data-vani-banner]");
      if (slot) slot.append(node); else document.body.prepend(node);
      paintBanner();
    }

    function paintBanner() {
      if (!banner) return;
      const show = state === "stale";
      banner.inner.hidden = !show;
      // Only the title is announced; the ticking age is not.
      setText(banner.title, show ? t(signedOut ? "ui.stale.signedOut" : "ui.stale.title") : "");
      if (!show) return;
      setText(banner.age, lastAt ? t("ui.stale.age", { time: time.clock(lastAt), ago: time.ago(lastAt) }) : t("ui.stale.never"));
      setText(banner.label, t(signedOut ? "login.submit" : "ui.stale.retry"));
    }

    i18n.onChange(paintBanner);

    return {
      on, start, stop, refresh,
      get state() { return state; },
      get lastAt() { return lastAt; },
      get leading() { return stream.leading; },
      _paint: evaluate,
      _reconnect() { if (opts) { stream.reconnect(); poll(); } },
    };
  })();

  function connection(host) {
    const KIND = { live: "ok", polling: "info", stale: "warn", connecting: "muted", idle: "muted" };
    const dot = el("span", { "aria-hidden": "true" });
    const text = el("span");
    const draw = () => { dot.className = "v-dot v-dot--" + KIND[events.state]; setText(text, t("ui.conn." + events.state)); };
    draw();
    events.on("state", draw);
    i18n.onChange(draw);
    host.append(el("span", { class: "v-conn" }, dot, text));
  }

  /* ----------------------------------------------------------- Keyed list */

  const listState = new WeakMap();

  // Indices of the longest increasing run: those nodes stay where they are, all others move around them.
  function longestIncreasing(seq) {
    const tails = [];
    const prev = new Array(seq.length).fill(-1);
    seq.forEach((v, i) => {
      if (v < 0) return;
      let lo = 0;
      let hi = tails.length;
      while (lo < hi) { const mid = (lo + hi) >> 1; if (seq[tails[mid]] < v) lo = mid + 1; else hi = mid; }
      if (lo) prev[i] = tails[lo - 1];
      tails[lo] = i;
    });
    const keep = new Set();
    for (let i = tails.length ? tails[tails.length - 1] : -1; i >= 0; i = prev[i]) keep.add(i);
    return keep;
  }

  function list(container, items, { key, create, update, empty }) {
    const old = listState.get(container) || { nodes: new Map(), empty: null };
    const nodes = new Map();
    const position = new Map([...old.nodes.keys()].map((k, i) => [k, i]));
    const order = [];
    const seq = [];
    for (const item of items || []) {
      const k = String(key(item));
      if (nodes.has(k)) { console.warn("Vani.list: duplicate key skipped", k); continue; }
      const node = old.nodes.get(k) || create(item);
      nodes.set(k, node);
      order.push([node, item]);
      seq.push(position.has(k) ? position.get(k) : -1);
    }
    const active = document.activeElement;
    // Children this function did not add keep their place: the list stays in front of the one that followed it.
    const oldNodes = [...old.nodes.values()].filter((n) => n.parentNode === container);
    let next = oldNodes.length ? oldNodes[oldNodes.length - 1].nextSibling : null;
    if (next && next === old.empty) next = next.nextSibling;
    let lostFocus = false;
    for (const [k, node] of old.nodes) {
      if (nodes.has(k)) continue;
      if (node.contains(active)) lostFocus = true;
      node.remove();
    }
    if (old.empty) old.empty.remove();

    const keep = longestIncreasing(seq);
    // Work from the end so every node has a settled right-hand neighbour.
    for (let i = order.length - 1; i >= 0; i--) {
      const node = order[i][0];
      if (!keep.has(i) || node.parentNode !== container) {
        // moveBefore (newer browsers) keeps focus and playback even for a moved node.
        if (container.moveBefore && node.isConnected && container.isConnected) container.moveBefore(node, next);
        else container.insertBefore(node, next);
      }
      next = node;
    }
    if (update) for (const [node, item] of order) update(node, item);
    const emptyNode = !order.length && empty ? empty() : null;
    if (emptyNode) container.append(emptyNode);
    listState.set(container, { nodes, empty: emptyNode });

    if (lostFocus) {
      if (!container.hasAttribute("tabindex")) container.tabIndex = -1;
      container.focus({ preventScroll: true });
    } else if (document.activeElement !== active && container.contains(active)) active.focus({ preventScroll: true });
  }

  /* -------------------------------------------------------------- Helpers */

  const BADGES = {
    priority: { CRITICAL: ["emergency", "alert"], HIGH: ["warn", "alert"], MEDIUM: ["info", "info"], LOW: ["muted", "circle"] },
    status: { NEW: ["warn", "plus"], ASSIGNED: ["info", "user"], DISPATCHED: ["info", "arrow-right"], ON_SCENE: ["ok", "pin"], CLOSED: ["muted", "check"] },
    callback: { PENDING: ["warn", "phone-missed"], IN_PROGRESS: ["info", "phone"], DONE: ["muted", "check"] },
    call: { ANSWERED: ["ok", "phone"], MISSED: ["warn", "phone-missed"], BUSY: ["warn", "phone-off"], FAILED: ["warn", "x"] },
    service: { 100: ["", "shield"], 101: ["", "flame"], 102: ["", "medical"], 103: ["", "car"] },
  };
  const badge = {};
  for (const group of Object.keys(BADGES)) {
    badge[group] = (value) => {
      const def = BADGES[group][value];
      if (!def) return el("span", { class: "v-badge v-badge--muted" }, value == null || value === "" ? "–" : String(value));
      const labelKey = `${group}.${value}`;
      return el("span", { class: "v-badge" + (def[0] ? ` v-badge--${def[0]}` : "") }, icon(def[1]), el("span", { "data-i18n": labelKey }, t(labelKey)));
    };
  }

  async function busy(button, work) {
    if (button.getAttribute("aria-busy") === "true") return undefined;
    const focused = document.activeElement === button;
    const spinner = el("span", { class: "v-spinner", "aria-hidden": "true" });
    button.setAttribute("aria-busy", "true");
    button.disabled = true;
    button.prepend(spinner);
    try {
      return await (typeof work === "function" ? work() : work);
    } finally {
      spinner.remove();
      button.removeAttribute("aria-busy");
      button.disabled = false;
      const now = document.activeElement;
      if (focused && (!now || now === document.body || now === button) && button.isConnected) button.focus({ preventScroll: true });
    }
  }

  async function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch { /* fall through */ }
    }
    // navigator.clipboard does not exist on plain http, which is how LAN clients may connect.
    const active = document.activeElement;
    const area = el("textarea", { class: "v-sr-only", readonly: true, "aria-hidden": "true", value: text });
    const top = dialogs[dialogs.length - 1];
    (top ? top.box : document.body).append(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    area.remove();
    if (active && active.focus) active.focus({ preventScroll: true });
    return ok;
  }

  function tabs(tablist, onSelect) {
    const all = () => [...tablist.querySelectorAll('[role="tab"]')].filter((x) => !x.disabled && !x.hidden);
    function select(id, focus) {
      const target = all().find((x) => x.id === id);
      if (!target) return;
      for (const tab of tablist.querySelectorAll('[role="tab"]')) {
        const isOn = tab === target;
        tab.setAttribute("aria-selected", String(isOn));
        tab.tabIndex = isOn ? 0 : -1;
        const panel = document.getElementById(tab.getAttribute("aria-controls"));
        if (panel) panel.hidden = !isOn;
      }
      if (focus) target.focus();
      if (onSelect) onSelect(id);
    }
    tablist.setAttribute("role", "tablist");
    tablist.addEventListener("click", (e) => { const tab = e.target.closest('[role="tab"]'); if (tab) select(tab.id); });
    tablist.addEventListener("keydown", (e) => {
      const items = all();
      const at = items.indexOf(document.activeElement);
      const to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: items.length - 1 }[e.key];
      if (at < 0 || to === undefined) return;
      e.preventDefault();
      select(items[(to + items.length) % items.length].id, true);
    });
    const initial = tablist.querySelector('[role="tab"][aria-selected="true"]') || all()[0];
    if (initial) select(initial.id);
    return { select };
  }

  const Vani = window.Vani = {
    api, ApiError, qs,
    get: (path, opts) => api(path, opts),
    post: (path, body, opts) => api(path, { ...opts, method: "POST", body }),
    put: (path, body, opts) => api(path, { ...opts, method: "PUT", body }),
    patch: (path, body, opts) => api(path, { ...opts, method: "PATCH", body }),
    del: (path, opts) => api(path, { ...opts, method: "DELETE" }),
    user: null, me, can, logout, safeNext,
    events, connection,
    dialog, confirm: confirmDialog, prompt: promptDialog,
    get dialogOpen() { return dialogs.length > 0; },
    toast, fail, announce,
    i18n, t, theme, prefs, time,
    esc, el, setText, icon, badge, list, busy, copy, tabs, field, fieldError,
    _signedIn: signedInElsewhere,
  };
})();
