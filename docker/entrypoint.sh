#!/bin/sh
# Container entrypoint (D11): bring the schema up to date, then replace this shell with uvicorn
# (exec => uvicorn is PID 1 and receives SIGTERM directly for a graceful shutdown).
set -eu

echo "running migrations: alembic upgrade head"
alembic -c /app/alembic.ini upgrade head

echo "starting ${APP}"
exec uvicorn "${APP}" --factory \
  --host 0.0.0.0 --port 8000 \
  --proxy-headers --forwarded-allow-ips='*' \
  --no-access-log \
  --timeout-graceful-shutdown 10
