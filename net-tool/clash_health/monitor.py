"""Bounded, local-only, wall-clock monitoring. One isolated core per scheduled slot."""
from __future__ import annotations

import argparse
import ipaddress
import os
import signal
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from . import api, diagnostics, latency, performance
from . import monitor_report as reports

INTERVAL = 300
MIB = 1024 * 1024
LIGHT = 384 * 1024  # reserve per slot, including failed probes
DOWNLOAD = 2 * MIB
TARGET = "https://hnd-jp-ping.vultr.com/vultr.com.100MB.bin"


@contextmanager
def exclusive(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise api.BusyError("已有长期监控正在运行。") from e
        yield


def read_download(proxy, cancel):
    started = time.monotonic()
    with diagnostics._transport(proxy, TARGET, 8, cancel) as (conn, _, _, path):
        conn.request("GET", path, headers={"Range": f"bytes=0-{DOWNLOAD-1}",
                                           "Connection": "close", "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if (response.status != 206 or response.getheader("Content-Range") !=
                    f"bytes 0-{DOWNLOAD-1}/104857600" or response.getheader("Content-Encoding", "identity") != "identity"):
                raise ValueError("range")
            first = time.monotonic()
            size = 0
            while size < DOWNLOAD and not cancel.is_set():
                left = 3 - (time.monotonic() - first)
                if left <= 0:
                    break
                conn.transport.settimeout(min(conn.remaining(), left))
                try:
                    part = response.read1(min(65536, DOWNLOAD-size))
                except socket.timeout:
                    if time.monotonic()-first >= 2.99:
                        break
                    raise
                if not part:
                    raise ValueError("incomplete")
                size += len(part)
            if not size or cancel.is_set():
                raise ValueError("no sample")
            return size, round(size*8 / (time.monotonic()-started) / 1e6, 3)


def guarded_download(proxy, row, stop):
    cancel = threading.Event()
    try:
        with diagnostics._transport(proxy, latency.TARGET, 16, stop) as (conn, _, _, path):
            latency._request(conn, path, 4, stop, False)
            row["idle_ms"] = latency._request(conn, path, 2, stop, True)
            if row["idle_ms"] > 500 or stop.is_set():
                row["events"].append("空闲延迟高，跳过下载")
                return
            with ThreadPoolExecutor(1) as pool:
                task = pool.submit(read_download, proxy, cancel)
                try:
                    while not task.done():
                        if stop.wait(.35):
                            return
                        if task.done():
                            break
                        try:
                            ms = latency._request(conn, path, 1.5, stop, True)
                        except Exception:
                            ms = None
                        if ms is not None:
                            row["loaded_ms"].append(ms)
                        if ms is None or ms > 1000 or (len(row["loaded_ms"]) >= 2 and min(row["loaded_ms"][-2:]) > 700):
                            row["events"].append("延迟保护，停止后续下载")
                            row["guard"] = True
                            return
                    row["bytes"], row["mbps"] = task.result()
                finally:
                    cancel.set()
    except Exception:
        row["events"].append("短下载或负载探针失败")


def sample(node, expected, row, stop, websocket, download):
    runtime = api.IsolatedMihomo(node)
    try:
        runtime.start(stop)
        try:
            address = api.request_exit_ip(runtime.proxy, api.EXIT_URL, 6)
        except (OSError, api.HealthError, ValueError):
            row["events"].append("出口核验失败，本轮跳过")
            return
        if address != expected:
            row["events"].append("出口不匹配，停止监控")
            row["mismatch"] = True
            return
        row["verified"] = True
        runtime.ensure_alive()
        started = time.monotonic()
        try:
            with socket.create_connection((node["server"], node["port"]), timeout=3):
                row["tcp"] = round((time.monotonic()-started)*1000, 1)
        except OSError:
            row["events"].append("TCP 建连失败")
        for url in api.DEFAULT_URLS:
            if stop.is_set():
                return
            p = api.strict_probe(url, runtime.proxy, 6, api.DEFAULT_EXPECTED_TEXTS.get(url))
            row["https"].append(p.elapsed_ms if p.ok else None)
            if not p.ok:
                row["events"].append(url.split("/")[2] + " 请求失败 " + (p.error_category or "unknown"))
            elif p.elapsed_ms > 2000:
                row["events"].append(url.split("/")[2] + " 超过 2 秒")
        if stop.is_set():
            return
        udp = performance.udp_series(runtime.proxy, 4, stop, 2)["metrics"]
        row["udp"] = [udp["success"], udp["queries"], udp["rtt_median_ms"]]
        if udp["success"] != 2:
            row["events"].append("UDP 查询未全部成功")
        if websocket and not stop.is_set():
            try:
                diagnostics._websocket(runtime.proxy, 15, stop, 8)
                row["ws"] = True
            except Exception:
                row["ws"] = False
                row["events"].append("WebSocket 心跳失败")
        if download and not stop.is_set():
            runtime.ensure_alive()
            if row["events"] or row["tcp"] > 500:
                row["events"].append("基础探测异常，跳过下载")
            else:
                row["reserved"] += DOWNLOAD
                guarded_download(runtime.proxy, row, stop)
    finally:
        runtime.close()


def plan(rows, epoch, index, budget, light_only):
    # Apply the budget over the preceding 24 hours, including across midnight.
    spent = sum(x["reserved"] for x in rows if epoch-x["epoch"] < 86400)
    room = budget - spent
    row = dict(epoch=epoch, slot=index, reserved=0, verified=False, tcp=None, https=[],
               udp=[0, 0, None], ws=None, mbps=None, loaded_ms=[], events=[])
    if room < LIGHT:
        row["events"].append("预算不足，跳过本轮")
        return row, False
    row["reserved"] = LIGHT
    due = index % 24 == 0 and not light_only and not any(x.get("guard") for x in rows)
    if due and room < LIGHT + DOWNLOAD:
        row["events"].append("预算不足，跳过下载")
        due = False
    return row, due


def run(node, expected, hours, budget, light_only, stop, root=None, ready=None):
    root = root or reports.ROOT
    if not 1 <= hours <= 168 or not 1 <= budget <= 1024:
        raise ValueError("监控时长限 1–168 小时，预算限 1–1024 MiB。")
    if not ipaddress.ip_address(expected).is_global:
        raise ValueError("预期出口必须为公网 IP。")
    with exclusive(root):
        start = time.time()
        folder = reports.new_folder(root, start)
        rows = []
        state = dict(start=start, end=start+hours*3600, interval=INTERVAL, budget=budget,
                     light_only=light_only, status="运行中", rows=rows, missed=0,
                     targets=[u.split("/")[2] for u in api.DEFAULT_URLS])
        print(folder, flush=True)
        reports.save(folder, state)
        if ready:
            ready(folder.name)
        index = 0
        try:
            while not stop.is_set():
                now = time.time()
                if (folder / "STOP").exists():
                    stop.set()
                    break
                if now >= state["end"]:
                    state["missed"] += max(0, hours*12-index)
                    state["status"] = "已完成"
                    break
                due = start+index*INTERVAL
                if now < due:
                    stop.wait(min(5, due-now))
                    continue
                latest = int((now-start)//INTERVAL)
                state["missed"] += latest-index
                index = latest
                # Never replay a missed slot or make two observations back to back.
                if rows and now-rows[-1]["epoch"] < INTERVAL-30:
                    state["missed"] += 1
                    index += 1
                    continue
                row, download = plan(rows, now, index, budget*MIB, light_only)
                if row["reserved"]:
                    try:
                        sample(node, expected, row, stop, index % 12 == 0, download)
                    except Exception as error:
                        row["events"].append("探测异常 " + type(error).__name__)
                if stop.is_set():
                    row["events"].append("本轮取消")
                row["elapsed"] = round(time.time()-now, 2)
                rows.append(row)
                index += 1
                if row.get("mismatch"):
                    state["status"] = "出口不匹配，已停止"
                    break
                reports.save(folder, state)
                print(reports.stamp(now), index, "verified" if row["verified"] else "skipped",
                      row["events"], flush=True)
        except BaseException:
            state["status"] = "异常结束"
            raise
        finally:
            if stop.is_set():
                state["status"] = "已停止"
            reports.save(folder, state)
        return folder


def main():
    parser = argparse.ArgumentParser(description="长期网络监控，每 5 分钟一次，时区为北京时间。")
    parser.add_argument("yaml", type=Path)
    parser.add_argument("--node", default="")
    parser.add_argument("--expected-ip", help="默认使用节点 server 的公网 IP")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--budget-mib", type=int, default=160)
    parser.add_argument("--light-only", action="store_true")
    args = parser.parse_args()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        node = api.parse_selected_node(args.yaml.read_text(encoding="utf-8-sig"), args.node)
        run(node, args.expected_ip or node["server"].strip(), args.hours, args.budget_mib, args.light_only, stop)
    except (OSError, ValueError, api.HealthError, api.BusyError) as error:
        parser.exit(1, f"监控未能正常完成，请检查配置、输出目录和现有任务（{type(error).__name__}）。\n")


if __name__ == "__main__":
    main()
