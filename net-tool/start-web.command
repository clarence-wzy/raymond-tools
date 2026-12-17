#!/bin/bash
# Run from this folder even when opened by Finder.
cd -- "$(dirname -- "$0")" || exit 1

if [ -x ".venv/bin/python" ]; then
    net_tool_python=".venv/bin/python"
else
    net_tool_python="python3"
fi

"$net_tool_python" app.py "$@"
net_tool_status=$?
if [ "$net_tool_status" -ne 0 ] && [ -t 0 ]; then
    printf '\n%s\n' "启动失败。请按 README.md 的 macOS 步骤安装 Python 3.10+ 和依赖。"
    read -r -p "按回车键关闭窗口…" net_tool_reply
fi
exit "$net_tool_status"
