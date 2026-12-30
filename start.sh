#!/usr/bin/env bash
set -euo pipefail
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE"

# 复制 config.example.json 为 config.json 并填入自己的 LLM 凭据后启动
if [ ! -f "$BASE/config.json" ]; then
  echo "缺少 config.json：请先 cp config.example.json config.json 并填写 ds1214.api_key" >&2
  exit 1
fi

# 可选代理，例如 export CODEX_PROXY=http://127.0.0.1:7890
export CODEX_PROXY="${CODEX_PROXY:-}"
export MANAGER_AGENT_HOME="${MANAGER_AGENT_HOME:-$BASE}"

# 1) Manager 常驻主循环：按 interval_hours 周期运行，负责方向树/上下文/静态看板
nohup python3 -u "$BASE/cli.py" --daemon >> "$BASE/manager.out" 2>&1 &

# 2) 轻量在线输入框：单线程，只入队 + 按输入短命唤醒 --drain-inbox
nohup python3 -u "$BASE/cli.py" --input-box >> "$BASE/input_box.out" 2>&1 &

sleep 1.5
echo "ManagerAgent 已启动（daemon + 轻量输入框；静态看板由 Manager 绘制）"
python3 "$BASE/cli.py" --status
echo "--- input_box.out ---"
tail -n 4 "$BASE/input_box.out" || true
