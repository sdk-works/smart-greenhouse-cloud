#!/usr/bin/env bash
# 用隔离测试库环境执行一个 python 脚本（DSN 从生产 .env 派生，只换库名）
set -uo pipefail
cd /opt/greenhouse-nightly/teleop-v1 || exit 1
DSN=$(grep -E '^DATABASE_URL=' /opt/greenhouse/.env | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//')
SYNC=$(grep -E '^DATABASE_SYNC_URL=' /opt/greenhouse/.env | head -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//')
export DATABASE_URL="${DSN%/*}/greenhouse_nightly_test"
export DATABASE_SYNC_URL="${SYNC%/*}/greenhouse_nightly_test"
export REDIS_URL=redis://localhost:6379/15
export MQTT_BROKER_PORT=1
export PYTHONPATH=/opt/greenhouse-nightly/teleop-v1
exec /opt/greenhouse/venv/bin/python "$@"
