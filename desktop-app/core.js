"use strict";
// Pure logic for the desktop shell. No Electron imports, so `npm test` covers it.
const crypto = require("crypto");
const net = require("net");

const DEFAULT_HTTP_PORT = 8080;
const DEFAULT_HTTPS_PORT = 8443;
const VERIFY_ACCEPT = 0;
const VERIFY_REJECT = -2;
const VERIFY_CHROMIUM = -3; // keep Chromium's own verdict

function bareHost(host) {
  return String(host || "").toLowerCase().replace(/^\[|\]$/g, "").replace(/\.$/, "");
}

function isLoopback(host) {
  const h = bareHost(host);
  return h === "localhost" || h === "::1" || (net.isIPv4(h) && h.startsWith("127."));
}

/**
 * Turn what an operator types into { origin, host, port, secure }.
 * Throws an Error whose message can be shown as is.
 */
function parseServerAddress(input) {
  const text = String(input == null ? "" : input).trim();
  if (!text) throw new Error("Enter the server address, for example 192.168.1.10.");
  if (text.length > 300 || /[\s\x00-\x1f\x7f\\]/.test(text)) {
    throw new Error("The server address must not contain spaces.");
  }
  let rest = text;
  let scheme = "";
  const schemeMatch = /^([a-z][a-z0-9+.-]*):\/\//i.exec(text);
  if (schemeMatch) {
    scheme = schemeMatch[1].toLowerCase();
    rest = text.slice(schemeMatch[0].length);
    if (scheme !== "http" && scheme !== "https") {
      throw new Error("The address must start with https:// or be just the server name or IP.");
    }
  }
  // People paste the phone page's full link; only the server part matters.
  const authority = rest.split(/[/?#]/, 1)[0];
  if (authority.includes("@")) throw new Error("Do not put a user name or password in the address.");

  let host;
  let portText;
  if (authority.startsWith("[")) {
    const m = /^\[([^\]]*)\](?::(.*))?$/.exec(authority);
    if (!m || !net.isIPv6(m[1]) || m[1].includes("%")) throw new Error("That IPv6 address is not valid.");
    host = m[1].toLowerCase();
    portText = m[2];
  } else if (net.isIPv6(authority) && !authority.includes("%")) {
    host = authority.toLowerCase();
  } else {
    const m = /^([^:]*)(?::(.*))?$/.exec(authority);
    if (!m) throw new Error("That server address is not valid.");
    host = m[1].toLowerCase().replace(/\.$/, "");
    portText = m[2];
    if (/^[\d.]+$/.test(host)) {
      if (!net.isIPv4(host)) {
        throw new Error("That IP address is not complete. It needs four numbers from 0 to 255, like 192.168.1.10.");
      }
    } else if (
      host.length > 253 ||
      !host.split(".").every((l) => /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(l))
    ) {
      throw new Error("That server name is not valid. Use letters, numbers, dots and hyphens only.");
    }
  }
  if (host === "0.0.0.0" || host === "::" || host === "255.255.255.255") {
    throw new Error("Use the server's own IP address, not a placeholder.");
  }

  let port = null;
  if (portText !== undefined) {
    port = /^\d{1,5}$/.test(portText) ? Number(portText) : 0;
    if (port < 1 || port > 65535) throw new Error("The port must be a number from 1 to 65535.");
  }

  const local = isLoopback(host);
  let secure;
  if (scheme) secure = scheme === "https";
  else secure = !local || port === DEFAULT_HTTPS_PORT;
  if (!secure && !local) {
    throw new Error("The microphone only works over a secure connection. Use https:// or leave out http://.");
  }
  if (secure && port === DEFAULT_HTTP_PORT) {
    throw new Error("Port 8080 is not encrypted. Leave the port out, or use 8443.");
  }
  if (port === null) port = secure ? DEFAULT_HTTPS_PORT : DEFAULT_HTTP_PORT;

  const urlHost = net.isIPv6(host) ? `[${host}]` : host;
  const origin = new URL(`${secure ? "https" : "http"}://${urlHost}:${port}`).origin;
  return { origin, host: bareHost(new URL(origin).hostname), port, secure };
}

/** Normalise any SHA-256 fingerprint spelling to AA:BB:..., or null. */
function normalizeFingerprint(value) {
  const hex = String(value || "").replace(/^sha-?256[/:= ]*/i, "").replace(/[:\s]/g, "");
  return /^[0-9a-f]{64}$/i.test(hex) ? hex.toUpperCase().match(/../g).join(":") : null;
}

function fingerprintOfDer(der) {
  return normalizeFingerprint(crypto.createHash("sha256").update(der).digest("hex"));
}

/** Fingerprint of the first certificate in a PEM string (Electron's certificate.data). */
function fingerprintOfPem(pem) {
  const m = /-----BEGIN CERTIFICATE-----([\s\S]+?)-----END CERTIFICATE-----/.exec(String(pem || ""));
  if (!m) return null;
  const der = Buffer.from(m[1].replace(/\s+/g, ""), "base64");
  return der.length ? fingerprintOfDer(der) : null;
}

/** Read a saved config, including the 1.0 format ({serverIp}). Returns null when setup is needed. */
function normalizeConfig(raw) {
  if (!raw || typeof raw !== "object") return null;
  const address = raw.server || raw.serverIp;
  if (typeof address !== "string") return null;
  let parsed;
  try {
    parsed = parseServerAddress(address);
  } catch (_) {
    return null;
  }
  return {
    version: 2,
    server: parsed.origin,
    pin: parsed.secure ? normalizeFingerprint(raw.pin) : null,
    autostart: raw.autostart !== false,
  };
}

/**
 * Decision for session.setCertificateVerifyProc. A pin replaces normal
 * validation for the configured host only, and is strict: a different
 * certificate is refused even if some authority signed it.
 */
function certificateVerdict(config, hostname, pem) {
  if (!config || !config.pin) return VERIFY_CHROMIUM;
  if (bareHost(hostname) !== bareHost(new URL(config.server).hostname)) return VERIFY_CHROMIUM;
  return fingerprintOfPem(pem) === config.pin ? VERIFY_ACCEPT : VERIFY_REJECT;
}

/** Compare a certificate seen by the probe with the saved trust. */
function trustState({ secure, authorized, fingerprint, pin }) {
  if (!secure) return "local";
  if (pin) return fingerprint === pin ? "pinned" : "changed";
  return authorized ? "authority" : "unverified";
}

function sameOrigin(url, origin) {
  try {
    const o = new URL(url).origin;
    return o !== "null" && o === origin;
  } catch (_) {
    return false;
  }
}

/** Only the configured server gets microphone audio, notifications, clipboard writes and speaker choice. */
function permissionAllowed(serverOrigin, permission, requestingUrl, media) {
  if (!serverOrigin || !sameOrigin(requestingUrl, serverOrigin)) return false;
  if (permission === "media") {
    const kinds = (media || []).filter(Boolean);
    return kinds.length > 0 && kinds.every((k) => k === "audio");
  }
  return ["notifications", "clipboard-sanitized-write", "speaker-selection"].includes(permission);
}

/** Seconds to wait before reconnect attempt n (1-based). Capped low: this is an emergency desk. */
function retryDelay(attempt) {
  return Math.min(15, 2 ** Math.max(1, Math.min(attempt, 10)));
}

/** A freedesktop autostart entry with the program path quoted per the Exec rules. */
function autostartEntry(execPath) {
  if (!execPath || /[\r\n\0]/.test(execPath)) throw new Error("Unusable program path");
  const quoted = execPath
    .replace(/(["`$\\])/g, "\\$1") // quoting inside "..."
    .replace(/\\/g, "\\\\") // general string escaping
    .replace(/%/g, "%%"); // field codes
  return [
    "[Desktop Entry]",
    "Type=Application",
    "Name=Vani Clean Phone",
    `Exec="${quoted}"`,
    "Terminal=false",
    "X-GNOME-Autostart-enabled=true",
    "",
  ].join("\n");
}

module.exports = {
  VERIFY_ACCEPT, VERIFY_REJECT, VERIFY_CHROMIUM,
  parseServerAddress, isLoopback, normalizeFingerprint, fingerprintOfDer, fingerprintOfPem,
  normalizeConfig, certificateVerdict, trustState, sameOrigin, permissionAllowed, retryDelay, autostartEntry,
};
