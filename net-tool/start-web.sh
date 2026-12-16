#!/bin/sh
cd -- "$(dirname -- "$0")" || exit 1
if [ -x ".venv/bin/python" ]; then
    net_tools_python=".venv/bin/python"
else
    net_tools_python="python3"
fi
exec "$net_tools_python" app.py "$@"
