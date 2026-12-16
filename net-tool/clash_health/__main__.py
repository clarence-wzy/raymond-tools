"""Command line entry point for clash_health."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .core import (
    DEFAULT_URLS,
    Controller,
    HealthError,
    discover_config,
    read_runtime_config,
    run_probes,
    summarize,
    write_report,
)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须为正整数。")
    return number


def _nonnegative_float(value: str) -> float:
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("不能为负数。")
    return number


def _base(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, help="Clash 配置文件；省略时查找当前系统常见目录")
    parser.add_argument("--proxy", help="显式测试代理；省略时使用配置中的 mixed-port，找不到配置则使用 7897")
    parser.add_argument("--timeout", type=_positive_int, default=15, help="每次请求超时秒数，默认 15")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="本地 Clash/Mihomo 节点健康检查；不修改系统代理和节点选择。")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="读取 Clash 控制接口状态")
    status.add_argument("--config", type=Path, help="Clash 配置文件；省略时自动查找")
    status.add_argument("--controller", help="控制接口，例如 http://127.0.0.1:9097 或 pipe://\\\\.\\pipe\\name")

    test = sub.add_parser("test", help="通过本地代理重复测试 HTTPS 连通性")
    _base(test)
    test.add_argument("--url", action="append", dest="urls", help="测试 URL；可重复，省略时使用四个不同提供商的轻量 HTTPS 地址")
    test.add_argument("--rounds", type=_positive_int, default=10, help="代理请求轮数，默认 10")
    test.add_argument("--interval", type=_nonnegative_float, default=5, help="每轮间隔秒数，默认 5")
    test.add_argument("--baseline", action="store_true", help=argparse.SUPPRESS)
    test.add_argument("--output", type=Path, help="输出 JSON/CSV 报告；默认只打印摘要")
    test.add_argument("--format", choices=("json", "csv"), default="json", help="--output 格式，默认 json")

    nodes = sub.add_parser("nodes", help="只读批量测试代理组中的节点延迟")
    nodes.add_argument("--config", type=Path, help="Clash 配置文件；省略时自动查找")
    nodes.add_argument("--controller", help="控制接口；省略时从配置读取")
    nodes.add_argument("--group", default="PROXY", help="代理组名称，默认 PROXY")
    nodes.add_argument("--url", default=DEFAULT_URLS[0], help="控制接口延迟测试 URL")
    nodes.add_argument("--timeout-ms", type=_positive_int, default=8000, help="单节点延迟测试超时毫秒数")
    nodes.add_argument("--output", type=Path, help="输出 JSON 报告")
    return parser


def _controller(args) -> Controller:
    config_path = discover_config(str(args.config) if args.config else None)
    config = read_runtime_config(config_path) if config_path else {}
    endpoint = getattr(args, "controller", None) or config.get("external-controller")
    pipe = config.get("external-controller-pipe")
    if not endpoint and pipe:
        endpoint = f"pipe://{pipe}"
    if not endpoint:
        raise HealthError("未找到 Clash 控制接口；请用 --controller 指定，或提供包含 external-controller 的配置。")
    return Controller(str(endpoint), secret=config.get("secret"))


def _test_proxy(args) -> str:
    if args.proxy:
        return args.proxy
    config_path = discover_config(str(args.config) if args.config else None)
    if args.config and not config_path:
        raise HealthError(f"找不到指定的 Clash 配置：{args.config}")
    if config_path:
        config = read_runtime_config(config_path)
        mixed_port = config.get("mixed-port")
        if isinstance(mixed_port, int) and mixed_port > 0:
            return f"http://127.0.0.1:{mixed_port}"
    return "http://127.0.0.1:7897"


def run(args) -> int:
    if args.command == "status":
        value = _controller(args).status()
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    if args.command == "nodes":
        controller = _controller(args)
        rows = []
        for node in controller.group_nodes(args.group):
            try:
                rows.append(controller.node_delay(node, args.url, args.timeout_ms))
            except HealthError as error:
                # A failed node should be recorded and allow the remaining
                # nodes in the group to be tested.
                rows.append({"node": node, "url": args.url, "delay_ms": None, "ok": False, "error": str(error)})
        report = {"group": args.group, "url": args.url, "results": rows}
        if args.output:
            if args.output.exists():
                raise HealthError(f"输出文件已经存在，请指定新路径：{args.output}")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    urls = args.urls or list(DEFAULT_URLS)
    def progress(round_number, rounds, result):
        print(f"[{round_number}/{rounds}] {'OK' if result.ok else 'FAIL'} {result.url} {result.elapsed_ms} ms", file=sys.stderr)
    report = summarize(run_probes(urls, _test_proxy(args), args.rounds, args.interval, args.timeout, args.baseline, progress))
    if args.output:
        write_report(report, args.output, args.format)
    for row in report["summary"]:
        print(f"{row['via']} {row['url']}: {row['success']}/{row['count']} 成功，平均 {row['avg_ms']} ms，P95 {row['p95_ms']} ms")
    return 0


def main() -> int:
    args = build_parser().parse_args()
    try:
        return run(args)
    except (HealthError, OSError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
