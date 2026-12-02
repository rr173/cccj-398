#!/usr/bin/env bash
# 运行全部 unittest 测试（无需 pytest）。
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -v "$@"
