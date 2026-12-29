"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const core = require("../core");

const origin = (text) => core.parseServerAddress(text).origin;
const PEM = (bytes) => `-----BEGIN CERTIFICATE-----\n${Buffer.from(bytes).toString("base64")}\n-----END CERTIFICATE-----\n`;

test("addresses operators type become the right origin", () => {
  assert.equal(origin(" 192.168.1.10 "), "https://192.168.1.10:8443");
  assert.equal(origin("Vani.Police.local"), "https://vani.police.local:8443");
  assert.equal(origin("https://10.0.0.5:9443/phone?x=1"), "https://10.0.0.5:9443");
  assert.equal(origin("pbx/phone"), "https://pbx:8443");
  assert.equal(origin("localhost"), "http://localhost:8080");
  assert.equal(origin("127.0.0.1:8099"), "http://127.0.0.1:8099");
  assert.equal(origin("localhost:8443"), "https://localhost:8443");
  assert.equal(origin("fd00::12"), "https://[fd00::12]:8443");
  assert.equal(origin("[fd00::12]:9000"), "https://[fd00::12]:9000");
});

test("bad addresses are refused with a message", () => {
  for (const bad of [
    "", "  ", "192.168.1", "192.168.1.300", "1", "a b", "file:///etc/passwd", "javascript://x", "http://192.168.1.10",
    "192.168.1.10:8080", "192.168.1.10:0", "192.168.1.10:99999", "192.168.1.10:abc", "user:pw@192.168.1.10",
    "0.0.0.0", "-pbx", "pbx_1", "pb\\x", "localhost.evil.com&calc", "[::1", "[zz]", "http://127.0.0.1.evil.com", null,
  ]) {
    assert.throws(() => core.parseServerAddress(bad), (e) => e.message.length > 10, String(bad));
  }
});

test("1.0 settings are kept but unpinned; broken ones ask for setup", () => {
  assert.deepEqual(core.normalizeConfig({ serverIp: "192.168.1.10" }), {
    version: 2, server: "https://192.168.1.10:8443", pin: null, autostart: true,
  });
  const pin = core.fingerprintOfDer("x");
  const saved = { version: 2, server: "https://10.0.0.5:9443", pin, autostart: false };
  assert.deepEqual(core.normalizeConfig(saved), saved);
  for (const bad of [null, [], "x", {}, { server: 5 }, { server: "http://10.0.0.5" }]) assert.equal(core.normalizeConfig(bad), null);
});

test("a pin applies strictly, and only to the configured host", () => {
  const good = PEM("server certificate");
  const pinned = { server: "https://192.168.1.10:8443", pin: core.fingerprintOfPem(good) };
  assert.equal(core.certificateVerdict(pinned, "192.168.1.10", good), core.VERIFY_ACCEPT);
  assert.equal(core.certificateVerdict(pinned, "192.168.1.10", PEM("other")), core.VERIFY_REJECT);
  assert.equal(core.certificateVerdict(pinned, "192.168.1.10", undefined), core.VERIFY_REJECT);
  assert.equal(core.certificateVerdict(pinned, "192.168.1.11", good), core.VERIFY_CHROMIUM);
  assert.equal(core.certificateVerdict({ ...pinned, pin: null }, "192.168.1.10", good), core.VERIFY_CHROMIUM);
  assert.equal(core.certificateVerdict(null, "192.168.1.10", good), core.VERIFY_CHROMIUM);
  const v6 = { ...pinned, server: "https://[fd00::12]:8443" };
  assert.equal(core.certificateVerdict(v6, "fd00::12", good), core.VERIFY_ACCEPT);
});

test("permissions: configured origin and audio only", () => {
  const server = "https://192.168.1.10:8443";
  const allowed = (p, url, media) => core.permissionAllowed(server, p, url, media);
  assert.ok(allowed("media", `${server}/phone`, ["audio"]));
  assert.ok(allowed("notifications", `${server}/`));
  assert.ok(allowed("clipboard-sanitized-write", `${server}/`));
  assert.ok(!allowed("media", `${server}/phone`, ["audio", "video"]));
  assert.ok(!allowed("media", `${server}/phone`, []));
  assert.ok(!allowed("clipboard-read", `${server}/`));
  assert.ok(!allowed("geolocation", `${server}/`));
  for (const url of ["https://192.168.1.10/", "http://192.168.1.10:8443/", `${server}.evil.com/`, "file:///x", "", "null"]) {
    assert.ok(!allowed("media", url, ["audio"]), url);
  }
  assert.ok(!core.permissionAllowed(null, "media", "https://a/", ["audio"]));
});

test("retries start fast and stay frequent", () => {
  assert.deepEqual([1, 2, 3, 4, 500].map(core.retryDelay), [2, 4, 8, 15, 15]);
});

test("autostart entry quotes the program path", () => {
  assert.match(core.autostartEntry("/opt/Vani Clean Phone/app"), /^Exec="\/opt\/Vani Clean Phone\/app"$/m);
  assert.match(core.autostartEntry("/a/100%$x"), /^Exec="\/a\/100%%\\\\\$x"$/m);
  assert.throws(() => core.autostartEntry("/a\nExec=evil"));
});

test("every file the app loads is packaged", () => {
  const root = path.join(__dirname, "..");
  const packaged = require("../package.json").build.files;
  const wanted = fs.readdirSync(root).filter((f) => /\.(js|html|css|png)$/.test(f));
  assert.deepEqual([...packaged].sort(), wanted.sort());
});
