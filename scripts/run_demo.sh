#!/usr/bin/env bash
# 运行甲/乙端到端情景（含重启复核）。用法：scripts/run_demo.sh [额外参数]
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m reading_point.cli demo "$@"
