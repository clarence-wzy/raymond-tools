"use strict";

// Behavioral checks for the small, dependency-free browser layer.  A tiny DOM
// shim is enough to exercise validation and report rendering without a browser.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Node {
  constructor(id = "") {
    this.id = id; this.value = ""; this.checked = false; this.hidden = false;
    this.disabled = false; this.textContent = ""; this.className = "";
    this.children = []; this.files = []; this.options = []; this.isFragment = false;
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items.flatMap((item) => item && item.isFragment ? item.children : [item]); }
  addEventListener() {}
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  scrollIntoView() {}
  querySelector(selector) {
    const match = /^option\[value=['"]([^'"]+)['"]\]$/.exec(selector);
    return match ? this.options.find((item) => item.value === match[1]) || null : null;
  }
}

const html = fs.readFileSync(path.join(__dirname, "..", "clash_health", "web", "index.html"), "utf8");
const ids = [...html.matchAll(/id="([^"]+)"/g)].map((match) => match[1]);
const elements = Object.fromEntries(ids.map((id) => [id, new Node(id)]));
elements.profile.options = ["quick", "standard", "long"].map((value) => { const item = new Node(); item.value = value; return item; });
elements.profile.value = "standard";
const document = {
  getElementById: (id) => elements[id] || (elements[id] = new Node(id)),
  createElement: () => new Node(),
  createDocumentFragment: () => { const item = new Node(); item.isFragment = true; return item; }
};
const context = {document, console, TextEncoder, setTimeout, clearTimeout, AbortController, fetch: () => { throw new Error("fetch not expected"); }};
vm.createContext(context);
let source = fs.readFileSync(path.join(__dirname, "..", "clash_health", "web", "app.js"), "utf8");
source = source.replace("void initialize();", "this.__api = {estimate, chooseMode, renderSources, expectedTexts, applyProfile, renderCoverage, renderDiagnostics, renderPhaseTiming, renderAssessment, diagnosticDetail}; this.__setExpectedTextEdited = (value) => { expectedTextEdited = value; };");
vm.runInContext(source, context, {filename: "app.js"});
const api = context.__api;

function resetReportNodes() {
  for (const id of ["coverage-list", "coverage-note", "diagnostics-list", "no-diagnostics", "timing-body", "no-timings"]) {
    elements[id].children = []; elements[id].textContent = ""; elements[id].hidden = false;
  }
}

elements["expected-texts"].value = JSON.stringify({"https://a.test": "ok", "https://old.test": "stale"});
context.__setExpectedTextEdited(false);
assert.equal(JSON.stringify(api.expectedTexts(["https://a.test"])), JSON.stringify({"https://a.test": "ok"}), "old default rules should be filtered after target removal");
elements["expected-texts"].value = JSON.stringify({"https://unknown.test": "custom"});
context.__setExpectedTextEdited(true);
assert.throws(() => api.expectedTexts(["https://a.test"]), /必须来自上方测试地址/);
elements["expected-texts"].value = JSON.stringify({"https://a.test": null});
assert.equal(JSON.stringify(api.expectedTexts(["https://a.test"])), JSON.stringify({"https://a.test": null}));

elements.profile.value = "quick";
api.applyProfile();
assert.equal(elements.duration.value, 10);
assert.equal(elements.interval.value, 10);
assert.equal(elements.timeout.value, 10);
assert.equal(elements["exit-interval"].value, 300);

resetReportNodes();
api.renderCoverage({summary:[{url:"https://a.test"}], content_checks:[{url:"https://a.test", status:"failed", passed:0, failed:1, unverified:0}], meta:{targets:["https://a.test"]}}, [{url:"https://a.test", ok:true, elapsed_ms:20}]);
const coverageText = elements["coverage-list"].children.map((item) => item.textContent).join(" ");
assert.ok(!coverageText.includes("✓ 响应内容校验"), "failed content validation must not be shown as passed");
assert.ok(coverageText.includes("! 响应内容校验"), "failed content validation should be visibly flagged");

resetReportNodes();
api.renderCoverage({content_checks:[{url:"https://a.test",enabled:false,status:"disabled"}],meta:{targets:["https://a.test"]},path:{trusted:false,verified_ip:"8.8.8.8",checks:[{ok:true}]}}, []);
const emptyCoverage = elements["coverage-list"].children.map((item) => item.textContent).join(" ");
assert.doesNotMatch(emptyCoverage, /✓/, "zero-sample disabled report must not claim successful coverage");
assert.doesNotMatch(emptyCoverage, /出口 IP 核验/, "stale verification must not count as current trusted coverage");

resetReportNodes();
api.renderDiagnostics({}, "cancelled");
assert.match(elements["no-diagnostics"].textContent, /已停止/);
assert.doesNotMatch(elements["no-diagnostics"].textContent, /未请求/);

resetReportNodes();
api.renderPhaseTiming([
  {url:"https://a.test", ok:true, phase_ms:{proxy_connect:10, tls:20, response_headers:30, response_body:40}},
  {url:"https://a.test", ok:false, phase_ms:{proxy_connect:999, tls:999, response_headers:999, response_body:999}}
]);
const timingCells = elements["timing-body"].children[0].children.map((item) => item.textContent);
assert.deepEqual(timingCells.slice(1), ["10", "20", "30", "40"], "phase table must average successful samples only");

api.renderAssessment({assessment:{label:"样本有限",level:"fair",confidence:"观察有限",evidence:{requests:2,observed_seconds:5,worst_target_success_rate:0.5},dimensions:[{label:"下载表现",level:"unknown",verdict:"未测试",detail:"<script>untrusted</script>"}],cautions:["阈值仅为经验规则"]}});
assert.equal(elements["assessment-label"].textContent,"样本有限");
assert.match(elements.assessment.className,/assessment-fair/);
assert.equal(elements["assessment-dimensions"].children[0].children[1].textContent,"未测试");
assert.equal(elements["assessment-dimensions"].children[0].children[2].textContent,"<script>untrusted</script>");
api.renderAssessment({});
assert.equal(elements["assessment-dimensions"].children.length,0,"old reports should clear prior assessment");
assert.match(api.diagnosticDetail({name:"throughput",metrics:{samples:[{status:"passed",mbps:20,elapsed_seconds:1,short_sample:true}],median_mbps:20,min_mbps:20,max_mbps:20,bytes_total:1048576}}),/短样本/);
assert.match(api.diagnosticDetail({name:"tcp",metrics:{attempts:15,success:15,p50_ms:76,p95_ms:92}}),/76.*92/);
assert.match(api.diagnosticDetail({name:"reuse",metrics:{pairs:10,saved_ms:234}}),/234 ms/);
assert.match(api.diagnosticDetail({name:"loaded",metrics:{valid:1,extra_ms:35,trials:[{extra_ms:35}]}}),/增量 35 ms/);
assert.doesNotMatch(api.diagnosticDetail({name:"loaded",metrics:{valid:0,trials:[]}}),/增量/);
elements.urls.value = "https://a.test\nhttps://a.test\nhttps://b.test";
api.estimate();
assert.equal(elements["test-estimate"].textContent,"预计 60 轮 · 每轮 2 个地址");
assert.equal(elements["preset-quick"]["aria-pressed"],"true");
elements.interval.value = "15";
api.estimate();
assert.equal(elements.custom.hidden,false);
assert.equal(elements["preset-quick"]["aria-pressed"],"false");
api.chooseMode("sources");
assert.equal(elements["panel-monitor"].hidden,true);
assert.equal(elements["panel-sources"].hidden,false);
api.renderSources({rounds:1,summary:{demo:{median_mbps:null,valid:0}},rows:[
  {round:1,source:"demo",loaded_ms:[],error:"timeout"}
]});
assert.equal(elements["sources-result"].hidden,false);
assert.equal(elements["source-bars"].children[0].children[2].textContent,"暂无样本");
api.chooseMode("test");
assert.equal(elements["sources-result"].hidden,true);
assert.equal(elements["expected-ip"].form,"test-form");
console.log("web behavior OK");
