#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

MODE="${1:-internal}"
case "$MODE" in
  internal) ;;
  *)
    echo "当前 Docker + Mihomo 部署只支持内网模式: ./docker-deploy.sh [internal]"
    exit 1
    ;;
esac

if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 Docker，请先在部署机安装 Docker Engine 与 Compose 插件"
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "未检测到 docker compose 插件"
  exit 1
fi

if [[ ! -f config.yaml ]]; then
  cp config.example.yaml config.yaml
  echo "已生成 config.yaml，请启用 mail.enabled 并填写邮箱配置后重新执行"
  exit 1
fi

if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "已生成 .env，请填写 MIS 与邮箱凭据后重新执行"
  exit 1
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

if [[ -z "${MIS_USERNAME:-}" || -z "${MIS_PASSWORD:-}" ]]; then
  echo "请在 .env 填写 MIS_USERNAME 和 MIS_PASSWORD"
  exit 1
fi

if [[ -z "${WEB_ADMIN_PASSWORD:-}" || "$WEB_ADMIN_PASSWORD" == "change-this-admin-password" ]]; then
  echo "请在 .env 设置至少 10 位 WEB_ADMIN_PASSWORD"
  exit 1
fi

if [[ -z "${WEB_CONFIG_KEY:-}" || -z "${WEB_SESSION_SECRET:-}" ]]; then
  echo "请生成 WEB_CONFIG_KEY 与 WEB_SESSION_SECRET，命令见 .env.example"
  exit 1
fi

if [[ -z "${MIS_HTTP_PROXY:-}" ]]; then
  echo "请在 .env 设置 MIS_HTTP_PROXY 为小主机 Mihomo 的 HTTP/mixed 监听地址"
  exit 1
fi

export DEPLOY_MODE="$MODE"
docker compose up -d --build
docker compose ps
echo "管理页面: http://当前服务器:${WEB_PORT:-3011}"
echo "部署完成，查看日志: docker compose logs -f --tail=200"
