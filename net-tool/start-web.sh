#!/bin/sh
cd -- "$(dirname -- "$0")" || exit 1
if [ -x ".venv/bin/python" ]; then
    net_tool_python=".venv/bin/python"
else
    net_tool_python="python3"
fi
exec "$net_tool_python" app.py "$@"
