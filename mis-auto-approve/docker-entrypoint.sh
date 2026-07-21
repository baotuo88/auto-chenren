#!/usr/bin/env bash
set -euo pipefail

cd /app

CONFIG_PATH="${CONFIG_PATH:-/app/config.yaml}"
DEPLOY_MODE="${DEPLOY_MODE:-auto}"
SETTINGS_PATH="${WEB_SETTINGS_PATH:-/app/data/settings.enc}"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "缺少配置文件: $CONFIG_PATH"
  echo "请将 config.yaml 挂载到容器 /app/config.yaml"
  exit 1
fi

# 只在首次启动(无加密配置)时强制 .env 里的 MIS 凭据;
# 一旦 settings.enc 存在,以 Web 后台保存的账号为准,允许清空 .env。
if [[ ! -f "$SETTINGS_PATH" ]]; then
  if [[ -z "${MIS_USERNAME:-}" || -z "${MIS_PASSWORD:-}" ]]; then
    echo "首次启动需要在 .env 提供 MIS_USERNAME 与 MIS_PASSWORD"
    echo "(存在 $SETTINGS_PATH 后可从环境变量移除,凭据以 Web 后台为准)"
    exit 1
  fi
fi

# data 目录权限自动修复
mkdir -p /app/data 2>/dev/null || true
# 尝试修复目录及所有文件的写权限
chmod -R u+w /app/data 2>/dev/null || true
# 如果存在数据库文件，确保可写
if [[ -f /app/data/tasks.db ]]; then
  chmod u+w /app/data/tasks.db 2>/dev/null || true
fi
if [[ -f /app/data/settings.enc ]]; then
  chmod u+w /app/data/settings.enc 2>/dev/null || true
fi

if [[ "${1:-}" == "gunicorn" ]]; then
  if [[ -z "${WEB_ADMIN_PASSWORD:-}" || -z "${WEB_CONFIG_KEY:-}" || -z "${WEB_SESSION_SECRET:-}" ]]; then
    echo "Web 模式需要 WEB_ADMIN_PASSWORD / WEB_CONFIG_KEY / WEB_SESSION_SECRET"
    exit 1
  fi
  export PYTHONPATH="/app/src${PYTHONPATH:+:$PYTHONPATH}"
  exec "$@"
fi

exec python3 src/main.py --config "$CONFIG_PATH" --mode "$DEPLOY_MODE" "$@"
