"use strict";
(() => {
  Vani.i18n.register({
    en: {
      "app.title": "Desk phone", "app.back": "Dashboard",
      "app.lead": "Answer emergency calls on this computer, in the browser or with the desktop app.",
      "app.web": "Phone in the browser", "app.web.t": "Nothing to install. Keep the tab open: a closed tab does not ring.",
      "app.web.open": "Open the phone",
      "app.insecure": "This page was opened without HTTPS, so the browser will not allow the microphone. Open the phone through the HTTPS address of this server, usually {url}",
      "app.desktop": "Desktop app",
      "app.desktop.t": "Starts with the computer, stays in the system tray and comes to the front when a call arrives.",
      "app.loading": "Looking for installers…", "app.failed": "The list of installers could not be loaded.",
      "app.outdated": "A new desktop build is needed", "app.outdated.t": "The desktop apps on this server are too old and are not offered. Ask the administrator to build a new version. Until then, use the phone in the browser.",
      "app.outdated.some": "Some old builds are not offered:", "app.nobuild": "No desktop app on this server yet",
      "app.nobuild.t": "Ask the administrator to build it. Until then, use the phone in the browser.",
      "app.missing": "There is no current build for {os}. Use the phone in the browser on those computers.",
      "app.already": "If an old desktop app is already installed on a desk, stop using it and use the browser phone.",
      "app.download": "Download", "app.yours": "For this computer", "app.sha": "SHA-256 checksum",
      "app.how.deb": "Debian or Ubuntu. Open a terminal in the download folder and run:",
      "app.how.appimage": "Other Linux systems. Allow the file to run, then start it:",
      "app.how.exe": "Windows 10 or 11. Open the file. If Windows says the publisher is unknown, continue only if you downloaded it from this page.",
      "app.how.zip": "Windows 10 or 11. Extract the whole folder first, then start the .exe file inside it.",
      "app.how.bat": "Windows. Open the file and enter the server address when asked.",
      "app.how.sh": "Linux. Run it with the address of this server:",
      "app.first": "First start of the desktop app",
      "app.first.need": "Before you start, get three things from the administrator: the certificate fingerprint of the server, your extension and its password.",
      "app.s1": "Enter the server address:",
      "app.s2": "The app shows the certificate fingerprint of the server: 32 pairs of letters and digits.",
      "app.s3": "Compare every pair with the fingerprint the administrator gave you. Tick the box only if all of them match.",
      "app.s4": "Save, then sign in with your extension and allow the microphone.",
      "app.differ": "If the fingerprints differ, stop and call the administrator. Another machine may be answering in place of the server and could listen to emergency calls.",
      "app.admin": "For the administrator: how to read the fingerprint",
      "app.admin.t": "Run this on the server and give the result to the operator in person or by phone, not through this page.",
      "app.short": "Shortcuts to the browser phone",
      "app.short.t": "These small files do not contain the desktop app. They open the browser phone in its own window."
    },
    ne: {
      "app.title": "डेस्क फोन", "app.back": "ड्यासबोर्ड",
      "app.lead": "यस कम्प्युटरमा ब्राउजर वा डेस्कटप एपबाट आपतकालीन कल उठाउनुहोस्।",
      "app.web": "ब्राउजरमा फोन", "app.web.t": "केही इन्स्टल गर्नु पर्दैन। ट्याब खुला राख्नुहोस्: बन्द ट्याबमा घन्टी बज्दैन।",
      "app.web.open": "फोन खोल्नुहोस्",
      "app.insecure": "यो पृष्ठ HTTPS बिना खोलिएको छ, त्यसैले ब्राउजरले माइक्रोफोन चलाउन दिँदैन। यस सर्भरको HTTPS ठेगानाबाट फोन खोल्नुहोस्, प्रायः {url}",
      "app.desktop": "डेस्कटप एप",
      "app.desktop.t": "कम्प्युटरसँगै सुरु हुन्छ, सिस्टम ट्रेमा बस्छ र कल आउँदा अगाडि आउँछ।",
      "app.loading": "इन्स्टलर खोज्दै…", "app.failed": "इन्स्टलरको सूची लोड हुन सकेन।",
      "app.outdated": "नयाँ डेस्कटप एप बनाउनु आवश्यक छ", "app.outdated.t": "यस सर्भरमा भएका डेस्कटप एप धेरै पुराना छन्, त्यसैले दिइएको छैन। प्रशासकलाई नयाँ संस्करण बनाउन भन्नुहोस्। त्यतिन्जेल ब्राउजरको फोन चलाउनुहोस्।",
      "app.outdated.some": "केही पुराना संस्करण दिइएको छैन:", "app.nobuild": "यस सर्भरमा अहिलेसम्म डेस्कटप एप छैन",
      "app.nobuild.t": "प्रशासकलाई बनाउन भन्नुहोस्। त्यतिन्जेल ब्राउजरको फोन चलाउनुहोस्।",
      "app.missing": "{os} का लागि हालको संस्करण छैन। ती कम्प्युटरमा ब्राउजरको फोन चलाउनुहोस्।",
      "app.already": "कुनै डेस्कमा पुरानो डेस्कटप एप इन्स्टल छ भने त्यो नचलाउनुहोस्, ब्राउजरको फोन चलाउनुहोस्।",
      "app.download": "डाउनलोड", "app.yours": "यस कम्प्युटरका लागि", "app.sha": "SHA-256 चेकसम",
      "app.how.deb": "Debian वा Ubuntu। डाउनलोड फोल्डरमा टर्मिनल खोलेर चलाउनुहोस्:",
      "app.how.appimage": "अन्य Linux। फाइललाई चल्न अनुमति दिएर सुरु गर्नुहोस्:",
      "app.how.exe": "Windows 10 वा 11। फाइल खोल्नुहोस्। Windows ले प्रकाशक अज्ञात भने, यही पृष्ठबाट डाउनलोड गरेको भए मात्र अगाडि बढ्नुहोस्।",
      "app.how.zip": "Windows 10 वा 11। पहिले पूरा फोल्डर एक्स्ट्र्याक्ट गर्नुहोस्, अनि भित्रको .exe फाइल खोल्नुहोस्।",
      "app.how.bat": "Windows। फाइल खोल्नुहोस् र सोधिएपछि सर्भरको ठेगाना लेख्नुहोस्।",
      "app.how.sh": "Linux। यस सर्भरको ठेगानासहित चलाउनुहोस्:",
      "app.first": "डेस्कटप एप पहिलो पटक खोल्दा",
      "app.first.need": "सुरु गर्नुअघि प्रशासकबाट तीन कुरा लिनुहोस्: सर्भरको प्रमाणपत्र फिंगरप्रिन्ट, तपाईंको एक्सटेन्सन र त्यसको पासवर्ड।",
      "app.s1": "सर्भरको ठेगाना लेख्नुहोस्:",
      "app.s2": "एपले सर्भरको प्रमाणपत्र फिंगरप्रिन्ट देखाउँछ: अक्षर र अंकका ३२ जोडी।",
      "app.s3": "प्रशासकले दिएको फिंगरप्रिन्टसँग हरेक जोडी मिलाउनुहोस्। सबै मिले मात्र बाकसमा चिन्ह लगाउनुहोस्।",
      "app.s4": "सेभ गर्नुहोस्, अनि आफ्नो एक्सटेन्सनबाट साइन इन गरी माइक्रोफोनलाई अनुमति दिनुहोस्।",
      "app.differ": "फिंगरप्रिन्ट मिलेन भने रोकिनुहोस् र प्रशासकलाई फोन गर्नुहोस्। सर्भरको सट्टा अर्को मेसिनले जवाफ दिइरहेको र आपतकालीन कल सुनिरहेको हुन सक्छ।",
      "app.admin": "प्रशासकका लागि: फिंगरप्रिन्ट कसरी हेर्ने",
      "app.admin.t": "सर्भरमा यो चलाउनुहोस् र नतिजा अपरेटरलाई भेटेर वा फोनमा दिनुहोस्, यस पृष्ठबाट होइन।",
      "app.short": "ब्राउजर फोनका सर्टकट",
      "app.short.t": "यी साना फाइलमा डेस्कटप एप हुँदैन। यिनले ब्राउजरको फोन छुट्टै विन्डोमा खोल्छन्।"
    }
  });

  const t = Vani.t;
  const el = Vani.el;
  const $ = (id) => document.getElementById(id);
  const OS = { linux: "Linux", windows: "Windows" };
  const agent = navigator.userAgent;
  const mine = /Windows/.test(agent) ? "windows" : /Linux/.test(agent) && !/Android/.test(agent) ? "linux" : "";
  const httpsHost = location.protocol === "https:" ? location.host : location.hostname + ":8443";
  let data = null;
  let failed = "";

  const kind = (name) => (/\.(deb|appimage|exe|zip|bat|sh)$/i.exec(name || "") || ["", ""])[1].toLowerCase();
  // Single quotes keep the shell from reading anything inside the name.
  const quote = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";

  function command(f) {
    const file = quote("./" + f.filename);
    return { deb: `sudo apt install ${file}`, appimage: `chmod +x ${file}\n${file}`,
      sh: `bash ${file} ${quote("https://" + httpsHost + "/phone")}` }[kind(f.filename)];
  }

  function fileRow(f) {
    const how = "app.how." + kind(f.filename);
    const cmd = command(f);
    // Only same-origin download links are followed.
    const url = new URL(f.url, location.origin);
    return el("div", { class: "ad-file" },
      el("div", { class: "ad-file__row" },
        el("div", {},
          el("div", { class: "ad-file__name" }, f.filename),
          el("div", { class: "v-muted v-small" }, [OS[f.os], f.version, f.size_mb].filter(Boolean).join(" · ")),
          f.os === mine && el("span", { class: "v-badge v-badge--info" }, t("app.yours"))),
        url.origin === location.origin && el("a", {
          class: "v-btn" + (f.os === mine ? " v-btn--primary" : ""), href: url.href, download: f.filename,
          "aria-label": t("app.download") + " " + f.filename
        }, Vani.icon("download"), t("app.download"))),
      t(how) !== how && el("p", { class: "v-muted" }, t(how)),
      cmd && el("pre", { class: "v-mono", tabindex: "0" }, cmd),
      f.sha256 && el("details", {}, el("summary", {}, t("app.sha")), el("pre", { class: "v-mono", tabindex: "0" }, f.sha256)));
  }

  function notice(tone, title, ...body) {
    return el("div", { class: "v-alert v-alert--" + tone }, Vani.icon(tone === "warn" ? "alert" : "info"),
      el("div", { class: "v-stack" }, el("strong", {}, title), ...body));
  }

  function render() {
    $("ad-host").textContent = httpsHost;
    $("ad-insecure").hidden = window.isSecureContext;
    $("ad-insecure").textContent = t("app.insecure", { url: "https://" + httpsHost + "/phone" });

    const state = $("ad-state");
    if (failed) {
      state.replaceChildren(notice("warn", t("app.failed"), el("span", {}, failed),
        el("div", {}, el("button", { class: "v-btn", type: "button", onclick: load }, t("ui.retry")))));
      return;
    }
    if (!data) return state.replaceChildren(el("p", { class: "v-muted" }, t("app.loading")));

    const files = [...(data.files || [])].sort((a, b) => (b.os === mine) - (a.os === mine));
    const isShortcut = (f) => ["bat", "sh"].includes(kind(f.filename));
    const apps = files.filter((f) => !isShortcut(f));
    const shortcuts = files.filter(isShortcut);
    const outdated = (data.outdated || []).map((o) => (typeof o === "string" ? { filename: o } : o));
    const oldList = outdated.length && el("ul", {}, ...outdated.map((o) =>
      el("li", {}, [[o.filename || o.label, o.version].filter(Boolean).join(" "), o.reason].filter(Boolean).join(": "))));

    const parts = [];
    if (!apps.length && outdated.length) {
      parts.push(notice("warn", t("app.outdated"), el("span", {}, t("app.outdated.t")), oldList, el("span", {}, t("app.already")),
        el("div", {}, el("a", { class: "v-btn v-btn--primary", href: "/phone" }, t("app.web.open")))));
    } else if (!apps.length) {
      parts.push(notice("info", t("app.nobuild"), el("span", {}, t("app.nobuild.t"))));
    } else {
      for (const os of Object.keys(OS)) {
        if (!apps.some((f) => f.os === os)) parts.push(el("p", { class: "v-alert v-alert--warn" }, t("app.missing", { os: OS[os] })));
      }
      if (oldList) parts.push(notice("info", t("app.outdated.some"), oldList, el("span", {}, t("app.already"))));
    }
    state.replaceChildren(...parts);
    $("ad-files").replaceChildren(...apps.map(fileRow));
    $("ad-short").hidden = !shortcuts.length;
    $("ad-shortcuts").replaceChildren(...shortcuts.map(fileRow));
  }

  async function load() {
    failed = "";
    data = null;
    render();
    try {
      data = await Vani.get("/api/app/files");
      if (!data || !Array.isArray(data.files)) throw new Error(t("app.failed"));
    } catch (err) {
      failed = err.message;
    }
    render();
  }

  Vani.prefs($("ad-prefs"));
  $("ad-copy").addEventListener("click", async () => {
    if (await Vani.copy($("ad-cmd").textContent)) Vani.toast(t("ui.copied"), { kind: "ok" });
  });
  Vani.i18n.onChange(render);
  load();
})();
