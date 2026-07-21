#!/usr/bin/env bash
set -euo pipefail

cd /app

CONFIG_PATH="${CONFIG_PATH:-/app/config.yaml}"
DEPLOY_MODE="${DEPLOY_MODE:-auto}"
SETTINGS_PATH="${WEB_SETTINGS_PATH:-/app/data/settings.enc}"
APP_USER="${APP_USER:-pwuser}"

if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "缺少配置文件: $CONFIG_PATH"
  echo "请将 config.yaml 挂载到容器 /app/config.yaml"
  exit 1
fi

# 只在首次启动(无加密配置)时强制 .env 里的 MIS 凭据;
# 一旦 settings.enc 存在,以 Web 后台保存的账号为准,允许清空 .env。
# 注意: SETTINGS_PATH 检查放到 chown 后,因为可能宿主机权限阻止 root 之外的用户读取。
_check_settings() {
  if [[ ! -f "$SETTINGS_PATH" ]]; then
    if [[ -z "${MIS_USERNAME:-}" || -z "${MIS_PASSWORD:-}" ]]; then
      echo "首次启动需要在 .env 提供 MIS_USERNAME 与 MIS_PASSWORD"
      echo "(存在 $SETTINGS_PATH 后可从环境变量移除,凭据以 Web 后台为准)"
      exit 1
    fi
  fi
}

# 如果当前是 root, 修正挂载卷属主为 APP_USER, 然后降权。
# 如果已经不是 root(旧镜像/K8s securityContext 场景), 尽力而为 chmod, 失败也继续。
if [[ "$(id -u)" == "0" ]]; then
  APP_UID="$(id -u "$APP_USER")"
  APP_GID="$(id -g "$APP_USER")"
  mkdir -p /app/data
  # 递归修正 data 目录属主,兼容宿主机上任意 uid/gid 或 root 属主的挂载卷
  chown -R "$APP_UID:$APP_GID" /app/data 2>/dev/null || true
  chmod -R u+rwX,g+rX /app/data 2>/dev/null || true
  _check_settings
  # 降权到 APP_USER 后重新执行本脚本(带 __DROPPED__ 标记避免重复 chown)
  exec gosu "$APP_USER" "$0" "$@"
fi

# 走到这里说明已经是非 root 用户,做兜底可写性检查。
mkdir -p /app/data 2>/dev/null || true
if ! touch /app/data/.write_test 2>/dev/null; then
  echo "警告: /app/data 无法写入。请确认宿主机挂载目录属主为容器 pwuser (uid=1000),"
  echo "或以 root 启动容器让 entrypoint 自动修复(默认行为)。"
fi
rm -f /app/data/.write_test 2>/dev/null || true

_check_settings

if [[ "${1:-}" == "gunicorn" ]]; then
  if [[ -z "${WEB_ADMIN_PASSWORD:-}" || -z "${WEB_CONFIG_KEY:-}" || -z "${WEB_SESSION_SECRET:-}" ]]; then
    echo "Web 模式需要 WEB_ADMIN_PASSWORD / WEB_CONFIG_KEY / WEB_SESSION_SECRET"
    exit 1
  fi
  export PYTHONPATH="/app/src${PYTHONPATH:+:$PYTHONPATH}"
  exec "$@"
fi

exec python3 src/main.py --config "$CONFIG_PATH" --mode "$DEPLOY_MODE" "$@"
