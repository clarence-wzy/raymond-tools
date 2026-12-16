"""Explainable, conservative labels for observations, never a node guarantee."""

from collections import Counter
from copy import deepcopy
from urllib.parse import urlsplit


VERSION = "1.0"
RULES = {
    "sufficient_seconds": 600, "sufficient_requests": 60, "sufficient_targets": 3,
    "minimum_per_target": 10, "stable_success_rate": .995, "stable_worst_target": .99,
    "acceptable_success_rate": .98, "acceptable_worst_target": .95,
    "response_ms": [800, 1500, 3000], "download_mbps": [5, 15, 50],
    "upload_mbps": [1, 3, 10],
}


def assess(report, state):
    rows = report.get("results", [])
    count = len(rows)
    success = sum(bool(row["ok"]) for row in rows)
    rate = success / count if count else 0
    targets = report.get("per_target", [])
    worst = min((row["success_count"] / row["sample_count"] for row in targets
                 if row["sample_count"]), default=0)
    elapsed = report.get("meta", {}).get("observed_seconds", 0)
    scheduling = report.get("scheduling", {})
    host_count = len({urlsplit(row.get("url", "")).hostname for row in targets if row.get("url")})
    sufficient = (elapsed >= RULES["sufficient_seconds"] and count >= RULES["sufficient_requests"]
                  and host_count >= RULES["sufficient_targets"]
                  and all(row["sample_count"] >= RULES["minimum_per_target"] for row in targets)
                  and scheduling.get("missed_slots", 0) == 0
                  and not scheduling.get("long_gaps", 0))
    path = report.get("path", {})
    check_failures = sum(not check["ok"] for check in path.get("checks", []))
    sufficient = sufficient and not check_failures and state == "completed"
    metrics = report.get("request_metrics", {})
    rounds = report.get("round_metrics", report.get("stability", {}))
    stable = (count > 0 and rate >= RULES["stable_success_rate"]
              and worst >= RULES["stable_worst_target"] and not rounds.get("outage_count", 0))
    acceptable = count > 0 and rate >= RULES["acceptable_success_rate"] and worst >= RULES["acceptable_worst_target"]
    dimensions = [{"key": "stability", "label": "访问稳定性",
                   "level": "unknown" if not count else "good" if stable else "fair" if acceptable else "poor",
                   "verdict": "尚无样本" if not count else "样本稳定" if stable else "有少量失败" if acceptable else "失败较多",
                   "detail": f"成功 {success}/{count} 次；最差目标成功率 {worst * 100:.1f}%；整轮全失败 {rounds.get('outage_count', 0)} 个故障区间。"}]
    latency = metrics.get("p95_ms")
    response_level = ("unknown" if latency is None else "good" if latency <= 800
                      else "fair" if latency <= 1500 else "poor")
    dimensions.append({"key": "response", "label": "响应体验", "level": response_level,
                       "verdict": "尚无成功请求" if latency is None else "较流畅" if latency <= 800
                       else "一般" if latency <= 1500 else "偏慢" if latency <= 3000 else "明显偏慢",
                       "detail": "成功请求的 P95，包含建链与响应；失败仍在成功率中单独计入。"
                       if latency is None else f"95% 成功请求在约 {latency / 1000:.2f} 秒内完成；失败和超时另计。"})
    diagnostics = report.get("diagnostics", [])
    for name, label, limits in (("throughput", "下载表现", RULES["download_mbps"]),
                                ("upload", "上传表现", RULES["upload_mbps"])):
        row = next((item for item in diagnostics if item.get("name") == name), None)
        samples = (row or {}).get("metrics", {}).get("samples", [])
        speeds = [item["mbps"] for item in samples if item.get("status") == "passed"]
        median = (row or {}).get("metrics", {}).get("median_mbps")
        measured = median is not None and len(speeds) >= 2 and row.get("status") == "passed"
        short = any(item.get("short_sample") for item in samples if item.get("status") == "passed")
        level = "unknown" if not measured else "poor" if median < limits[0] else "fair" if median < limits[1] else "good"
        label_value = ("未测试" if row is None else "未完成" if row.get("status") == "skipped"
                       else "检测到失败" if row.get("status") == "failed" else "样本不足" if not measured else "较慢" if median < limits[0]
                       else "一般" if median < limits[1] else "日常够用" if median < limits[2] else "较快")
        if measured and short:
            label_value += "（短样本）"
            if level == "good":
                level = "fair"
        if row and row.get("status") == "failed":
            level = "poor"
        detail = ("开启对应专项后可获取传输样本。" if row is None else
                  "有失败样本，请结合专项明细排查。" if row.get("status") == "failed" else
                  "需要至少两次完整成功样本。" if not measured else
                  f"{len(speeds)} 次有效样本，中位数 {median:.2f} Mbps；仅代表到测试目标的有界传输。")
        dimensions.append({"key": name, "label": label, "level": level, "verdict": label_value,
                           "detail": detail})
    for name, label in (("udp", "UDP 查询"), ("websocket", "WebSocket"), ("stream", "持续响应"), ("ipv6", "IPv6 出口"), ("load", "并发访问")):
        observations = [item for item in diagnostics if item.get("name") == name]
        checks = [item for item in observations if item.get("status") != "skipped"]
        good = bool(checks) and all(item["status"] == "passed" for item in checks)
        dimensions.append({"key": name, "label": label, "level": "unknown" if not checks else "good" if good else "poor",
                           "verdict": "未完成" if not checks and observations else "未测试" if not checks else "所测样本通过" if good else "检测到失败",
                           "detail": "未取得完整结果。" if not checks and observations else "尚无专项样本。" if not checks else
                           f"已记录 {len(checks)} 组，详见专项明细。"})
    if state == "failed":
        verdict, level = "测试异常结束，需排查", "poor"
    elif state == "cancelled":
        verdict, level = "测试提前停止，结论有限", "unknown"
    elif state not in {"completed", "failed", "cancelled"}:
        verdict, level = "观察中，尚未形成最终评价", "unknown"
    elif not count:
        verdict, level = "无有效观察，无法评价", "unknown"
    elif not path.get("trusted") or check_failures:
        verdict, level = "出口校验存在空窗，结论有限", "fair"
    elif not acceptable:
        verdict, level = "访问稳定性较差，建议排查", "poor"
    elif any(row.get("status") == "failed" for row in diagnostics):
        verdict, level = "基础访问已测，专项出现失败", "fair"
    elif not sufficient:
        verdict, level = "已有观察结果，样本仍有限", "fair"
    elif any(row["level"] == "poor" for row in dimensions if row["key"] in {"throughput", "upload"}):
        verdict, level = "访问可用，传输表现偏慢", "fair"
    elif not stable:
        verdict, level = "基本可用，出现少量失败", "fair"
    elif response_level == "good":
        verdict, level = "本次访问稳定、响应较流畅", "good"
    else:
        verdict, level = "本次访问稳定，响应仍有改善空间", "fair"
    cautions = ["等级来自本工具的经验阈值，不是行业认证；反映本机到所测目标的整条链路。",
                "未测项目不会按通过处理；没有评估游戏、视频解锁、系统泄漏或峰值带宽。"]
    if not sufficient:
        cautions.append("较充分观察要求：至少 10 分钟、60 次请求、3 个不同主机且每目标至少 10 次，无漏调度或出口校验空窗。")
    if scheduling.get("missed_slots") or scheduling.get("long_gaps"):
        cautions.append("存在采样空窗；可能与请求超时、专项检测、休眠或调度延迟有关。")
    if success < 1000:
        cautions.append("成功样本少于 1000 次，P99 只能作粗略参考。")
    failures = Counter(row.get("error_category") or "other" for row in rows if not row["ok"])
    return {"version": VERSION, "label": verdict, "level": level,
            "confidence": "观察较充分" if sufficient else "观察有限", "dimensions": dimensions,
            "evidence": {"requests": count, "success_rate": rate if count else None,
                         "worst_target_success_rate": worst if targets else None,
                         "observed_seconds": elapsed, "failure_categories": dict(failures)},
            "cautions": cautions, "rules": deepcopy(RULES)}
