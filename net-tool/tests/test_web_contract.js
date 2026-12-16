"use strict";

// Small dependency-free regression checks for the browser contract.  These do
// not pretend to execute DOM code; they catch accidental drift between the
// rendered controls, payload fields, and report sections.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "clash_health", "web", "index.html"), "utf8");
const app = fs.readFileSync(path.join(root, "clash_health", "web", "app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "clash_health", "web", "style.css"), "utf8");

const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
assert.equal(new Set(ids).size,ids.length,"duplicate DOM IDs");
for (const id of [
  "tab-test", "tab-monitor", "tab-sources", "monitor-start", "monitor-stop", "sources-start",
  "source-bars", "connection", "dropzone", "paste", "clear", "preset-quick", "preset-standard", "preset-long",
  "profile", "expected-texts", "diagnostic-udp", "diagnostic-websocket",
  "diagnostic-throughput", "diagnostic-stream", "diagnostic-ipv6",
  "content-check-body", "diagnostics-list", "timing-body", "assessment", "assessment-dimensions",
  "diagnostic-tcp", "diagnostic-reuse", "diagnostic-loaded", "traffic-estimate", "diagnostic-upload", "diagnostic-load", "diagnostic-repeats", "download-mib", "sample-seconds",
  "upload-mib", "connection-seconds", "udp-samples", "udp-interval", "load-concurrency", "runtime-events"
]) assert.match(html, new RegExp(`id="${id}"`), `missing #${id}`);
for (const profile of ["quick", "standard", "long"]) assert.match(html, new RegExp(`value="${profile}"`));
for (const field of ["profile", "expected_texts", "diagnostics"]) assert.match(app, new RegExp(field));
assert.match(app, /diagnostics:"运行专项诊断"/);
assert.match(app, /if \(!item\.url \|\| !item\.ok\) continue/);
for (const className of ["diagnostic-row", "coverage-fail", "diagnostic-options"]) assert.match(css, new RegExp(`\\.${className}`));
console.log("web contract OK");
