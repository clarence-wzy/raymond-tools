"""Redacted monitoring snapshots, local day reports and cross-run history."""
from collections import defaultdict
import csv
from datetime import datetime, timedelta, timezone
from html import escape
import io
import json
import os
import re
from statistics import median
from pathlib import Path
import time
import uuid

from .core import _percentile

ROOT = Path(__file__).resolve().parents[2] / "net-tool-reports" / "monitor"
TZ = timezone(timedelta(hours=8))
CSS = Path(__file__).with_name("web") / "monitor.css"


def stamp(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime("%Y-%m-%d %H:%M:%S")


def new_folder(root, start):
    folder = root / (datetime.fromtimestamp(start, TZ).strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
    folder.mkdir(mode=0o700)
    return folder


def atomic(path, data):
    tmp = path.with_suffix(path.suffix + ".part")
    with tmp.open("w", encoding="utf-8", newline="") as stream:
        stream.write(data)
    os.replace(tmp, path)


def metrics(rows):
    http = [ms for r in rows for ms in r["https"]]
    good = [ms for ms in http if ms is not None]
    tcp = [r["tcp"] for r in rows if r["tcp"] is not None]
    speeds = [r["mbps"] for r in rows if r["mbps"] is not None]
    ws = [r["ws"] for r in rows if r["ws"] is not None]
    pairs = [abs(a["tcp"]-b["tcp"]) for a, b in zip(rows, rows[1:])
             if b["slot"] == a["slot"]+1 and a["tcp"] is not None and b["tcp"] is not None]
    return dict(rounds=len(rows), verified=sum(r["verified"] for r in rows),
                http=f"{len(good)}/{len(http)}", p50=_percentile(good, .5),
                p95=_percentile(good, .95), p99=_percentile(good, .99),
                tcp=_percentile(tcp, .5), jitter=_percentile(pairs, .5),
                udp=f'{sum(r["udp"][0] for r in rows)}/{sum(r["udp"][1] for r in rows)}',
                udp_ms=_percentile([r["udp"][2] for r in rows if r["udp"][2] is not None], .5),
                ws=f"{sum(ws)}/{len(ws)}", speed=round(median(speeds), 3) if speeds else None, downloads=len(speeds),
                events=sum(bool(r["events"]) for r in rows))


def groups(rows, size):
    result = defaultdict(list)
    for row in rows:
        result[stamp(row["epoch"])[:size]].append(row)
    return result


def display(value):
    return "—" if value is None or value == "0/0" else escape(str(value))


def table(recs):
    headings = ["时段 / 任务", "轮次", "出口通过", "HTTPS", "P50", "P95", "P99", "TCP", "波动",
                "UDP", "UDP RTT", "WSS", "Mbps", "下载次数", "异常轮"]
    head = "".join(f"<th>{s}</th>" for s in headings)
    body = "".join("<tr><td>" + title + "</td>" +
                   "".join(f"<td>{display(v)}</td>" for v in data.values()) + "</tr>"
                   for title, data in recs)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def plot(rows, series, unit, start, end):
    values = [r[k] for r in rows for k in series if r.get(k) is not None]
    if not values:
        return "<p>暂无有效样本</p>"
    top = max(max(values)*1.1, 1)
    parts = ['<svg viewBox="0 0 940 204" role="img" aria-label="按时间展示的趋势图">']
    for n in range(5):
        y = 16+n*38
        parts.append(f'<path d="M65 {y}H908" stroke="#e2e9e7"/><text x="56" y="{y+4}" text-anchor="end">{top*(4-n)/4:.1f}</text>')
        parts.append(f'<text x="{65+n*210}" y="193" text-anchor="middle">{stamp(start+(end-start)*n/4)[5:16]}</text>')
    for key, (title, color) in series.items():
        last = None
        for row in rows:
            if row.get(key) is None:
                continue
            x = 65+843*(row["epoch"]-start)/max(1,end-start)
            y = 168-152*row[key]/top
            if last and row["slot"]-last[0] == (24 if key == "mbps" else 1):
                parts.append(f'<path d="M{last[1]:.1f} {last[2]:.1f}L{x:.1f} {y:.1f}" stroke="{color}" stroke-width="1.8"/>')
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="{color}"><title>{stamp(row["epoch"])} · {title} {row[key]} {unit}</title></circle>')
            last = row["slot"], x, y
    return "".join(parts) + "</svg>"


def page(title, body, refresh=False, offline=True):
    style = f"<style>{CSS.read_text(encoding='utf-8')}</style>" if offline else '<link rel="stylesheet" href="/clash_health/monitor.css">'
    reload = '<meta http-equiv="refresh" content="90">' if refresh else ""
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{title} · Net Tool</title>{style}{reload}<main><header>NET TOOL　 /　 网络观测　 ·　 北京时间</header>'
            f'<h1>{title}</h1>{body}<footer>仅本机保存　 ·　 连接与协议探针均可能受测试站影响</footer></main></html>')


def render(state, day=None, offline=True):
    all_rows = state["rows"]
    rows = [r for r in all_rows if day is None or stamp(r["epoch"]).startswith(day)]
    stats = metrics(rows)
    start, end = state["start"], state["end"]
    if day:
        lo = datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp()
        start, end = max(start, lo), min(end, lo+86400)
    live = state["status"] == "运行中"
    title = f"网络日报 · {day}" if day else "网络质量趋势"
    cards = [("HTTPS 成功 / 尝试", stats["http"]), ("HTTPS P95 · ms", stats["p95"]),
             ("UDP 成功 / 尝试", stats["udp"]), ("下载中位 · Mbps", stats["speed"])]
    block = "".join(f"<div>{key}<strong>{display(value)}</strong></div>" for key, value in cards)
    total = sum(r["reserved"] for r in all_rows if state["updated"]-r["epoch"] < 86400)
    body = (f'<p><b>{display(state["status"])}</b>　{stamp(start)} 至 {stamp(end)}　·　更新于 {stamp(state["updated"])}</p>'
            f'<p>任务共记录 {len(all_rows)} / {int((state["end"]-state["start"])/300)} 轮，漏调度 {state["missed"]} 轮。'
            f'近 24 小时预算预留 {total/1048576:.2f} / {state["budget"]} MiB，协议和重传开销另计。</p>'
            f'<div class="cards">{block}</div>')
    if live and time.time()-state["updated"] > 660:
        body += "<aside>记录已超过两轮未更新，请检查本机休眠状态或采样进程。</aside>"
    if not day:
        body += '<p>按日期查看　' + '　'.join(f'<a href="{d}.html">{d}</a>' for d in groups(rows, 10)) + '</p>'
    else:
        body += '<p><a href="report.html">返回完整趋势</a></p>'
    if any(r.get("guard") for r in all_rows):
        body += "<aside>已触发负载保护，本任务不再安排短下载。</aside>"
    if state["light_only"]:
        body += "<aside>本任务仅做轻量监控。</aside>"
    points = [dict(r, http=_percentile([x for x in r["https"] if x is not None], .5)) for r in rows]
    body += '<section><h2>响应延迟 · ms</h2><p><b>● HTTPS 每轮中位</b>　<em>● TCP 建连</em>　悬停查看样本</p>'
    body += plot(points, {"http": ("HTTPS", "#137765"), "tcp": ("TCP", "#b45c1c")}, "ms", start, end)
    body += '</section><section><h2>单连接下载 · Mbps</h2><p>东京 Vultr，正文最多 2 MiB 或 3 秒。计入建立连接时间，空缺不计为零。</p>'
    body += plot(points, {"mbps": ("下载", "#285c99")}, "Mbps", start, end)
    body += '</section><section><h2>分时对照</h2><p>耗时单位为毫秒。波动为相邻轮 TCP 耗时差绝对值的中位数。仅用成功请求计算分位数。小样本 P99 仅供参考。</p>'
    body += table([("合计", stats)]+[(k+":00", metrics(v)) for k,v in groups(rows,13).items()]) + "</section>"
    failures = [f'<li><time>{stamp(r["epoch"])}</time>　{escape("、".join(r["events"]))}</li>' for r in rows if r["events"]]
    for prev, row in zip(rows, rows[1:]):
        gap = row["slot"]-prev["slot"]-1
        if gap:
            failures.append(f'<li>{stamp(prev["epoch"])} 至 {stamp(row["epoch"])} 间缺测 {gap} 轮</li>')
    body += f'<section><h2>异常时间记录</h2><ul>{"".join(failures) or "<li>暂无异常记录</li>"}</ul></section>'
    return page(title, body, live and not day, offline)


def history(root, offline=True):
    recs = []
    for path in sorted(root.glob("*/state.json"), reverse=True):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not valid_id(path.parent.name):
                continue
            name = path.parent.name
            link = f'{name}/report.html'
            label = f'<a href="{link}">{stamp(state["start"])}</a> · {display(state["status"])}'
            recs.append((label, metrics(state["rows"])))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    body = '<p>点击开始时间查看趋势和异常。跨任务比较时，请核对测试时间、节点和下载次数。单位为毫秒及 Mbps。</p>'
    body += table(recs) if recs else '<p>暂无长期监控记录。请从 Net Tool 启动任务。</p>'
    return page("监控历史与对比", body, True, offline)


def valid_id(name):
    return bool(re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", name))


def save(folder, state):
    state["updated"] = time.time()
    data = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    atomic(folder/"state.json", data)
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["beijing_time", "slot", "verified", "tcp_ms", *state["targets"], "udp_ok",
                     "udp_n", "udp_ms", "websocket", "download_mbps", "reserved_bytes", "events"])
    for row in state["rows"]:
        writer.writerow([stamp(row["epoch"]), row["slot"], row["verified"], row["tcp"],
                         *row["https"], *([None]*(4-len(row["https"]))), *row["udp"],
                         row["ws"], row["mbps"], row["reserved"], " | ".join(row["events"])])
    atomic(folder/"samples.csv", "\ufeff"+stream.getvalue())
    atomic(folder/"report.html", render(state))
    for day in groups(state["rows"], 10):
        if not (folder/f"{day}.html").exists() or day == stamp(state["rows"][-1]["epoch"])[:10] or state["status"] != "运行中":
            atomic(folder/f"{day}.html", render(state, day))
    atomic(folder.parent/"index.html", history(folder.parent))
