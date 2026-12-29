"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { probeServer } = require("../probe");
const { fingerprintOfPem } = require("../core");

const PHONE = (_req, res) => res.end("<title>Vani Clean Phone</title>");

async function serve(t, handler, tls) {
  const server = tls ? https.createServer(tls, handler) : http.createServer(handler);
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  return `${tls ? "https" : "http"}://127.0.0.1:${server.address().port}`;
}

function selfSigned(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "vani-probe-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const key = path.join(dir, "k.pem");
  const cert = path.join(dir, "c.pem");
  execFileSync("openssl", ["req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "2", "-keyout", key, "-out", cert, "-subj", "/CN=vani-test"], { stdio: "ignore" });
  return { key: fs.readFileSync(key), cert: fs.readFileSync(cert) };
}

const hasOpenssl = (() => {
  try {
    execFileSync("openssl", ["version"], { stdio: "ignore" });
    return true;
  } catch (_) {
    return false;
  }
})();

test("recognises Vani, its sign-in redirect, and things that are not Vani", async (t) => {
  const check = async (handler) => probeServer(await serve(t, handler));
  assert.deepEqual((await check(PHONE)).ok, true);
  assert.equal((await check((_q, r) => r.writeHead(302, { Location: "/login?next=/phone" }).end())).ok, true);
  assert.equal((await check((_q, r) => r.writeHead(302, { Location: "https://other.example/login" }).end())).code, "not-vani");
  assert.equal((await check((_q, r) => r.end("<title>Router</title>"))).code, "not-vani");
  assert.equal((await check((_q, r) => r.writeHead(401).end())).code, "old-server");
  assert.equal((await check((_q, r) => r.writeHead(503).end())).code, "server-error");
});

test("reports bad addresses, closed ports and stalled servers", async (t) => {
  assert.equal((await probeServer("192.168.1")).code, "address");
  const probe = http.createServer();
  await new Promise((done) => probe.listen(0, "127.0.0.1", done));
  const { port } = probe.address();
  await new Promise((done) => probe.close(done));
  assert.equal((await probeServer(`127.0.0.1:${port}`)).code, "network");
  const stalled = await serve(t, () => {});
  assert.equal((await probeServer(stalled, { timeoutMs: 150 })).code, "timeout");
  const dripping = await serve(t, (_q, r) => { const i = setInterval(() => r.write("x"), 20); r.on("close", () => clearInterval(i)); });
  assert.equal((await probeServer(dripping, { timeoutMs: 200 })).code, "timeout");
});

test("certificate: first sight, matching pin, changed pin", { skip: !hasOpenssl && "openssl not found" }, async (t) => {
  const tls = selfSigned(t);
  const url = await serve(t, PHONE, tls);
  const first = await probeServer(url);
  assert.equal(first.ok, true);
  assert.equal(first.trust, "unverified");
  assert.equal(first.certificate.fingerprint, fingerprintOfPem(tls.cert));
  assert.equal(first.certificate.subject, "vani-test");
  const again = await probeServer(url, { pin: first.certificate.fingerprint });
  assert.deepEqual([again.ok, again.trust], [true, "pinned"]);
  const changed = await probeServer(url, { pin: Array(32).fill("AA").join(":") });
  assert.deepEqual([changed.ok, changed.code, changed.trust], [false, "changed", "changed"]);
  assert.equal((await probeServer(url.replace("https", "http"))).ok, false);
});
