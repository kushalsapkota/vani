"use strict";
// Checks a server from the main process before any page is loaded from it.
const http = require("http");
const https = require("https");
const { parseServerAddress, fingerprintOfDer, trustState } = require("./core");

const MAX_BODY = 256 * 1024;

const NETWORK_ERRORS = {
  ENOTFOUND: "No server with that name was found. Check the spelling or use the IP address.",
  EAI_AGAIN: "The name could not be looked up. Check this computer's network connection.",
  ECONNREFUSED: "The computer answered, but Vani is not running on that port.",
  ECONNRESET: "The server closed the connection.",
  EHOSTUNREACH: "That address cannot be reached from this network.",
  ENETUNREACH: "This computer is not connected to the network.",
  EPROTO: "That port does not offer a secure connection.",
  ERR_SSL_WRONG_VERSION_NUMBER: "That port does not offer a secure connection.",
};

/**
 * @returns {Promise<{ok:boolean, code?:string, error?:string, origin?:string,
 *   trust?:string, certificate?:{fingerprint,subject,validTo}}>}
 * ok means a Vani server answered. Trust is reported separately.
 */
function probeServer(address, { pin = null, timeoutMs = 6000 } = {}) {
  let target;
  try {
    target = parseServerAddress(address);
  } catch (err) {
    return Promise.resolve({ ok: false, code: "address", error: err.message });
  }
  return new Promise((resolve) => {
    const result = { ok: false, origin: target.origin };
    let settled = false;
    let request;
    const finish = (extra) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      request.destroy();
      resolve(Object.assign(result, extra));
    };
    // One deadline for the whole exchange, so a stalled server cannot hang setup.
    const timer = setTimeout(
      () => finish({ code: "timeout", error: "The server did not answer in time. Check the address and network cable or Wi-Fi." }),
      timeoutMs
    );

    // Verification is off only so the certificate can be read and compared with
    // the pin. No credentials are sent, and pages load only after that check.
    request = (target.secure ? https : http).get(
      `${target.origin}/phone`,
      { agent: false, rejectUnauthorized: false, headers: { Accept: "text/html" } },
      (res) => {
        const status = res.statusCode;
        if (status >= 300 && status < 400) {
          let next = null;
          try {
            next = new URL(res.headers.location || "", `${target.origin}/phone`);
          } catch (_) { /* handled below */ }
          if (next && next.origin === target.origin && next.pathname === "/login") finish({ ok: true });
          else finish({ code: "not-vani", error: "That address is not a Vani server." });
          return;
        }
        if (status === 401) {
          finish({ code: "old-server", error: "This Vani server uses an older sign-in that the desktop app does not support. Update the server." });
          return;
        }
        if (status >= 500) {
          finish({ code: "server-error", error: `The server reported a fault (${status}).` });
          return;
        }
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => {
          body += chunk;
          if (body.length > MAX_BODY) finish({ code: "not-vani", error: "That address is not a Vani server." });
        });
        res.on("end", () => {
          if (status === 200 && /<title>[^<]*vani/i.test(body)) finish({ ok: true });
          else finish({ code: "not-vani", error: "Something answered, but it is not a Vani server." });
        });
        res.on("error", () => finish({ code: "network", error: "The connection was interrupted." }));
      }
    );
    request.on("socket", (socket) => {
      if (!target.secure) {
        result.trust = "local";
        return;
      }
      socket.once("secureConnect", () => {
        const cert = socket.getPeerCertificate();
        if (!cert || !cert.raw) {
          finish({ code: "certificate", error: "The server did not present a certificate." });
          return;
        }
        const fingerprint = fingerprintOfDer(cert.raw);
        result.certificate = {
          fingerprint,
          subject: String((cert.subject && cert.subject.CN) || "unnamed"),
          validTo: String(cert.valid_to || ""),
        };
        result.trust = trustState({ secure: true, authorized: socket.authorized, fingerprint, pin });
        if (result.trust === "changed") {
          finish({ code: "changed", error: "The server's certificate is not the one this phone was set up with." });
        }
      });
    });
    request.on("error", (err) => {
      const tls = /SSL|TLS/.test(String(err.code)) ? NETWORK_ERRORS.EPROTO : null;
      finish({ code: "network", error: NETWORK_ERRORS[err.code] || tls || "The server could not be reached." });
    });
  });
}

module.exports = { probeServer };
