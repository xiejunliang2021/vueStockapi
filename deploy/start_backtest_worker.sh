#!/usr/bin/env bash
# 专用 CPU 密集型回测 Worker（使用 prefork 多进程池，避免阻塞 eventlet I/O 队列）
set -euo pipefail

cd /home/opc/vueStockapi
export TNS_ADMIN="${TNS_ADMIN:-/home/opc/oracle_wallet}"

exec /home/opc/vueStockapi/.venv/bin/celery -A vueStockapi worker \
  -Q backtest \
  -P prefork \
  -c 2 \
  -n "backtest-worker@%h" \
  --loglevel=INFO
