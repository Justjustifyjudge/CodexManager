#!/usr/bin/env bash
set -euo pipefail
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE"

if [ -f "$BASE/input_server.pid" ]; then
  pid="$(cat "$BASE/input_server.pid" | tr -d '[:space:]')"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill -TERM "$pid" 2>/dev/null || true
    echo "sent SIGTERM to input_server $pid"
    for _ in $(seq 1 20); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.2
    done
  fi
  rm -f "$BASE/input_server.pid"
fi

python3 "$BASE/cli.py" --stop

# 兜底：仅当 manager.pid 对应进程确为本包 daemon 且仍未退出时强制结束
if [ -f "$BASE/manager.pid" ]; then
  pid="$(cat "$BASE/manager.pid" | tr -d '[:space:]')"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "manager_agent/cli.py"; then
    kill -KILL "$pid" 2>/dev/null || true
    echo "force killed stale manager daemon $pid"
    sleep 0.3
  fi
  rm -f "$BASE/manager.pid"
fi
