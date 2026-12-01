#!/bin/sh
# 容器入口：空库时自动播种示范数据，然后启动 Web
set -e

if [ "${FIN_SEED:-1}" = "1" ]; then
  python -m app.seed "${SAMPLES_DIR:-/app/samples}" || true
fi

exec python -m flask --app app run --host 0.0.0.0 --port "${PORT:-8000}"
