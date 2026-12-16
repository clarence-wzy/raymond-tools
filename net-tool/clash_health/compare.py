"""Hourly comparison of exported reports or concurrent lightweight jobs."""

import argparse
import json
import time
from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .api import JobManager
from .latency import distribution


def hourly(report):
    groups = defaultdict(list)
    for row in report["results"]:
        hour = datetime.fromisoformat(row["timestamp"]).astimezone().strftime("%Y-%m-%d %H:00 %z")
        groups[hour, row["url"]].append(row["elapsed_ms"] if row["ok"] else None)
    for (hour, url), values in sorted(groups.items()):
        yield hour, url, distribution(values)


def display(label, report):
    print(label, report["node"]["name"], report.get("state", "未知状态"))
    if not report.get("path", {}).get("trusted") or any(not c["ok"] for c in report["path"]["checks"]):
        print("出口未核实或曾出现校验异常，请检查原报告")
    for hour, url, stats in hourly(report):
        print(hour, urlsplit(url).hostname, f'{stats["success"]}/{stats["attempts"]}',
              "P50", stats["p50_ms"], "P95", stats["p95_ms"], "ms")


def compare(nodes, minutes, output):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with ExitStack() as stack:
        jobs = []
        for file, name, ip in nodes:
            manager = JobManager()
            stack.callback(manager.close)
            job = manager.start({"yaml": Path(file).read_text(encoding="utf-8"), "node": name,
                                 "expected_ip": ip, "duration_minutes": minutes, "interval": 5})
            jobs.append((manager, job["id"]))
        for i, (manager, job_id) in enumerate(jobs, 1):
            while manager.snapshot(job_id)["state"] in ("running", "stopping"):
                time.sleep(2)
            data = manager.export(job_id, "json")[0]
            path = output / f"node-{i}.json"
            with path.open("xb") as stream:
                stream.write(data)
            display(path.name, json.loads(data))


def main():
    parser = argparse.ArgumentParser(description="按本地小时、节点和目标对比报告，或同时测试 2–4 条节点。")
    parser.add_argument("reports", type=Path, nargs="*")
    parser.add_argument("--node", action="append", nargs=3, metavar=("YAML", "NAME", "EXIT_IP"))
    parser.add_argument("--minutes", type=int, default=10)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.node:
        if args.reports or not 2 <= len(args.node) <= 4 or not args.out or not 1 <= args.minutes <= 120:
            parser.error("请指定 2–4 组 --node、--out 新目录及 1–120 分钟时长。")
        compare(args.node, args.minutes, args.out)
    elif args.reports:
        for path in args.reports:
            display(path.name, json.loads(path.read_text(encoding="utf-8")))
    else:
        parser.error("请指定 JSON 报告或 --node。")


if __name__ == "__main__":
    main()
