"use strict";

const $ = (id) => document.getElementById(id);
const MAX_YAML_BYTES = 256 * 1024;
const PAGE_SIZE = 50;
const terminalStates = new Set(["completed", "cancelled", "failed"]);
const stateLabels = {running:"测试进行中",stopping:"正在停止",completed:"测试完成",cancelled:"测试已停止",failed:"测试未完成"};
const phaseLabels = {starting:"启动独立 Mihomo",verifying:"核验代理出口",testing:"持续观察中",diagnostics:"运行专项诊断",stopping:"清理测试进程",finished:"检查结束"};
const diagnosticFields = {repeats:"diagnostic-repeats",download_mib:"download-mib",sample_seconds:"sample-seconds",
  upload_mib:"upload-mib",connection_seconds:"connection-seconds",udp_samples:"udp-samples",
  udp_interval:"udp-interval",load_concurrency:"load-concurrency"};
let currentJob = null;
let currentReport = null;
let active = false;
let comparing = false;
let selectedMode = "test";
let starting = false;
let parsing = false;
let pollTimer = null;
let pollFailures = 0;
let page = 0;
let nodes = [];
let inspectedYaml = null;
let yamlRevision = 0;
let fileReadRevision = 0;
let noticeSource = "";
let formEdited = false;
let expectedTextEdited = false;
let profileSettings = {
  quick:{duration_minutes:10,interval:10,timeout:10,exit_interval:300},
  standard:{duration_minutes:30,interval:10,timeout:10,exit_interval:300},
  long:{duration_minutes:120,interval:10,timeout:10,exit_interval:300}
};

function notice(message, source = "general", retry = false) {
  $("notice-text").textContent = message || "";
  $("notice").hidden = !message;
  if (message && !retry) $("notice").scrollIntoView({block:"nearest"});
  $("retry").hidden = !retry;
  noticeSource = source;
}

async function request(path, payload) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 25000);
  try {
    const response = await fetch(path, {
      method:payload === undefined ? "GET" : "POST",
      headers:payload === undefined ? {} : {"Content-Type":"application/json"},
      body:payload === undefined ? undefined : JSON.stringify(payload),
      cache:"no-store", signal:abort.signal
    });
    let data;
    try { data = await response.json(); }
    catch { throw new Error("本机服务返回了无法识别的响应，请检查启动窗口。"); }
    if (!response.ok) {
      const error = new Error(data.error || "请求失败（HTTP " + response.status + "）。");
      error.status = response.status;
      throw error;
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("本机服务响应超时，请稍后重新连接。");
    if (error instanceof TypeError) throw new Error("无法连接本机服务，请确认启动窗口仍在运行。");
    throw error;
  } finally { clearTimeout(timer); }
}

function setBusy(value) {
  active = value;
  $("connection").disabled = active || starting || comparing || parsing;
  $("test-dot").hidden = !active;
  $("test-settings").disabled = active || starting || comparing;
  $("run").disabled = active || starting || parsing || comparing;
  $("run").hidden = active;
  $("monitor-start").disabled = active || starting || parsing || comparing;
  $("sources-start").disabled = active || starting || parsing || comparing;
  $("inspect").disabled = active || starting || parsing;
  $("cancel").hidden = !active;
  if (!active) $("cancel").disabled = false;
}

function estimate() {
  const count = new Set($("urls").value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean)).size;
  $("target-count").textContent = count + " 个目标";
  const interval = Number($("interval").value);
  const rounds = interval > 0 ? Math.ceil(Number($("duration").value)*60/interval) : 0;
  $("test-estimate").textContent = rounds ? "预计 " + rounds + " 轮 · 每轮 " + count + " 个地址" : "请检查测试参数";
  const defaults = profileSettings[$("profile").value];
  const changed = !!defaults && (Number($("duration").value) !== defaults.duration_minutes ||
    interval !== defaults.interval || Number($("timeout").value) !== defaults.timeout ||
    Number($("exit-interval").value) !== defaults.exit_interval);
  $("custom").hidden = !changed;
  for (const key of Object.keys(profileSettings)) {
    $("preset-" + key).setAttribute("aria-pressed", String(!changed && $("profile").value === key));
  }
}

function applyProfile() {
  const value = $("profile").value;
  const settings = profileSettings[value];
  if (settings) {
    for (const [key,id] of Object.entries({duration_minutes:"duration",interval:"interval",timeout:"timeout",exit_interval:"exit-interval"})) {
      if (typeof settings[key] === "number" && Number.isFinite(settings[key])) $(id).value = settings[key];
    }
  }
  estimate();
}

function expectedTexts(urls) {
  const value = $("expected-texts").value.trim();
  if (!value) return undefined;
  let entries;
  try { entries = JSON.parse(value); }
  catch { throw new Error("响应内容校验必须是有效 JSON 对象。"); }
  if (!entries || Array.isArray(entries) || typeof entries !== "object") {
    throw new Error("响应内容校验必须是 JSON 对象，格式如 {\"https://…\": \"文本\"}。");
  }
  const normalized = {};
  for (const [url, text] of Object.entries(entries)) {
    if (!urls.includes(url)) {
      if (!expectedTextEdited) continue;
      throw new Error("响应内容校验地址必须来自上方测试地址：" + url);
    }
    if (text !== null && (typeof text !== "string" || !text.trim() || text.length > 512)) {
      throw new Error("响应内容校验必须是 null 或不超过 512 个字符的非空文本。");
    }
    normalized[url] = text === null ? null : text;
  }
  return normalized;
}

function updateTraffic() {
  if (!$("traffic-estimate")) return;
  const opts = diagnosticsOptions();
  const selected = Object.values(opts).filter(Boolean).length;
  $("diagnostic-count").textContent = selected ? selected + " 项已选" : "未开启";
  const times = Number($("diagnostic-repeats").value);
  const down = times * Number($("download-mib").value) * (Number(opts.loaded) + Number(opts.throughput));
  const up = opts.upload ? times * Number($("upload-mib").value) : 0;
  $("traffic-estimate").textContent = "已选传输上限为下载 " + down + " MiB、上传 " + up + " MiB，另计轻量请求与协议开销。";
}

function diagnosticsOptions() {
  return Object.fromEntries(["udp", "websocket", "throughput", "upload", "stream", "ipv6", "load", "tcp", "reuse", "loaded"]
    .map((name) => [name, !!$("diagnostic-" + name)?.checked]));
}

function invalidateNodes() {
  yamlRevision += 1;
  inspectedYaml = null;
  nodes = [];
  $("node").disabled = true;
  $("node").replaceChildren(new Option("请先导入配置", ""));
  $("node-info").hidden = true;
  $("node-info").textContent = "";
  $("node").removeAttribute("title");
  $("clear").hidden = !$("yaml").value;
  $("source-hint").hidden = !$("yaml").value;
  $("source-hint").textContent = "请读取节点后再开始测试。";
}

function yamlText() {
  const value = $("yaml").value;
  if (!value.trim()) throw new Error("请先选择 YAML 文件或粘贴节点配置。");
  if (new TextEncoder().encode(value).length > MAX_YAML_BYTES) throw new Error("YAML 超过 256 KB，请使用仅包含所需节点的配置。");
  return value;
}

function showSelectedNode() {
  const select = $("node");
  const info = $("node-info");
  if (!nodes.length) return;
  const label = select.value ? select.selectedOptions[0].textContent : "";
  select.title = label;
  info.textContent = label || "请选择要测试的节点。";
  // Native select.scrollWidth does not reliably include the selected text.
  const style = getComputedStyle(select);
  const width = select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const context = document.createElement("canvas").getContext("2d");
  if (context) context.font = style.fontWeight + " " + style.fontSize + " " + style.fontFamily;
  info.hidden = !!label && !!context && context.measureText(label).width <= width;
}

if (typeof ResizeObserver !== "undefined") {
  new ResizeObserver(showSelectedNode).observe($("node"));
}

async function inspectYaml(silent = false) {
  if (parsing) return false;
  const text = yamlText();
  const revision = yamlRevision;
  parsing = true;
  $("inspect").textContent = "读取中…";
  setBusy(active);
  try {
    const data = await request("/api/inspect", {yaml:text});
    if (revision !== yamlRevision || text !== $("yaml").value) return false;
    nodes = Array.isArray(data.nodes) ? data.nodes : [];
    if (!nodes.length) throw new Error("配置中没有可测试的节点。");
    const previous = $("node").value;
    $("node").replaceChildren();
    if (nodes.length > 1) {
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = "请选择一个节点";
      $("node").append(placeholder);
    }
    for (const item of nodes) {
      const option = document.createElement("option");
      option.value = item.name;
      option.textContent = item.name + " · " + String(item.type).toUpperCase();
      $("node").append(option);
    }
    $("node").value = nodes.length === 1 ? nodes[0].name : nodes.some((item) => item.name === previous) ? previous : "";
    inspectedYaml = text;
    $("node").disabled = false;
    $("source-hint").hidden = false;
    $("clear").hidden = false;
    $("paste").setAttribute("aria-expanded", "false");
    $("editor").hidden = true;
    $("import-box").hidden = true;
    $("source-hint").textContent = "已读取 " + nodes.length + " 个节点 · 配置已收起";
    showSelectedNode();
    if (!silent || noticeSource === "inspect") notice("");
    return true;
  } finally {
    parsing = false;
    $("inspect").textContent = "读取节点";
    setBusy(active);
  }
}

async function readYamlFile(file) {
  const revision = ++fileReadRevision;
  if (!file) return;
  try {
    if (!/\.ya?ml$/i.test(file.name)) throw new Error("请选择 .yaml 或 .yml 文件。");
    if (file.size > MAX_YAML_BYTES) throw new Error("YAML 文件不能超过 256 KB。");
    const value = await file.text();
    if (revision !== fileReadRevision || active || starting || comparing) return;
    $("yaml").value = value.replace(/^\uFEFF/, "");
    invalidateNodes();
    $("source-hint").textContent = "正在读取节点…";
    formEdited = true;
    notice("");
    await inspectYaml();
  } catch (error) {
    $("source-hint").hidden = true;
    notice(error.message,"inspect");
  }
  finally { $("yaml-file").value = ""; }
}

function remember(id) {
  try { sessionStorage.setItem("net-tool-stability-job", id); } catch { /* Storage is optional. */ }
}
function remembered() {
  try { return sessionStorage.getItem("net-tool-stability-job"); } catch { return null; }
}
function forget() {
  try { sessionStorage.removeItem("net-tool-stability-job"); } catch { /* Storage is optional. */ }
}
function schedulePoll(delay = 1000) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, delay);
}

async function poll() {
  if (!currentJob) return;
  const id = currentJob;
  try {
    const job = await request("/api/jobs/" + encodeURIComponent(id));
    if (id !== currentJob) return;
    pollFailures = 0;
    if (noticeSource === "poll") notice("");
    renderJob(job);
    if (active) schedulePoll();
  } catch (error) {
    if (id !== currentJob) return;
    if (error.status === 404) {
      forget();
      currentJob = null;
      setBusy(false);
      $("export-json").disabled = true;
      $("export-csv").disabled = true;
      $("progress-state").textContent = "任务已过期";
      $("progress-meta").textContent = "服务可能已重启，请重新提供配置开始测试。";
      notice(error.message,"job");
      return;
    }
    pollFailures += 1;
    notice(error.message + " 测试可能仍在运行，正在尝试恢复进度。","poll",true);
    if (pollFailures >= 3) {
      $("progress-state").textContent = "连接中断";
      $("progress-meta").textContent = "自动重试中，恢复连接后会继续显示结果。";
    }
    schedulePoll(Math.min(10000,pollFailures * 1500));
  }
}

function number(value, decimals = 1) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  return Number(value).toLocaleString("zh-CN",{maximumFractionDigits:decimals});
}
function duration(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return "—";
  const value = Math.max(0,Math.floor(Number(seconds)));
  if (value < 60) return value + " 秒";
  if (value < 3600) return Math.floor(value/60) + " 分 " + value%60 + " 秒";
  return Math.floor(value/3600) + " 时 " + Math.floor(value%3600/60) + " 分";
}
function timestamp(value) {
  if (!value) return "—";
  if (typeof value === "number") value = new Date(value*1000).toISOString();
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN",{hour12:false});
}
function cell(row, value, className = "") {
  const td = document.createElement("td");
  td.textContent = value === undefined || value === null ? "—" : String(value);
  if (className) td.className = className;
  row.append(td);
  return td;
}
function percentile(values,q) {
  if (!values.length) return null;
  const ordered = [...values].sort((a,b) => a-b);
  const position = (ordered.length-1)*q;
  const lower = Math.floor(position);
  return ordered[lower]+(ordered[Math.ceil(position)]-ordered[lower])*(position-lower);
}

function phaseValue(item, name) {
  const phases = item && item.phase_ms;
  const value = phases && typeof phases === "object" ? phases[name] : undefined;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const aliases = {proxy_connect:"proxy_connect_ms",tls:"tls_ms",response_headers:"response_headers_ms",response_body:"response_body_ms"};
  const fallback = item?.[aliases[name]];
  return typeof fallback === "number" && Number.isFinite(fallback) ? fallback : null;
}

function renderCoverage(report, rows) {
  const summaries = Array.isArray(report.summary) ? report.summary : [];
  const successful = rows.filter((item) => item && item.ok);
  const timings = successful.map((item) => item.elapsed_ms).filter((value) => typeof value === "number" && Number.isFinite(value));
  const path = report.path || {};
  const contentChecks = report.content_checks || report.meta?.content_checks;
  const contentCheckItems = Array.isArray(contentChecks) ? contentChecks : contentChecks && typeof contentChecks === "object" ? Object.values(contentChecks) : [];
  const enabledContentChecks = contentCheckItems.filter((item) => item && item.enabled !== false && item.status !== "disabled");
  const contentStatus = enabledContentChecks.some((item) => item.status === "failed") ? "failed" :
    enabledContentChecks.length && enabledContentChecks.every((item) => item.status === "passed") ? "passed" :
    enabledContentChecks.some((item) => ["partial", "unverified"].includes(item.status)) ? "partial" : "not_run";
  const covered = [];
  if (rows.length) covered.push("HTTPS 状态码", "响应大小", "总耗时");
  if (summaries.length) covered.push("按地址成功率");
  if (timings.length) covered.push("P95 / P99");
  if (path.trusted && path.verified_ip && path.checks?.length) covered.push("出口 IP 核验");
  const configuredTargets = Array.isArray(report.meta?.targets) ? report.meta.targets.length : report.meta?.targets && typeof report.meta.targets === "object" ? Object.keys(report.meta.targets).length : new Set(rows.map((item) => item.url).filter(Boolean)).size;
  const diagnostics = Array.isArray(report.diagnostics) ? report.diagnostics : Array.isArray(report.meta?.diagnostics) ? report.meta.diagnostics : [];
  const diagnosticLabels = {udp:"UDP 往返",websocket:"WebSocket",throughput:"下载吞吐",upload:"上传吞吐",stream:"长连接",ipv6:"IPv6 代理出口",load:"并发访问",tcp:"节点 TCP 建连",reuse:"新建与复用连接",loaded:"下载负载延迟"};
  const fragment = document.createDocumentFragment();
  for (const label of covered) {
    const item = document.createElement("span");
    item.className = "coverage-item coverage-yes";
    item.textContent = "✓ " + label;
    fragment.append(item);
  }
  if (enabledContentChecks.length) {
    const item = document.createElement("span");
    item.className = "coverage-item " + (contentStatus === "passed" ? "coverage-yes" : contentStatus === "failed" ? "coverage-fail" : "coverage-no");
    item.textContent = (contentStatus === "passed" ? "✓ " : contentStatus === "failed" ? "! " : "— ") + "响应内容校验" +
      (contentStatus === "partial" ? "（部分验证）" : contentStatus === "not_run" ? "（未运行）" : "");
    fragment.append(item);
  }
  for (const key of Object.keys(diagnosticLabels)) {
    const matches = diagnostics.filter((item) => item && (item.name === key || item.key === key));
    const result = matches.find((item) => item.status === "failed") || matches.find((item) => item.status === "skipped") || matches[0];
    const label = diagnosticLabels[key];
    const item = document.createElement("span");
    const status = result?.status;
    item.className = "coverage-item " + (status === "passed" ? "coverage-yes" : status === "failed" ? "coverage-fail" : "coverage-no");
    item.textContent = (status === "passed" ? "✓ " : status === "failed" ? "! " : "— ") + label +
      (status === "skipped" ? "（已跳过）" : !result ? report.meta?.diagnostics?.[key] === true ? "（未运行）" : "（未请求）" : "");
    fragment.append(item);
  }
  $("coverage-list").replaceChildren(fragment);
  const addresses = new Set(rows.map((item) => item.url).filter(Boolean));
  const limitations = report.meta?.limitations || "结果来自本机单点 HTTPS 观测，不能单独归因于代理。";
  $("coverage-note").textContent = "本次配置 " + configuredTargets + " 个测试地址，实际采样 " + addresses.size + " 个；" + limitations;
}

function diagnosticDetail(item) {
  const m = item.metrics || {};
  const stats = (d) => d?.success ? d.success + "/" + d.attempts + " 次，P50 / P95 " + number(d.p50_ms) + " / " + number(d.p95_ms) + " ms" : "无有效样本";
  if (item.name === "tcp") return stats(m) + "；相邻波动 " + number(m.median_change_ms) + " ms；最高 " + number(m.max_ms) + " ms";
  if (item.name === "reuse") return "新建 " + stats(m.cold) + "；复用 " + stats(m.warm) + (m.pairs ? "；配对节省 " + number(m.saved_ms) + " ms" : "");
  if (item.name === "loaded") {
    const trials = (m.trials || []).map((t,i) => "第" + (i+1) + "轮 " + (t.error || (number(t.download?.mbps) + " Mbps，增量 " + number(t.extra_ms) + " ms")));
    return ["有效 " + m.valid + "/" + trials.length + " 轮", ...(m.valid ? ["下载前 " + stats(m.idle), "下载中 " + stats(m.loaded), "停止后 " + stats(m.recovery), "增量 " + number(m.extra_ms) + " ms"] : []), ...trials].join("；");
  }
  if (Array.isArray(m.samples)) {
    const passed = m.samples.filter((sample) => sample.status === "passed");
    return "有效样本 " + passed.length + "/" + m.samples.length + "；中位数 " + number(m.median_mbps,2) + " Mbps；范围 " + number(m.min_mbps,2) + "–" + number(m.max_mbps,2) + " Mbps；成功样本流量 " + number((m.bytes_total || 0)/1048576,1) + " MiB。" +
      m.samples.map((sample,index) => "第" + (index+1) + "次：" + (sample.status === "passed" ? number(sample.mbps,2) + " Mbps / " + number(sample.elapsed_seconds,1) + " 秒" + (sample.short_sample ? "（短样本）" : "") : sample.error || "失败")).join("；");
  }
  if (item.name === "udp" && m.queries !== undefined) return "查询成功 " + m.success + "/" + m.queries + (m.timeouts ? "；超时 " + m.timeouts + " 次" : "") + "；失败率 " + number(m.query_failure_rate*100,1) + "%；往返中位数 " + number(m.rtt_median_ms) + " ms，P95 " + number(m.rtt_p95_ms) + " ms";
  if (item.name === "load") return "并发 " + m.concurrency + "；成功 " + m.success + "/" + m.requests + "；成功请求 P95 " + number(m.p95_ms) + " ms";
  if (item.name === "websocket" && m.echo_count !== undefined) return "同一连接维持 " + number(m.session_seconds,1) + " 秒；完成 " + m.echo_count + " 次消息回显";
  if (item.name === "stream" && m.stream_seconds !== undefined) return "持续接收 " + number(m.stream_seconds,1) + " 秒；收到 " + m.receive_chunks + " 个数据片段";
  if (item.name === "ipv6" && m.exit_ip) return "代理出口 " + m.exit_ip;
  const names = {rtt_ms:"往返 ms",download_mbps:"下载 Mbps",bytes_read:"接收字节",elapsed_ms:"耗时 ms",http_status:"HTTP",body_ms:"读取 ms",echo_bytes:"回显字节",answers:"DNS 回答"};
  return Object.entries(m).filter(([,value]) => typeof value !== "object").map(([key,value]) => (names[key] || key) + "：" + value).join(" · ");
}

function renderDiagnostics(report, state = null) {
  const raw = Array.isArray(report.diagnostics) ? report.diagnostics : Array.isArray(report.meta?.diagnostics) ? report.meta.diagnostics : [];
  const items = raw.map((item) => typeof item === "string" ? {name:item,status:"skipped"} : item).filter(Boolean);
  const labels = {udp:"UDP 查询采样",websocket:"WebSocket 心跳",throughput:"多次下载",upload:"多次上传",stream:"持续响应",ipv6:"IPv6 代理出口",load:"并发访问",tcp:"节点 TCP 建连",reuse:"新建与复用连接",loaded:"下载负载延迟"};
  const fragment = document.createDocumentFragment();
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "diagnostic-row diagnostic-" + (item.status || "skipped");
    const name = document.createElement("strong");
    name.textContent = (labels[item.name || item.key] || item.name || item.key || "专项诊断") + (item.phase === "periodic" ? "（周期复查）" : "");
    const status = document.createElement("span");
    status.textContent = item.status === "passed" ? "通过" : item.status === "failed" ? "失败" : "跳过";
    status.className = "diagnostic-status";
    const detail = document.createElement("span");
    const metrics = diagnosticDetail(item);
    const endpoint = item.endpoint ? "目标 " + item.endpoint : "";
    const limitation = item.limitations || "";
    detail.textContent = [item.error, metrics, endpoint, limitation].filter(Boolean).join(" · ") || (item.status === "skipped" ? "已跳过" : "已完成");
    row.append(name,status,detail);
    fragment.append(row);
  }
  $("diagnostics-list").replaceChildren(fragment);
  $("no-diagnostics").textContent = state === "cancelled" ? "测试已停止，专项诊断未开始。" : "尚无专项诊断记录。";
  $("no-diagnostics").hidden = items.length > 0;
}

function renderAssessment(report) {
  const value = report.assessment;
  $("assessment").className = "assessment assessment-" + (value?.level || "unknown");
  $("assessment-label").textContent = value?.label || "此报告尚无直观评价";
  $("assessment-confidence").textContent = value?.confidence || "请结合下方原始指标";
  const evidence = value?.evidence || {};
  $("assessment-evidence").textContent = value ? "已观察 " + duration(evidence.observed_seconds) + " · " + (evidence.requests || 0) + " 次请求 · 最差目标成功率 " + (evidence.worst_target_success_rate === null ? "—" : number(evidence.worst_target_success_rate*100,1) + "%") : "原始指标仍完整保留。";
  const fragment = document.createDocumentFragment();
  for (const dimension of value?.dimensions || []) {
    const card = document.createElement("div");
    card.className = "assessment-dimension dimension-" + dimension.level + (["stability","response","throughput","upload"].includes(dimension.key) ? "" : " assessment-secondary");
    const label = document.createElement("span"); label.textContent = dimension.label;
    const verdict = document.createElement("strong"); verdict.textContent = dimension.verdict;
    const detail = document.createElement("p"); detail.textContent = dimension.detail;
    card.append(label,verdict,detail); fragment.append(card);
  }
  $("assessment-dimensions").replaceChildren(fragment);
  const cautions = document.createDocumentFragment();
  for (const text of value?.cautions || []) { const item = document.createElement("li"); item.textContent = text; cautions.append(item); }
  $("assessment-cautions").replaceChildren(cautions);
  const events = document.createDocumentFragment();
  for (const event of report.runtime_events || []) { const item = document.createElement("li"); item.textContent = timestamp(event.timestamp) + "：" + event.error; events.append(item); }
  $("runtime-events").replaceChildren(events);
  $("runtime-event-section").hidden = !(report.runtime_events || []).length;
}

function renderContentChecks(report) {
  const items = Array.isArray(report.content_checks) ? report.content_checks : [];
  const fragment = document.createDocumentFragment();
  const labels = {passed:"通过",failed:"失败",partial:"部分通过",disabled:"已禁用",unverified:"未验证",not_run:"未运行"};
  for (const item of items) {
    const row = document.createElement("tr");
    cell(row,item.url,"url-cell");
    cell(row,labels[item.status] || item.status || "—", item.status === "passed" ? "result-ok" : item.status === "failed" ? "result-fail" : "");
    cell(row,item.passed, "numeric");
    cell(row,item.failed, "numeric");
    cell(row,item.unverified, "numeric");
    fragment.append(row);
  }
  $("content-check-body").replaceChildren(fragment);
  $("no-content-checks").hidden = items.length > 0;
}

function renderPhaseTiming(rows) {
  const byUrl = new Map();
  for (const item of rows) {
    if (!item.url || !item.ok) continue;
    if (!byUrl.has(item.url)) byUrl.set(item.url, {proxy_connect:[],tls:[],response_headers:[],response_body:[]});
    const values = byUrl.get(item.url);
    for (const key of Object.keys(values)) {
      const value = phaseValue(item, key);
      if (value !== null) values[key].push(value);
    }
  }
  const fragment = document.createDocumentFragment();
  let hasValues = false;
  for (const [url, values] of byUrl) {
    const row = document.createElement("tr");
    cell(row,url,"url-cell");
    for (const key of ["proxy_connect","tls","response_headers","response_body"]) {
      const value = values[key].length ? values[key].reduce((sum, item) => sum + item, 0) / values[key].length : null;
      hasValues ||= value !== null;
      cell(row,number(value),"numeric");
    }
    fragment.append(row);
  }
  $("timing-body").replaceChildren(fragment);
  $("no-timings").hidden = hasValues;
}

function renderPath(report) {
  const path = report.path || {};
  const checks = Array.isArray(path.checks) ? path.checks : [];
  const latest = checks[checks.length-1];
  const mismatch = latest && latest.ip && !latest.ok;
  $("path-light").className = "status-dot" + (path.trusted ? " connected" : checks.length ? " disconnected" : "");
  $("path-state").textContent = path.trusted ? "最近一次出口校验匹配" : mismatch ? "出口不符，测试已停止" : path.verified_ip ? "出口暂未复核" : "等待出口校验";
  if (!path.trusted && checks.length && !path.verified_ip && !mismatch) $("path-state").textContent = "出口尚未核验";
  const detail = [
    path.expected_ip ? "预期 " + path.expected_ip : "",
    path.verified_ip ? "已核验 " + path.verified_ip : "",
    path.verified_at ? "校验于 " + timestamp(path.verified_at) : ""
  ];
  $("path-info").textContent = detail.filter(Boolean).join(" · ") || "先确认出口，再开始持续探测。";
  $("result-node").textContent = report.node?.name ? report.node.name + (report.node.type ? " · " + String(report.node.type).toUpperCase() : "") : "";
  const fragment = document.createDocumentFragment();
  for (const item of checks) {
    const row = document.createElement("tr");
    cell(row,timestamp(item.timestamp),"time-cell");
    cell(row,item.ip || "—");
    cell(row,item.ok ? "匹配" : "未通过",item.ok ? "result-ok" : "result-fail");
    cell(row,item.error || (item.ok ? "与预期出口一致" : "未取得有效校验结果"),"error-cell");
    fragment.append(row);
  }
  $("path-body").replaceChildren(fragment);
  $("no-path-checks").hidden = !!checks.length;
}

function renderReport(report, state = null) {
  currentReport = report;
  $("results").hidden = false;
  const rows = Array.isArray(report.results) ? report.results : [];
  const stability = report.stability || {};
  renderAssessment(report);
  const successful = rows.filter((item) => item.ok);
  const timings = successful.map((item) => item.elapsed_ms).filter((value) => typeof value === "number" && Number.isFinite(value));
  $("success-rate").textContent = rows.length ? number(successful.length/rows.length*100) + "%" : "—";
  $("max-failures").textContent = stability.sample_count ? number(stability.max_consecutive_failures,0) : "—";
  $("outage-count").textContent = stability.sample_count ? number(stability.outage_count,0) : "—";
  $("longest-outage").textContent = stability.sample_count ? duration(stability.longest_outage_seconds) : "—";
  $("p95").textContent = number(report.request_metrics?.p95_ms ?? percentile(timings,.95));
  $("p99").textContent = number(report.request_metrics?.p99_ms ?? percentile(timings,.99));
  $("sample-description").textContent = "已完成 " + rows.length + " 次请求，" + successful.length + " 次成功；已观察 " + number(stability.sample_count || report.rounds?.length || 0,0) + " 轮。" + (stability.partial_failure_rounds ? "其中 " + stability.partial_failure_rounds + " 轮存在部分地址失败。" : "") + (stability.ongoing_outage ? "目前处于连续失败区间。" : "");
  if (report.scheduling) $("sample-description").textContent += " 漏调度 " + report.scheduling.missed_slots + " 轮；最长轮间隔 " + number(report.scheduling.max_round_gap_seconds,1) + " 秒。";
  renderCoverage(report, rows);
  renderContentChecks(report);
  renderDiagnostics(report, state);
  renderPhaseTiming(rows);
  renderPath(report);
  const outages = Array.isArray(stability.outages) ? stability.outages : [];
  const outageFragment = document.createDocumentFragment();
  for (const item of outages) {
    const row = document.createElement("tr");
    cell(row,timestamp(item.started_at),"time-cell");
    cell(row,item.recovered_at ? timestamp(item.recovered_at) : "尚未观测到恢复","time-cell");
    cell(row,duration(item.duration_seconds),"numeric");
    cell(row,item.open ? "未恢复" : "已恢复",item.open ? "result-fail" : "result-ok");
    outageFragment.append(row);
  }
  $("outage-body").replaceChildren(outageFragment);
  $("no-outages").hidden = !!outages.length;
  $("outage-description").textContent = outages.length ? "累计观测故障 " + duration(stability.total_outage_seconds) : "按完整轮次观察";
  const summary = Array.isArray(report.summary) ? report.summary : [];
  const summaryFragment = document.createDocumentFragment();
  for (const item of summary) {
    const target = (report.per_target || []).find((entry) => entry.url === item.url);
    const row = document.createElement("tr");
    cell(row,item.url,"url-cell");
    cell(row,item.success + " / " + item.count,"numeric");
    cell(row,number(item.success_rate*100) + "%","numeric");
    cell(row,number(target?.max_consecutive_failures,0),"numeric");
    cell(row,duration(target?.longest_outage_seconds),"numeric");
    cell(row,number(item.avg_ms),"numeric");
    cell(row,number(item.p95_ms),"numeric");
    cell(row,number(item.p99_ms),"numeric");
    summaryFragment.append(row);
  }
  $("summary-body").replaceChildren(summaryFragment);
  $("no-summary").hidden = !!summary.length;
  renderPage();
}

function renderPage() {
  const rows = currentReport?.results || [];
  page = Math.max(0,Math.min(page,Math.ceil(rows.length/PAGE_SIZE)-1));
  const fragment = document.createDocumentFragment();
  for (const item of rows.slice(page*PAGE_SIZE,(page+1)*PAGE_SIZE)) {
    const row = document.createElement("tr");
    cell(row,timestamp(item.timestamp),"time-cell");
    cell(row,item.url,"url-cell");
    cell(row,item.ok ? "成功" : "失败",item.ok ? "result-ok" : "result-fail");
    cell(row,item.status,"numeric");
    cell(row,number(item.elapsed_ms),"numeric");
    cell(row,item.error_category || "—");
    for (const key of ["proxy_connect","tls","response_headers","response_body"]) cell(row,number(phaseValue(item,key)),"numeric");
    cell(row,item.error || "—","error-cell");
    fragment.append(row);
  }
  $("detail-body").replaceChildren(fragment);
  $("empty-results").hidden = !!rows.length;
  $("page-description").textContent = rows.length ? "第 " + (page*PAGE_SIZE+1) + "–" + Math.min((page+1)*PAGE_SIZE,rows.length) + " 项，共 " + rows.length + " 项" : "尚无请求记录";
  $("previous-page").disabled = page === 0;
  $("next-page").disabled = (page+1)*PAGE_SIZE >= rows.length;
}

function renderJob(job) {
  const running = !terminalStates.has(job.state);
  setBusy(running);
  $("progress-section").hidden = false;
  const phase = job.phase || job.report?.meta?.phase;
  $("progress-state").textContent = running && job.state !== "stopping" ? (phaseLabels[phase] || stateLabels[job.state] || "读取进度中") : stateLabels[job.state] || "读取进度中";
  const elapsed = Math.max(0,Number(job.elapsed_seconds ?? job.report?.stability?.elapsed_seconds) || 0);
  const total = Math.max(1,Number(job.duration_seconds ?? job.report?.meta?.duration_seconds) || 1);
  $("progress-count").textContent = duration(elapsed) + " / " + duration(total) + " · " + number(job.completed || 0,0) + " 次请求";
  $("progress").max = total;
  $("progress").value = Math.min(elapsed,total);
  $("progress-meta").textContent = job.state === "stopping" ? "正在等待当前请求结束并清理独立进程，请稍候…" : running ? (phase === "starting" ? "临时分配本地端口，启动本次专用实例。" : phase === "verifying" ? "通过所选节点核对预期出口 IP；不匹配时立即停止。" : phase === "diagnostics" ? "正在执行有界专项，基础观察尚未开始计时。" : "轻量请求每轮并行进行；漏调度、异常和出口校验空窗会记录。") : job.state === "failed" ? job.error || "测试未完成，请查看出口检查与报告。" : job.state === "cancelled" ? "已停止测试并保留现有结果，临时进程和配置已清理。" : "本次观察已结束，可下载报告或调整参数再次测试。";
  if (job.state === "stopping") $("cancel").disabled = true;
  $("export-json").disabled = running || !currentJob;
  $("export-csv").disabled = running || !currentJob;
  if (job.error) notice(job.error,"job");
  renderReport(job.report || {}, job.state);
  if (selectedMode !== "test") {
    $("progress-section").hidden = true;
    $("results").hidden = true;
  }
}

async function startTest(event) {
  event.preventDefault();
  if (active || starting || parsing || comparing) return;
  notice("");
  starting = true;
  setBusy(false);
  try {
    const text = yamlText();
    if (inspectedYaml !== text) {
      const parsed = await inspectYaml(true);
      if (!parsed) throw new Error("配置已变更，请重新读取节点。");
    }
    if (!$("node").value) throw new Error("配置包含多个节点，请先选择本次测试节点。");
    const urls = $("urls").value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean);
    const expected = expectedTexts(urls);
    const payload = {
      kind:"stability",yaml:text,node:$("node").value,
      mihomo_path:$("mihomo-path").value.trim(),expected_ip:$("expected-ip").value.trim(),
      exit_url:$("exit-url").value.trim(),exit_interval:Number($("exit-interval").value),
      duration_minutes:Number($("duration").value),interval:Number($("interval").value),
      timeout:Number($("timeout").value),
      urls, profile:$("profile").value, diagnostics:diagnosticsOptions(),
      diagnostic_settings:Object.fromEntries(Object.entries(diagnosticFields).map(([key,id]) => [key,Number($(id).value)]))
    };
    if (expected !== undefined) payload.expected_texts = expected;
    const job = await request("/api/start",payload);
    clearTimeout(pollTimer);
    currentJob = job.id;
    currentReport = null;
    page = 0;
    pollFailures = 0;
    remember(currentJob);
    starting = false;
    renderJob(job);
    $("progress-section").scrollIntoView({block:"nearest"});
    if (active) schedulePoll(100);
  } catch (error) {
    starting = false;
    setBusy(false);
    notice(error.message,"start");
  }
}

async function cancelTest() {
  if (!active || !currentJob) return;
  $("cancel").disabled = true;
  try {
    const job = await request("/api/jobs/" + encodeURIComponent(currentJob) + "/cancel",{});
    renderJob(job);
    if (active) schedulePoll(300);
  } catch (error) {
    notice(error.message,"cancel");
    if (!active) $("cancel").disabled = false;
  }
}

async function download(format) {
  if (active || !currentJob) return;
  const id = currentJob;
  const button = $("export-"+format);
  button.disabled = true;
  try {
    const response = await fetch("/api/jobs/" + encodeURIComponent(id) + "/report?format=" + format,{cache:"no-store"});
    if (!response.ok) {
      const data = await response.json();
      throw new Error(data.error || "报告下载失败。");
    }
    const url = URL.createObjectURL(await response.blob());
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "proxy-stability-" + id + "." + format;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url),1000);
  } catch (error) { notice(error.message || "报告下载失败。","download"); }
  finally { button.disabled = active || currentJob !== id; }
}

async function initialize() {
  try {
    const data = await request("/api/defaults");
    if (!formEdited) {
      if (Array.isArray(data.urls) && data.urls.length) $("urls").value = data.urls.join("\n");
      if (data.expected_texts && typeof data.expected_texts === "object") $("expected-texts").value = JSON.stringify(data.expected_texts, null, 2);
      if (typeof data.profile === "string" && $("profile").querySelector("option[value='" + data.profile + "']")) $("profile").value = data.profile;
      if (data.exit_url) $("exit-url").value = data.exit_url;
      const fields = {duration_minutes:"duration",interval:"interval",timeout:"timeout",exit_interval:"exit-interval"};
      for (const [key,id] of Object.entries(fields)) if (data.defaults?.[key] !== undefined) $(id).value = data.defaults[key];
      if (data.profiles && typeof data.profiles === "object") {
        for (const [key,value] of Object.entries(data.profiles)) {
          const settings = typeof value === "number" ? {duration_minutes:value} : value;
          if (settings && typeof settings === "object") profileSettings[key] = {...profileSettings[key], ...settings};
          const option = $("profile").querySelector("option[value='" + key + "']");
          if (option && settings && typeof settings.label === "string") option.textContent = settings.label + " · " + settings.duration_minutes + " 分钟";
        }
      }
      if (data.diagnostics && typeof data.diagnostics === "object") {
        for (const [key,value] of Object.entries(data.diagnostics)) if ($("diagnostic-" + key)) $("diagnostic-" + key).checked = value === true;
      }
      for (const [key,id] of Object.entries(diagnosticFields)) if (data.diagnostic_settings?.[key] !== undefined) $(id).value = data.diagnostic_settings[key];
      updateTraffic();
      if (typeof data.profile === "string" && profileSettings[data.profile]) applyProfile();
    }
    if (data.mihomo_path) $("mihomo-hint").textContent = "已自动找到本机核心。";
    estimate();
  } catch (error) { notice(error.message,"defaults"); }
  const id = remembered();
  if (id && /^[a-zA-Z0-9_-]+$/.test(id)) {
    currentJob = id;
    try {
      const job = await request("/api/jobs/" + encodeURIComponent(id));
      renderJob(job);
      if (active) schedulePoll();
    } catch (error) {
      if (error.status === 404) {
        forget();
        currentJob = null;
        notice("上次任务已过期，请重新提供配置开始测试。","job");
      } else {
        setBusy(true);
        $("progress-section").hidden = false;
        $("progress-state").textContent = "恢复上次任务中";
        $("progress-meta").textContent = "正在重新连接本机服务，配置不会从浏览器存储恢复。";
        notice(error.message,"poll",true);
        schedulePoll();
      }
    }
  }
}

function chooseMode(key) {
  selectedMode = key;
  for (const mode of ["test","sources","monitor"]) {
    $("panel-" + mode).hidden = mode !== key;
    $("tab-" + mode).setAttribute("aria-pressed", String(mode === key));
  }
  if (key === "test") $("expected-ip").setAttribute("form", "test-form");
  else $("expected-ip").removeAttribute("form");
  $("sources-result").hidden = key !== "sources" || !$("sources-body").children.length;
  if (currentReport) $("results").hidden = key !== "test";
  if (currentJob) $("progress-section").hidden = key !== "test";
  if (!pollFailures) notice("");
}

function showEditor(open) {
  $("editor").hidden = !open;
  $("import-box").hidden = open;
  $("paste").setAttribute("aria-expanded", String(open));
  if (open) $("yaml").focus();
}

for (const key of ["monitor","sources","test"]) {
  $("tab-"+key).addEventListener("click", () => chooseMode(key));
}
for (const key of ["quick","standard","long"]) {
  $("preset-"+key).addEventListener("click", () => {
    formEdited = true;
    $("profile").value = key;
    applyProfile();
  });
}
$("monitor-link").addEventListener("click", () => {
  chooseMode("monitor");
  $("tab-monitor").focus();
});
$("paste").addEventListener("click", () => showEditor(true));
$("back").addEventListener("click", () => showEditor(false));
$("clear").addEventListener("click", () => {
  fileReadRevision++;
  $("yaml").value = $("expected-ip").value = "";
  invalidateNodes();
  showEditor(false);
  notice("");
  $("yaml-file").focus();
});
$("yaml-file").addEventListener("change", () => readYamlFile($("yaml-file").files?.[0]));
$("dropzone").addEventListener("dragover", event => {
  event.preventDefault();
  if (!$("connection").disabled) $("dropzone").classList.add("dragging");
});
$("dropzone").addEventListener("dragleave", () => $("dropzone").classList.remove("dragging"));
$("dropzone").addEventListener("drop", event => {
  event.preventDefault();
  $("dropzone").classList.remove("dragging");
  if ($("connection").disabled || parsing) return;
  if (event.dataTransfer.files.length !== 1) return notice("每次请拖入一份 YAML 配置。");
  void readYamlFile(event.dataTransfer.files[0]);
});
$("test-form").addEventListener("invalid", event => {
  const section = event.target.closest("details");
  if (section) section.open = true;
},true);
$("advanced").addEventListener("input",updateTraffic);
$("yaml").addEventListener("input",() => { fileReadRevision += 1; invalidateNodes(); });
$("inspect").addEventListener("click",async() => { if (active || starting || parsing || comparing) return; notice(""); try { await inspectYaml(); } catch (error) { notice(error.message,"inspect"); } });
$("node").addEventListener("change",showSelectedNode);
$("test-form").addEventListener("input",() => { formEdited = true; });
$("test-form").addEventListener("submit",startTest);
$("profile").addEventListener("change",applyProfile);
$("expected-texts").addEventListener("input",() => { expectedTextEdited = true; formEdited = true; });
$("cancel").addEventListener("click",cancelTest);
$("retry").addEventListener("click",() => { pollFailures = 0; clearTimeout(pollTimer); void poll(); });
for (const id of ["urls","duration","interval","timeout","exit-interval"]) $(id).addEventListener("input",estimate);
$("previous-page").addEventListener("click",() => { page -= 1; renderPage(); });
$("next-page").addEventListener("click",() => { page += 1; renderPage(); });
$("export-json").addEventListener("click",() => download("json"));
$("export-csv").addEventListener("click",() => download("csv"));
void initialize();

let monitorId = null;
async function refreshMonitor() {
  try {
    const state = await request("/api/monitor");
    monitorId = state.id || null;
    $("monitor-link").hidden = !monitorId;
    $("monitor-dot").hidden = !monitorId;
    $("monitor-badge").textContent = state.stopping ? "监控正在停止" : "监控中 · " + state.rounds + " 轮";
    $("monitor-setup").hidden = !!monitorId;
    $("monitor-stop").hidden = !monitorId;
    $("monitor-stop").disabled = !!state.stopping;
    $("monitor-report").hidden = !monitorId;
    if (monitorId) $("monitor-report").href = "/monitor/" + encodeURIComponent(monitorId) + "/report.html";
    $("monitor-status").textContent = !monitorId ? "暂无运行中的任务。可查看过往日报与趋势。" :
      state.stopping ? "正在停止，等待本轮结束。" :
      "运行中 · 已记录 " + state.rounds + " 轮 · 计划结束 " + state.end + "（北京时间）";
  } catch (error) { $("monitor-status").textContent = error.message; }
}

async function readyConfig() {
  const yaml = yamlText();
  if (inspectedYaml !== yaml && !(await inspectYaml())) throw new Error("配置已更新，请重新读取。");
  if (!$("node").value) throw new Error("请先选择要测试的节点。");
  if (!$("expected-ip").value.trim()) {
    $("expected-ip").focus();
    throw new Error("请填写预期出口 IP。");
  }
  return yaml;
}
$("sources-reverse").addEventListener("change", () => {
  $("source-budget").textContent = $("sources-reverse").checked ?
    "两轮最多 12 MiB 正文，延迟异常时自动停止。" : "单轮最多 6 MiB 正文，延迟异常时自动停止。";
});
$("monitor-start").addEventListener("click", async () => {
  if (active || starting || parsing || comparing) return notice("请先等待当前任务结束。");
  starting = true;
  setBusy(active);
  try {
    const yaml = await readyConfig();
    if (!$("monitor-hours").reportValidity() || !$("monitor-budget").reportValidity()) return;
    await request("/api/monitor/start", {yaml, node:$("node").value, expected_ip:$("expected-ip").value.trim(),
      hours:Number($("monitor-hours").value), budget:Number($("monitor-budget").value), light_only:$("monitor-light").checked});
    notice("");
    await refreshMonitor();
  } catch (error) { notice(error.message); }
  finally { starting = false; setBusy(active); }
});
$("monitor-stop").addEventListener("click", async () => {
  if (!monitorId || !window.confirm("确定停止当前长期监控吗？已采集的报告会保留，原任务无法继续。")) return;
  try {
    await request("/api/monitor/stop", {id:monitorId});
    await refreshMonitor();
  } catch (error) { notice(error.message); }
});
if (typeof window !== "undefined") {
  void refreshMonitor();
  window.setInterval(refreshMonitor, 30000);
}

let sourceTask = null;
let sourceTimer = null;

function renderSources(data) {
  clearTimeout(sourceTimer);
  sourceTask = data.task || null;
  comparing = !!data.running;
  $("sources-dot").hidden = !comparing;
  $("sources-start").hidden = comparing;
  setBusy(active);
  $("sources-stop").hidden = !data.running;
  $("sources-reverse").disabled = !!data.running;
  $("sources-status").textContent = data.status || "";
  const rows = data.rows || [];
  $("sources-result").hidden = selectedMode !== "sources" || !rows.length;
  const values = Object.entries(data.summary || {});
  const max = Math.max(1,...values.map(([,s]) => s.median_mbps || 0));
  $("source-bars").replaceChildren(...values.map(([name,s]) => {
    const line = document.createElement("div");
    const meter = document.createElement("meter");
    meter.max = max;
    meter.value = s.median_mbps || 0;
    meter.setAttribute("aria-label",name);
    meter.hidden = s.median_mbps == null;
    const speed = document.createElement("strong");
    speed.textContent = s.median_mbps == null ? "暂无样本" : s.median_mbps + " Mbps";
    line.append(name, meter, speed);
    return line;
  }));
  $("sources-body").replaceChildren(...rows.map(row => {
    const tr = document.createElement("tr");
    const peak = row.loaded_ms.length ? Math.max(...row.loaded_ms) : "—";
    for (const value of [row.round, row.source, row.mbps, row.body_mbps, row.first_ms,
      (row.idle_ms ?? "—") + " / " + peak, row.error || (row.complete ? "2 MiB" : "3 秒")]) {
      const td = document.createElement("td");
      td.textContent = String(value ?? "—");
      tr.append(td);
    }
    return tr;
  }));
  $("sources-summary").textContent = "有效样本　" +
    Object.entries(data.summary || {}).map(([name, s]) => name + " " + s.valid + "/" + data.rounds).join(" · ");
  if (data.running) sourceTimer = setTimeout(refreshSources, 1000);
}

async function refreshSources() {
  try { renderSources(await request("/api/sources")); }
  catch (error) {
    $("sources-status").textContent = error.message;
    if (sourceTask) sourceTimer = setTimeout(refreshSources, 3000);
  }
}

$("sources-start").addEventListener("click", async () => {
  if (active || starting || parsing) return notice("请先等待当前测试结束。");
  starting = true;
  setBusy(active);
  try {
    const yaml = await readyConfig();
    renderSources(await request("/api/sources/start", {
      yaml, node:$("node").value, expected_ip:$("expected-ip").value.trim(),
      rounds:$("sources-reverse").checked ? 2 : 1
    }));
    notice("");
  } catch (error) {
    notice(error.message);
    void refreshSources();
  } finally { starting = false; setBusy(active); }
});
$("sources-stop").addEventListener("click", async () => {
  if (!sourceTask) return;
  try { renderSources(await request("/api/sources/stop", {task:sourceTask})); }
  catch (error) { notice(error.message); }
});
if (typeof window !== "undefined") void refreshSources();
