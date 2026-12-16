"""Local Web adapter. Only accept opaque run IDs, never filesystem paths."""
import ipaddress
import json
import queue
import threading

from . import api, monitor, monitor_report as reports


def load(run_id):
    if not isinstance(run_id, str) or not reports.valid_id(run_id):
        raise api.JobNotFound()
    folder = reports.ROOT / run_id
    path = folder / "state.json"
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise api.JobNotFound()
    return json.loads(path.read_text(encoding="utf-8"))


def status():
    if not reports.ROOT.is_dir():
        return {}
    try:
        with monitor.exclusive(reports.ROOT):
            return {}
    except api.BusyError:
        pass
    for folder in sorted(reports.ROOT.iterdir(), reverse=True):
        if reports.valid_id(folder.name) and (folder/"state.json").is_file():
            data = load(folder.name)
            if data["status"] == "运行中":
                return {"id": folder.name, "rounds": len(data["rows"]), "end": reports.stamp(data["end"]),
                        "stopping": (folder/"STOP").exists()}
    return {}


def page(parts):
    if parts == ["monitor"]:
        return reports.history(reports.ROOT, offline=False)
    if len(parts) == 3:
        state = load(parts[1])
        if parts[2] == "report.html":
            return reports.render(state, offline=False)
        for day in reports.groups(state["rows"], 10):
            if parts[2] == day + ".html":
                return reports.render(state, day, offline=False)
    raise api.JobNotFound()


class Service:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop = None

    def start(self, payload):
        node = api.parse_selected_node(api._yaml(payload), api._string(payload, "node", limit=256))
        try:
            address = ipaddress.ip_address(api._string(payload, "expected_ip", limit=64))
            if not address.is_global:
                raise ValueError
        except ValueError as e:
            raise ValueError("请填写预期公网出口 IP。") from e
        hours, budget = payload.get("hours"), payload.get("budget")
        light = payload.get("light_only", False)
        if type(hours) is not int or type(budget) is not int or type(light) is not bool:
            raise ValueError("请检查监控时长和流量预算。")
        if not api.find_mihomo():
            raise ValueError("长期监控未找到本机 Mihomo。")
        ready = queue.Queue()
        stop = threading.Event()

        def worker():
            try:
                monitor.run(node, str(address), hours, budget, light, stop, ready=ready.put)
            except (api.BusyError, ValueError) as error:
                ready.put(error)
            except Exception:
                ready.put(ValueError("长期监控无法运行，请检查报告目录。"))

        with self.lock:
            if self.thread and self.thread.is_alive():
                raise api.BusyError("已有长期监控正在运行。")
            self.stop = stop
            self.thread = threading.Thread(target=worker, name="long-monitor", daemon=True)
            self.thread.start()
            try:
                result = ready.get(timeout=10)
            except queue.Empty as e:
                stop.set()
                raise ValueError("监控启动超时。") from e
            if isinstance(result, Exception):
                raise result
            return {"id": result}

    def cancel(self, run_id):
        if not run_id or run_id != status().get("id"):
            raise api.JobNotFound()
        folder = reports.ROOT / run_id
        (folder / "STOP").touch(mode=0o600)
        return {"stopping": True}

    def close(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                self.stop.set()
                self.thread.join(timeout=20)
