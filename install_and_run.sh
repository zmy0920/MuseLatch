#!/usr/bin/env bash
# MuseLatch 0.3 一句话安装与启动脚本（零第三方依赖，仅绑定 127.0.0.1）
# 用法：bash install_and_run.sh
# 可选环境变量：MUSELATCH_DB=~/.muselatch/muselatch.db  MUSELATCH_PORT=8765
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DB_PATH="${MUSELATCH_DB:-$HOME/.muselatch/muselatch.db}"
PORT="${MUSELATCH_PORT:-8765}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[MuseLatch] 未检测到 python3，请先安装 Python 3.11+（Ubuntu: sudo apt install python3）。" >&2
  exit 1
fi

mkdir -p "$(dirname "$DB_PATH")"

echo "============================================================"
echo "  MuseLatch 0.3.0-rc2 本地规则库启动中（零依赖 · 仅本机访问）"
echo "  数据库路径: $DB_PATH"
echo "  管理界面:   http://127.0.0.1:$PORT/"
echo "  只读对照:   http://127.0.0.1:$PORT/readonly"
echo "  按 Ctrl+C 随时停止"
echo "============================================================"

exec python3 -B "$SCRIPT_DIR/muselatch_web.py" --db "$DB_PATH" --host 127.0.0.1 --port "$PORT"
