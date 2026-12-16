"""Short, serial HTTPS comparisons on one isolated node. No monitor writes."""
import argparse
import copy
import ipaddress
import json
import signal
import socket
import ssl
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

from . import api, diagnostics, latency, monitor, monitor_report as reports, monitor_web

LIMIT = monitor.DOWNLOAD
SOURCES = {
    "Vultr 东京": monitor.TARGET,
    "OVHcloud 新加坡": "https://sin1-sgp.speedtest.network.ovh.net/files/100Mb.dat",
    "Cloudflare": f"https://speed.cloudflare.com/__down?bytes={LIMIT}",
}
ROOT = reports.ROOT.parent / "multisource"


class Pause(Exception):
    """Only use fixed, non-sensitive messages for user-facing interruptions."""


def window():
    """An on-disk row is committed only after its isolated core has closed."""
    if not (reports.ROOT / ".lock").exists():
        return None
    try:
        with monitor.exclusive(reports.ROOT):
            return None
    except api.BusyError:
        pass
    for folder in sorted(reports.ROOT.iterdir(), reverse=True):
        if not reports.valid_id(folder.name) or not (folder / "state.json").is_file():
            continue
        data = monitor_web.load(folder.name)
        if data["status"] != "运行中":
            continue
        now = time.time()
        interval = data["interval"]
        slot = int((now - data["start"]) // interval)
        due = min(data["end"], data["start"] + (slot + 1) * interval)
        rows = data["rows"]
        if (not rows or rows[-1]["slot"] != slot or (folder / "STOP").exists()
                or now < rows[-1]["epoch"] + rows[-1]["elapsed"] + 15):
            raise Pause("请等待监控本轮采样完成并留出 15 秒。")
        if not rows[-1]["verified"] or rows[-1]["events"] or any(r.get("guard") for r in rows):
            raise Pause("长期监控有异常或已触发延迟保护，本次不测速。")
        return due - 45
    raise Pause("无法确认监控采样进度，本次不测速。")


def download(proxy, source, stop):
    url = SOURCES[source]
    ranged = source != "Cloudflare"
    headers = {"Connection": "close", "Accept-Encoding": "identity"}
    if ranged:
        headers["Range"] = f"bytes=0-{LIMIT-1}"
    start = time.monotonic()
    with diagnostics._transport(proxy, url, 8, stop) as (conn, _, _, path):
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if response.status != (206 if ranged else 200):
                return {"error": f"HTTP {response.status} 响应不符合预期"}
            length = response.getheader("Content-Length")
            if (response.getheader("Content-Encoding", "identity").lower() != "identity"
                    or (length is not None and length != str(LIMIT))
                    or (ranged and response.getheader("Content-Range") != f"bytes 0-{LIMIT-1}/104857600")
                    or "text/html" in response.getheader("Content-Type", "").lower()):
                return {"error": "响应范围、长度或编码不符"}
            begin = time.monotonic()
            count = 0
            while count < LIMIT:
                if stop.is_set():
                    raise diagnostics._Cancelled
                left = 3 - (time.monotonic() - begin)
                if left <= 0:
                    break
                conn.transport.settimeout(min(conn.remaining(), left))
                try:
                    part = response.read1(min(65536, LIMIT-count))
                except socket.timeout:
                    if time.monotonic() - begin >= 2.99:
                        break
                    raise
                if not part:
                    return {"error": "响应提前结束"}
                if not count:
                    first = time.monotonic()
                count += len(part)
            end = time.monotonic()
            if not count:
                return {"error": "正文超时"}
            return dict(bytes=count, complete=count == LIMIT, first_ms=round((first-start)*1000, 1),
                        total_ms=round((end-start)*1000, 1), mbps=round(count*8/(end-start)/1e6, 3),
                        body_mbps=round(count*8/max(end-begin, 1e-6)/1e6, 3))


def guarded(proxy, row, stop):
    """Use a warm independent connection; a failed probe stops the whole series."""
    cancel = threading.Event()
    loaded = row["loaded_ms"]
    with diagnostics._transport(proxy, latency.TARGET, 16, stop) as (conn, _, _, path):
        latency._request(conn, path, 4, stop, False)
        row["idle_ms"] = latency._request(conn, path, 2, stop, True)
        if row["idle_ms"] > 300 or stop.is_set():
            raise Pause("空闲延迟超过 300 ms 或已取消，停止对照。")
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(download, proxy, row["source"], cancel)
            try:
                while not task.done():
                    if stop.wait(.3):
                        raise Pause("已停止。")
                    if task.done():
                        break
                    ms = latency._request(conn, path, 1, stop, True)
                    loaded.append(ms)
                    if ms > 700 or (len(loaded) >= 2 and min(loaded[-2:]) > 400):
                        raise Pause("触发负载延迟保护，停止全部后续下载。")
                try:
                    row.update(task.result())
                except ssl.SSLError:
                    row["error"] = "测速源 TLS 握手或传输失败"
                except TimeoutError:
                    row["error"] = "下载超时"
                except Exception:
                    row["error"] = "测速源连接或读取失败"
            finally:
                cancel.set()


def summary(rows):
    result = {}
    for name in SOURCES:
        samples = [r for r in rows if r["source"] == name and "mbps" in r]
        result[name] = dict(valid=len(samples), complete=sum(r["complete"] for r in samples),
                            median_mbps=round(median(r["mbps"] for r in samples), 3) if samples else None)
    return result


def compare(node, expected, rounds, stop, publish=None):
    ip = ipaddress.ip_address(expected)
    if not ip.is_global or rounds not in (1, 2):
        raise ValueError("请检查预期出口及轮数。")
    with monitor.exclusive(ROOT):
        cutoff = window()
        if cutoff is not None and cutoff - time.time() < 20 + rounds * 60:
            raise Pause("距下一轮监控太近，请在下轮采样结束 15 秒后重试。")
        folder = reports.new_folder(ROOT, time.time())
        rows = []
        data = dict(id=folder.name, rounds=rounds, status="正在核验出口", rows=rows, verified=False)

        def save():
            data["summary"] = summary(rows)
            reports.atomic(folder / "result.json", json.dumps(data, ensure_ascii=False, indent=2))
            if publish:
                publish(data)

        def check():
            if stop.is_set():
                raise Pause("已取消。")
            if window() != cutoff or (cutoff is not None and time.time() + 18 >= cutoff):
                raise Pause("为长期监控预留时间，已停止。")

        runtime = api.IsolatedMihomo(node)
        done = threading.Event()

        def protect_slot():
            # Check wall time too, so waking from sleep cannot resume an old slot.
            while not done.wait(.2):
                if time.time() >= cutoff:
                    stop.set()
                    return

        if cutoff is not None:
            threading.Thread(target=protect_slot, daemon=True).start()
        try:
            save()
            runtime.start(stop)
            for index in range(rounds):
                check()
                runtime.ensure_alive()
                data["verified"] = False
                if api.request_exit_ip(runtime.proxy, api.EXIT_URL, 6) != str(ip):
                    raise Pause("出口不匹配，已停止。")
                data["verified"] = True
                order = list(SOURCES)
                if index:
                    order.reverse()
                for source in order:
                    if rows:
                        stop.wait(5)
                    check()
                    runtime.ensure_alive()
                    data["status"] = f"第 {index+1} 轮 · {source}"
                    save()
                    row = dict(source=source, round=index+1, time=reports.stamp(time.time()), loaded_ms=[])
                    rows.append(row)
                    guarded(runtime.proxy, row, stop)
                    if stop.is_set():
                        raise Pause("已取消。")
                    save()
            data["status"] = "已完成" if all("mbps" in r for r in rows) else "已结束，部分测速源失败"
        except Pause as error:
            data["status"] = str(error)
        except Exception:
            data["status"] = "已取消。" if stop.is_set() else "核心、出口核验或延迟探针异常，已停止。"
        finally:
            done.set()
            runtime.close()
            if cutoff is not None and time.time() >= cutoff:
                data["status"] = "为长期监控预留时间，已停止。"
            if rows and "mbps" not in rows[-1] and "error" not in rows[-1]:
                rows[-1]["error"] = "保护停止或取消"
            save()
        return data


class Service:
    """Keep the latest redacted result available across browser reloads."""
    def __init__(self):
        self.lock = threading.RLock()
        self.thread = None
        self.stop = threading.Event()
        self.task = None
        self.data = {}

    def status(self):
        with self.lock:
            return dict(self.data, task=self.task, running=bool(self.thread and self.thread.is_alive()))

    def start(self, payload):
        node = api.parse_selected_node(api._yaml(payload), api._string(payload, "node", limit=256))
        try:
            ip = ipaddress.ip_address(api._string(payload, "expected_ip", limit=64))
        except ValueError as error:
            raise ValueError("请填写预期公网出口 IP。") from error
        rounds = payload.get("rounds", 1)
        if not ip.is_global or type(rounds) is not int or rounds not in (1, 2):
            raise ValueError("请检查预期公网出口和轮数。")

        def publish(data):
            with self.lock:
                self.data = copy.deepcopy(data)

        def worker():
            try:
                compare(node, str(ip), rounds, self.stop, publish)
            except Pause as error:
                publish({"status": str(error)})
            except api.BusyError:
                publish({"status": "已有多源对照任务。"})
            except Exception:
                publish({"status": "请检查本地核心和报告目录。"})
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise api.BusyError("已有多源对照任务。")
            self.task = uuid.uuid4().hex
            self.stop.clear()
            self.data = {"status": "正在检查监控时间"}
            self.thread = threading.Thread(target=worker, name="source-compare", daemon=True)
            self.thread.start()
            return self.status()

    def cancel(self, task):
        with self.lock:
            if not task or task != self.task:
                raise api.JobNotFound()
            self.stop.set()
            return self.status()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(18)


def main():
    parser = argparse.ArgumentParser(description="隔离节点多源单连接短测，自动避开长期监控采样。")
    parser.add_argument("yaml", type=Path)
    parser.add_argument("--node", default="")
    parser.add_argument("--expected-ip")
    parser.add_argument("--rounds", type=int, choices=(1, 2), default=1, help="两轮时第二轮反序")
    args = parser.parse_args()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        node = api.parse_selected_node(args.yaml.read_text(encoding="utf-8-sig"), args.node)
        data = compare(node, args.expected_ip or node["server"].strip(), args.rounds, stop)
    except Pause as error:
        parser.exit(2, f"{error}\n")
    except api.BusyError:
        parser.exit(2, "已有多源对照正在运行。\n")
    except (OSError, ValueError, api.HealthError):
        parser.exit(2, "请检查节点、预期出口、本地核心和报告目录。\n")
    print(ROOT / data["id"] / "result.json")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data["status"] == "已完成" else 1


if __name__ == "__main__":
    raise SystemExit(main())
